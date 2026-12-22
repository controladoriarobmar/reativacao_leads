from datetime import datetime
from google.cloud import firestore
from config_e_servicos import (
    db,
    FUSO_BR,
    NOMES_LOJAS,
    parse_timestamp_utc,
    verificar_janela_aberta,
    lead_esta_finalizado,
    chamar_gemini,
    enviar_e_registrar_mensagem,
    enviar_e_registrar_template_visita_robmar
)

CHAVES_CRIACAO = ["createdAt", "dataCriacao", "dataCadastro", "criadoEm", "timestamp", "dataEntrada"]
REMETENTES_CLIENTE = {"cliente", "client", "lead", "user", "usuario"}
REMETENTES_AUTOMACAO = {"stella", "stella ia", "ia", "bot", "sistema", "system"}

def _normalizar_telefone_br(telefone):
    digits = "".join(filter(str.isdigit, str(telefone or "")))
    if not digits:
        return None
    if not digits.startswith("55") and len(digits) in [10, 11]:
        return f"55{digits}"
    return digits

def _parse_data_visita(raw_data):
    """Aceita 'YYYY-MM-DD' ou 'DD/MM/YYYY' e retorna (data_iso, data_br)."""
    if not raw_data:
        return None, ""
    texto = str(raw_data).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(texto, fmt)
            return dt.strftime("%Y-%m-%d"), dt.strftime("%d/%m")
        except ValueError:
            continue
    return texto, texto

def _obter_data_criacao_br(ag_doc, ag_dict):
    # 1. Tenta ler dos campos gravados no documento
    for chave in CHAVES_CRIACAO:
        val = ag_dict.get(chave)
        if not val:
            continue
        if isinstance(val, str) and len(val.strip()) == 10 and "-" in val:
            return val.strip()
        ts = parse_timestamp_utc(val)
        if ts:
            return ts.astimezone(FUSO_BR).strftime("%Y-%m-%d")

    # 2. Fallback: usa o metadado nativo create_time do próprio documento no Firestore
    if getattr(ag_doc, "create_time", None):
        return ag_doc.create_time.astimezone(FUSO_BR).strftime("%Y-%m-%d")

    return None

def _humano_assumiu_conversa(historico, hoje_str, ultima_tentativa_ts):
    """Retorna True se um atendente humano enviou mensagem hoje ou após a última tentativa da IA."""
    for m in historico:
        remetente = str(m.get("sender") or "").strip().lower()
        if not remetente or remetente in REMETENTES_CLIENTE or remetente in REMETENTES_AUTOMACAO:
            continue
        # Se tem tipoAutomacao gravado, foi disparo automático e não humano
        if m.get("tipoAutomacao"):
            continue

        ts_msg = parse_timestamp_utc(m.get("timestamp"))
        if not ts_msg:
            continue

        # Se um humano falou após a última tentativa da Stella IA, bloqueia
        if ultima_tentativa_ts and ts_msg > ultima_tentativa_ts:
            return True

        # Se um humano já falou com o cliente hoje, bloqueia o disparo automático do dia
        if ts_msg.astimezone(FUSO_BR).strftime("%Y-%m-%d") == hoje_str:
            return True

    return False

def processar_agendamentos(cfg, meta_data, agora_utc, agora_br, clientes_processados, lojas_ativas):
    print("\n📅 [MÓDULO 1] Verificando agendamentos ativos (apenas Visitas)...")

    if not lojas_ativas:
        print("⏸️ [MÓDULO 1] Nenhuma loja ativa para agendamentos. Pulando.")
        return

    # Janela exclusiva para confirmação de visitas: 08:00 às 17:00
    if agora_br.hour < 8 or agora_br.hour >= 17:
        print("⛔ [MÓDULO 1] Fora da janela de confirmação de visitas (08:00 às 17:00). Pulando.")
        return

    ia_cfg = cfg.get("iaConfig", {})
    nome_ia = ia_cfg.get("identidadeNome", "Stella")
    cargo_ia = ia_cfg.get("cargoIdentidade", "Consultora Digital de Vendas")

    hoje_str = agora_br.strftime("%Y-%m-%d")
    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    # QUERY OTIMIZADA: busca apenas VISITAS ativas, de hoje para frente e das lojas liberadas no painel
    agendamentos_stream = (
        db.collection("agendamentos")
        .where("Status", "==", "Agendada")
        .where("Finalizado", "==", "Não")
        .where("Tipo", "==", "VISITA")
        .where("storeId", "in", lojas_ativas)
        .where("Data", ">=", hoje_str)
        .stream()
    )

    total_disparos = 0

    for ag_doc in agendamentos_stream:
        ag = ag_doc.to_dict()

        if str(ag.get("Confirmado", "")).lower() in ["sim", "true", "confirmado"]:
            continue

        # Regra: se o agendamento foi criado hoje, nunca dispara hoje (vale para hoje e para dias futuros)
        data_criacao_str = _obter_data_criacao_br(ag_doc, ag)
        if data_criacao_str == hoje_str:
            continue

        data_visita = ag.get("Data")
        data_iso, data_br = _parse_data_visita(data_visita)
        hora_visita = ag.get("Hora", "10:00")
        loja_id = ag.get("storeId") or "robmar-carros"

        telefone = _normalizar_telefone_br(ag.get("Telefone"))
        if not telefone or f"{loja_id}:{telefone}" in clientes_processados:
            continue

        ultima_tentativa_ts = parse_timestamp_utc(ag.get("ultimaConfirmacaoEm"))
        tentativas = int(ag.get("tentativasConfirmacao", 0))
        is_hoje = (data_iso == hoje_str)

        if is_hoje:
            try:
                dt_visita = datetime.strptime(f"{data_iso} {hora_visita}", "%Y-%m-%d %H:%M").replace(tzinfo=FUSO_BR)
                if agora_br >= dt_visita:
                    continue
            except ValueError:
                pass

            # Agendamentos do dia (criados em dias anteriores): insiste de 1 em 1 hora (60 minutos)
            if ultima_tentativa_ts:
                minutos_desde_ultimo = (agora_utc - ultima_tentativa_ts).total_seconds() / 60.0
                if minutos_desde_ultimo < 60.0:
                    continue
        else:
            # Agendamentos futuros (criados em dias anteriores): envia no máximo 1 vez por dia
            if ultima_tentativa_ts:
                data_ultimo_envio_br = ultima_tentativa_ts.astimezone(FUSO_BR).strftime("%Y-%m-%d")
                if data_ultimo_envio_br == hoje_str:
                    continue

        doc_cliente_ref = db.collection("conversas").document(loja_id).collection("clientes").document(telefone)
        doc_cliente = doc_cliente_ref.get()

        if not doc_cliente.exists:
            continue

        dados_cliente = doc_cliente.to_dict()
        if lead_esta_finalizado(dados_cliente):
            continue

        msgs_stream = (
            doc_cliente_ref.collection("mensagens")
            .order_by("timestamp", direction=firestore.Query.DESCENDING)
            .limit(10)
            .stream()
        )
        historico = [m.to_dict() for m in msgs_stream]

        # Se um atendente humano já interagiu no chat hoje ou após a última tentativa da IA, não atropela
        if _humano_assumiu_conversa(historico, hoje_str, ultima_tentativa_ts):
            continue

        # Se o cliente respondeu após o último toque, aguarda resposta do fluxo antes de insistir
        if historico and ultima_tentativa_ts:
            ultima_msg = historico[0]
            if (ultima_msg.get("sender") or "").lower() in REMETENTES_CLIENTE:
                ts_msg_cliente = parse_timestamp_utc(ultima_msg.get("timestamp"))
                if ts_msg_cliente and ts_msg_cliente > ultima_tentativa_ts:
                    continue

        if not dados_cliente.get("mediaSource") and ag.get("Mídia"):
            dados_cliente["mediaSource"] = ag.get("Mídia")

        janela_ok, _, _ = verificar_janela_aberta(dados_cliente, historico, agora_utc)

        # CENÁRIO A: Janela fechada -> dispara template APENAS 1x/dia e SOMENTE para robmar-carros
        if not janela_ok:
            if loja_id != "robmar-carros":
                continue

            if ag.get("templateConfirmacaoData") == hoje_str:
                continue

            # Trava anti-duplicidade ANTES de chamar a API da Meta
            ag_doc.reference.update({
                "templateConfirmacaoData": hoje_str,
                "ultimaConfirmacaoEm": agora_iso
            })

            sucesso_tpl = enviar_e_registrar_template_visita_robmar(
                doc_cliente_ref=doc_cliente_ref,
                dados_cliente=dados_cliente,
                meta_data=meta_data,
                ia_cfg=ia_cfg,
                agora_utc=agora_utc,
                agora_br=agora_br
            )

            if sucesso_tpl:
                ag_doc.reference.update({"tentativasConfirmacao": tentativas + 1})
                clientes_processados.add(f"{loja_id}:{telefone}")
                total_disparos += 1
            else:
                # Se falhou na Meta, libera a flag para poder tentar novamente depois
                ag_doc.reference.update({"templateConfirmacaoData": firestore.DELETE_FIELD})
            continue

        # CENÁRIO B: Janela aberta -> envia mensagem personalizada via IA
        nome_cliente = (ag.get("Nome") or dados_cliente.get("clientName") or "Cliente").split()[0]
        veiculo = ag.get("Veículo") or "veículo de interesse"
        nome_unidade = NOMES_LOJAS.get(loja_id, ag.get("Unidade") or "nossa loja")

        if is_hoje:
            contexto_momento = (
                f"A visita está agendada para HOJE ({data_br}) às {hora_visita} na {nome_unidade}. "
                f"Esta é a tentativa de confirmação nº {tentativas + 1}. "
                "Peça de forma simpática, leve e objetiva para o cliente confirmar se está tudo certo para o horário combinado."
            )
        else:
            contexto_momento = (
                f"A visita está agendada para o dia {data_br} às {hora_visita} na {nome_unidade}. "
                "Faça um acompanhamento cordial reforçando que o veículo e o consultor estarão aguardando, "
                "perguntando se ele precisa de alguma informação adicional ou localização antes do dia."
            )

        prompt = f"""Você é {nome_ia}, {cargo_ia} da {nome_unidade}.
Cliente: {nome_cliente}
Veículo agendado: {veiculo}
Situação: {contexto_momento}

Escreva uma mensagem curta e natural para WhatsApp (máximo 3 frases), sem parecer robótica, sem usar markdown/asteriscos e sem usar colchetes.
Não envie em hipotese alguma na mensagem de confirmação a placa do veiculo."""

        texto_envio = chamar_gemini(prompt, ia_cfg)
        if not texto_envio:
            continue

        # Trava anti-duplicidade ANTES de disparar a mensagem
        ag_doc.reference.update({"ultimaConfirmacaoEm": agora_iso})

        sucesso = enviar_e_registrar_mensagem(
            doc_cliente_ref=doc_cliente_ref,
            dados_cliente=dados_cliente,
            texto=texto_envio,
            meta_data=meta_data,
            ia_cfg=ia_cfg,
            agora_utc=agora_utc,
            agora_br=agora_br,
            tipo_acao="confirmacao_agendamento"
        )

        if sucesso:
            ag_doc.reference.update({"tentativasConfirmacao": tentativas + 1})
            clientes_processados.add(f"{loja_id}:{telefone}")
            total_disparos += 1

    print(f"📅 [MÓDULO 1] Concluído. Confirmações de visita enviadas: {total_disparos}")
