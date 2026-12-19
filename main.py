from datetime import datetime, timezone
from config_e_servicos import FUSO_BR, carregar_configuracoes, obter_lojas_ativas_modulo
from modulo_agendamentos import processar_agendamentos
from modulo_conversas_abertas import processar_conversas_abandonadas
from modulo_leads_sem_resposta import processar_leads_sem_resposta

def main():
    cfg, meta_data, controle_lojas = carregar_configuracoes()

    if not cfg.get("ativo", True):
        print("⚠️ Motor de reativação pausado no Firestore (reativacao_config.ativo = False). Encerrando.")
        return

    if not controle_lojas.get("ativoGlobal", False):
        print("⚠️ Reativação pausada globalmente no painel (reativacao_controle_lojas.ativoGlobal = False). Encerrando.")
        return

    agora_br = datetime.now(FUSO_BR)
    agora_utc = datetime.now(timezone.utc)
    hora_atual = agora_br.hour

    print(f"🕒 Execução iniciada em Brasília: {agora_br.strftime('%d/%m/%Y %H:%M:%S')}")
    if hora_atual < 8 or hora_atual >= 21:
        print("⛔ Fora da janela de atendimento permitida (08:00 às 21:00). Encerrando.")
        return

    # Define exatamente quais lojas podem rodar em cada módulo
    lojas_agendamentos = obter_lojas_ativas_modulo(controle_lojas, "modulo_agendamentos")
    lojas_conversas = obter_lojas_ativas_modulo(controle_lojas, "modulo_conversas_abertas")
    lojas_sem_resposta = obter_lojas_ativas_modulo(controle_lojas, "modulo_leads_sem_resposta")

    if not lojas_agendamentos and not lojas_conversas and not lojas_sem_resposta:
        print("⚠️ Nenhuma loja/módulo ativo no painel de controle. Encerrando sem consultar leads.")
        return

    # Conjunto para evitar que um mesmo cliente receba duas mensagens na mesma rodada
    clientes_processados = set()

    # Prioridade 1: Confirmação e insistência (1h) de visitas agendadas
    if lojas_agendamentos:
        print(f"▶️ [AGENDAMENTOS] Lojas ativas: {', '.join(lojas_agendamentos)}")
        processar_agendamentos(cfg, meta_data, agora_utc, agora_br, clientes_processados, lojas_agendamentos)
    else:
        print("⏸️ [AGENDAMENTOS] Nenhuma loja ativa. Módulo pulado.")

    # Prioridade 2: Conversas em andamento onde o cliente já interagiu e parou
    if lojas_conversas:
        print(f"▶️ [CONVERSAS ABERTAS] Lojas ativas: {', '.join(lojas_conversas)}")
        processar_conversas_abandonadas(cfg, meta_data, agora_utc, agora_br, clientes_processados, lojas_conversas)
    else:
        print("⏸️ [CONVERSAS ABERTAS] Nenhuma loja ativa. Módulo pulado.")

    # Prioridade 3: Leads recém-chegados que nunca responderam (janela 72h / 24h)
    if lojas_sem_resposta:
        print(f"▶️ [LEADS SEM RESPOSTA] Lojas ativas: {', '.join(lojas_sem_resposta)}")
        processar_leads_sem_resposta(cfg, meta_data, agora_utc, agora_br, clientes_processados, lojas_sem_resposta)
    else:
        print("⏸️ [LEADS SEM RESPOSTA] Nenhuma loja ativa. Módulo pulado.")

    print(f"\n🏁 Ciclo multi-loja concluído! Total de clientes acionados nesta rodada: {len(clientes_processados)}")

if __name__ == "__main__":
    main()
