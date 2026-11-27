# app/api/etiquetas.py
"""
Rotas das etiquetas e do modo de atendimento do contato.

Registrar em main.py:
    from app.api import etiquetas
    app.include_router(etiquetas.router, prefix="/organizacao", tags=["Organização"])
"""

import logging
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.core import etiquetas as etq
from app.core.atendimento import MODOS
from app.core.database import db
from app.services.contato_service import ContatoService

router = APIRouter()
logger = logging.getLogger(__name__)
contato_service = ContatoService()


# --------------------------------------------------------------- etiquetas

class NovaEtiqueta(BaseModel):
    nome: str
    cor: str = "bruma"
    descricao: str = ""
    grupo: str = ""
    por: str = "Atendente"
    # Quem é admin é decidido pelo painel, que já sabe o tipo do usuário
    # logado. O bot não tem tabela de usuários própria — duplicar isso aqui
    # criaria duas verdades sobre quem manda.
    admin: bool = False


class DecisaoEtiqueta(BaseModel):
    por: str = "Administrador"
    nome: Optional[str] = None
    cor: Optional[str] = None
    descricao: Optional[str] = None


@router.get("/etiquetas")
async def listar_etiquetas(status: Optional[str] = Query(default=None)):
    """Sem filtro devolve tudo; o painel separa aprovadas de sugeridas."""
    return {"sucesso": True, "cores": etq.CORES, "etiquetas": await etq.listar(status)}


@router.post("/etiquetas")
async def criar_etiqueta(req: NovaEtiqueta):
    try:
        return await etq.criar(req.nome, req.por, req.admin, req.cor, req.descricao, req.grupo)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/etiquetas/{etiqueta_id}/aprovar")
async def aprovar_etiqueta(etiqueta_id: str, req: DecisaoEtiqueta):
    try:
        return await etq.decidir(etiqueta_id, True, req.por, req.nome, req.cor, req.descricao)
    except LookupError as e:
        raise HTTPException(404, str(e))


@router.post("/etiquetas/{etiqueta_id}/recusar")
async def recusar_etiqueta(etiqueta_id: str, req: DecisaoEtiqueta):
    try:
        return await etq.decidir(etiqueta_id, False, req.por)
    except LookupError as e:
        raise HTTPException(404, str(e))


@router.post("/etiquetas/{etiqueta_id}/arquivar")
async def arquivar_etiqueta(etiqueta_id: str, req: DecisaoEtiqueta):
    try:
        return await etq.arquivar(etiqueta_id, req.por)
    except LookupError as e:
        raise HTTPException(404, str(e))


# ----------------------------------------------------------------- contato

class AplicarEtiqueta(BaseModel):
    etiqueta_id: str
    por: str = "Atendente"


class ModoAtendimento(BaseModel):
    modo: str
    por: str = "Atendente"


class NotaRequest(BaseModel):
    texto: str
    por: str = "Atendente"


@router.get("/contatos/{contato_id}")
async def ficha_do_contato(contato_id: str):
    """
    O que o painel mostra na coluna da direita: quem responde, etiquetas e
    notas.
    """
    try:
        contato = await db.db.contatos.find_one({"_id": ObjectId(contato_id)})
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Id inválido.")
    if not contato:
        raise HTTPException(404, "Contato não encontrado.")

    from app.core.atendimento import modo_do_contato

    return {
        "sucesso": True,
        "id": str(contato["_id"]),
        "nome": contato.get("nome"),
        "telefone": contato.get("telefone"),
        # Vazio para quem so fala pela API oficial da Meta: la o webhook
        # traz so nome e wa_id, sem foto. O painel cai no avatar com a
        # inicial, que e o certo - melhor que imagem quebrada.
        "foto_url": await contato_service.foto_atual(contato),
        "atendimento": modo_do_contato(contato),
        "atendimento_por": contato.get("atendimento_por"),
        "setor_padrao": contato.get("setor_padrao"),
        "etiquetas": await etq.do_contato(contato),
        "notas": contato.get("notas", []),
    }


@router.put("/contatos/{contato_id}/atendimento")
async def definir_atendimento(contato_id: str, req: ModoAtendimento):
    """
    Liga ou desliga a Peper para esse cliente. Era isto que exigia editar
    o `.env` e reiniciar o bot.
    """
    if req.modo not in MODOS:
        raise HTTPException(400, f"Modo precisa ser um de: {', '.join(MODOS)}.")
    try:
        return await contato_service.definir_atendimento(contato_id, req.modo, req.por)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/contatos/{contato_id}/etiquetas")
async def aplicar_etiqueta(contato_id: str, req: AplicarEtiqueta):
    try:
        return await etq.aplicar(contato_id, req.etiqueta_id, req.por)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.delete("/contatos/{contato_id}/etiquetas/{etiqueta_id}")
async def remover_etiqueta(contato_id: str, etiqueta_id: str):
    return await etq.remover_do_contato(contato_id, etiqueta_id)


@router.post("/contatos/{contato_id}/notas")
async def adicionar_nota(contato_id: str, req: NotaRequest):
    try:
        return await contato_service.adicionar_nota(contato_id, req.texto, req.por)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ------------------------------------------------- modo de atendimento em massa

class MassaRequest(BaseModel):
    modo: str
    por: str = "Administrador"
    # True = mexe só em quem nunca foi classificado. Preserva cada escolha
    # que a equipe já fez contato a contato.
    apenas_sem_definicao: bool = False
    # Trava proposital: quem chama precisa dizer quantos espera mudar. Sem
    # isso, um clique distraído vira a loja inteira na IA.
    confirmo_total: Optional[int] = None


@router.get("/contatos-por-atendimento")
async def contar_atendimento():
    """Os números antes da decisão: quantos na Peper, quantos no manual."""
    return {"sucesso": True, **(await contato_service.contar_por_atendimento())}


@router.post("/contatos/atendimento-em-massa")
async def atendimento_em_massa(req: MassaRequest):
    """
    Vira o modo de muitos contatos de uma vez.

    Pede `confirmo_total` igual ao número que a contagem devolveu — trava
    barata contra o pior caso: mandar a loja inteira para a IA sem querer
    e só descobrir quando os clientes começarem a responder.
    """
    if req.modo not in MODOS:
        raise HTTPException(400, f"Modo precisa ser um de: {', '.join(MODOS)}.")

    numeros = await contato_service.contar_por_atendimento()
    previstos = (
        numeros["sem_definicao"]
        if req.apenas_sem_definicao
        else numeros["total"] - numeros[req.modo]
    )

    if req.confirmo_total is None:
        return {
            "sucesso": False,
            "precisa_confirmar": True,
            "previstos": previstos,
            "numeros": numeros,
            "mensagem": (
                f"{previstos} contato(s) mudariam para '{req.modo}'. "
                "Repita com confirmo_total igual a esse número."
            ),
        }

    if req.confirmo_total != previstos:
        raise HTTPException(
            409,
            f"A lista mudou desde a conferência: agora são {previstos}, "
            f"não {req.confirmo_total}. Confira de novo antes de aplicar.",
        )

    try:
        r = await contato_service.atendimento_em_massa(
            req.modo, req.por, req.apenas_sem_definicao
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"sucesso": True, **r}
