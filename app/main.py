# app/main.py
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import logging
from app.core.database import connect_to_mongo, close_mongo_connection
from app.api import webhook, contatos, fila, estatisticas, admin
from app.api import webhook_meta
from app.api import curadoria
from app.api import loja, palavras
from app.api import etiquetas, atribuicao
from app.api.human import router as human_router
from app.workers.envio_worker import start_envio_worker, stop_envio_worker
from app.workers.limpeza_worker import start_limpeza_worker, stop_limpeza_worker
from app.workers.contato_sync_worker import start_contato_sync_worker, stop_contato_sync_worker
from app.workers.posse_worker import start_posse_worker, stop_posse_worker
from app.workers.followup_worker import start_followup_worker, stop_followup_worker

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 Iniciando YUP Customer Service Platform...")
    await connect_to_mongo()
    await start_envio_worker()
    await start_limpeza_worker()
    await start_contato_sync_worker()
    # Quem olha o relogio da posse. Sem ele nenhum prazo vence sozinho.
    await start_posse_worker()
    await start_followup_worker()
    # Carrega a base aprovada para a memoria uma vez, na subida.
    from app.core.conhecimento import recarregar
    await recarregar()
    # Tira do .env a decisao de quem a Peper atende: o que valia em
    # IA_NUMEROS passa a ser campo do contato. Idempotente.
    from app.services.contato_service import ContatoService
    await ContatoService().migrar_lista_branca()
    yield
    await stop_envio_worker()
    await stop_limpeza_worker()
    await stop_followup_worker()
    await stop_posse_worker()
    await stop_contato_sync_worker()
    await close_mongo_connection()

app = FastAPI(
    title="YUP Customer Service Platform",
    description="Plataforma de atendimento Peper 💙",
    version="2.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rotas da API
app.include_router(webhook.router, prefix="/bot/yup", tags=["Webhook"])
# Mesmo prefixo de propósito: /bot/yup/webhook continua sendo a Z-API e
# /bot/yup/webhook-meta é a API oficial. Os dois canais rodam juntos.
app.include_router(webhook_meta.router, prefix="/bot/yup", tags=["Webhook Meta"])
app.include_router(contatos.router, prefix="/bot/yup", tags=["Contatos"])
app.include_router(fila.router, prefix="/bot/yup", tags=["Filas"])
app.include_router(estatisticas.router, prefix="/bot/yup", tags=["Estatísticas"])
app.include_router(curadoria.router, prefix="/curadoria", tags=["Curadoria"])
# Ficha da loja e palavras proibidas: editaveis pelo painel, sem deploy.
app.include_router(loja.router, prefix="/loja", tags=["Loja"])
app.include_router(palavras.router, prefix="/palavras", tags=["Palavras"])
# Etiquetas, modo de atendimento do contato e atribuicao de conversa.
app.include_router(etiquetas.router, prefix="/organizacao", tags=["Organização"])
app.include_router(atribuicao.router, prefix="/atribuicao", tags=["Atribuição"])
app.include_router(admin.router, prefix="/admin", tags=["Administrativo"])
app.include_router(human_router, prefix="/human", tags=["Atendimento Humano"])

@app.get("/")
async def root():
    return {
        "platform": "YUP Customer Service",
        "assistant": "Peper 💙",
        "version": "2.0.0",
        "status": "online"
    }

@app.get("/health")
async def health_check():
    from app.core.database import db
    try:
        await db.db.command('ping')
        mongodb_status = "healthy"
    except:
        mongodb_status = "unhealthy"
    
    return {
        "status": "healthy",
        "mongodb": mongodb_status,
        "workers": "running"
    }
