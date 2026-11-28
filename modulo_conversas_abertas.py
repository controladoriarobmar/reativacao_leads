from google.cloud import firestore
from config_e_servicos import (
    db,
    LOJAS_REDE,
    NOMES_LOJAS,
    parse_timestamp_utc,
    verificar_janela_aberta,
    lead_esta_finalizado,
    chamar_gemini,
    enviar_e_registrar_mensagem
)

# Tempo de espera (em minutos) desde a última mensagem antes de disparar cada etapa
INTERVALOS_PADRAO_ABANDONO = {
    "etapa_1": 30,    # 30 minutos após última msg
    "etapa_2": 90,    # 90 minutos após etapa 1
    "etapa_3": 360,   # 6 horas após etapa 2
    "etapa_4": 1380,  # 23 horas após etapa 3
    "etapa_5": 2160,  # 36 horas após etapa 4
    "etapa_6": 2640,  # 44 horas após etapa 5
    "etapa_7": 4260   # 71 horas após etapa 6
}

def _normalizar_telefone_br(telefone):
    digits = "".join(filter(str.isdigit, str(telefone or "")))
    if not digits:
        return None
    if not digits.startswith("55") and len(digits) in [10, 11]:
        return f"55{digits}"
    return digits

def _obter_clientes_com_visita_ativa(hoje_str):
    """Retorna conjunto de 'loja_id:telefone' que já possuem visita Agendada ou Confirmada."""
    bloqueados = set()
    ag_stream = (
        db.collection("agendamentos")
        .where("Finalizado", "==", "Não")
        .stream()
    )
    for ag_doc in list(ag_stream):
        ag = ag_doc.to_dict()
        tipo = str(ag.get("Tipo") or "").strip().upper()
        status = str(ag.get("Status") or "").strip().lower()
        data_visita = ag.get("Data") or ""
        if tipo == "VISITA" and status in ["agendada", "confirmada"] and data_visita >= hoje_str:
            tel = _normalizar_telefone_br(ag.get("Telefone"))
            loja = ag.get("storeId") or "robmar-carros"
            if tel:
                bloqueados.add(f"{loja}:{tel}")
    return bloqueados

def processar_conversas_abandonadas(cfg, meta_data, agora_utc, agora_br, clientes_processados):
    print("\n💬 [MÓDULO 2] Verificando conversas em andamento abandonadas...")
    ia_cfg = cfg.get("iaConfig", {})
    nome_ia = ia_cfg.get("identidadeNome", "Stella")
    cargo_ia = ia_cfg.get("cargoIdentidade", "Consultora Digital de Vendas")

    intervalos_abandono = cfg.get("intervalosAbandonoMinutos", INTERVALOS_PADRAO_ABANDONO)
    max_etapas_abandono = int(cfg.get("totalEtapasAbandono", len(intervalos_abandono)))

    hoje_str = agora_br.strftime("%Y-%m-%d")
    clientes_com_visita = _obter_clientes_com_visita_ativa(hoje_str)

    total_resgates = 0

    for loja_id in LOJAS_REDE:
        clientes_ref = db.collection("conversas").document(loja_id).collection("clientes")
        docs_clientes = list(clientes_ref.stream())
        for doc in docs_clientes:
            cliente_id = doc.id
            chave_unica = f"{loja_id}:{cliente_id}"

            if chave_unica in clientes_processados or chave_unica in clientes_com_visita:
                continue

            dados = doc.to_dict()
            if lead_esta_finalizado(dados):
                continue

            # Carrega as últimas 12 mensagens da conversa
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
                (m.get("sender") or "").lower() in ["cliente", "client", "lead", "user", "usuario"]
                for m in historico
            )
            if not cliente_ja_interagiu:
                continue  # Pertence ao Módulo 3 (Leads sem resposta inicial)

            # A última mensagem precisa ser da loja/vendedor/IA (aguardando resposta do cliente)
            ultima_msg = historico[0]
            remetente_ultima = (ultima_msg.get("sender") or "").lower()
            if remetente_ultima in ["cliente", "client", "lead", "user", "usuario"]:
                continue

            # Se o cliente chegou a responder depois da última reativação, reinicia a régua da etapa 1
            etapa_abandono = int(dados.get("abandonoEtapa", 0))
            ultima_reativacao_ts = parse_timestamp_utc(dados.get("ultimaReativacaoEm"))
            if etapa_abandono > 0 and ultima_reativacao_ts:
                ts_ultima_cliente = None
                for m in historico:
                    if (m.get("sender") or "").lower() in ["cliente", "client", "lead", "user", "usuario"]:
                        ts_ultima_cliente = parse_timestamp_utc(m.get("timestamp"))
                        break
                if ts_ultima_cliente and ts_ultima_cliente > ultima_reativacao_ts:
                    etapa_abandono = 0

            if etapa_abandono >= max_etapas_abandono:
                continue

            # Valida se a janela (72h Campanha / 24h Orgânico / Ilimitado Direct) ainda está aberta
            janela_ok, horas_restantes, media_source = verificar_janela_aberta(dados, historico, agora_utc)
            if not janela_ok:
                continue

            # Mede o silêncio a partir da ÚLTIMA mensagem enviada no chat (respeita o intervalo real entre etapas)
            ts_referencia_silencio = parse_timestamp_utc(ultima_msg.get("timestamp"))
            if not ts_referencia_silencio:
                continue

            minutos_silencio = (agora_utc - ts_referencia_silencio).total_seconds() / 60.0
            proxima_etapa = etapa_abandono + 1
            tempo_exigido = intervalos_abandono.get(f"etapa_{proxima_etapa}")

            if tempo_exigido is None or minutos_silencio < float(tempo_exigido):
                continue

            # Monta histórico cronológico para a IA retomar exatamente do ponto em que pararam
            historico_cronologico = list(reversed(historico))
            linhas_hist = []
            for m in historico_cronologico:
                txt = m.get("text")
                if txt:
                    rem = m.get("senderName") or m.get("sender") or "Atendimento"
                    linhas_hist.append(f"{rem}: {txt}")

            historico_str = "\n".join(linhas_hist[-8:])
            nome_cliente = (
                dados.get("cadastralData", {}).get("clientName")
                or dados.get("clientName")
                or "Cliente"
            ).split()[0]
            nome_loja = NOMES_LOJAS.get(loja_id, "Grupo Robmar")

            prompt = f"""Você é {nome_ia}, {cargo_ia} da {nome_loja}.
O cliente {nome_cliente} iniciou atendimento conosco, mas parou de responder.
Esta é a tentativa de retomada nº {proxima_etapa} de {max_etapas_abandono}.

Histórico recente da conversa:
{historico_str}

Regras obrigatórias:
1. Escreva NO MÁXIMO 1 LINHA CURTA de texto (até 120 caracteres), natural e direta para WhatsApp.
2. O único objetivo é gerar uma nova resposta do cliente: contextualize com o assunto parado e termine OBRIGATORIAMENTE com uma pergunta leve.
3. NUNCA afirme ou prometa aprovação de financiamento/crédito.
4. Só convide o cliente para visitar a loja se no histórico acima já constar claramente que ele recebeu uma pré-aprovação; caso contrário, apenas convide a retomar o atendimento.
5. Não use markdown, asteriscos, aspas, quebras de linha ou emojis em excesso. Retorne apenas a frase pronta.
6. Não tratar sobre parcelas e valores com o cliente.
7. Não envie na reativação a placa dos veiculos."""

            texto_envio = chamar_gemini(prompt, ia_cfg)
            if not texto_envio:
                continue

            # Garante que saia em apenas 1 linha limpa
            texto_envio = " ".join(texto_envio.splitlines()).strip()

            agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            sucesso = enviar_e_registrar_mensagem(
                doc_cliente_ref=doc.reference,
                dados_cliente=dados,
                texto=texto_envio,
                meta_data=meta_data,
                ia_cfg=ia_cfg,
                agora_utc=agora_utc,
                agora_br=agora_br,
                tipo_acao="resgate_conversa_aberta",
                metadados_extra={"abandonoEtapa": proxima_etapa}
            )

            if sucesso:
                doc.reference.collection("reativacoes").document(f"abandono_etapa_{proxima_etapa}").set({
                    "tipo": "conversa_aberta",
                    "etapa": proxima_etapa,
                    "mediaSource": media_source,
                    "horasRestantesJanela": horas_restantes,
                    "mensagemEnviada": texto_envio,
                    "enviadoPor": nome_ia,
                    "timestamp": agora_iso
                })
                clientes_processados.add(chave_unica)
                total_resgates += 1

    print(f"💬 [MÓDULO 2] Concluído. Conversas retomadas: {total_resgates}")
