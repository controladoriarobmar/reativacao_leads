from datetime import datetime, timedelta
from google.cloud import firestore
from config_e_servicos import (
    db,
    FUSO_BR,
    NOMES_LOJAS,
    parse_timestamp_utc,
    verificar_janela_aberta,
    obter_limite_janela_horas,
    lead_esta_finalizado,
    chamar_gemini,
    enviar_e_registrar_mensagem
)

# Cadência para quem já interagiu (Módulo 2): até 2 toques por dia bem espaçados
INTERVALOS_PADRAO_ABANDONO = {
    "etapa_1": 90,    # 1h30 após última msg
    "etapa_2": 360,   # 6h após etapa 1 (2º toque do dia)
    "etapa_3": 1380,  # ~23h (dia seguinte)
    "etapa_4": 1800,  # ~30h (2º toque do dia seguinte)
    "etapa_5": 2880,  # ~48h (3º dia)
    "etapa_6": 3600   # ~60h (último toque seguro dentro de 72h)
}

# Cadência para quem NUNCA respondeu (Módulo 3): 1 toque por dia, bem espaçado
INTERVALOS_PADRAO_LEAD_NOVO = {
    "etapa_1": 180,   # 3h após abordagem inicial sem resposta
    "etapa_2": 1200,  # ~20h após etapa 1 (dia seguinte)
    "etapa_3": 1380   # ~23h após etapa 2 (3º dia - apenas 72h ou sem expiração)
}

STATUS_EXCLUIDOS = ["finalizado", "vendido", "perdido", "desistiu", "cancelado", "encerrado"]
REMETENTES_CLIENTE = {"cliente", "client", "lead", "user", "usuario"}
REMETENTES_LOJA = {"vendedor", "bot", "stella", "ia", "stella ia"}

# Lista simples e explícita de bloqueio (evita falsos positivos da IA)
FRASES_BLOQUEIO_EXPLICITO = (
    # Desinteresse / desistência
    "não tenho interesse", "nao tenho interesse",
    "não tenho mais interesse", "nao tenho mais interesse",
    "sem interesse",
    "não quero", "nao quero",
    "não quero mais", "nao quero mais",
    "não vou querer", "nao vou querer",
    "desisti", "desistir", "vou desistir",
    "deixa pra lá", "deixa pra la", "deixa quieto",
    "pode cancelar", "cancela", "cancelar atendimento",
    "pode encerrar", "encerra o atendimento",
    # Já comprou
    "já comprei", "ja comprei",
    "já fechei", "ja fechei",
    "comprei em outro", "fechei em outro", "comprei outro",
    "não preciso mais", "nao preciso mais",
    # Pedido para parar / spam / engano
    "para de mandar", "pare de mandar",
    "não me mande", "nao me mande",
    "não manda mais", "nao manda mais",
    "não me ligue", "nao me ligue",
    "me remove", "remove meu número", "remove meu numero", "remover meu número",
    "tira meu número", "tira meu numero", "excluir meu número",
    "número errado", "numero errado", "foi engano", "engano",
    "é spam", "spam", "vou bloquear", "bloquear", "denunciar",
    # Adiamento longo / sem previsão
    "só ano que vem", "so ano que vem",
    "só pro ano que vem", "so pro ano que vem",
    "sem previsão", "sem previsao",
    "não vou comprar agora", "nao vou comprar agora",
    "mais pra frente te chamo", "quando quiser eu chamo",
)


def _normalizar_telefone_br(telefone):
    digits = "".join(filter(str.isdigit, str(telefone or "")))
    if not digits:
        return None
    if not digits.startswith("55") and len(digits) in [10, 11]:
        return f"55{digits}"
    return digits


def _parse_data_agenda_iso(raw_data):
    """Aceita 'YYYY-MM-DD' ou 'DD/MM/YYYY' e retorna string ISO 'YYYY-MM-DD'."""
    if not raw_data:
        return None
    texto = str(raw_data).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(texto, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _parse_last_message_time(raw_str):
    """Converte '08/12/2026 15:02' ou '19:15' (BR) para datetime em UTC sem quebrar o job."""
    if not raw_str or not isinstance(raw_str, str):
        return None
    texto = raw_str.strip()
    try:
        dt_br = datetime.strptime(texto, "%d/%m/%Y %H:%M").replace(tzinfo=FUSO_BR)
        return dt_br.astimezone(parse_timestamp_utc(dt_br.isoformat()).tzinfo)
    except ValueError:
        pass
    try:
        hora = datetime.strptime(texto, "%H:%M")
        agora_br = datetime.now(FUSO_BR)
        dt_br = agora_br.replace(hour=hora.hour, minute=hora.minute, second=0, microsecond=0)
        return dt_br.astimezone(parse_timestamp_utc(dt_br.isoformat()).tzinfo)
    except ValueError:
        pass
    try:
        return parse_timestamp_utc(texto)
    except Exception:
        return None


def _cliente_pediu_bloqueio_explicito(historico):
    """Verifica apenas na última mensagem de texto enviada pelo cliente se há recusa clara."""
    for m in historico:
        if (m.get("sender") or "").lower() in REMETENTES_CLIENTE:
            texto = (m.get("text") or "").strip().lower()
            if not texto:
                return None  # Ignora áudio sem transcrição / mídia
            for frase in FRASES_BLOQUEIO_EXPLICITO:
                if frase in texto:
                    return frase
            return None
    return None


def _obter_clientes_com_agenda_ativa(hoje_str, lojas_ativas):
    """Bloqueia cliente que tenha QUALQUER agenda em aberto (Finalizado == 'Não') de hoje em diante."""
    bloqueados = set()
    ag_docs = (
        db.collection("agendamentos")
        .where("Finalizado", "==", "Não")
        .where("storeId", "in", lojas_ativas)
        .get()
    )
    for ag_doc in ag_docs:
        ag = ag_doc.to_dict()
        data_iso = _parse_data_agenda_iso(ag.get("Data"))
        if data_iso and data_iso < hoje_str:
            continue
        tel = _normalizar_telefone_br(ag.get("Telefone"))
        loja = ag.get("storeId") or "robmar-carros"
        if tel:
            bloqueados.add(f"{loja}:{tel}")
    return bloqueados


def _obter_teto_tentativas_por_janela(media_source):
    """Define o máximo de tentativas para leads que nunca responderam."""
    limite_horas = obter_limite_janela_horas(media_source)
    if limite_horas == 24.0:
        return 2  # Orgânico 24h: no máximo 2 tentativas (1/dia)
    return 3      # Campanha 72h ou Direct sem expiração: no máximo 3 tentativas (1/dia)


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


def processar_reativacao_unificada(
    cfg,
    meta_data,
    agora_utc,
    agora_br,
    clientes_processados,
    lojas_conversas,
    lojas_sem_resposta
):
    print("\n🚀 [REATIVAÇÃO UNIFICADA] Varrendo conversas abertas e leads sem resposta em uma única passada...")

    set_conversas = set(lojas_conversas or [])
    set_sem_resposta = set(lojas_sem_resposta or [])
    todas_lojas = sorted(set_conversas | set_sem_resposta)

    if not todas_lojas:
        print("⏸️ [REATIVAÇÃO UNIFICADA] Nenhuma loja ativa. Pulando.")
        return

    ia_cfg = cfg.get("iaConfig", {})
    nome_ia = ia_cfg.get("identidadeNome", "Stella")
    cargo_ia = ia_cfg.get("cargoIdentidade", "Consultora Digital de Vendas")

    # Configs Módulo 2 (Conversas Abertas)
    intervalos_abandono = cfg.get("intervalosAbandonoMinutos", INTERVALOS_PADRAO_ABANDONO)
    max_etapas_abandono = int(cfg.get("totalEtapasAbandono", len(intervalos_abandono)))

    # Configs Módulo 3 (Leads sem Resposta)
    intervalos_cfg_novo = cfg.get("intervalosMinutos") or {}
    intervalos_lead_novo = {**INTERVALOS_PADRAO_LEAD_NOVO, **intervalos_cfg_novo}
    instrucoes_etapas = cfg.get("instrucoesEtapas", {})
    minimo_mensagens = int(cfg.get("minimoMensagens", 1))
    prompt_template_novo = cfg.get("promptTemplate", "")

    hoje_str = agora_br.strftime("%Y-%m-%d")
    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    limite_recente_utc = agora_utc - timedelta(days=4)

    # ÚNICA consulta de agendamentos para os dois fluxos
    clientes_com_agenda = _obter_clientes_com_agenda_ativa(hoje_str, todas_lojas)

    total_resgates = 0
    total_leads_novos = 0
    total_bloqueados_kw = 0

    for loja_id in todas_lojas:
        pode_conversa = loja_id in set_conversas
        pode_sem_resposta = loja_id in set_sem_resposta
        nome_loja = NOMES_LOJAS.get(loja_id, cfg.get("concessionaria", "Grupo Robmar"))

        clientes_ref = db.collection("conversas").document(loja_id).collection("clientes")

        # ÚNICA QUERY NO FIRESTORE: .get() fecha a conexão na hora (evita 504 DeadlineExceeded e erro _retry)
        query_clientes = (
            clientes_ref
            .where("lastMessageDirection", "==", "outbound")
            .where("status", "not-in", STATUS_EXCLUIDOS)
        )
        docs_clientes = list(query_clientes.get())

        for doc in docs_clientes:
            cliente_id = doc.id
            chave_unica = f"{loja_id}:{cliente_id}"

            if chave_unica in clientes_processados or chave_unica in clientes_com_agenda:
                continue

            dados = doc.to_dict()
            dados.setdefault("storeId", loja_id)

            if lead_esta_finalizado(dados) or dados.get("reativacaoBloqueada") is True:
                continue

            # Trava rápida global: se já houve reativação nos últimos 60 min, pula sem ler mensagens
            ts_ultima_reat = parse_timestamp_utc(dados.get("ultimaReativacaoEm"))
            if ts_ultima_reat and (agora_utc - ts_ultima_reat).total_seconds() < 3600:
                continue

            # Teto diário máximo considerando o que está ativo para a loja (2 para conversa, 1 para lead novo)
            qtd_hoje = int(dados.get("reativacoesHoje", 0)) if dados.get("reativacoesData") == hoje_str else 0
            limite_diario_loja = 2 if pode_conversa else 1
            if qtd_hoje >= limite_diario_loja:
                continue

            # Corte rápido por data antes de abrir a subcoleção 'mensagens'
            media_src_doc = str(dados.get("mediaSource") or dados.get("midia") or "").lower()
            is_social_direto = media_src_doc in ["facebook", "instagram"]
            ts_last_msg_doc = _parse_last_message_time(dados.get("lastMessageTime"))
            ts_entrada = parse_timestamp_utc(dados.get("dataEntrada"))
            ts_ref_doc = ts_last_msg_doc or ts_ultima_reat or ts_entrada

            if not is_social_direto and ts_ref_doc and ts_ref_doc < limite_recente_utc:
                continue

            # ÚNICA LEITURA DAS 12 MENSAGENS (.get() em vez de .stream())
            msgs_docs = (
                doc.reference.collection("mensagens")
                .order_by("timestamp", direction=firestore.Query.DESCENDING)
                .limit(12)
                .get()
            )
            historico = [m.to_dict() for m in msgs_docs]
            if not historico:
                continue

            ultima_msg = historico[0]
            remetente_ultima = (ultima_msg.get("sender") or "").lower()
            if remetente_ultima in REMETENTES_CLIENTE:
                continue

            cliente_ja_interagiu = any(
                (m.get("sender") or "").lower() in REMETENTES_CLIENTE
                for m in historico
            )

            # =========================================================================
            # FLUXO A — CONVERSA ABERTA (cliente já interagiu e parou no meio)
            # =========================================================================
            if cliente_ja_interagiu:
                if not pode_conversa or qtd_hoje >= 2:
                    continue

                # Trava anti-spam simples por palavra-chave explícita (0 chamadas à IA)
                frase_bloqueio = _cliente_pediu_bloqueio_explicito(historico)
                if frase_bloqueio:
                    doc.reference.update({
                        "reativacaoBloqueada": True,
                        "motivoBloqueioReativacao": f"palavra_chave:{frase_bloqueio}",
                        "bloqueadoReativacaoEm": agora_iso
                    })
                    print(f"🛑 [ANTI-SPAM KW] {chave_unica} bloqueado por recusa explícita ('{frase_bloqueio}').")
                    total_bloqueados_kw += 1
                    continue

                etapa_abandono = int(dados.get("abandonoEtapa", 0))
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

                janela_ok, horas_restantes, media_source = verificar_janela_aberta(dados, historico, agora_utc)
                if not janela_ok:
                    continue

                ts_referencia_silencio = parse_timestamp_utc(ultima_msg.get("timestamp"))
                if not ts_referencia_silencio:
                    continue

                minutos_silencio = (agora_utc - ts_referencia_silencio).total_seconds() / 60.0
                proxima_etapa = etapa_abandono + 1
                tempo_exigido = intervalos_abandono.get(f"etapa_{proxima_etapa}")
                if tempo_exigido is None or minutos_silencio < float(tempo_exigido):
                    continue

                historico_cronologico = list(reversed(historico))
                linhas_hist = [
                    f"{m.get('senderName') or m.get('sender') or 'Atendimento'}: {m.get('text')}"
                    for m in historico_cronologico if m.get("text")
                ]
                historico_str = "\n".join(linhas_hist[-10:])
                contexto_estruturado = _montar_resumo_contexto_cliente(dados)
                nome_cliente = (
                    dados.get("cadastralData", {}).get("clientName")
                    or dados.get("clientName")
                    or "Cliente"
                ).split()[0]

                prompt = f"""Você é {nome_ia}, {cargo_ia} da {nome_loja}.
O cliente {nome_cliente} iniciou atendimento conosco, mas parou de responder.
Esta é a tentativa de retomada nº {proxima_etapa} de {max_etapas_abandono}.

Contexto estruturado do lead:
{contexto_estruturado}

Histórico recente da conversa:
{historico_str}

OBJETIVO — IDENTIFIQUE O ÚLTIMO PONTO DE IMPORTÂNCIA E CONTINUE DALI:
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

                nova_qtd_hoje = qtd_hoje + 1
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
                    doc.reference.update({
                        "abandonoEtapa": etapa_abandono,
                        "reativacoesHoje": qtd_hoje
                    })

            # =========================================================================
            # FLUXO B — LEAD SEM RESPOSTA INICIAL (1x/dia | 24h: 2 | 72h/Direct: 3)
            # =========================================================================
            else:
                if not pode_sem_resposta or qtd_hoje >= 1:
                    continue

                if len(historico) < minimo_mensagens or remetente_ultima not in REMETENTES_LOJA:
                    continue

                etapa_atual = int(dados.get("reativacaoEtapa", 0))
                teto_tentativas = _obter_teto_tentativas_por_janela(media_src_doc)
                if etapa_atual >= teto_tentativas:
                    continue

                janela_ok, horas_restantes, media_source = verificar_janela_aberta(dados, historico, agora_utc)
                if not janela_ok:
                    continue

                teto_tentativas = _obter_teto_tentativas_por_janela(media_source)
                if etapa_atual >= teto_tentativas:
                    continue

                msg_inicial_loja = ultima_msg
                for m in historico:
                    if m.get("tipoAutomacao") != "reativacao_lead_novo":
                        msg_inicial_loja = m
                        break

                ts_referencia = parse_timestamp_utc(ultima_msg.get("timestamp"))
                if not ts_referencia:
                    continue

                minutos_silencio = (agora_utc - ts_referencia).total_seconds() / 60.0
                proxima_etapa = etapa_atual + 1
                tempo_necessario = intervalos_lead_novo.get(f"etapa_{proxima_etapa}")
                if tempo_necessario is None or minutos_silencio < float(tempo_necessario):
                    continue

                nome = (
                    dados.get("cadastralData", {}).get("clientName")
                    or dados.get("clientName")
                    or "Cliente"
                ).split()[0]

                status_msg = msg_inicial_loja.get("status", "delivered")
                modo = "read" if status_msg == "read" else "delivered"
                status_leitura = (
                    "O cliente LEU a mensagem inicial e ainda não respondeu."
                    if modo == "read"
                    else "O cliente NÃO visualizou a mensagem inicial ainda."
                )

                interesse_anuncio = (
                    dados.get("campaignName")
                    or dados.get("veiculoInteresse")
                    or dados.get("currentVehicle")
                    or ""
                )

                historico_cronologico = list(reversed(historico))
                linhas_hist = [
                    f"{m.get('senderName') or m.get('sender') or 'Loja'}: {m.get('text')}"
                    for m in historico_cronologico if m.get("text")
                ]
                historico_formatado = "\n".join(linhas_hist) if linhas_hist else "(Sem histórico textual recente)"

                if proxima_etapa == teto_tentativas:
                    objetivo_etapa = "Último contato cordial avisando que vai encerrar o atendimento para não incomodar, deixando a porta aberta caso queira retomar."
                else:
                    objetivo_etapa = instrucoes_etapas.get(
                        f"etapa_{proxima_etapa}",
                        "Gerar a primeira resposta do cliente puxando assunto leve sobre o interesse inicial."
                    )

                if prompt_template_novo:
                    base_prompt = prompt_template_novo.format(
                        identidadeNome=nome_ia,
                        cargoIdentidade=cargo_ia,
                        concessionaria=nome_loja,
                        nomeCliente=nome,
                        statusLeitura=status_leitura,
                        numeroEtapa=proxima_etapa,
                        objetivoEtapa=objetivo_etapa,
                        historicoMensagens=historico_formatado
                    )
                    prompt = f"""{base_prompt}

Regras obrigatórias de formato:
1. Escreva NO MÁXIMO 1 LINHA CURTA de texto (até 120 caracteres), natural e direta para WhatsApp.
2. Termine OBRIGATORIAMENTE com uma pergunta leve para incentivar a primeira resposta do cliente.
3. NUNCA afirme ou prometa aprovação de financiamento/crédito.
4. Não use markdown, asteriscos, aspas ou quebras de linha. Retorne apenas a frase pronta.
5. Não tratar sobre parcelas e valores com o cliente.
6. Não envie na reativação a placa dos veiculos."""
                else:
                    contexto_campanha = f"\nAnúncio/Interesse de origem: {interesse_anuncio}" if interesse_anuncio else ""
                    prompt = f"""Você é {nome_ia}, {cargo_ia} da {nome_loja}.
O cliente {nome} entrou em contato, recebeu a primeira abordagem, mas ainda não respondeu nada.
Esta é a tentativa de contato nº {proxima_etapa} de {teto_tentativas}.
Status da abordagem inicial: {status_leitura}{contexto_campanha}
Objetivo da etapa: {objetivo_etapa}

Histórico recente:
{historico_formatado}

Regras obrigatórias:
1. Escreva NO MÁXIMO 1 LINHA CURTA de texto (até 120 caracteres), natural e direta para WhatsApp.
2. O único objetivo é gerar a primeira interação do cliente: contextualize com a mensagem inicial/veículo de interesse e termine OBRIGATORIAMENTE com uma pergunta leve.
3. NUNCA afirme ou prometa aprovação de financiamento/crédito.
4. Não use markdown, asteriscos, aspas, quebras de linha ou emojis em excesso. Retorne apenas a frase pronta.
5. Não tratar sobre parcelas e valores com o cliente.
6. Não envie na reativação a placa dos veiculos."""

                texto_envio = chamar_gemini(prompt, ia_cfg)
                if not texto_envio:
                    continue

                texto_limpo = " ".join(texto_envio.splitlines()).strip()
                nova_qtd_hoje = qtd_hoje + 1

                doc.reference.update({
                    "reativacaoEtapa": proxima_etapa,
                    "totalReativacoes": proxima_etapa,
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
                    tipo_acao="reativacao_lead_novo",
                    metadados_extra={
                        "reativacaoEtapa": proxima_etapa,
                        "totalReativacoes": proxima_etapa,
                        "reativacoesData": hoje_str,
                        "reativacoesHoje": nova_qtd_hoje
                    }
                )

                if sucesso:
                    doc.reference.collection("reativacoes").document(f"etapa_{proxima_etapa}").set({
                        "tipo": "lead_sem_resposta",
                        "etapa": proxima_etapa,
                        "tetoEtapas": teto_tentativas,
                        "mediaSource": media_source,
                        "horasRestantesJanela": horas_restantes,
                        "statusUltimaMensagemLead": modo,
                        "mensagemEnviada": texto_limpo,
                        "enviadoPor": nome_ia,
                        "geradoPorIa": True,
                        "timestamp": agora_iso,
                        "tempoSilencioMinutos": round(minutos_silencio, 2)
                    })
                    clientes_processados.add(chave_unica)
                    total_leads_novos += 1
                else:
                    doc.reference.update({
                        "reativacaoEtapa": etapa_atual,
                        "totalReativacoes": etapa_atual,
                        "reativacoesHoje": qtd_hoje
                    })

    print(
        f"🚀 [REATIVAÇÃO UNIFICADA] Concluído. "
        f"Conversas retomadas: {total_resgates} | "
        f"Leads novos reativados: {total_leads_novos} | "
        f"Bloqueados por palavra-chave: {total_bloqueados_kw}"
    )
