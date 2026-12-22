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
    enviar_e_registrar_template_visita_robmar,
    enviar_e_registrar_template_visita_outros_dias_robmar
)

CHAVES_CRIACAO = ["createdAt", "dataCriacao", "dataCadastro", "criadoEm", "timestamp", "dataEntrada"]
REMETENTES_CLIENTE = {"cliente", "client", "lead", "user", "usuario"}
REMETENTES_AUTOMACAO = {"stella", "stella ia", "ia", "bot", "sistema", "system"}
DIAS_SEMANA_PT = {
    0: "segunda-feira",
    1: "terça-feira",
    2: "quarta-feira",
    3: "quinta-feira",
    4: "sexta-feira",
    5: "sábado",
    6: "domingo"
}

def _normalizar_telefone_br(telefone):
    digits = "".join(filter(str.isdigit, str(telefone or "")))
    if not digits:
        return None
    if not digits.startswith("55") and len(digits) in [10, 11]:
        return f"55{digits}"
    return digits

def _parse_data_visita(raw_data):
    """Aceita 'YYYY-MM-DD' ou 'DD/MM/YYYY' e retorna (data_iso, data_br, dt_date, dia_semana_texto)."""
    if not raw_data:
        return None, "", None, ""
    texto = str(raw_data).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(texto, fmt)
            data_br = dt.strftime("%d/%m")
            dia_semana = DIAS_SEMANA_PT.get(dt.weekday(), "")
            data_dia_semana = f"{dia_semana} ({data_br})" if dia_semana else data_br
            return dt.strftime("%Y-%m-%d"), data_br, dt.date(), data_dia_semana
        except ValueError:
            continue
    return None, texto, None, texto

def _obter_data_criacao_br(ag_doc, ag_dict):
    for chave in CHAVES_CRIACAO:
        val = ag_dict.get(chave)
        if not val:
            continue
        if isinstance(val, str) and len(val.strip()) == 10 and "-" in val:
            return val.strip()
        ts = parse_timestamp_utc(val)
        if ts:
            return ts.astimezone(FUSO_BR).strftime("%Y-%m-%d")

    if getattr(ag_doc, "create_time", None):
        return ag_doc.create_time.astimezone(FUSO_BR).strftime("%Y-%m-%d")

    return None

def _humano_assumiu_conversa(historico, hoje_str, ultima_tentativa_ts):
    for m in historico:
        remetente = str(m.get("sender") or "").strip().lower()
        if not remetente or remetente in REMETENTES_CLIENTE or remetente in REMETENTES_AUTOMACAO:
            continue
        if m.get("tipoAutomacao"):
            continue

        ts_msg = parse_timestamp_utc(m.get("timestamp"))
        if not ts_msg:
            continue

        if ultima_tentativa_ts and ts_msg > ultima_tentativa_ts:
            return True

        if ts_msg.astimezone(FUSO_BR).strftime("%Y-%m-%d") == hoje_str:
            return True

    return False

def processar_agendamentos(cfg, meta_data, agora_utc, agora_br, clientes_processados, lojas_ativas):
    print("\n📅 [MÓDULO 1] Verificando agendamentos ativos (futuras, hoje e reagendamento no-show)...")

    if not lojas_ativas:
        print("⏸️ [MÓDULO 1] Nenhuma loja ativa para agendamentos. Pulando.")
        return

    if agora_br.hour < 8 or agora_br.hour >= 17:
        print("⛔ [MÓDULO 1] Fora da janela de confirmação de visitas (08:00 às 17:00). Pulando.")
        return

    ia_cfg = cfg.get("iaConfig", {})
    nome_ia = ia_cfg.get("identidadeNome", "Stella")
    cargo_ia = ia_cfg.get("cargoIdentidade", "Consultora Digital de Vendas")

    hoje_date = agora_br.date()
    hoje_str = agora_br.strftime("%Y-%m-%d")
    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    # SEM filtro de Data em string no Firestore (evita bug "21/12/2026" > "2026-12-22")
    agendamentos_stream = (
        db.collection("agendamentos")
        .where("Status", "==", "Agendada")
        .where("Finalizado", "==", "Não")
        .where("Tipo", "==", "VISITA")
        .where("storeId", "in", lojas_ativas)
        .stream()
    )

    total_disparos = 0

    for ag_doc in agendamentos_stream:
        ag = ag_doc.to_dict()

        if str(ag.get("Confirmado", "")).lower() in ["sim", "true", "confirmado"]:
            continue

        # Regra: se o agendamento foi criado hoje, nunca dispara hoje
        data_criacao_str = _obter_data_criacao_br(ag_doc, ag)
        if data_criacao_str == hoje_str:
            continue

        data_visita = ag.get("Data")
        data_iso, data_br, dt_visita_date, data_dia_semana = _parse_data_visita(data_visita)
        if not dt_visita_date:
            continue

        dias_diferenca = (dt_visita_date - hoje_date).days
        is_passada = dias_diferenca < 0
        is_hoje = dias_diferenca == 0

        # Ignora agendamentos passados há mais de 3 dias
        if is_passada and dias_diferenca < -3:
            continue

        hora_visita = ag.get("Hora", "10:00")
        loja_id = ag.get("storeId") or "robmar-carros"

        telefone = _normalizar_telefone_br(ag.get("Telefone"))
        if not telefone or f"{loja_id}:{telefone}" in clientes_processados:
            continue

        ultima_tentativa_ts = parse_timestamp_utc(ag.get("ultimaConfirmacaoEm"))
        tentativas = int(ag.get("tentativasConfirmacao", 0))

        if is_hoje:
            try:
                dt_visita = datetime.strptime(f"{data_iso} {hora_visita}", "%Y-%m-%d %H:%M").replace(tzinfo=FUSO_BR)
                if agora_br >= dt_visita:
                    # Se o horário da visita de hoje já passou, trata como reagendamento (no-show)
                    is_hoje = False
                    is_passada = True
            except ValueError:
                pass

            if is_hoje and ultima_tentativa_ts:
                minutos_desde_ultimo = (agora_utc - ultima_tentativa_ts).total_seconds() / 60.0
                if minutos_desde_ultimo < 60.0:
                    continue
        else:
            # Futuras ou passadas (reagendamento no-show): no máximo 1x por dia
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

        if _humano_assumiu_conversa(historico, hoje_str, ultima_tentativa_ts):
            continue

        if historico and ultima_tentativa_ts:
            ultima_msg = historico[0]
            if (ultima_msg.get("sender") or "").lower() in REMETENTES_CLIENTE:
                ts_msg_cliente = parse_timestamp_utc(ultima_msg.get("timestamp"))
                if ts_msg_cliente and ts_msg_cliente > ultima_tentativa_ts:
                    continue

        if not dados_cliente.get("mediaSource") and ag.get("Mídia"):
            dados_cliente["mediaSource"] = ag.get("Mídia")

        janela_ok, _, _ = verificar_janela_aberta(dados_cliente, historico, agora_utc)
        nome_cliente = (ag.get("Nome") or dados_cliente.get("clientName") or "Cliente").split()[0]

        # CENÁRIO A: Janela fechada -> template 1x/dia somente para robmar-carros
        if not janela_ok:
            if is_passada or loja_id != "robmar-carros":
                continue

            if ag.get("templateConfirmacaoData") == hoje_str:
                continue

            ag_doc.reference.update({
                "templateConfirmacaoData": hoje_str,
                "ultimaConfirmacaoEm": agora_iso
            })

            if is_hoje:
                sucesso_tpl = enviar_e_registrar_template_visita_robmar(
                    doc_cliente_ref=doc_cliente_ref,
                    dados_cliente=dados_cliente,
                    meta_data=meta_data,
                    ia_cfg=ia_cfg,
                    agora_utc=agora_utc,
                    agora_br=agora_br
                )
            else:
                sucesso_tpl = enviar_e_registrar_template_visita_outros_dias_robmar(
                    doc_cliente_ref=doc_cliente_ref,
                    dados_cliente=dados_cliente,
                    meta_data=meta_data,
                    ia_cfg=ia_cfg,
                    agora_utc=agora_utc,
                    agora_br=agora_br,
                    nome_cliente=nome_cliente,
                    data_dia_semana=data_dia_semana,
                    hora_visita=hora_visita
                )

            if sucesso_tpl:
                ag_doc.reference.update({"tentativasConfirmacao": tentativas + 1})
                clientes_processados.add(f"{loja_id}:{telefone}")
                total_disparos += 1
            else:
                ag_doc.reference.update({"templateConfirmacaoData": firestore.DELETE_FIELD})
            continue

        # CENÁRIO B: Janela aberta -> envia mensagem personalizada via IA
        veiculo = ag.get("Veículo") or "veículo de interesse"
        nome_unidade = NOMES_LOJAS.get(loja_id, ag.get("Unidade") or "nossa loja")

        if is_passada:
            tipo_acao = "resgate_no_show"
            referencia_dia = "ontem" if dias_diferenca == -1 else f"na {data_dia_semana}"
            contexto_momento = (
                f"A visita do cliente estava agendada para {referencia_dia} às {hora_visita} na {nome_unidade}, "
                "mas o cliente não compareceu (ou não avisou se teve algum imprevisto). "
                "Mande uma mensagem leve, simpática e sem cobrança perguntando se aconteceu algum imprevisto "
                "e oferecendo reagendar um novo dia e horário para conhecer o veículo."
            )
        elif is_hoje:
            tipo_acao = "confirmacao_agendamento"
            contexto_momento = (
                f"A visita está agendada para HOJE ({data_br}) às {hora_visita} na {nome_unidade}. "
                f"Esta é a tentativa de confirmação nº {tentativas + 1}. "
                "Peça de forma simpática, leve e objetiva para o cliente confirmar se está tudo certo para o horário combinado."
            )
        else:
            tipo_acao = "confirmacao_agendamento"
            contexto_momento = (
                f"A visita está agendada para {data_dia_semana} às {hora_visita} na {nome_unidade}. "
                "Faça um acompanhamento cordial reforçando que o veículo e o consultor estarão aguardando, "
                "perguntando se ele precisa de alguma informação adicional ou localização antes do dia."
            )

        prompt = f"""Você é {nome_ia}, {cargo_ia} da {nome_unidade}.
Cliente: {nome_cliente}
Veículo agendado: {veiculo}
Situação: {contexto_momento}

Escreva uma mensagem curta e natural para WhatsApp (máximo 2 ou 3 frases), sem parecer robótica, sem usar markdown/asteriscos e sem usar colchetes.
Não envie em hipótese alguma na mensagem a placa do veículo."""

        texto_envio = chamar_gemini(prompt, ia_cfg)
        if not texto_envio:
            continue

        ag_doc.reference.update({"ultimaConfirmacaoEm": agora_iso})

        sucesso = enviar_e_registrar_mensagem(
            doc_cliente_ref=doc_cliente_ref,
            dados_cliente=dados_cliente,
            texto=texto_envio,
            meta_data=meta_data,
            ia_cfg=ia_cfg,
            agora_utc=agora_utc,
            agora_br=agora_br,
            tipo_acao=tipo_acao
        )

        if sucesso:
            ag_doc.reference.update({"tentativasConfirmacao": tentativas + 1})
            clientes_processados.add(f"{loja_id}:{telefone}")
            total_disparos += 1

    print(f"📅 [MÓDULO 1] Concluído. Mensagens de agendamento enviadas: {total_disparos}")
