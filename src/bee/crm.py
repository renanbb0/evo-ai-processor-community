"""O que o Agente da Bee lê e grava no PRÓPRIO CRM, pela API dele, com o token de quem pergunta (a permissão é a
dessa pessoa; o processador não tem acesso direto ao banco do CRM).

- `CrmEvo`: o cliente da API do CRM (`settings.EVO_AI_CRM_URL` + `/api/v1`). Envelope `{success, data, meta}`;
  aceita também a resposta sem envelope.
- `resumo` e `buscar_contato`: as duas leituras do CRM que o agente responde (sem chamar a Bee).

Endpoints usados (os mesmos do front, `docs/api.md` §6 e §8): `GET /conversations/:id`, `GET /conversations`
(`meta.total_count`), `GET /conversations/:id/messages?before=`, `POST /conversations/:id/messages` (nota
interna), `GET /contacts/search?q=`, `GET` e `PATCH /contacts/:id`.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from src.bee import formato as f
from src.bee.contexto import Pessoa
from src.bee.erros import ErroApi
from src.bee.leituras import Execucao, Falha, PedidoInvalido, Resultado

log = logging.getLogger("src.bee")

ROTULO_TIPO = {"entregador": "Entregador", "loja": "Loja"}
CRM_FORA = "O CRM não respondeu agora. Tente de novo em instantes."


def _base_padrao() -> str:
    from src.config.settings import settings  # noqa: PLC0415 - só com o processador de pé

    return settings.EVO_AI_CRM_URL


class CrmEvo:
    """A API do CRM em nome de uma pessoa. Um por pergunta (ou por pedido de rota)."""

    def __init__(self, pessoa: Pessoa, base_url: str | None = None, *,
                 transporte: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0):
        self.pessoa = pessoa
        self.base = (base_url or _base_padrao()).rstrip("/")
        self.transporte = transporte
        self.timeout = timeout

    async def _pedir(self, metodo: str, caminho: str, *, params: dict | None = None, json: Any = None) -> Any:
        cabecalhos = {"Accept": "application/json", **self.pessoa.cabecalhos_crm()}
        try:
            async with httpx.AsyncClient(transport=self.transporte, timeout=self.timeout) as cliente:
                r = await cliente.request(metodo, f"{self.base}/api/v1{caminho}", params=params, json=json,
                                          headers=cabecalhos)
        except httpx.HTTPError as e:
            log.warning("a API do CRM não respondeu (%s %s): %s", metodo, caminho.split("?")[0], type(e).__name__)
            raise ErroApi("CRM_INDISPONIVEL", CRM_FORA, status=502) from None
        if r.status_code == 404:
            raise ErroApi("NOT_FOUND", "Não encontrei isso no CRM.")
        if r.status_code in (401, 403):
            raise ErroApi("FORBIDDEN", "Você não tem acesso a isto no CRM.")
        if r.status_code >= 400:
            log.warning("a API do CRM respondeu %s em %s %s", r.status_code, metodo, caminho.split("?")[0])
            raise ErroApi("CRM_INDISPONIVEL", CRM_FORA, status=502)
        if not r.content.strip():
            return None
        try:
            return r.json()
        except ValueError:
            raise ErroApi("CRM_INDISPONIVEL", CRM_FORA, status=502) from None

    @staticmethod
    def _dados(corpo: Any) -> Any:
        if isinstance(corpo, dict) and "data" in corpo:
            return corpo["data"]
        return corpo

    @staticmethod
    def _lista(dados: Any) -> list[dict]:
        if isinstance(dados, dict):
            for chave in ("payload", "data", "items"):
                if isinstance(dados.get(chave), list):
                    dados = dados[chave]
                    break
        return [d for d in dados if isinstance(d, dict)] if isinstance(dados, list) else []

    async def conversa(self, conversation_id: str) -> dict:
        d = self._dados(await self._pedir("GET", f"/conversations/{conversation_id}"))
        return d if isinstance(d, dict) else {}

    async def contato(self, contact_id: str) -> dict:
        d = self._dados(await self._pedir("GET", f"/contacts/{contact_id}"))
        return d if isinstance(d, dict) else {}

    async def mensagens(self, conversation_id: str, antes: str | None = None) -> list[dict]:
        """Até 20 mensagens, as mais recentes (ou as anteriores a `antes`)."""
        params = {"before": antes} if antes else None
        return self._lista(self._dados(await self._pedir("GET", f"/conversations/{conversation_id}/messages",
                                                         params=params)))

    async def conversas(self, **params: Any) -> tuple[list[dict], dict]:
        corpo = await self._pedir("GET", "/conversations", params={k: v for k, v in params.items() if v is not None})
        meta = corpo.get("meta") if isinstance(corpo, dict) and isinstance(corpo.get("meta"), dict) else {}
        return self._lista(self._dados(corpo)), meta

    async def buscar_contatos(self, q: str) -> list[dict]:
        return self._lista(self._dados(await self._pedir("GET", "/contacts/search", params={"q": q})))

    async def nota_interna(self, conversation_id: str, texto: str) -> None:
        await self._pedir("POST", f"/conversations/{conversation_id}/messages",
                          json={"content": texto, "message_type": "outgoing", "private": True})

    async def atualizar_contato(self, contact_id: str, custom: dict, additional: dict | None = None, *,
                                additional_se_vazio: dict | None = None) -> dict:
        """Relê o contato e mescla (o PATCH troca o objeto inteiro): só as chaves daqui mudam; o resto dos atributos
        fica como está. `additional_se_vazio` só preenche o que, relido agora, ainda está vazio."""
        atual = await self.contato(contact_id)
        corpo: dict[str, Any] = {}
        if custom:
            corpo["custom_attributes"] = {**(atual.get("custom_attributes") or {}), **custom}
        extra = dict(additional or {})
        atuais = atual.get("additional_attributes") or {}
        extra.update({k: v for k, v in (additional_se_vazio or {}).items() if atuais.get(k) in (None, "")})
        if extra:
            corpo["additional_attributes"] = {**atuais, **extra}
        if not corpo:
            return atual
        d = self._dados(await self._pedir("PATCH", f"/contacts/{contact_id}", json=corpo))
        return d if isinstance(d, dict) else atual


def criar(ctx, pessoa: Pessoa) -> CrmEvo:
    """O cliente do CRM desta pessoa (os testes trocam `ctx.crm` por um com transporte de mentira)."""
    return ctx.crm(pessoa) if ctx.crm is not None else CrmEvo(pessoa)


# ====================================================================== leituras do CRM pelo agente

def _contagem(meta: dict, chave: str) -> int:
    total = meta.get("total_count")
    if isinstance(total, dict):
        v = total.get(chave)
    elif chave == "all_count":
        v = total if total is not None else meta.get("count")
    else:
        v = None
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


async def resumo(x: Execucao) -> Resultado:
    """Como está o atendimento agora: abertas, minhas, sem atendente, pendentes e quem está sem atendente há mais
    tempo. Três leituras na API do CRM; nenhuma na Bee."""
    try:
        _, abertas = await x.crm.conversas(status="open", assignee_type="all", page=1)
        _, pendentes = await x.crm.conversas(status="pending", assignee_type="all", page=1)
        sem_dono, _ = await x.crm.conversas(status="open", assignee_type="unassigned", sort_by="waiting_since_asc",
                                            page=1)
    except ErroApi as e:
        raise Falha(e.mensagem) from None
    n_abertas, n_minhas = _contagem(abertas, "all_count"), _contagem(abertas, "mine_count")
    n_sem, n_pendentes = _contagem(abertas, "unassigned_count"), _contagem(pendentes, "all_count")
    hoje = x.hoje
    esperando = sem_dono[:8]
    blocos = [f.ficha("Atendimento agora", campos=[
        f.campo("Conversas abertas", n_abertas), f.campo("Com você", n_minhas), f.campo("Sem atendente", n_sem),
        f.campo("Pendentes", n_pendentes)], rodape="Números do CRM, sem consultar a Bee")]
    if esperando:
        blocos.append(f.lista(
            "Sem atendente há mais tempo", ["Contato", "Caixa", "Última atividade"],
            [f.linha([(c.get("contact") or {}).get("name"), (c.get("inbox") or {}).get("name"),
                      f.dia_hora(c.get("last_activity_at"), hoje)], link=f"/conversas/{c.get('id')}")
             for c in esperando]))
    texto = (f"Agora há {f.plural(n_abertas, 'conversa aberta', 'conversas abertas')}: {n_sem} sem atendente e "
             f"{n_minhas} com você. {f.plural(n_pendentes, 'conversa pendente', 'conversas pendentes')}.")
    para_ia = {"abertas": n_abertas, "com_quem_pergunta": n_minhas, "sem_atendente": n_sem,
               "pendentes": n_pendentes,
               "sem_atendente_ha_mais_tempo": [{"contato": (c.get("contact") or {}).get("name"),
                                                "ultima_atividade": f.dia_hora(c.get("last_activity_at"), hoje)}
                                               for c in esperando]}
    return Resultado(texto, blocos, [], para_ia)


async def buscar_contato(x: Execucao, q: str | None) -> Resultado:
    """Contatos do CRM pelo nome, telefone ou e-mail. Sem telefone na resposta: ela fica guardada."""
    q = (q or "").strip()
    if len(q) < 2:
        raise PedidoInvalido("Diga o nome ou o telefone do contato (pelo menos 2 letras).")
    try:
        achados = (await x.crm.buscar_contatos(q))[:10]
    except ErroApi as e:
        raise Falha(e.mensagem) from None
    q = f.mascarar(q)   # daqui em diante `q` só aparece na resposta: telefone buscado não volta nem fica guardado
    if not achados:
        return Resultado(f"Não encontrei contato com “{q}” no CRM.", achou=False, para_ia={"contatos": []})

    def attr(c: dict, chave: str) -> str | None:
        return f.texto((c.get("custom_attributes") or {}).get(chave))

    linhas = [f.linha([c.get("name"), ROTULO_TIPO.get(attr(c, "bee_tipo") or "", "—"),
                       attr(c, "bee_id") or "Sem vínculo", attr(c, "bee_franquia")], link=f"/contatos/{c.get('id')}")
              for c in achados]
    bloco = f.lista(f"Contatos com “{q}”", ["Nome", "Na Bee", "Nº na Bee", "Franquia"], linhas,
                    rodape="Do CRM, sem consultar a Bee · clique para abrir o contato")
    um = achados[0] if len(achados) == 1 else None
    if um is None:
        texto = f"Encontrei {f.plural(len(achados), 'contato', 'contatos')} com “{q}”."
    else:
        texto = f"Encontrei {f.texto(um.get('name')) or 'um contato'}" + (
            f", nº {attr(um, 'bee_id')} na Bee." if attr(um, "bee_id") else ", ainda sem vínculo com a Bee.")
    sugestoes = []
    if um is not None and attr(um, "bee_id") and attr(um, "bee_tipo") in ROTULO_TIPO:
        tipo, id_bee = attr(um, "bee_tipo"), attr(um, "bee_id")
        de_quem = "do entregador" if tipo == "entregador" else "da loja"
        sugestoes = [f"{tipo} {id_bee}", f"pedidos {de_quem} {id_bee} hoje"]
    para_ia = {"contatos": [{"nome": c.get("name"), "tipo": attr(c, "bee_tipo"), "numero_na_bee": attr(c, "bee_id")}
                            for c in achados]}
    return Resultado(texto, [bloco], sugestoes, para_ia)
