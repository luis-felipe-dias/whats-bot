# app/services/contato_service.py
from app.core.database import db
from app.core.config import settings
from app.core.atendimento import MODOS
from datetime import datetime
from app.utils.helpers import now_utc
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
import logging

logger = logging.getLogger(__name__)

class ContatoService:
    
    async def get_or_create_contato(self, chat_lid: str = None, telefone: str = None, nome: str = None, is_group: bool = False) -> dict:
        """
        Busca ou cria um contato seguindo a ordem de prioridade:
        1. chat_lid (prioritário)
        2. telefone
        3. Cria novo se nenhum existir
        """
        try:
            logger.info(f"🔍 Buscando contato: chat_lid={chat_lid}, telefone={telefone}")
            
            contato = None
            
            # 1. BUSCAR POR CHAT_LID (PRIORITÁRIO)
            if chat_lid:
                contato = await db.db.contatos.find_one({"chat_lid": chat_lid})
                if contato:
                    logger.info(f"📌 Contato encontrado por chat_lid: {chat_lid}")
                    # Atualizar telefone se necessário
                    if telefone and contato.get("telefone") != telefone:
                        await db.db.contatos.update_one(
                            {"_id": contato["_id"]},
                            {"$set": {"telefone": telefone, "data_atualizacao": now_utc()}}
                        )
                        contato["telefone"] = telefone
                        logger.info(f"🔄 Telefone atualizado para contato: {telefone}")
                    contato = await self._sincronizar_nome(contato, nome)
                    return self._format_contato(contato)

            # 2. BUSCAR POR TELEFONE (SECUNDÁRIO)
            if telefone and not contato:
                contato = await db.db.contatos.find_one({"telefone": telefone})
                if not contato:
                    # Fallback pro caso clássico do celular BR: o mesmo
                    # número às vezes é salvo com e sem o 9º dígito
                    # (55DDD9XXXXXXXX vs 55DDDXXXXXXXX), dependendo de
                    # quando/como o contato entrou. Sem isso, iniciar
                    # conversa pelo painel criava um contato duplicado
                    # pra alguém que já tinha conversado antes.
                    variante = self._variante_telefone_br(telefone)
                    if variante:
                        contato = await db.db.contatos.find_one({"telefone": variante})
                        if contato:
                            logger.info(f"📌 Contato encontrado por variante de telefone: {telefone} ~ {variante}")
                if contato:
                    logger.info(f"📌 Contato encontrado por telefone: {telefone}")
                    # Atualizar chat_lid se necessário
                    if chat_lid and contato.get("chat_lid") != chat_lid:
                        await db.db.contatos.update_one(
                            {"_id": contato["_id"]},
                            {"$set": {"chat_lid": chat_lid, "data_atualizacao": now_utc()}}
                        )
                        contato["chat_lid"] = chat_lid
                        logger.info(f"🔄 chat_lid atualizado para contato: {chat_lid}")
                    contato = await self._sincronizar_nome(contato, nome)
                    return self._format_contato(contato)
            
            # 3. CRIAR NOVO CONTATO
            if not contato:
                logger.info(f"✨ Criando novo contato: chat_lid={chat_lid}, telefone={telefone}")
                contato_data = {
                    "chat_lid": chat_lid,
                    "telefone": telefone,
                    "nome": nome or telefone or "Cliente",
                    # "personalizado" = alguém do painel corrigiu manualmente.
                    # O nome que chega do próprio WhatsApp (chatName) é
                    # automático, não personalizado - por isso sempre nasce
                    # False, mesmo quando já veio um nome do WhatsApp.
                    "nome_personalizado": False,
                    "is_group": is_group,
                    "data_criacao": now_utc(),
                    "data_atualizacao": now_utc(),
                    "ultima_interacao": now_utc(),
                    # Modo de atendimento: permanente, do contato.
                    # Nasce no padrao do .env (hoje "manual") porque na
                    # duvida quem fala com o cliente e gente. Trocar e um
                    # clique no painel, sem deploy.
                    "atendimento": settings.contato_atendimento_padrao,
                    "tags": ["grupo"] if is_group else [],
                    "etiquetas": [],
                    "notas": [],
                    "observacoes": f"{'Grupo' if is_group else 'Contato'} - chat_lid: {chat_lid}, telefone: {telefone}"
                }
                try:
                    result = await db.db.contatos.insert_one(contato_data)
                    contato_data["_id"] = result.inserted_id
                    contato = contato_data
                    logger.info(f"✅ Contato criado com ID: {result.inserted_id}")
                except DuplicateKeyError:
                    # CORRIDA ENTRE DUAS MENSAGENS (08/12/2026)
                    #
                    # O cliente manda "Oi" e "Bom dia" em dois segundos.
                    # Os dois webhooks rodam ao mesmo tempo, os dois
                    # procuram o contato, os dois não acham, e os dois
                    # tentam inserir. O segundo batia no índice único e
                    # levantava E11000 — que subia pelo `raise` lá
                    # embaixo e DERRUBAVA O PROCESSAMENTO INTEIRO da
                    # mensagem. O cliente escrevia e ninguém respondia.
                    #
                    # Estava no log de hoje, duas vezes:
                    #   "E11000 duplicate key error collection:
                    #    yup_customer_service.contatos"
                    #
                    # Não é erro: é a prova de que o contato JÁ existe.
                    # Relê e segue — exatamente o que teria acontecido se
                    # as duas mensagens tivessem chegado em ordem.
                    logger.info("↩️ Contato criado por outra mensagem ao mesmo tempo — relendo.")
                    contato = None
                    for filtro in (
                        {"chat_lid": chat_lid} if chat_lid else None,
                        {"telefone": telefone} if telefone else None,
                    ):
                        if not filtro:
                            continue
                        contato = await db.db.contatos.find_one(filtro)
                        if contato:
                            break
                    if not contato:
                        # Índice único em outro campo, ou o documento
                        # sumiu entre o erro e a releitura. Aí sim é
                        # erro de verdade.
                        raise
            
            return self._format_contato(contato)
            
        except Exception as e:
            logger.error(f"❌ Erro ao buscar/criar contato: {str(e)}")
            raise
    
    async def _sincronizar_nome(self, contato: dict, nome: str) -> dict:
        """
        Atualiza o nome automaticamente com o que vier do WhatsApp, mas só
        quando ninguém corrigiu esse nome manualmente pelo painel
        (nome_personalizado=True protege a correção). Sem isso, um contato
        criado sem chatName (ex: primeira mensagem foi uma mídia) ficava
        com o telefone como "nome" para sempre, mesmo depois do WhatsApp
        mandar o nome certo em mensagens seguintes.
        """
        if not nome:
            return contato
        if contato.get("nome_personalizado"):
            return contato
        if contato.get("nome") == nome:
            return contato
        await db.db.contatos.update_one(
            {"_id": contato["_id"]},
            {"$set": {"nome": nome, "data_atualizacao": now_utc()}}
        )
        contato["nome"] = nome
        logger.info(f"🔄 Nome sincronizado automaticamente: {nome}")
        return contato

    async def atualizar_nome(self, contato_id: str, nome: str):
        """Atualiza o nome do contato"""
        try:
            if isinstance(contato_id, str):
                contato_id = ObjectId(contato_id)
            
            await db.db.contatos.update_one(
                {"_id": contato_id},
                {"$set": {
                    "nome": nome,
                    "nome_personalizado": True,
                    "data_atualizacao": now_utc()
                }}
            )
            logger.info(f"✏️ Nome atualizado: {contato_id} -> {nome}")
        except Exception as e:
            logger.error(f"Erro ao atualizar nome: {str(e)}")
            raise
    
    def _variante_telefone_br(self, telefone: str) -> str:
        """
        Gera a variante com/sem o 9º dígito de um celular BR normalizado
        (55DDNNNNNNNNN, 13 dígitos com o 9, ou 55DDNNNNNNNN, 12 sem).
        Retorna "" quando o formato não bate com nenhum dos dois casos.
        """
        if telefone.startswith('55') and len(telefone) == 13 and telefone[4] == '9':
            return telefone[:4] + telefone[5:]  # tira o 9
        if telefone.startswith('55') and len(telefone) == 12:
            return telefone[:4] + '9' + telefone[4:]  # adiciona o 9
        return ""

    def _format_contato(self, contato: dict) -> dict:
        """Formata o contato para retorno"""
        contato["id"] = str(contato["_id"])
        return contato

    async def definir_atendimento(self, contato_id: str, modo: str, por: str) -> dict:
        """
        Troca quem responde esse cliente: a Peper ou só gente.

        Fica registrado quem trocou e quando. Sem isso, daqui a um mês
        ninguém sabe por que um cliente parou de ser atendido pelo bot —
        e alguém vai desfazer sem saber o motivo.
        """
        if modo not in MODOS:
            raise ValueError(f"Modo inválido: {modo}. Use um de {MODOS}.")

        if isinstance(contato_id, str):
            contato_id = ObjectId(contato_id)

        await db.db.contatos.update_one(
            {"_id": contato_id},
            {"$set": {
                "atendimento": modo,
                "atendimento_por": por,
                "atendimento_em": now_utc(),
                "data_atualizacao": now_utc(),
            }},
        )
        logger.info("🔀 Atendimento de %s definido como %s por %s", contato_id, modo, por)
        return {"ok": True, "atendimento": modo}

    async def adicionar_nota(self, contato_id: str, texto: str, por: str) -> dict:
        """Recado interno sobre o cliente. Nunca sai para o WhatsApp dele."""
        texto = (texto or "").strip()
        if not texto:
            raise ValueError("Nota vazia.")

        if isinstance(contato_id, str):
            contato_id = ObjectId(contato_id)

        nota = {"texto": texto, "por": por, "em": now_utc()}
        await db.db.contatos.update_one(
            {"_id": contato_id},
            {"$push": {"notas": nota}, "$set": {"data_atualizacao": now_utc()}},
        )
        return {"ok": True}

    async def migrar_lista_branca(self) -> dict:
        """
        Roda uma vez, na subida: todo telefone de IA_NUMEROS passa a ter
        `atendimento: "peper"` gravado no contato, e o resto ganha o padrão.

        Depois disso o `.env` deixa de mandar em quem a Peper atende — que
        era o ponto. A função é idempotente: só escreve em quem ainda não
        tem o campo.
        """
        from app.core.atendimento import PEPER, _so_digitos

        brutos = [n.strip() for n in (settings.ia_numeros or "").split(",") if n.strip()]
        telefones = {_so_digitos(n) for n in brutos}

        # Inclui a variante com/sem o 9º dígito: o mesmo cliente pode estar
        # salvo das duas formas, e migrar só uma deixaria a outra manual.
        variantes = set()
        for t in telefones:
            v = self._variante_telefone_br(t)
            if v:
                variantes.add(v)
        telefones |= variantes

        promovidos = 0
        if telefones:
            r = await db.db.contatos.update_many(
                {"telefone": {"$in": list(telefones)}, "atendimento": {"$exists": False}},
                {"$set": {"atendimento": PEPER, "atendimento_por": "migração IA_NUMEROS",
                          "atendimento_em": now_utc()}},
            )
            promovidos = r.modified_count

        # Quem nao tem o campo recebe o padrao. Quem JA tem fica como
        # esta - inclusive os "manual" gravados na primeira migracao.
        # Mudar em massa e decisao de gente, nao efeito colateral de um
        # restart: /organizacao/contatos/atendimento-em-massa faz isso
        # com confirmacao e contagem na tela.
        r = await db.db.contatos.update_many(
            {"atendimento": {"$exists": False}},
            {"$set": {"atendimento": settings.contato_atendimento_padrao}},
        )

        if promovidos or r.modified_count:
            logger.info("🔀 Migração de atendimento: %d para peper, %d para o padrão (%s).",
                        promovidos, r.modified_count, settings.contato_atendimento_padrao)
        return {"peper": promovidos, "padrao": r.modified_count}

    async def registrar_foto(self, contato_id, url: str) -> None:
        """Guarda a foto e QUANDO foi guardada — o link da Z-API vive 48h."""
        if not url:
            return
        if isinstance(contato_id, str):
            contato_id = ObjectId(contato_id)
        await db.db.contatos.update_one(
            {"_id": contato_id},
            {"$set": {"foto_url": url, "foto_em": now_utc()}},
        )

    async def foto_atual(self, contato: dict, telefone: str = "") -> str:
        """
        A foto boa para exibir agora.

        Se a guardada tem menos de 24h, serve. Passou disso, busca uma nova
        na Z-API — o link antigo pode já ter morrido, e foto quebrada na
        lista é pior que avatar com a inicial.

        Na API oficial da Meta NÃO existe foto de perfil do cliente: o
        webhook traz só `profile.name` e `wa_id`. Para contato que só
        conversa por lá, isto devolve "" e o painel mostra a inicial.
        """
        from datetime import timedelta

        url = contato.get("foto_url") or ""
        em = contato.get("foto_em")
        if url and em:
            if em.tzinfo is not None:
                em = em.replace(tzinfo=None)
            from app.utils.helpers import now_utc_naive
            if now_utc_naive() - em < timedelta(hours=24):
                return url

        telefone = telefone or contato.get("telefone") or ""
        if not telefone or contato.get("is_group"):
            return url

        from app.core.whatsapp_api import WhatsAppAPI
        nova = await WhatsAppAPI().foto_de_perfil(telefone)
        if nova:
            await self.registrar_foto(contato["_id"], nova)
            return nova
        return url

    async def contar_por_atendimento(self) -> dict:
        """Quantos contatos em cada modo — o número antes da decisão."""
        total = await db.db.contatos.count_documents({"is_group": {"$ne": True}})
        peper = await db.db.contatos.count_documents(
            {"is_group": {"$ne": True}, "atendimento": "peper"}
        )
        manual = await db.db.contatos.count_documents(
            {"is_group": {"$ne": True}, "atendimento": "manual"}
        )
        return {
            "total": total,
            "peper": peper,
            "manual": manual,
            "sem_definicao": total - peper - manual,
            "padrao_novos": settings.contato_atendimento_padrao,
        }

    async def atendimento_em_massa(self, modo: str, por: str, apenas_sem_definicao: bool = False) -> dict:
        """
        Muda o modo de MUITOS contatos de uma vez.

        Existe separado do restart de propósito. Virar 14 mil contatos
        para "peper" significa a Peper começar a atender a loja inteira na
        manhã seguinte — é uma decisão de negócio, e decisão de negócio
        não pode ser efeito colateral de subir o serviço.

        `apenas_sem_definicao` é a versão conservadora: mexe só em quem
        nunca foi classificado, preservando cada escolha que a equipe já
        fez contato a contato.
        """
        if modo not in MODOS:
            raise ValueError(f"Modo inválido: {modo}.")

        filtro: dict = {"is_group": {"$ne": True}}
        if apenas_sem_definicao:
            filtro["atendimento"] = {"$nin": list(MODOS)}
        else:
            filtro["atendimento"] = {"$ne": modo}

        r = await db.db.contatos.update_many(
            filtro,
            {"$set": {"atendimento": modo, "atendimento_por": f"{por} (em massa)",
                      "atendimento_em": now_utc()}},
        )
        logger.warning("🔀 Atendimento em massa: %d contato(s) para '%s' por %s.",
                       r.modified_count, modo, por)
        return {"ok": True, "alterados": r.modified_count, "modo": modo}

