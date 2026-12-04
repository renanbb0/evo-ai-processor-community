"""O que o pacote precisa de fora, num objeto só por processo (`obter()`), e a pessoa que fez o pedido.

- `fabrica`: sessões do banco (a `SessionLocal` do processador; os testes trocam pela do banco de teste);
- `criar_cliente`: o cliente do MCP da Bee (`ClienteBeeMcp`; os testes usam o `ClienteBeeSimulado`). Um cliente
  por credencial, guardado aqui enquanto ela vale: o aperto de mão com a Bee é feito uma vez só;
- `franquias`: as franquias da chave em memória, por 10 minutos, por credencial;
- a trava e o "não antes de" da renovação da chave;
- `crm` e `ia`: quem fala com a API do CRM (com o token de quem pergunta) e com a IA.

O uvicorn do processador roda num processo só; o disjuntor e a renovação valem entre processos mesmo assim, porque
o estado deles fica no banco (`bee_chamadas`, `pg_advisory_xact_lock`).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

log = logging.getLogger("src.bee")

# Quem administra o CRM: lê e grava a configuração e o registro de chamadas. A Evo Community não cria o papel
# `administrator` nos seeds (só `account_owner`, `agent` e `super_admin`), então o dono da conta e o super
# administrador também valem.
PAPEIS_ADMINISTRADOR = frozenset({"administrator", "account_owner", "super_admin"})


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def _fabrica_padrao():
    from src.config.database import SessionLocal  # noqa: PLC0415 - só quando o processador está de pé

    return SessionLocal()


def _cliente_padrao(url: str, token: str, *, timeout: float, dormir: Callable[[float], Awaitable[Any]]):
    from src.bee.cliente_mcp import ClienteBeeMcp  # noqa: PLC0415

    return ClienteBeeMcp(url, token, timeout=timeout, dormir=dormir)


@dataclass(frozen=True)
class Pessoa:
    """Quem fez o pedido, tirado do `user_context` que o EvoAuthMiddleware põe na requisição."""
    id: str
    nome: str
    papel: str | None
    token: str
    tipo_token: str  # "bearer" ou "api_access_token"

    @property
    def administradora(self) -> bool:
        return (self.papel or "") in PAPEIS_ADMINISTRADOR

    def autor(self) -> dict:
        return {"id": self.id, "nome": self.nome}

    def cabecalhos_crm(self) -> dict[str, str]:
        """O token de quem chamou, do mesmo jeito que chegou, para a API do CRM valer a permissão dessa pessoa."""
        if self.tipo_token == "bearer":
            return {"Authorization": f"Bearer {self.token}"}
        return {"api_access_token": self.token}


@dataclass
class ContextoBee:
    fabrica: Callable[[], Any] = _fabrica_padrao
    criar_cliente: Callable[..., Any] = _cliente_padrao
    transporte_renovacao: httpx.AsyncBaseTransport | None = None
    agora: Callable[[], datetime] = _agora
    dormir: Callable[[float], Awaitable[Any]] = asyncio.sleep
    validade_franquias: timedelta = timedelta(minutes=10)
    # fala com a API do CRM em nome da pessoa (crm.py); os testes trocam por um CRM de mentira
    crm: Callable[[Pessoa], Any] | None = None
    # fala com a IA (ia.py); os testes trocam por uma IA de mentira
    ia: Callable[..., Any] | None = None
    clientes: dict[str, Any] = field(default_factory=dict, repr=False)
    franquias: dict[str, tuple[datetime, list[dict]]] = field(default_factory=dict, repr=False)
    trava_franquias: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    trava_renovacao: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    nao_renovar_antes_de: datetime | None = None

    def cliente_para(self, url: str, token: str, timeout: float) -> Any:
        """O cliente desta credencial. Credencial nova (trocada na tela ou renovada) = cliente novo; os antigos são
        fechados. Só o hash da credencial serve de chave."""
        chave = assinatura(url, token, timeout)
        cliente = self.clientes.get(chave)
        if cliente is None:
            for antigo in list(self.clientes.values()):
                _fechar_depois(antigo)
            self.clientes.clear()
            cliente = self.criar_cliente(url, token, timeout=float(timeout), dormir=self.dormir)
            self.clientes[chave] = cliente
            log.info("ligação com a Bee aberta (credencial nova ou primeira chamada)")
        return cliente


def assinatura(url: str, token: str, timeout: float | None = None) -> str:
    base = f"{url}\n{token}" + ("" if timeout is None else f"\n{float(timeout)}")
    return hashlib.sha256(base.encode()).hexdigest()


def _fechar_depois(cliente: Any) -> None:
    fechar = getattr(cliente, "fechar", None)
    if fechar is None:
        return
    try:
        asyncio.get_running_loop().create_task(fechar())
    except RuntimeError:
        pass


_atual: ContextoBee | None = None


def obter() -> ContextoBee:
    global _atual
    if _atual is None:
        _atual = ContextoBee()
    return _atual


def trocar(ctx: ContextoBee | None) -> None:
    """Para os testes: põe outro contexto no lugar (None volta ao padrão na próxima chamada)."""
    global _atual
    _atual = ctx
