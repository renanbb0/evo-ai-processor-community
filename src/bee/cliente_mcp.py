"""Cliente do MCP da Bee por HTTP (JSON-RPC 2.0, "streamable HTTP"), assíncrono.

Portado do CRM operacional (`integracao_bee/cliente_mcp.py`), com o que a Bee real ensinou lá:
- o aperto de mão (`initialize` + `notifications/initialized`) é feito UMA vez por ligação e marcado em
  `_iniciada`, porque a Bee não devolve `Mcp-Session-Id`. Antes disso cada leitura repetia o aperto (3 pedidos
  HTTP por leitura) e estourava o limite de chamadas três vezes mais cedo. N leituras custam 2 + N pedidos;
- 404 com sessão: a sessão expirou no servidor, reabre uma vez;
- 429 com `Retry-After` (sem ele, 3 s): espera segurando a trava, para as outras leituras também esperarem; no
  máximo 3 tentativas e 12 s por espera. O pedido não foi executado, então repetir é seguro;
- 401: `CredencialRecusada` (quem chama renova a chave e tenta de novo uma vez);
- erro de rede depois de enviar uma escrita: `incerto`, e nunca é repetido.

A chave vai SÓ no cabeçalho Authorization; nunca em URL, log ou mensagem de erro. Um cliente por credencial, no
processo inteiro (`contexto.ContextoBee.cliente_para`), com `asyncio.Lock`: uma chamada por vez à Bee.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from src.bee.erros import (
    BeeIndisponivel,
    BeeRecusou,
    CredencialRecusada,
    LimiteDaBee,
    NaoEncontradoNaBee,
)
from src.bee.ferramentas import FERRAMENTAS_ESCRITA

log = logging.getLogger("src.bee")

VERSAO_PROTOCOLO = "2025-03-26"
TENTATIVAS_NO_LIMITE = 3
ESPERA_PADRAO = 3.0
ESPERA_MAXIMA = 12.0
PAGINAS_DE_FERRAMENTAS = 10

SINAIS_NAO_ENCONTRADO = ("not found", "não encontrad", "nao encontrad", "does not exist", "no such", "404")
ONDE_CONFIGURAR = "Configurações › Integrações › Bee Delivery"


def desvio(status: int, location: str | None) -> str | None:
    """Se a resposta é um desvio (3xx), o texto que explica para onde. O MCP da Bee não desvia: quando acontece,
    é a rede (filtro, proxy) respondendo no lugar dele."""
    if not 300 <= status < 400:
        return None
    destino = urlsplit(location or "").hostname or "endereço não informado"
    return f"a rede deste servidor desviou a chamada para outro endereço (HTTP {status} para {destino})"


class ClienteBeeMcp:
    def __init__(self, url: str, token: str, *, timeout: float = 15.0,
                 transporte: httpx.AsyncBaseTransport | None = None,
                 dormir: Callable[[float], Awaitable[Any]] | None = None):
        self._url = url
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)), transport=transporte,
            follow_redirects=False,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                     "Content-Type": "application/json"})
        self._sessao: str | None = None
        self._iniciada = False
        self._proximo_id = 0
        self._trava = asyncio.Lock()
        self._dormir = dormir if dormir is not None else asyncio.sleep   # os testes trocam (sem esperar de verdade)

    async def fechar(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ protocolo

    def _id(self) -> int:
        self._proximo_id += 1
        return self._proximo_id

    async def _post(self, corpo: dict, *, escrita: bool = False) -> httpx.Response:
        cab = {"Mcp-Session-Id": self._sessao} if self._sessao else {}
        try:
            return await self._http.post(self._url, json=corpo, headers=cab)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # nem chegou ao servidor: seguro tentar de novo depois
            raise BeeIndisponivel(f"Não consegui falar com a Bee ({type(e).__name__}).") from None
        except httpx.HTTPError as e:
            # pode ter chegado e a resposta se perdeu
            raise BeeIndisponivel(f"A Bee não respondeu a tempo ({type(e).__name__}).", incerto=escrita) from None

    @staticmethod
    def _ler_mensagem(r: httpx.Response, id_esperado: int) -> dict:
        ilegivel = BeeIndisponivel("A Bee devolveu uma resposta que não consegui ler.")
        if "text/event-stream" in r.headers.get("content-type", ""):
            for linha in r.text.splitlines():
                if linha.startswith("data:"):
                    try:
                        msg = json.loads(linha[5:].strip())
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == id_esperado:
                        return msg
            raise ilegivel
        try:
            msg = r.json()
        except ValueError:
            raise ilegivel from None
        if not isinstance(msg, dict):
            raise ilegivel
        return msg

    @staticmethod
    def _checar_http(r: httpx.Response) -> None:
        desviada = desvio(r.status_code, r.headers.get("location"))
        if desviada:
            raise BeeIndisponivel(f"Não consegui falar com a Bee: {desviada}.")
        if r.status_code == 401:
            raise CredencialRecusada("A Bee recusou a chave do CRM (venceu ou foi revogada). Confira a chave do MCP "
                                     f"em {ONDE_CONFIGURAR}.")
        if r.status_code == 403:
            raise BeeIndisponivel(f"A Bee recusou a chave do CRM. Confira a chave do MCP em {ONDE_CONFIGURAR}.")
        if r.status_code == 429:
            try:
                espera = float(r.headers.get("retry-after", ""))
            except ValueError:
                espera = ESPERA_PADRAO
            limite = r.headers.get("x-ratelimit-limit")
            log.warning("a Bee respondeu 429: retry-after=%s x-ratelimit-limit=%s x-ratelimit-remaining=%s",
                        r.headers.get("retry-after"), limite, r.headers.get("x-ratelimit-remaining"))
            raise LimiteDaBee("A Bee limitou as chamadas do CRM agora (muitas em pouco tempo"
                              + (f"; o limite é {limite} por minuto" if limite else "")
                              + f"). Tente de novo em {max(1, round(espera))} s.", espera)
        if r.status_code >= 500:
            raise BeeIndisponivel(f"A Bee respondeu com erro do servidor ({r.status_code}).")

    async def _iniciar_sessao(self) -> None:
        self._sessao = None
        self._iniciada = False
        id_ = self._id()
        r = await self._post({"jsonrpc": "2.0", "id": id_, "method": "initialize", "params": {
            "protocolVersion": VERSAO_PROTOCOLO, "capabilities": {},
            "clientInfo": {"name": "bee-crm-comercial", "version": "1"}}})
        if r.status_code == 404:
            raise BeeIndisponivel("A Bee respondeu que o endereço do MCP não existe (404). Confira o endereço em "
                                  f"{ONDE_CONFIGURAR}.")
        self._checar_http(r)
        msg = self._ler_mensagem(r, id_)
        if "error" in msg:
            raise BeeIndisponivel("A Bee não aceitou abrir a conexão.")
        self._sessao = r.headers.get("Mcp-Session-Id")
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._iniciada = True

    async def _pedido(self, metodo: str, params: dict, *, escrita: bool) -> dict:
        """Um pedido JSON-RPC com o aperto de mão, a reabertura no 404 e as esperas do 429."""
        async with self._trava:
            sessao_reaberta, no_limite = False, 0
            while True:
                try:
                    if not self._iniciada:
                        await self._iniciar_sessao()
                    id_ = self._id()
                    r = await self._post({"jsonrpc": "2.0", "id": id_, "method": metodo, "params": params},
                                         escrita=escrita)
                    if r.status_code == 404 and self._sessao and not sessao_reaberta:
                        sessao_reaberta = True
                        self._iniciada = False  # a sessão expirou no servidor: abre outra, uma vez só
                        continue
                    self._checar_http(r)
                    if r.status_code == 404:
                        try:
                            return self._ler_mensagem(r, id_)
                        except BeeIndisponivel:
                            raise BeeIndisponivel("A Bee respondeu que o endereço do MCP não existe (404).") from None
                except LimiteDaBee as e:
                    no_limite += 1
                    if no_limite >= TENTATIVAS_NO_LIMITE or e.espera > ESPERA_MAXIMA:
                        raise
                    await self._dormir(max(0.5, e.espera))   # com a trava: segura as outras leituras também
                    continue
                return self._ler_mensagem(r, id_)

    # ------------------------------------------------------------------ interface

    async def chamar(self, ferramenta: str, argumentos: dict[str, Any]) -> Any:
        msg = await self._pedido("tools/call", {"name": ferramenta, "arguments": argumentos},
                                 escrita=ferramenta in FERRAMENTAS_ESCRITA)
        return self._interpretar(msg)

    async def listar_ferramentas(self) -> list[str]:
        """Os nomes das ferramentas que a chave tem (`tools/list`, com paginação por cursor). Só leitura."""
        nomes: list[str] = []
        cursor: str | None = None
        for _ in range(PAGINAS_DE_FERRAMENTAS):
            msg = await self._pedido("tools/list", {"cursor": cursor} if cursor else {}, escrita=False)
            if "error" in msg:
                self._levantar(str((msg["error"] or {}).get("message", "erro sem texto"))[:300])
            resultado = msg.get("result") or {}
            for f in resultado.get("tools") or []:
                if isinstance(f, dict) and isinstance(f.get("name"), str):
                    nomes.append(f["name"])
            cursor = resultado.get("nextCursor")
            if not cursor:
                break
        return sorted(set(nomes))

    def _interpretar(self, msg: dict) -> Any:
        if "error" in msg:
            self._levantar(str((msg["error"] or {}).get("message", "erro sem texto"))[:300])
        resultado = msg.get("result") or {}
        if resultado.get("isError"):
            texto = " ".join(c.get("text", "") for c in resultado.get("content", []) if isinstance(c, dict))[:300]
            self._levantar(texto or "A Bee recusou a operação.")
        if resultado.get("structuredContent") is not None:
            return resultado["structuredContent"]
        textos = [c.get("text", "") for c in resultado.get("content", [])
                  if isinstance(c, dict) and c.get("type") == "text"]
        bruto = "\n".join(textos).strip()
        if not bruto:
            return {}
        try:
            return json.loads(bruto)
        except ValueError:
            return {"texto": bruto}

    @staticmethod
    def _levantar(texto: str) -> None:
        baixo = texto.lower()
        if any(s in baixo for s in SINAIS_NAO_ENCONTRADO):
            raise NaoEncontradoNaBee(texto)
        raise BeeRecusou(texto)
