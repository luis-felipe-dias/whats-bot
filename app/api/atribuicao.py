# app/api/atribuicao.py
"""
Pegar, soltar e atribuir conversa.

O MAIOR BURACO DE HOJE
A sessão tem `atendente_id`, mas nada o preenche de propósito: não existe
"pegar", não existe fila por setor e não existe como o supervisor passar
uma conversa para alguém. Na prática, duas pessoas respondem o mesmo
cliente e ninguém sabe de quem é o quê.

A REGRA (Pablo, 25/11/2026): manual e automática convivem, e a manual
sempre vence.

1. Conversa nova entra na fila do SETOR, sem dono.
2. Qualquer atendente do setor PEGA — ou o supervisor ATRIBUI.
3. Atribuição manual sobrepõe regra automática; conversa com dono não é
   re-roteada.
4. A distribuição automática só considera quem está DISPONÍVEL.
5. SOLTAR devolve para a fila, sem dono.

PEGAR NÃO É RESPONDER
Pegar marca o dono para a equipe não se atropelar. A POSSE — o tempo em
que a Peper fica calada — só começa quando o atendente de fato responde.
São coisas diferentes e foi decisão explícita do Pablo: quem abre e não
responde não parou o relógio da fila.
"""

import logging
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.core.atendimento import CAMPOS_SEM_POSSE
from app.core.database import db
from app.utils.helpers import format_iso_brasilia, now_utc

router = APIRouter()
logger = logging.getLogger(__name__)

SETORES = ("atendimento", "financeiro", "tecnico", "comercial", "rh", "ouvidoria", "qualidade")


class AcaoAtendente(BaseModel):
    atendente: str
    atendente_id: Optional[str] = None


class AtribuirRequest(BaseModel):
    para: str
    por: str = "Supervisor"


def _oid(valor: str) -> ObjectId:
    try:
        return ObjectId(valor)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Id inválido.")


@router.get("/fila")
async def listar_fila(setor: Optional[str] = Query(default=None),
                      sem_dono: bool = Query(default=False)):
    """A fila de quem espera. Mais antigo primeiro — é fila, não pilha."""
    filtro = {
        "status": {"$in": ["humano", "aguardando_atendente"]},
        "arquivada": {"$ne": True},
    }
    if setor:
        filtro["setor_responsavel"] = setor
    if sem_dono:
        filtro["atendente_id"] = None

    sessoes = await db.db.sessoes.find(filtro).sort("aguardando_desde", 1).to_list(length=200)

    itens = []
    for s in sessoes:
        contato = None
        if s.get("contato_id"):
            try:
                contato = await db.db.contatos.find_one({"_id": ObjectId(s["contato_id"])})
            except Exception:  # noqa: BLE001
                contato = None
        itens.append({
            "sessao_id": str(s["_id"]),
            "contato_id": s.get("contato_id"),
            "nome": (contato or {}).get("nome") or s.get("cliente_nome"),
            "setor": s.get("setor_responsavel"),
            "dono": s.get("atendente_id"),
            "esperando_desde": format_iso_brasilia(s.get("aguardando_desde")),
            "posse_expira_em": format_iso_brasilia(s.get("posse_expira_em")),
            "motivo_fila": s.get("motivo_fila"),
        })
    return {"sucesso": True, "total": len(itens), "itens": itens}


@router.post("/sessoes/{sessao_id}/pegar")
async def pegar(sessao_id: str, req: AcaoAtendente):
    """
    O atendente assume. Falha se já tem dono — é o que impede dois
    atendentes de pegarem a mesma conversa no mesmo segundo: a condição
    está no próprio update, não numa leitura anterior.
    """
    r = await db.db.sessoes.update_one(
        {"_id": _oid(sessao_id), "$or": [{"atendente_id": None}, {"atendente_id": {"$exists": False}}]},
        {"$set": {
            "atendente_id": req.atendente,
            "pego_em": now_utc(),
            "pasta": "entrada",
            "atendido_por": "humano",
        }},
    )
    if not r.matched_count:
        atual = await db.db.sessoes.find_one({"_id": _oid(sessao_id)}, {"atendente_id": 1})
        if atual and atual.get("atendente_id"):
            raise HTTPException(409, f"Essa conversa já é de {atual['atendente_id']}.")
        raise HTTPException(404, "Conversa não encontrada.")

    logger.info("🙋 %s pegou a sessão %s.", req.atendente, sessao_id)
    return {"sucesso": True, "dono": req.atendente}


@router.post("/sessoes/{sessao_id}/soltar")
async def soltar(sessao_id: str, req: AcaoAtendente):
    """
    Devolve para a fila, sem dono e sem posse.

    `status: "humano"` entra junto (02/12/2026). Soltar marcava
    `aguardando_atendente: True` e deixava o `status` como estava — então
    uma conversa solta a partir de `status: "ativa"` ficava nos dois
    mundos: esperando gente na fila do painel E aberta para a Peper, que
    é o único campo que o webhook consulta. O cliente recebia "já estou
    chamando a equipe" e, na mensagem seguinte, a Peper respondendo como
    se nada tivesse acontecido.

    Quem está na fila não é da Peper. Os dois campos dizem a mesma coisa
    ou um deles está mentindo.
    """
    r = await db.db.sessoes.update_one(
        {"_id": _oid(sessao_id)},
        {"$set": {
            "atendente_id": None,
            **CAMPOS_SEM_POSSE,
            "status": "humano",
            "aguardando_atendente": True,
            "aguardando_desde": now_utc(),
            "atendido_por": "ninguem",
            "motivo_fila": f"solta por {req.atendente}",
        }},
    )
    if not r.matched_count:
        raise HTTPException(404, "Conversa não encontrada.")
    return {"sucesso": True}


@router.post("/sessoes/{sessao_id}/atribuir")
async def atribuir(sessao_id: str, req: AtribuirRequest):
    """
    Passa para outra pessoa. Sobrepõe qualquer dono atual — é o supervisor
    decidindo, e decisão de gente vence regra automática.

    A posse NÃO é transferida junto: quem recebe ainda não respondeu, e
    posse só nasce de resposta. Até lá a Peper continua fora, porque a
    conversa está em `status: humano`.
    """
    r = await db.db.sessoes.update_one(
        {"_id": _oid(sessao_id)},
        {"$set": {
            "atendente_id": req.para,
            "atribuida_por": req.por,
            "atribuida_em": now_utc(),
            **CAMPOS_SEM_POSSE,
            "pasta": "entrada",
            "atendido_por": "humano",
        }},
    )
    if not r.matched_count:
        raise HTTPException(404, "Conversa não encontrada.")
    logger.info("➡️ Sessão %s atribuída a %s por %s.", sessao_id, req.para, req.por)
    return {"sucesso": True, "dono": req.para}


class SetorRequest(BaseModel):
    setor: str
    por: str = "Atendente"


@router.post("/sessoes/{sessao_id}/setor")
async def mudar_setor(sessao_id: str, req: SetorRequest):
    """Troca de setor devolve a conversa para a fila daquele setor."""
    if req.setor not in SETORES:
        raise HTTPException(400, f"Setor precisa ser um de: {', '.join(SETORES)}.")
    r = await db.db.sessoes.update_one(
        {"_id": _oid(sessao_id)},
        {"$set": {
            "setor_responsavel": req.setor,
            "atendente_id": None,
            **CAMPOS_SEM_POSSE,
            "aguardando_atendente": True,
            "aguardando_desde": now_utc(),
            "motivo_fila": f"transferida para {req.setor}",
        }},
    )
    if not r.matched_count:
        raise HTTPException(404, "Conversa não encontrada.")
    return {"sucesso": True}


class PastaRequest(BaseModel):
    pasta: str
    por: str = "Atendente"


@router.post("/sessoes/{sessao_id}/pasta")
async def mover_pasta(sessao_id: str, req: PastaRequest):
    """
    Entrada, Concluídos ou Spam.

    Concluir NÃO mexe no relógio: a posse já corria desde a primeira
    resposta. Mover de pasta é organização da tela, não regra de
    atendimento — foi o que o Pablo definiu em 25/11.
    """
    if req.pasta not in ("entrada", "concluidos", "spam"):
        raise HTTPException(400, "Pasta precisa ser entrada, concluidos ou spam.")
    r = await db.db.sessoes.update_one(
        {"_id": _oid(sessao_id)},
        {"$set": {"pasta": req.pasta, "pasta_por": req.por, "pasta_em": now_utc()}},
    )
    if not r.matched_count:
        raise HTTPException(404, "Conversa não encontrada.")
    return {"sucesso": True}
