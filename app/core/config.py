# app/core/config.py
from pydantic_settings import BaseSettings
from typing import Optional
import pytz

class Settings(BaseSettings):
    # MongoDB Atlas
    mongodb_url: str
    mongodb_db_name: str = "yup_customer_service"
    
    # Z-API
    zapi_instance_id: str
    zapi_token: str
    zapi_client_token: str
    zapi_url: str = "https://api.z-api.io"
    
    # ------------------------------------------------------------------
    # API Oficial da Meta (Cloud API)
    # Convivem com a Z-API de propósito: durante o teste o 8882 segue na
    # Z-API e o número novo entra pela Meta. Uma não desliga a outra.
    # ------------------------------------------------------------------
    meta_enabled: bool = False
    meta_api_version: str = "v23.0"
    meta_phone_number_id: str = ""      # ID do número (não é o telefone)
    meta_waba_id: str = ""              # conta de mensagens
    meta_access_token: str = ""         # token do usuário do sistema
    meta_app_secret: str = ""           # assina o webhook — sem ele, porta aberta
    meta_verify_token: str = ""         # string que VOCÊ inventa, igual nos dois lados

    # URL pública deste bot, com HTTPS. A Meta não aceita IP nem HTTP
    # para webhook, e é ela que monta o link da mídia que o painel abre.
    # Com o domínio novo: https://peper.grupoyup.com.br
    backend_public_url: str = "https://peper.grupoyup.com.br"

    # ------------------------------------------------------------------
    # Peper IA (MVP) — faixa paralela à máquina de estados
    # Desligada por padrão. Liga por telefone, nunca para todos.
    # ------------------------------------------------------------------
    ia_enabled: bool = False
    # Lista branca, separada por vírgula, com DDI. Vazia = ninguém.
    ia_numeros: str = ""
    # "meta" (número de teste / 0424) ou "zapi" (produção, 8882).
    ia_canal: str = "meta"
    # Teto de consultas ao ERP por conversa. A cota do Olist é POR CONTA
    # e é dividida com o sync de reposição da Daiane.
    # Teto de CONFIRMAÇÕES de preço por conversa (buscar não entra: é
    # espelho local). Era 3, subiu para 8 em 30/11/2026.
    #
    # A conta: uma conversa real pede dois ou três produtos, e cada um
    # custa uma confirmação — "mochila + estojo + lancheira" já são 3, e
    # com uma troca de ideia pelo caminho passa disso. Com teto 3 a Peper
    # ficava sem cota no meio do atendimento.
    #
    # O limite do Olist é por conta (54/min na filial, dividido com o sync
    # da reposição). No pico da loja, ~100 conversas/hora usando 8 cada dá
    # ~13 chamadas/min — cabe com folga. Se um dia apertar, o que se baixa
    # é este número, não o da busca.
    # Consulta ao Olist não custa dinheiro, mas custa COTA: o rate limit
    # é por conta (54/min na filial) e já é dividido com o sync de
    # reposição. Por isso o teto subiu de 8 para 12 e não foi removido —
    # com a lista reduzida a três opções, 12 é folga larga para uma
    # mensagem, e o limitador continua existindo para o caso de um laço
    # maluco consumir a cota da loja inteira no dia de movimento.
    ia_max_consultas_erp: int = 12
    # Minutos que o cliente pode ficar na FILA sem nenhum atendente
    # responder antes de a Peper reassumir. 0 desliga.
    # Este prazo NAO e reposto quando o cliente manda outra mensagem: ele
    # conta desde a entrada na fila. Era exatamente esse o bug de ate
    # 25/11 - cliente insistindo reiniciava o relogio e a conversa nunca
    # voltava para a Peper, ou pior, voltava uma ja atendida por gente.
    ia_retomar_apos_minutos: int = 15

    # POSSE: minutos que a conversa pertence ao atendente depois que ele
    # RESPONDE. Desliza a cada mensagem do cliente. Enquanto vale, a Peper
    # nao fala, mesmo em contato marcado como "peper".
    posse_minutos: int = 30

    # Modo de atendimento de contato NOVO.
    # "peper" por decisao do Pablo (27/11): todo mundo passa pela triagem
    # dela e depois a equipe muda caso a caso. Quem nunca falou com a loja
    # e justamente quem mais ganha com a triagem.
    #
    # ATENCAO: isto vale para contato NOVO. Virar os ja existentes e uma
    # acao separada e explicita (POST /organizacao/contatos/atendimento-em-massa),
    # porque sao milhares de clientes reais de uma vez. E IA_ENABLED
    # continua sendo o disjuntor geral: com ele desligado, ninguem e
    # atendido por IA, por mais que o contato diga "peper".
    contato_atendimento_padrao: str = "peper"

    # OpenAI
    openai_api_key: str = ""
    # Modelo do dia a dia: barato, dá conta de horário, endereço e
    # pergunta simples de produto.
    openai_model: str = "gpt-4o-mini"

    # Modelo para quando a conversa pede mais: áudio transcrito, ou quando
    # o modelo pequeno quis transferir sem nem ter buscado. Sobe UMA vez
    # por conversa — ver `_escalar` em ia_handler.py. Vazio desliga o
    # escalonamento e tudo roda no modelo padrão.
    openai_model_avancado: str = "gpt-4o"
    openai_model_audio: str = "whisper-1"
    openai_model_embedding: str = "text-embedding-3-small"
    # 0.4, não 0.6. Atendimento não é escrita criativa: a Peper precisa
    # repetir a mesma resposta certa para a mesma pergunta. Temperatura alta
    # é o que faz ela "variar" um dado da ficha ou reformular uma regra até
    # ela deixar de ser a regra.
    openai_temperature: float = 0.4
    # TETO POR RESPOSTA — subiu de 350 para 700 em 04/12/2026.
    #
    # 350 cortava a Peper no meio da frase sempre que ela listava três
    # produtos com preço, ou explicava frete e já emendava a próxima
    # pergunta. O cliente recebia "me diz o que você quer levar que eu já
    # vejo qu" e a conversa morria ali.
    #
    # Subir o teto NÃO aumenta o custo: token de saída é cobrado pelo que
    # se gera, não pelo que se autoriza. Resposta curta continua custando
    # o mesmo. Quem segura o tamanho é o prompt, não este número — este
    # número só decide onde a frase quebra quando o prompt falha.
    openai_max_tokens: int = 700

    # FOLLOW-UP — minutos de silêncio do cliente antes de a loja voltar
    # nele. 30 é o pedido do Pablo (04/12/2026). Fica aqui, e não no
    # código do worker, porque é número de negócio: muda com a estação,
    # e volta às aulas pede um prazo diferente de um fevereiro parado.
    followup_minutos: int = 30

    # Filtro de palavras proibidas na resposta PRONTA, antes de enviar.
    # Ligado significa que resposta com termo bloqueado NÃO sai e a conversa
    # vira chamada de equipe. É mudança de comportamento em produção: se a
    # lista ficar mal preenchida, o efeito é transferência demais, não texto
    # errado — por isso o padrão é ligado, e desligar é uma linha no .env.
    filtro_palavras_ativo: bool = True

    # Fora do horário da loja, nada automático fala: só a mensagem de
    # ausência (uma por período fechado). O padrão é False porque a Peper
    # ainda não foi testada o bastante para atender sem ninguém por perto.
    # Quando o Pablo confiar nela, ATENDER_FORA_DO_HORARIO=true no .env
    # devolve o comportamento antigo — sem deploy, sem mexer em código.
    atender_fora_do_horario: bool = False

    # Backend de estoque (meu_projeto). O bot consulta produto AQUI,
    # nunca direto no Olist — um dono do token, um limitador.
    #
    # 127.0.0.1 continua sendo o padrão de propósito: bot e backend de
    # estoque rodam na MESMA máquina, e tráfego que não sai do servidor
    # não precisa dar a volta pela internet, pelo DNS e pelo TLS. O
    # domínio público (api.grupoyup.com.br) é para o painel, que roda no
    # navegador de quem atende.
    backend_estoque_url: str = "http://127.0.0.1:8000"

    # WhatsApp Config
    whatsapp_save_contacts: bool = True
    whatsapp_delay_min: int = 1
    whatsapp_delay_max: int = 3
    whatsapp_retry_attempts: int = 3
    
    # Environment
    environment: str = "development"
    log_level: str = "INFO"
    
    # Timezone
    timezone: str = "America/Sao_Paulo"
    
    class Config:
        env_file = ".env"
        extra = "ignore"

settings = Settings()

# Criar objeto de timezone para usar em toda a aplicação
TIMEZONE = pytz.timezone(settings.timezone)
