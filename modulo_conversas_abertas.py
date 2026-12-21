from datetime import datetime, timedelta
from google.cloud import firestore
from config_e_servicos import (
    db,
    FUSO_BR,
    NOMES_LOJAS,
    parse_timestamp_utc,
    verificar_janela_aberta,
    lead_esta_finalizado,
    chamar_gemini,
    enviar_e_registrar_mensagem
)

# Cadência para quem já interagiu: até 2 toques por dia bem espaçados
INTERVALOS_PADRAO_ABANDONO = {
    "etapa_1": 90,    # 1h30 após última msg
    "etapa_2": 360,   # 6h após etapa 1 (2º toque do dia)
    "etapa_3": 1380,  # ~23h (dia seguinte)
    "etapa_4": 1800,  # ~30h (2º toque do dia seguinte)
    "etapa_5": 2880,  # ~48h (3º dia)
    "etapa_6": 3600   # ~60h (último toque seguro dentro de 72h)
}

REMETENTES_CLIENTE = {"cliente", "client", "lead", "user", "usuario"}

def _normalizar_telefone_br(telefone):
    digits = "".join(filter(str.isdigit, str(telefone or "")))
    if not digits:
        return None
    if not digits.startswith("55") and len(digits) in [10, 11]:
        return f"55{digits}"
    return digits

def _parse_last_message_time(raw_str):
    """Converte '08/12/2026 15:02' (BR) para datetime em UTC."""
    if not raw_str or not isinstance(raw_str, str):
        return None
    try:
        dt_br = datetime.strptime(raw_str.strip(), "%d/%m/%Y %H:%M").replace(tzinfo=FUSO_BR)
        return dt_br.astimezone(parse_timestamp_utc(dt_br.isoformat()).tzinfo)
    except ValueError:
        return parse_timestamp_utc(raw_str)

def _obter_clientes_com_agenda_ativa(hoje_str, lojas_ativas):
    """Bloqueia cliente que tenha QUALQUER agenda em aberto (Finalizado == 'Não') de hoje em diante."""
    bloqueados = set()
    ag_stream = (
        db.collection("agendamentos")
        .where("Finalizado", "==", "Não")
        .where("storeId", "in", lojas_ativas)
        .where("Data", ">=", hoje_str)
        .stream()
    )
    for ag_doc in ag_stream:
        ag = ag_doc.to_dict()
        tel = _normalizar_telefone_br(ag.get("Telefone"))
        loja = ag.get("storeId") or "robmar-carros"
        if tel:
            bloqueados.add(f"{loja}:{tel}")
    return bloqueados

def _montar_resumo_contexto_cliente(dados):
    """Extrai sinais já carregados no documento do cliente (0 leituras extras no Firestore)."""
    linhas = []

    etapa_funil = dados.get("funnelStep")
    if etapa_funil is not None:
        linhas.append(f"- Etapa atual no funil: {etapa_funil}")

    pagamento = dados.get("paymentMethod") or (dados.get("cadastralData") or {}).get("paymentMethod")
    if pagamento:
        linhas.append(f"- Forma de pagamento: {pagamento}")

    veiculo_interesse = (dados.get("cadastralData") or {}).get("vehicleInterest") or dados.get("vehicleInterest")
    if veiculo_interesse:
        linhas.append(f"- Interesse declarado: {veiculo_interesse}")

    apresentados = dados.get("lastPresentedVehicles") or []
    if isinstance(apresentados, list) and apresentados:
        ultimo = apresentados[-1]
        if isinstance(ultimo, dict):
            marca = ultimo.get("brand") or ""
            modelo = ultimo.get("model") or ""
            nome_veiculo = f"{marca} {modelo}".strip()
            if nome_veiculo:
                linhas.append(f"- Último veículo apresentado (NÃO citar placa): {nome_veiculo}")

    return "\n".join(linhas) if linhas else "- Sem metadados extras; use apenas o histórico de mensagens."

def processar_conversas_abandonadas(cfg, meta_data, agora_utc, agora_br, clientes_processados, lojas_ativas):
    print("\n💬 [MÓDULO 2] Verificando conversas em andamento abandonadas...")

    if not lojas_ativas:
        print("⏸️ [MÓDULO 2] Nenhuma loja ativa para conversas abertas. Pulando.")
        return

    ia_cfg = cfg.get("iaConfig", {})
    nome_ia = ia_cfg.get("identidadeNome", "Stella")
    cargo_ia = ia_cfg.get("cargoIdentidade", "Consultora Digital de Vendas")

    intervalos_abandono = cfg.get("intervalosAbandonoMinutos", INTERVALOS_PADRAO_ABANDONO)
    max_etapas_abandono = int(cfg.get("totalEtapasAbandono", len(intervalos_abandono)))

    hoje_str = agora_br.strftime("%Y-%m-%d")
    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    clientes_com_agenda = _obter_clientes_com_agenda_ativa(hoje_str, lojas_ativas)

    limite_recente_utc = agora_utc - timedelta(days=4)
    total_resgates = 0
    total_bloqueados_ia = 0

    for loja_id in lojas_ativas:
        clientes_ref = db.collection("conversas").document(loja_id).collection("clientes")

        # FILTRO DIRETO NO FIRESTORE: apenas conversas aguardando resposta do cliente
        query_clientes = clientes_ref.where("lastMessageDirection", "==", "outbound")

        for doc in query_clientes.stream():
            cliente_id = doc.id
            chave_unica = f"{loja_id}:{cliente_id}"

            if chave_unica in clientes_processados or chave_unica in clientes_com_agenda:
                continue

            dados = doc.to_dict()

            # Pula imediatamente quem já foi finalizado ou bloqueado pela IA por desinteresse/recusa
            if lead_esta_finalizado(dados) or dados.get("reativacaoBloqueada") is True:
                continue

            # Trava rápida: se já houve reativação nos últimos 60 minutos, pula sem ler mensagens
            ts_ultima_reat = parse_timestamp_utc(dados.get("ultimaReativacaoEm"))
            if ts_ultima_reat and (agora_utc - ts_ultima_reat).total_seconds() < 3600:
                continue

            # Limite diário: no máximo 2 reativações por dia para quem já respondeu
            if dados.get("reativacoesData") == hoje_str and int(dados.get("reativacoesHoje", 0)) >= 2:
                continue

            # Corte rápido por data antes de abrir a subcoleção 'mensagens'
            media_src_doc = str(dados.get("mediaSource") or dados.get("midia") or "").lower()
            is_social_direto = media_src_doc in ["facebook", "instagram"]
            ts_last_msg_doc = _parse_last_message_time(dados.get("lastMessageTime"))
            ts_entrada = parse_timestamp_utc(dados.get("dataEntrada"))
            ts_ref_doc = ts_last_msg_doc or ts_ultima_reat or ts_entrada

            if not is_social_direto and ts_ref_doc and ts_ref_doc < limite_recente_utc:
                continue

            etapa_abandono = int(dados.get("abandonoEtapa", 0))
            if etapa_abandono >= max_etapas_abandono and ts_last_msg_doc and ts_ultima_reat and ts_last_msg_doc <= ts_ultima_reat:
                continue

            # Carrega as últimas 12 mensagens apenas para quem passou pelos filtros acima
            msgs_stream = (
                doc.reference.collection("mensagens")
                .order_by("timestamp", direction=firestore.Query.DESCENDING)
                .limit(12)
                .stream()
            )
            historico = [m.to_dict() for m in msgs_stream]
            if not historico:
                continue

            # Verifica se o cliente JÁ interagiu pelo menos uma vez na conversa
            cliente_ja_interagiu = any(
                (m.get("sender") or "").lower() in REMETENTES_CLIENTE
                for m in historico
            )
            if not cliente_ja_interagiu:
                continue  # Pertence ao Módulo 3 (Leads sem resposta inicial)

            # A última mensagem precisa ser da loja/vendedor/IA
            ultima_msg = historico[0]
            remetente_ultima = (ultima_msg.get("sender") or "").lower()
            if remetente_ultima in REMETENTES_CLIENTE:
                continue

            # Se o cliente respondeu após a última reativação, reinicia a régua da etapa 1
            if etapa_abandono > 0 and ts_ultima_reat:
                ts_ultima_cliente = None
                for m in historico:
                    if (m.get("sender") or "").lower() in REMETENTES_CLIENTE:
                        ts_ultima_cliente = parse_timestamp_utc(m.get("timestamp"))
                        break
                if ts_ultima_cliente and ts_ultima_cliente > ts_ultima_reat:
                    etapa_abandono = 0

            if etapa_abandono >= max_etapas_abandono:
                continue

            # Valida se a janela (72h Campanha / 24h Orgânico / Ilimitado Direct) ainda está aberta
            janela_ok, horas_restantes, media_source = verificar_janela_aberta(dados, historico, agora_utc)
            if not janela_ok:
                continue

            # Mede o silêncio a partir da ÚLTIMA mensagem enviada no chat
            ts_referencia_silencio = parse_timestamp_utc(ultima_msg.get("timestamp"))
            if not ts_referencia_silencio:
                continue

            minutos_silencio = (agora_utc - ts_referencia_silencio).total_seconds() / 60.0
            proxima_etapa = etapa_abandono + 1
            tempo_exigido = intervalos_abandono.get(f"etapa_{proxima_etapa}")

            if tempo_exigido is None or minutos_silencio < float(tempo_exigido):
                continue

            # Monta histórico cronológico para a IA avaliar intenção + gerar mensagem contextual
            historico_cronologico = list(reversed(historico))
            linhas_hist = []
            for m in historico_cronologico:
                txt = m.get("text")
                if txt:
                    rem = m.get("senderName") or m.get("sender") or "Atendimento"
                    linhas_hist.append(f"{rem}: {txt}")

            historico_str = "\n".join(linhas_hist[-10:])
            contexto_estruturado = _montar_resumo_contexto_cliente(dados)
            nome_cliente = (
                dados.get("cadastralData", {}).get("clientName")
                or dados.get("clientName")
                or "Cliente"
            ).split()[0]
            nome_loja = NOMES_LOJAS.get(loja_id, "Grupo Robmar")

            prompt = f"""Você é {nome_ia}, {cargo_ia} da {nome_loja}.
O cliente {nome_cliente} iniciou atendimento conosco, mas parou de responder.
Esta é a tentativa de retomada nº {proxima_etapa} de {max_etapas_abandono}.

Contexto estruturado do lead:
{contexto_estruturado}

Histórico recente da conversa:
{historico_str}

PASSO 1 — VERIFICAÇÃO OBRIGATÓRIA DE RECUSA / DESINTERESSE (ANTI-SPAM):
Analise com atenção as mensagens do cliente acima.
Se o cliente demonstrou que:
- Não tem mais interesse ou desistiu da compra;
- Vai deixar mais para frente / só no futuro / sem previsão;
- Já comprou em outro lugar;
- Pediu para parar, cancelar ou não receber mais mensagens;
- Demonstrou irritação com as mensagens ou disse que é spam/engano;
Responda APENAS com a palavra exata: BLOQUEAR_REATIVACAO

PASSO 2 — IDENTIFIQUE O ÚLTIMO PONTO DE IMPORTÂNCIA E CONTINUE DALI:
Identifique exatamente onde a conversa parou e continue de forma natural como um humano:
- Se parou PEDINDO DADOS (CPF, CNH, nascimento, renda, e-mail etc.): retome pedindo especificamente o dado que ficou pendente de forma leve.
- Se parou APRESENTANDO UM PRODUTO: cite o modelo (sem placa) e pergunte o que achou ou se prefere ver outra opção.
- Se parou em QUALIFICAÇÃO / FORMA DE PAGAMENTO: continue perguntando o que faltou para avançar (ex.: se prefere avaliar troca ou financiamento).
- Se parou TENTANDO AGENDAR (apenas se já houver pré-aprovação ou convite claro no histórico): retome perguntando qual melhor dia ou período para vir na loja.

Regras obrigatórias de estilo:
1. Escreva NO MÁXIMO 1 LINHA CURTA (até 130 caracteres), natural e direta para WhatsApp, terminando com uma pergunta leve.
2. PROIBIDO usar frases robóticas como "notei que não respondeu", "passando para lembrar", "ainda tem interesse?" ou "retomando nosso contato".
3. NUNCA afirme ou prometa aprovação de financiamento/crédito.
4. NUNCA trate sobre parcelas, valores ou placa de veículo.
5. Não use markdown, asteriscos, aspas, quebras de linha ou excesso de emojis. Retorne apenas a frase pronta."""

            texto_envio = chamar_gemini(prompt, ia_cfg)
            if not texto_envio:
                continue

            texto_limpo = " ".join(texto_envio.splitlines()).strip()

            # AÇÃO DE PROTEÇÃO: IA detectou recusa/desinteresse/adiamento -> bloqueia permanentemente
            if "BLOQUEAR_REATIVACAO" in texto_limpo.upper():
                doc.reference.update({
                    "reativacaoBloqueada": True,
                    "motivoBloqueioReativacao": "ia_detectou_recusa_ou_desinteresse",
                    "bloqueadoReativacaoEm": agora_iso
                })
                print(f"🛑 [ANTI-SPAM] {chave_unica} bloqueado pela IA (recusa/desinteresse detectado).")
                total_bloqueados_ia += 1
                continue

            qtd_hoje_anterior = int(dados.get("reativacoesHoje", 0)) if dados.get("reativacoesData") == hoje_str else 0
            nova_qtd_hoje = qtd_hoje_anterior + 1

            # TRAVA ANTI-DUPLICIDADE: grava ANTES de chamar a API da Meta
            doc.reference.update({
                "abandonoEtapa": proxima_etapa,
                "ultimaReativacaoEm": agora_iso,
                "reativacoesData": hoje_str,
                "reativacoesHoje": nova_qtd_hoje
            })

            sucesso = enviar_e_registrar_mensagem(
                doc_cliente_ref=doc.reference,
                dados_cliente=dados,
                texto=texto_limpo,
                meta_data=meta_data,
                ia_cfg=ia_cfg,
                agora_utc=agora_utc,
                agora_br=agora_br,
                tipo_acao="resgate_conversa_aberta",
                metadados_extra={
                    "abandonoEtapa": proxima_etapa,
                    "reativacoesData": hoje_str,
                    "reativacoesHoje": nova_qtd_hoje
                }
            )

            if sucesso:
                doc.reference.collection("reativacoes").document(f"abandono_etapa_{proxima_etapa}").set({
                    "tipo": "conversa_aberta",
                    "etapa": proxima_etapa,
                    "mediaSource": media_source,
                    "horasRestantesJanela": horas_restantes,
                    "mensagemEnviada": texto_limpo,
                    "enviadoPor": nome_ia,
                    "timestamp": agora_iso
                })
                clientes_processados.add(chave_unica)
                total_resgates += 1
            else:
                # Se falhou na Meta, reverte a etapa e a contagem diária
                doc.reference.update({
                    "abandonoEtapa": etapa_abandono,
                    "reativacoesHoje": qtd_hoje_anterior
                })

    print(f"💬 [MÓDULO 2] Concluído. Conversas retomadas: {total_resgates} | Bloqueados pela IA (anti-spam): {total_bloqueados_ia}")
