# app/models/contato.py
"""
O contato como ele REALMENTE e gravado.

Ate 25/11/2026 este modelo nao declarava `chat_lid` nem `is_group`, que o
`contato_service` grava direto no Mongo ha meses. Modelo que nao bate com o
que existe no banco nao valida nada - so da a impressao de que valida.
"""
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

# Permanente, do contato. Nao confundir com posse, que e da conversa.
ModoAtendimento = Literal["peper", "manual"]


class Nota(BaseModel):
    """Recado interno sobre o cliente. Nunca vai para o WhatsApp dele."""
    texto: str
    por: str
    em: datetime = Field(default_factory=datetime.now)


class Contato(BaseModel):
    id: Optional[str] = Field(default=None, alias="_id")
    nome: str
    telefone: Optional[str] = None
    chat_lid: Optional[str] = None
    is_group: bool = False
    foto_url: Optional[str] = None
    nome_personalizado: bool = False
    data_criacao: datetime = Field(default_factory=datetime.now)
    data_atualizacao: datetime = Field(default_factory=datetime.now)
    ultima_interacao: Optional[datetime] = None

    # --- atendimento
    atendimento: ModoAtendimento = "manual"
    atendimento_por: Optional[str] = None      # quem trocou o modo
    atendimento_em: Optional[datetime] = None  # quando trocou
    setor_padrao: Optional[str] = None

    # --- organizacao
    # `tags` e a lista velha, de texto livre. Fica para nao quebrar o que
    # ja existe; o que vale daqui para a frente e `etiquetas`, que aponta
    # para a colecao com nome, cor e dono.
    tags: list[str] = []
    etiquetas: list[str] = []
    notas: list[Nota] = []
    observacoes: Optional[str] = None

    class Config:
        populate_by_name = True
        arbitrary_types_allowed = True
