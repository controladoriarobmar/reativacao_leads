import os
import unicodedata
import requests
import dateutil.parser
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import firebase_admin
from google.cloud import firestore
from google.cloud import secretmanager

# =====================================================================
# 1. INICIALIZAÇÃO FIREBASE / FIRESTORE & SECRET MANAGER
# =====================================================================
DATABASE_ID = os.getenv("DATABASE_ID", "ai-studio-59483fc8-da5a-456d-a48b-6ca587e00652")
SECRET_ANTHROPIC_REATIVACAO = os.getenv(
    "SECRET_ANTHROPIC_REATIVACAO",
    "projects/956861334815/secrets/crm-reativacao-leads/versions/latest"
)

if not firebase_admin._apps:
    firebase_admin.initialize_app()

db = firestore.Client(database=DATABASE_ID)
FUSO_BR = ZoneInfo("America/Sao_Paulo")
_CACHE_ANTHROPIC_KEY = None

LOJAS_REDE = [
    "robmar-carros",
    "robmar-motos",
    "shineray-belford-roxo",
    "shineray-caxias",
    "shineray-nova-iguacu",
    "shineray-sao-joao",
    "shineray-valqueire"
]

NOMES_LOJAS = {
    "robmar-carros": "Robmar Automóveis (Vila Valqueire)",
    "robmar-motos": "Robmar Motos",
    "shineray-belford-roxo": "Shineray Belford Roxo",
    "shineray-caxias": "Shineray Duque de Caxias",
    "shineray-nova-iguacu": "Shineray Nova Iguaçu",
    "shineray-sao-joao": "Shineray São João de Meriti",
    "shineray-valqueire": "Shineray Vila Valqueire"
}

def carregar_controle_lojas():
    """Lê o painel de controle (1 única leitura no Firestore por execução)."""
    controle_doc = db.collection("configuracoes").document("reativacao_controle_lojas").get()
    if not controle_doc.exists:
        print("⚠️ Documento configuracoes/reativacao_controle_lojas não encontrado. Assumindo tudo pausado.")
        return {"ativoGlobal": False, "lojas": {}}
    return controle_doc.to_dict()

def obter_lojas_ativas_modulo(controle_lojas, nome_modulo):
    """Retorna a lista de storeIds ativos para um módulo específico."""
    if not controle_lojas or not controle_lojas.get("ativoGlobal", False):
        return []

    lojas_map = controle_lojas.get("lojas", {})
    return [
        store_id for store_id, dados in lojas_map.items()
        if dados.get("ativo", False) and dados.get("modulos", {}).get(nome_modulo, False)
    ]

def carregar_configuracoes():
    controle_lojas = carregar_controle_lojas()

    cfg_doc = db.collection("configuracoes").document("reativacao_config").get()
    if not cfg_doc.exists:
        cfg_doc = db.collection("reativacao_config").document("padrao").get()
        if not cfg_doc.exists:
            raise Exception("Documento de configuração de reativação não encontrado no Firestore!")

    meta_doc = db.collection("configuracoes").document("crm_meta").get()
    if not meta_doc.exists:
        raise Exception("Documento configuracoes/crm_meta não encontrado!")

    return cfg_doc.to_dict(), meta_doc.to_dict(), controle_lojas

# =====================================================================
# 2. VALIDAÇÃO DE JANELA DE CONVERSA (72H / 24H / ILIMITADO)
# =====================================================================
def _normalizar_texto(texto):
    if not texto:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(texto))
    return "".join(c for c in nfkd if not unicodedata.combining(c)).strip().lower()

def parse_timestamp_utc(raw_ts):
    if not raw_ts:
        return None
    try:
        dt = dateutil.parser.isoparse(raw_ts) if isinstance(raw_ts, str) else raw_ts
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None

def obter_limite_janela_horas(media_source):
    src = _normalizar_texto(media_source)
    if "campanha facebook" in src or "campanha instagram" in src:
        return 72.0
    if src in ["facebook", "instagram"]:
        return None
    return 24.0

def verificar_janela_aberta(dados_cliente, historico_msgs, agora_utc):
    media_source = dados_cliente.get("mediaSource") or dados_cliente.get("midia") or ""
    limite_horas = obter_limite_janela_horas(media_source)

    if limite_horas is None:
        return True, None, media_source

    ts_referencia = None
    for msg in historico_msgs:
        sender = _normalizar_texto(msg.get("sender"))
        if sender in ["cliente", "client", "lead", "user", "usuario"]:
            ts_referencia = parse_timestamp_utc(msg.get("timestamp"))
            if ts_referencia:
                break

    if not ts_referencia:
        ts_referencia = parse_timestamp_utc(dados_cliente.get("dataEntrada"))

    if not ts_referencia:
        return False, 0.0, media_source

    horas_decorridas = (agora_utc - ts_referencia).total_seconds() / 3600.0
    horas_restantes = (limite_horas - 0.25) - horas_decorridas

    return (horas_restantes > 0), round(horas_restantes, 2), media_source

def lead_esta_finalizado(dados_cliente):
    status_crm = _normalizar_texto(dados_cliente.get("status"))
    if status_crm in ["vendido", "perdido", "desistiu", "cancelado", "finalizado", "encerrado"]:
        return True
    if dados_cliente.get("finalizacaoMotivo") or dados_cliente.get("finalizacaoMotivoId"):
        return True
    if dados_cliente.get("finalizado") is True:
        return True
    return False

# =====================================================================
# 3. GERAÇÃO DE TEXTO VIA ANTHROPIC CLAUDE API (COM SECRET MANAGER)
# =====================================================================
def _obter_chave_anthropic(ia_cfg=None):
    global _CACHE_ANTHROPIC_KEY
    if _CACHE_ANTHROPIC_KEY:
        return _CACHE_ANTHROPIC_KEY

    # 1. Tenta carregar do Google Cloud Secret Manager (padrão produção)
    try:
        sm_client = secretmanager.SecretManagerServiceClient()
        response = sm_client.access_secret_version(request={"name": SECRET_ANTHROPIC_REATIVACAO})
        chave = response.payload.data.decode("UTF-8").strip()
        if chave:
            _CACHE_ANTHROPIC_KEY = chave
            return chave
    except Exception as e:
        print(f"⚠️ Aviso ao buscar secret no GCP Secret Manager: {e}")

    # 2. Fallback opcional via variável de ambiente ou Firestore
    chave_env = (os.getenv("ANTHROPIC_API_KEY") or (ia_cfg or {}).get("anthropicApiKey") or "").strip()
    if chave_env:
        _CACHE_ANTHROPIC_KEY = chave_env
        return chave_env

    raise Exception("Chave da Anthropic não encontrada no Secret Manager nem nas variáveis de ambiente!")

def chamar_claude(prompt, ia_cfg):
    api_key = _obter_chave_anthropic(ia_cfg)
    modelo_cfg = ia_cfg.get("modelo", "")

    # Se o Firestore ainda tiver configurado "gemini-...", força automaticamente o Claude Haiku 5.5
    if not modelo_cfg or "gemini" in modelo_cfg.lower():
        modelo_principal = "claude-haiku-5-5"
    else:
        modelo_principal = modelo_cfg

    max_tokens = ia_cfg.get("maxTokens", 300)
    system_prompt = ia_cfg.get(
        "systemPrompt",
        "Você é um assistente comercial direto e cordial do Grupo Robmar. Responda apenas com a mensagem pronta para enviar ao cliente no WhatsApp, sem markdown, aspas ou explicações."
    )

    modelos_tentativa = list(dict.fromkeys([modelo_principal, "claude-haiku-4-5"]))
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json"
    }

    for modelo in modelos_tentativa:
        payload = {
            "model": modelo,
            "max_tokens": max_tokens,
            "thinking": {"type": "disabled"},
            "system": system_prompt,
            "messages": [{"role": "user", "content": prompt}]
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=20)
            if resp.status_code == 200:
                dados = resp.json()
                blocos = dados.get("content", [])
                texto = "".join(b.get("text", "") for b in blocos if b.get("type") == "text").strip()
                if texto:
                    return texto
            else:
                print(f"⚠️ Erro ao consultar {modelo} ({resp.status_code}): {resp.text}")
        except Exception as e:
            print(f"⚠️ Falha de conexão com {modelo}: {e}")

    return None

# Mantém compatibilidade caso os módulos ainda importem ou chamem chamar_gemini
def chamar_gemini(prompt, ia_cfg):
    return chamar_claude(prompt, ia_cfg)

# =====================================================================
# 4. ROTEAMENTO & DISPARO (WHATSAPP CLOUD API / INSTAGRAM DIRECT)
# =====================================================================
def _detectar_canal_envio(cliente_id, dados_cliente):
    """Identifica se o cliente é Instagram Direct ou WhatsApp sem leituras extras."""
    media_src = _normalizar_texto(dados_cliente.get("mediaSource") or dados_cliente.get("midia") or "")
    canal_doc = _normalizar_texto(dados_cliente.get("channel") or dados_cliente.get("canal") or "")

    if media_src == "instagram" or canal_doc == "instagram":
        return "instagram"

    # IGSIDs do Instagram costumam ter 15 a 17 dígitos e não são telefones BR (55 + 10/11 dígitos)
    cid = str(cliente_id or "").strip()
    if cid.isdigit() and len(cid) > 13:
        return "instagram"

    return "whatsapp"

def _obter_credenciais_instagram(loja_id, dados_cliente, meta_data):
    """Busca (page_id/ig_id, token) da loja no meta_data já em memória (0 leituras extras)."""
    mapa_ig = meta_data.get("instagram") or meta_data.get("redesSociais") or {}
    cfg_loja = mapa_ig.get(loja_id) if isinstance(mapa_ig, dict) else None

    if not cfg_loja and isinstance(meta_data.get("tokensPorLoja"), dict):
        cfg_loja = meta_data["tokensPorLoja"].get(loja_id)

    page_id = None
    token = None

    if isinstance(cfg_loja, dict):
        page_id = (
            cfg_loja.get("igId")
            or cfg_loja.get("pageId")
            or cfg_loja.get("page_id")
            or cfg_loja.get("instagramId")
        )
        token = (
            cfg_loja.get("token")
            or cfg_loja.get("accessToken")
            or cfg_loja.get("pageToken")
        )

    # Fallbacks diretos no documento do cliente ou raiz do crm_meta
    if not page_id:
        page_id = (
            dados_cliente.get("destinationIgId")
            or dados_cliente.get("destinationPageId")
            or dados_cliente.get("pageId")
            or dados_cliente.get("igId")
            or meta_data.get("instagramPageId")
        )
    if not token:
        token = (
            meta_data.get("instagramToken")
            or meta_data.get("pageToken")
            or meta_data.get("token")
        )

    return page_id, token

def _enviar_instagram_direct(cliente_id, loja_id, dados_cliente, texto, meta_data):
    """Envia mensagem de texto via Instagram Messaging API."""
    page_id, token = _obter_credenciais_instagram(loja_id, dados_cliente, meta_data)
    if not page_id or not token:
        print(f"⚠️ [INSTAGRAM] Loja '{loja_id}' sem page_id/token configurado em configuracoes/crm_meta. Pulando {cliente_id}.")
        return False, None

    url = f"https://graph.facebook.com/v21.0/{page_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    payload = {
        "recipient": {"id": str(cliente_id)},
        "message": {"text": texto}
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=12)
    resp_json = resp.json()

    if resp.status_code not in [200, 201]:
        print(f"❌ Erro Instagram API ({loja_id} -> {cliente_id}): {resp_json}")
        return False, None

    msg_id = resp_json.get("message_id")
    return True, msg_id

def enviar_e_registrar_mensagem(doc_cliente_ref, dados_cliente, texto, meta_data, ia_cfg, agora_utc, agora_br, tipo_acao, metadados_extra=None):
    cliente_id = doc_cliente_ref.id
    nome_ia = ia_cfg.get("identidadeNome", "Stella IA")

    # Deduz a loja pelo próprio caminho do documento (conversas/{loja_id}/clientes/{cliente_id})
    loja_id = dados_cliente.get("storeId")
    if not loja_id:
        try:
            loja_id = doc_cliente_ref.parent.parent.id
        except Exception:
            loja_id = "robmar-carros"

    canal = _detectar_canal_envio(cliente_id, dados_cliente)

    if canal == "instagram":
        sucesso_ig, msg_id = _enviar_instagram_direct(cliente_id, loja_id, dados_cliente, texto, meta_data)
        if not sucesso_ig:
            return False
        wamid = msg_id or f"ig.{tipo_acao}_{int(agora_utc.timestamp())}"
        tag_log = f"{tipo_acao.upper()} | INSTAGRAM"
    else:
        phone_number_id = dados_cliente.get("destinationPhoneId") or meta_data.get("phoneNumberId")
        token = meta_data.get("token")

        url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": cliente_id,
            "type": "text",
            "text": {"preview_url": False, "body": texto}
        }

        resp = requests.post(url, headers=headers, json=payload, timeout=12)
        resp_json = resp.json()

        if resp.status_code not in [200, 201]:
            print(f"❌ Erro WhatsApp API ({cliente_id}): {resp_json}")
            return False

        wamid = resp_json.get("messages", [{}])[0].get("id") or f"wamid.{tipo_acao}_{int(agora_utc.timestamp())}"
        tag_log = tipo_acao.upper()

    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    hora_formatada = agora_br.strftime("%H:%M")

    doc_cliente_ref.collection("mensagens").document(wamid).set({
        "fileName": "",
        "id": wamid,
        "mediaType": None,
        "mediaUrl": None,
        "sender": "stella",
        "senderName": nome_ia,
        "status": "sent",
        "statusUpdatedAt": agora_iso,
        "text": texto,
        "time": hora_formatada,
        "timestamp": agora_iso,
        "wamid": wamid,
        "tipoAutomacao": tipo_acao,
        "canal": canal
    })

    update_data = {
        "ultimaReativacaoEm": agora_iso,
        "ultimoTipoAutomacao": tipo_acao
    }
    if metadados_extra:
        update_data.update(metadados_extra)

    doc_cliente_ref.update(update_data)
    print(f"✅ [{tag_log}] Enviado para {cliente_id} | ID: {wamid}")
    return True

def enviar_e_registrar_template_visita_robmar(doc_cliente_ref, dados_cliente, meta_data, ia_cfg, agora_utc, agora_br):
    cliente_id = doc_cliente_ref.id
    phone_number_id = dados_cliente.get("destinationPhoneId") or meta_data.get("phoneNumberId")
    token = meta_data.get("token")
    nome_ia = ia_cfg.get("identidadeNome", "Stella IA")

    url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    # Coordenadas aproximadas da Estrada Intendente Magalhães, 1185 - Vila Valqueire
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": cliente_id,
        "type": "template",
        "template": {
            "name": "confirmao_de_visitas",
            "language": {"code": "pt_BR"},
            "components": [
                {
                    "type": "header",
                    "parameters": [
                        {
                            "type": "location",
                            "location": {
                                "latitude": -22.8794,
                                "longitude": -43.3688,
                                "name": "Robmar Automóveis",
                                "address": "Estrada Intendente Magalhães, 1185 - Vila Valqueire, Rio de Janeiro - RJ"
                            }
                        }
                    ]
                }
            ]
        }
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=12)
    resp_json = resp.json()

    if resp.status_code not in [200, 201]:
        print(f"❌ Erro WhatsApp Template ({cliente_id}): {resp_json}")
        return False

    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    hora_formatada = agora_br.strftime("%H:%M")
    wamid = resp_json.get("messages", [{}])[0].get("id") or f"wamid.tpl_visita_{int(agora_utc.timestamp())}"

    texto_registro = (
        "[TEMPLATE: confirmao_de_visitas] "
        "Olá! Tudo bem? Só passando para confirmar a sua visita aqui em loja hoje. "
        "Esta tudo certinho? Já lhe enviei acima o endereço da loja certinho e só preciso da sua confirmação."
    )

    doc_cliente_ref.collection("mensagens").document(wamid).set({
        "fileName": "",
        "id": wamid,
        "mediaType": "template",
        "mediaUrl": None,
        "sender": "stella",
        "senderName": nome_ia,
        "status": "sent",
        "statusUpdatedAt": agora_iso,
        "text": texto_registro,
        "time": hora_formatada,
        "timestamp": agora_iso,
        "wamid": wamid,
        "tipoAutomacao": "template_confirmacao_visita"
    })

    doc_cliente_ref.update({
        "ultimaReativacaoEm": agora_iso,
        "ultimoTipoAutomacao": "template_confirmacao_visita"
    })
    print(f"✅ [TEMPLATE_VISITA] Enviado para {cliente_id} | WAMID: {wamid}")
    return True

def enviar_e_registrar_template_visita_outros_dias_robmar(
    doc_cliente_ref,
    dados_cliente,
    meta_data,
    ia_cfg,
    agora_utc,
    agora_br,
    nome_cliente,
    data_dia_semana,
    hora_visita
):
    cliente_id = doc_cliente_ref.id
    phone_number_id = dados_cliente.get("destinationPhoneId") or meta_data.get("phoneNumberId")
    token = meta_data.get("token")
    nome_ia = ia_cfg.get("identidadeNome", "Stella IA")

    url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    # Coordenadas aproximadas da Estrada Intendente Magalhães, 1185 - Vila Valqueire
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": cliente_id,
        "type": "template",
        "template": {
            "name": "agendamentos_outros_dias",
            "language": {"code": "pt_BR"},
            "components": [
                {
                    "type": "header",
                    "parameters": [
                        {
                            "type": "location",
                            "location": {
                                "latitude": -22.8794,
                                "longitude": -43.3688,
                                "name": "Robmar Automóveis",
                                "address": "Estrada Intendente Magalhães, 1185 - Vila Valqueire, Rio de Janeiro - RJ"
                            }
                        }
                    ]
                },
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": str(nome_cliente)},
                        {"type": "text", "text": str(data_dia_semana)},
                        {"type": "text", "text": str(hora_visita)}
                    ]
                }
            ]
        }
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=12)
    resp_json = resp.json()

    if resp.status_code not in [200, 201]:
        print(f"❌ Erro WhatsApp Template Outros Dias ({cliente_id}): {resp_json}")
        return False

    agora_iso = agora_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    hora_formatada = agora_br.strftime("%H:%M")
    wamid = resp_json.get("messages", [{}])[0].get("id") or f"wamid.tpl_visita_fut_{int(agora_utc.timestamp())}"

    texto_registro = (
        f"[TEMPLATE: agendamentos_outros_dias] "
        f"Olá, {nome_cliente}! Tudo bem? Só passando para confirmar a sua visita aqui em loja na {data_dia_semana} às {hora_visita}. "
        f"Está tudo certinho? Já lhe enviei acima o endereço da loja certinho e só preciso da sua confirmação."
    )

    doc_cliente_ref.collection("mensagens").document(wamid).set({
        "fileName": "",
        "id": wamid,
        "mediaType": "template",
        "mediaUrl": None,
        "sender": "stella",
        "senderName": nome_ia,
        "status": "sent",
        "statusUpdatedAt": agora_iso,
        "text": texto_registro,
        "time": hora_formatada,
        "timestamp": agora_iso,
        "wamid": wamid,
        "tipoAutomacao": "template_confirmacao_visita_futura"
    })

    doc_cliente_ref.update({
        "ultimaReativacaoEm": agora_iso,
        "ultimoTipoAutomacao": "template_confirmacao_visita_futura"
    })
    print(f"✅ [TEMPLATE_VISITA_FUTURA] Enviado para {cliente_id} ({data_dia_semana} às {hora_visita}) | WAMID: {wamid}")
    return True
