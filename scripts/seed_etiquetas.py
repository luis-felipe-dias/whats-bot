#!/usr/bin/env python
"""
Cadastra a lista oficial de etiquetas da Central Yup.

Decidida pelo Pablo em 04/12/2026, a partir do rascunho da seção 6.1 de
`central-yup-inbox-especificacao.md`.

É IDEMPOTENTE: `etiquetas.criar` devolve `ja_existia` quando a chave
normalizada bate, então rodar duas vezes não duplica nada. Pode rodar
depois de cada deploy sem medo.

    cd /automacao-yup/whats-bot && ./venv/bin/python scripts/seed_etiquetas.py

Três grupos, e o grupo não é enfeite:
  Etapa          — UMA por conversa. Numerada porque a ordem é o funil.
  Assunto        — várias por conversa. É o que vira relatório no fim do mês.
  Relacionamento — como a loja enxerga aquele cliente.

Cores saem só da paleta da marca (app/core/etiquetas.py → CORES).
A lógica de cor: chama = exige ação ou deu problema; folha = resolvido ou
bom; noite = parado/frio; bruma = neutro; abraço e brincadeira = etapas
intermediárias do funil.
"""

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import etiquetas  # noqa: E402
from app.core.database import connect_to_mongo  # noqa: E402

logging.disable(logging.WARNING)

AUTOR = "Padronização"

# (nome, cor, grupo, descrição)
LISTA = [
    # ---- Etapa: uma só por conversa ---------------------------------
    ("1. Novo contato", "bruma", "Etapa",
     "Primeira vez que essa pessoa escreve. Sai assim que o assunto fica claro."),
    ("2. Orçamento", "abraco", "Etapa",
     "Pedimos ou enviamos valores e estamos esperando a decisão do cliente."),
    ("3. Aguardando pagamento", "chama", "Etapa",
     "Cliente fechou e falta o pagamento cair. É a etapa que mais perde venda parada."),
    ("4. Pedido efetuado", "brincadeira", "Etapa",
     "Pago e em separação ou a caminho. Sai quando o cliente confirma que recebeu."),
    ("5. Entregue", "folha", "Etapa",
     "Cliente recebeu ou retirou. Conversa pronta para ir aos Concluídos."),
    ("6. Sem resposta", "noite", "Etapa",
     "Respondemos e o cliente sumiu. Use antes de encerrar, para o follow-up achar depois."),

    # ---- Assunto: pode ter mais de um -------------------------------
    ("Lista escolar", "folha", "Assunto",
     "Lista de material de escola, do orçamento à entrega. Carro-chefe da temporada."),
    ("Encomenda", "abraco", "Assunto",
     "Item que a loja não tem em estoque e vai pedir ao fornecedor para esse cliente."),
    ("Troca ou garantia", "chama", "Assunto",
     "Produto com defeito, errado ou que o cliente quer trocar."),
    ("Reclamação", "chama", "Assunto",
     "Cliente insatisfeito com atendimento, prazo ou produto. Vai para Ouvidoria."),
    ("Currículo", "bruma", "Assunto",
     "Candidato mandando currículo ou perguntando de vaga. Vai para o RH."),
    ("Fornecedor", "noite", "Assunto",
     "Representante ou fornecedor, não é cliente. Serve para tirar da fila de vendas."),
    ("Atacado", "brincadeira", "Assunto",
     "Compra em quantidade, revenda, escola ou empresa com CNPJ."),
    # Aplicada SOZINHA pela Peper quando o cliente manda o print da
    # oferta ou diz que veio do grupo. É o que responde "quanto o grupo
    # VIP vende?", pergunta que hoje não tem resposta nenhuma.
    ("Oferta do grupo", "chama", "Assunto",
     "Chegou pela oferta do grupo VIP. A Peper marca sozinha — é a medida da campanha."),

    # ---- Relacionamento ---------------------------------------------
    ("VIP", "brincadeira", "Relacionamento",
     "Cliente recorrente ou de ticket alto. Prioridade na fila e no follow-up."),
    ("Cliente novo", "folha", "Relacionamento",
     "Primeira compra concluída. Diferente de '1. Novo contato', que é só o primeiro oi."),
]


async def main() -> None:
    await connect_to_mongo()

    criadas = repetidas = 0
    for nome, cor, grupo, descricao in LISTA:
        r = await etiquetas.criar(
            nome=nome, por=AUTOR, admin=True,
            cor=cor, descricao=descricao, grupo=grupo,
        )
        if r.get("ja_existia"):
            repetidas += 1
            print(f"  = já existia  {nome}")
        else:
            criadas += 1
            print(f"  + criada      {nome:24} {grupo:15} {cor}")

    print(f"\n{criadas} criadas, {repetidas} já existiam, {len(LISTA)} no total.")
    print("\nConfira em Configurações → Etiquetas no painel.")


if __name__ == "__main__":
    asyncio.run(main())
