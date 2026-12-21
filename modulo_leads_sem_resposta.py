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

# Cadência para quem NUNCA respondeu: 1 toque por dia, bem espaçado
INTERVALOS_PADRAO_LEAD_NOVO = {
    "etapa_1": 180,   # 3h após abordagem inicial sem resposta
    "etapa_2": 1200,  # ~20h após etapa 1 (dia seguinte)
    "etapa_3": 1380   # ~23h após etapa 2 (3º dia - apenas 72h ou sem expiração)
}

REMETENTES_CLIENTE = {"cliente", "client", "lead", "user", "usuario"}
REMETENTES_LOJA = {"vendedor", "bot", "stella", "ia", "stella ia"}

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

def _obter_teto_tentativas_por_janela(media_source):
    """Define o máximo de tentativas de acordo com o tipo de janela."""
    limite_horas = obter_limite_janela_horas(media_source)
    if limite_horas == 24.0:
        return 2  # Orgânico 24h: no máximo 2 tentativas (1/dia)
    return 3      # Campanha 72h ou Direct sem expiração: no máximo 3 tentativas (1/dia)

def processar_leads_sem_resposta(cfg, meta_data, agora_utc, agora_br, clientes_processados, lojas_ativas):
    print("\n🎯 [MÓDULO 3] Verificando leads sem resposta inicial (1x/dia | 24h: 2 | 72h/Direct: 3)...")

    if not lojas_ativas:
        print("⏸️ [MÓDULO 3] Nenhuma loja ativa para leads sem resposta. Pulando.")
        return

    intervalos_cfg = cfg.get("intervalosMinutos") or {}
    intervalos_minutos = {**INTERVALOS_PADRAO_LEAD_NOVO, **intervalos_cfg}

    instrucoes_etapas = cfg.get("instrucoesEtapas", {})
    minimo_mensagens = int(cfg.get("minimoMensagens", 1))
    prompt_template = cfg.get("promptTemplate", "")

    ia_cfg = cfg.get("iaConfig", {})
    nome_ia = ia_cfg.get("identidadeNome", "Stella")
    cargo_ia = ia_cfg.get("cargoIdentidade", "Consultora Digital de Vendas")

    hoje_str = agora_br.strftime("%Y-%m-%d")
    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    clientes_com_agenda = _obter_clientes_com_agenda_ativa(hoje_str, lojas_ativas)

    limite_recente_utc = agora_utc - timedelta(days=4)
    total_reativados = 0

    for loja_id in lojas_ativas:
        clientes_ref = db.collection("conversas").document(loja_id).collection("clientes")
        nome_loja = NOMES_LOJAS.get(loja_id, cfg.get("concessionaria", "Grupo Robmar"))

        # FILTRO DIRETO NO FIRESTORE: lê apenas conversas aguardando resposta do cliente
        query_clientes = clientes_ref.where("lastMessageDirection", "==", "outbound")

        for doc in query_clientes.stream():
            cliente_id = doc.id
            chave_unica = f"{loja_id}:{cliente_id}"

            if chave_unica in clientes_processados or chave_unica in clientes_com_agenda:
                continue

            dados = doc.to_dict()
            if lead_esta_finalizado(dados) or dados.get("reativacaoBloqueada") is True:
                continue

            # Regra rígida: no máximo 1 reativação por dia para lead sem resposta
            if dados.get("reativacoesData") == hoje_str and int(dados.get("reativacoesHoje", 0)) >= 1:
                continue

            media_src_doc = dados.get("mediaSource") or dados.get("midia") or ""
            teto_tentativas = _obter_teto_tentativas_por_janela(media_src_doc)
            etapa_atual = int(dados.get("reativacaoEtapa", 0))
            if etapa_atual >= teto_tentativas:
                continue

            # Corte rápido por data antes de abrir a subcoleção 'mensagens'
            is_social_direto = str(media_src_doc).lower() in ["facebook", "instagram"]
            ts_last_msg_doc = _parse_last_message_time(dados.get("lastMessageTime"))
            ts_ultima_reat = parse_timestamp_utc(dados.get("ultimaReativacaoEm"))
            ts_entrada = parse_timestamp_utc(dados.get("dataEntrada"))
            ts_ref_doc = ts_last_msg_doc or ts_ultima_reat or ts_entrada

            if not is_social_direto and ts_ref_doc and ts_ref_doc < limite_recente_utc:
                continue

            msgs_stream = (
                doc.reference.collection("mensagens")
                .order_by("timestamp", direction=firestore.Query.DESCENDING)
                .limit(12)
                .stream()
            )
            historico = [m.to_dict() for m in msgs_stream]

            if len(historico) < minimo_mensagens:
                continue

            # Garante que este módulo atue apenas nos leads que AINDA NÃO responderam nenhuma vez
            cliente_respondeu = any(
                (m.get("sender") or "").lower() in REMETENTES_CLIENTE
                for m in historico
            )
            if cliente_respondeu:
                continue

            ultima_msg = historico[0]
            remetente = (ultima_msg.get("sender") or "").lower()
            if remetente not in REMETENTES_LOJA:
                continue

            # Verifica janela de 72h (Campanha FB/IG), 24h (Orgânico) ou Ilimitado (FB/IG)
            janela_ok, horas_restantes, media_source = verificar_janela_aberta(dados, historico, agora_utc)
            if not janela_ok:
                continue

            # Recalcula teto usando o media_source retornado pelo validador
            teto_tentativas = _obter_teto_tentativas_por_janela(media_source)
            if etapa_atual >= teto_tentativas:
                continue

            # Localiza a mensagem inicial da loja/IA para ler o status de visualização (read vs delivered)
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
            tempo_necessario = intervalos_minutos.get(f"etapa_{proxima_etapa}")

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

            # Na última tentativa permitida, adota tom leve de encerramento para reduzir risco de spam
            if proxima_etapa == teto_tentativas:
                objetivo_etapa = "Último contato cordial avisando que vai encerrar o atendimento para não incomodar, deixando a porta aberta caso queira retomar."
            else:
                objetivo_etapa = instrucoes_etapas.get(
                    f"etapa_{proxima_etapa}",
                    "Gerar a primeira resposta do cliente puxando assunto leve sobre o interesse inicial."
                )

            if prompt_template:
                base_prompt = prompt_template.format(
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

            texto_envio = " ".join(texto_envio.splitlines()).strip()

            qtd_hoje_anterior = int(dados.get("reativacoesHoje", 0)) if dados.get("reativacoesData") == hoje_str else 0
            nova_qtd_hoje = qtd_hoje_anterior + 1

            # TRAVA ANTI-DUPLICIDADE: grava ANTES de chamar a API da Meta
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
                texto=texto_envio,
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
                    "mensagemEnviada": texto_envio,
                    "enviadoPor": nome_ia,
                    "geradoPorIa": True,
                    "timestamp": agora_iso,
                    "tempoSilencioMinutos": round(minutos_silencio, 2)
                })
                clientes_processados.add(chave_unica)
                total_reativados += 1
            else:
                # Se falhou na Meta, reverte para não perder o lead
                doc.reference.update({
                    "reativacaoEtapa": etapa_atual,
                    "totalReativacoes": etapa_atual,
                    "reativacoesHoje": qtd_hoje_anterior
                })

    print(f"🎯 [MÓDULO 3] Concluído. Leads novos reativados: {total_reativados}")
