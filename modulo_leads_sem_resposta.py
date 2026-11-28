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

# Mesma régua de 7 etapas em minutos acumulados desde a abordagem inicial da loja/IA
INTERVALOS_PADRAO_LEAD_NOVO = {
    "etapa_1": 30,    # 30 minutos
    "etapa_2": 90,    # 90 minutos (1h30)
    "etapa_3": 360,   # 6 horas
    "etapa_4": 1380,  # 23 horas (antes de fechar janela de 24h)
    "etapa_5": 2160,  # 36 horas
    "etapa_6": 2640,  # 44 horas
    "etapa_7": 4260   # 71 horas (antes de fechar janela de 72h)
}

def processar_leads_sem_resposta(cfg, meta_data, agora_utc, agora_br, clientes_processados):
    print("\n🎯 [MÓDULO 3] Verificando leads sem resposta inicial (Janela 72h/24h)...")
    intervalos_cfg = cfg.get("intervalosMinutos") or {}
    # Mescla os intervalos do Firestore sobre o padrão de 7 etapas para garantir a régua completa
    intervalos_minutos = {**INTERVALOS_PADRAO_LEAD_NOVO, **intervalos_cfg}

    instrucoes_etapas = cfg.get("instrucoesEtapas", {})
    total_etapas = max(int(cfg.get("totalEtapas", 7)), len(intervalos_minutos))
    minimo_mensagens = int(cfg.get("minimoMensagens", 1))
    prompt_template = cfg.get("promptTemplate", "")

    ia_cfg = cfg.get("iaConfig", {})
    nome_ia = ia_cfg.get("identidadeNome", "Stella")
    cargo_ia = ia_cfg.get("cargoIdentidade", "Consultora Digital de Vendas")

    total_reativados = 0

    for loja_id in LOJAS_REDE:
        clientes_ref = db.collection("conversas").document(loja_id).collection("clientes")
        nome_loja = NOMES_LOJAS.get(loja_id, cfg.get("concessionaria", "Grupo Robmar"))
        docs_clientes = list(clientes_ref.stream())

        for doc in docs_clientes:
            cliente_id = doc.id
            chave_unica = f"{loja_id}:{cliente_id}"

            if chave_unica in clientes_processados:
                continue

            dados = doc.to_dict()
            if lead_esta_finalizado(dados):
                continue

            etapa_atual = int(dados.get("reativacaoEtapa", 0))
            if etapa_atual >= total_etapas:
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
                (m.get("sender") or "").lower() in ["cliente", "client", "lead", "user", "usuario"]
                for m in historico
            )
            if cliente_respondeu:
                continue

            ultima_msg = historico[0]
            remetente = (ultima_msg.get("sender") or "").lower()
            if remetente not in ["vendedor", "bot", "stella", "ia", "stella ia"]:
                continue

            # Verifica janela de 72h (Campanha FB/IG), 24h (Orgânico) ou Ilimitado (FB/IG)
            janela_ok, horas_restantes, media_source = verificar_janela_aberta(dados, historico, agora_utc)
            if not janela_ok:
                continue

            # Calcula o tempo decorrido desde a mensagem inicial da loja/IA (antes das reativações)
            ts_referencia = parse_timestamp_utc(ultima_msg.get("timestamp"))
            msg_inicial_loja = ultima_msg
            for m in historico:
                if m.get("tipoAutomacao") != "reativacao_lead_novo":
                    ts_referencia = parse_timestamp_utc(m.get("timestamp"))
                    msg_inicial_loja = m
                    break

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

            # Mantém a leitura do status da mensagem inicial (se visualizou ou não) e interesse do anúncio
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
7. Não envie na reativação a placa dos veiculos."""
            else:
                contexto_campanha = f"\nAnúncio/Interesse de origem: {interesse_anuncio}" if interesse_anuncio else ""
                prompt = f"""Você é {nome_ia}, {cargo_ia} da {nome_loja}.
O cliente {nome} entrou em contato, recebeu a primeira abordagem, mas ainda não respondeu nada.
Esta é a tentativa de contato nº {proxima_etapa} de {total_etapas}.
Status da abordagem inicial: {status_leitura}{contexto_campanha}
Objetivo da etapa: {objetivo_etapa}

Histórico recente:
{historico_formatado}

Regras obrigatórias:
1. Escreva NO MÁXIMO 1 LINHA CURTA de texto (até 120 caracteres), natural e direta para WhatsApp.
2. O único objetivo é gerar a primeira interação do cliente: contextualize com a mensagem inicial/veículo de interesse e termine OBRIGATORIAMENTE com uma pergunta leve.
3. NUNCA afirme ou prometa aprovação de financiamento/crédito.
4. Não use markdown, asteriscos, aspas, quebras de linha ou emojis em excesso. Retorne apenas a frase pronta.
5. Não tratar sobre parcelas e valores com o cliente."""

            texto_envio = chamar_gemini(prompt, ia_cfg)
            if not texto_envio:
                continue

            # Garante saída estritamente em 1 linha limpa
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
                tipo_acao="reativacao_lead_novo",
                metadados_extra={
                    "reativacaoEtapa": proxima_etapa,
                    "totalReativacoes": proxima_etapa
                }
            )

            if sucesso:
                doc.reference.collection("reativacoes").document(f"etapa_{proxima_etapa}").set({
                    "tipo": "lead_sem_resposta",
                    "etapa": proxima_etapa,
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

    print(f"🎯 [MÓDULO 3] Concluído. Leads novos reativados: {total_reativados}")
