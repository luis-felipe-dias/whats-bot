# app/core/etiquetas.py
"""
Etiquetas com dono — a lista que não vira bagunça.

O QUE DEU ERRADO NO PAINEL DA META
Lá qualquer pessoa cria etiqueta digitando. O resultado, hoje, na conta da
Yup: "Comprou" duas vezes, "GRUPO VIP" três, "Anúncio Black" duas, além de
tags técnicas que o sistema criou sozinho. Com a lista livre, em três meses
ninguém mais consegue filtrar por nada, porque metade das conversas está
numa grafia e metade na outra.

A REGRA DO PABLO (25/11/2026)
Só administrador cria. Os demais SUGEREM e o admin aprova.

E a sugestão não pode travar o trabalho de quem atende: ao digitar um nome
que não existe, a etiqueta nasce como `sugerida` e já fica aplicada no
contato. Se o admin aprovar, vira oficial e todas as aplicações passam a
valer de uma vez; se recusar, as aplicações caem. O atendente não espera.

DESCRIÇÃO NÃO É ENFEITE
É o campo que evita o terceiro "GRUPO VIP": quem vai criar lê para que
serve a que já existe, e desiste de criar outra.
"""

import logging
import re
from typing import Any, Dict, List, Optional

from bson import ObjectId

from app.core.database import db
from app.utils.helpers import now_utc

logger = logging.getLogger(__name__)

COLECAO = "etiquetas"

# sugerida -> aprovada (vale) | recusada (cai) ; arquivada = some da escolha
STATUS = ("sugerida", "aprovada", "recusada", "arquivada")

# Cores da paleta da Yup. Lista fechada de propósito: etiqueta com cor
# livre vira arco-íris e deixa de comunicar.
CORES = {
    "noite": "#272D4F",
    "bruma": "#DDE3F1",
    "abraco": "#FFC6C5",
    "brincadeira": "#EA70B0",
    "chama": "#F15040",
    "folha": "#ACBD6F",
}


def normalizar(nome: str) -> str:
    """
    Chave de comparação: sem acento, sem caixa, sem espaço repetido.
    É o que faz "Grupo VIP", "GRUPO VIP " e "grupo vip" colidirem em vez
    de virarem três etiquetas.
    """
    import unicodedata
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFD", nome or "")
        if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


async def listar(status: Optional[str] = None) -> List[Dict[str, Any]]:
    filtro: Dict[str, Any] = {} if not status else {"status": status}
    itens = await db.db[COLECAO].find(filtro).sort("nome", 1).to_list(length=300)
    return [_formatar(i) for i in itens]


def _formatar(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(doc["_id"]),
        "nome": doc.get("nome"),
        "chave": doc.get("chave"),
        "cor": doc.get("cor"),
        "hex": CORES.get(doc.get("cor"), CORES["bruma"]),
        "descricao": doc.get("descricao"),
        "grupo": doc.get("grupo"),
        "status": doc.get("status"),
        "criada_por": doc.get("criada_por"),
        "aprovada_por": doc.get("aprovada_por"),
        "usos": doc.get("usos", 0),
    }


async def criar(nome: str, por: str, admin: bool, cor: str = "bruma",
                descricao: str = "", grupo: str = "") -> Dict[str, Any]:
    """
    Admin cria direto como `aprovada`. Atendente cria como `sugerida`.
    O mesmo caminho para os dois — muda só o status de nascimento.
    """
    nome = (nome or "").strip()
    if not nome:
        raise ValueError("Nome vazio.")
    if cor not in CORES:
        cor = "bruma"

    chave = normalizar(nome)
    existente = await db.db[COLECAO].find_one({"chave": chave})
    if existente:
        # Não é erro: é o caso que a lista fechada existe para resolver.
        return {"ok": True, "ja_existia": True, "etiqueta": _formatar(existente)}

    doc = {
        "nome": nome,
        "chave": chave,
        "cor": cor,
        "descricao": (descricao or "").strip() or None,
        "grupo": (grupo or "").strip() or None,
        "status": "aprovada" if admin else "sugerida",
        "criada_por": por,
        "criada_em": now_utc(),
        "aprovada_por": por if admin else None,
        "usos": 0,
    }
    r = await db.db[COLECAO].insert_one(doc)
    doc["_id"] = r.inserted_id
    logger.info("🏷️ Etiqueta '%s' criada por %s (%s).", nome, por, doc["status"])
    return {"ok": True, "ja_existia": False, "etiqueta": _formatar(doc)}


async def decidir(etiqueta_id: str, aprovar: bool, por: str,
                  nome: Optional[str] = None, cor: Optional[str] = None,
                  descricao: Optional[str] = None) -> Dict[str, Any]:
    """
    O admin aprova (podendo corrigir o nome antes) ou recusa.

    Recusar NÃO apaga a etiqueta: ela fica como `recusada`, some da
    escolha, e as aplicações param de valer. Guardar a recusa evita que a
    mesma sugestão volte toda semana sem ninguém lembrar por que caiu.
    """
    oid = ObjectId(etiqueta_id)
    mudanca: Dict[str, Any] = {
        "status": "aprovada" if aprovar else "recusada",
        "aprovada_por": por,
        "decidida_em": now_utc(),
    }
    if nome:
        mudanca["nome"] = nome.strip()
        mudanca["chave"] = normalizar(nome)
    if cor in CORES:
        mudanca["cor"] = cor
    if descricao is not None:
        mudanca["descricao"] = descricao.strip() or None

    r = await db.db[COLECAO].update_one({"_id": oid}, {"$set": mudanca})
    if not r.matched_count:
        raise LookupError("Etiqueta não encontrada.")
    return {"ok": True}


async def arquivar(etiqueta_id: str, por: str) -> Dict[str, Any]:
    """
    Some da lista de escolha e continua nas conversas antigas e nos
    filtros. Apagar de vez perderia o histórico de quem já foi marcado.
    """
    r = await db.db[COLECAO].update_one(
        {"_id": ObjectId(etiqueta_id)},
        {"$set": {"status": "arquivada", "arquivada_por": por, "arquivada_em": now_utc()}},
    )
    if not r.matched_count:
        raise LookupError("Etiqueta não encontrada.")
    return {"ok": True}


async def aplicar(contato_id: str, etiqueta_id: str, por: str) -> Dict[str, Any]:
    """Marca o contato. Vale para etiqueta aprovada e para sugerida."""
    etiqueta = await db.db[COLECAO].find_one({"_id": ObjectId(etiqueta_id)})
    if not etiqueta:
        raise LookupError("Etiqueta não encontrada.")
    if etiqueta.get("status") in ("recusada", "arquivada"):
        raise ValueError("Essa etiqueta não está mais em uso.")

    await db.db.contatos.update_one(
        {"_id": ObjectId(contato_id)},
        {"$addToSet": {"etiquetas": str(etiqueta["_id"])},
         "$set": {"data_atualizacao": now_utc()}},
    )
    await db.db[COLECAO].update_one({"_id": etiqueta["_id"]}, {"$inc": {"usos": 1}})
    return {"ok": True}


async def remover_do_contato(contato_id: str, etiqueta_id: str) -> Dict[str, Any]:
    await db.db.contatos.update_one(
        {"_id": ObjectId(contato_id)},
        {"$pull": {"etiquetas": etiqueta_id}, "$set": {"data_atualizacao": now_utc()}},
    )
    return {"ok": True}


async def do_contato(contato: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    As etiquetas de um contato, já sem as recusadas — que seguem gravadas
    no contato, mas não valem mais e não devem aparecer para ninguém.
    """
    ids = contato.get("etiquetas") or []
    if not ids:
        return []
    oids = []
    for i in ids:
        try:
            oids.append(ObjectId(i))
        except Exception:  # noqa: BLE001
            continue
    if not oids:
        return []
    itens = await db.db[COLECAO].find(
        {"_id": {"$in": oids}, "status": {"$in": ["aprovada", "sugerida"]}}
    ).to_list(length=50)
    return [_formatar(i) for i in itens]
