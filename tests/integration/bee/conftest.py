"""Base dos testes do Agente da Bee com Postgres de verdade (o disjuntor, a renovação e as ações dependem de
transação e de trava do Postgres).

Rodam só com `BEE_TESTE_POSTGRES` apontando para um banco DESCARTÁVEL (as tabelas bee_* são apagadas e recriadas):

    docker run --rm --network <rede> -e BEE_TESTE_POSTGRES=postgresql://u:s@host:5432/banco \\
        -v <worktree>:/app -w /app <imagem do processador> python -m pytest tests/unit/bee tests/integration/bee

Nada fala com a rede: a Bee é o `ClienteBeeSimulado`, a renovação e o CRM usam `httpx.MockTransport`.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from src.bee import contexto as contexto_mod
from src.bee import rotas
from src.bee.config import cifrar, dica
from src.bee.contexto import ContextoBee
from src.bee.erros import CredencialRecusada
from src.bee.modelos import BaseBee, ConfiguracaoBee
from src.bee.simulado import ClienteBeeSimulado

URL_BANCO = os.environ.get("BEE_TESTE_POSTGRES", "").strip()

CHAVE = "chave-bee-de-teste-0001-abcdef"
REFRESH = "refresh-bee-de-teste-0001-uvwxyz"
URL_MCP = "https://mcp.bee.example/mcp/franchising"

ADMIN = {"user_id": "11111111-1111-1111-1111-111111111111", "name": "Renata Admin", "email": "renata@bee.example",
         "role": {"id": "r1", "key": "administrator", "name": "Administrador"}, "is_agent_bot": False}
DONA = {"user_id": "22222222-2222-2222-2222-222222222222", "name": "Olga Dona", "email": "olga@bee.example",
        "role": {"id": "r2", "key": "account_owner", "name": "Dono da conta"}, "is_agent_bot": False}
ANA = {"user_id": "33333333-3333-3333-3333-333333333333", "name": "Ana Atendente", "display_name": "Ana",
       "email": "ana@bee.example", "role": {"id": "r3", "key": "agent", "name": "Agente"}, "is_agent_bot": False}
BIA = {"user_id": "44444444-4444-4444-4444-444444444444", "name": "Bia Atendente", "email": "bia@bee.example",
       "role": "agent", "is_agent_bot": False}
ROBO = {"agent_id": "55555555-5555-5555-5555-555555555555", "agent_name": "Robô", "is_agent_bot": True}
PESSOAS = {"tok-admin": ADMIN, "tok-dona": DONA, "tok-ana": ANA, "tok-bia": BIA, "tok-robo": ROBO}


def cab(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class Relogio:
    def __init__(self):
        self.agora = datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.agora

    def andar(self, **delta) -> None:
        self.agora += timedelta(**delta)


class Esperas(list):
    async def __call__(self, segundos: float) -> None:
        self.append(segundos)


class ClienteComChave:
    """O simulado atrás de uma credencial: chave na lista de recusadas = 401, como a Bee real."""

    def __init__(self, fabrica: "FabricaDeClientes", token: str):
        self.fabrica, self.token = fabrica, token

    def _conferir(self) -> None:
        self.fabrica.tokens_usados.append(self.token)
        if self.token in self.fabrica.recusadas:
            raise CredencialRecusada("A Bee recusou a chave do CRM (venceu ou foi revogada).")

    async def chamar(self, ferramenta, argumentos):
        self._conferir()
        return await self.fabrica.bee.chamar(ferramenta, argumentos)

    async def listar_ferramentas(self):
        self._conferir()
        return await self.fabrica.bee.listar_ferramentas()

    async def fechar(self):
        pass


class FabricaDeClientes:
    def __init__(self, bee: ClienteBeeSimulado):
        self.bee = bee
        self.criados: list[tuple[str, str]] = []
        self.tokens_usados: list[str] = []
        self.recusadas: set[str] = set()

    def __call__(self, url, token, *, timeout, dormir):
        self.criados.append((url, token))
        return ClienteComChave(self, token)


@pytest.fixture(scope="session")
def motor():
    if not URL_BANCO:
        pytest.skip("defina BEE_TESTE_POSTGRES (banco descartável) para rodar os testes do Agente da Bee")
    engine = create_engine(URL_BANCO)
    BaseBee.metadata.drop_all(engine)
    BaseBee.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def fabrica(motor):
    with motor.begin() as c:   # DELETE: o TRUNCATE sincroniza arquivos no disco e deixa cada teste lento
        for tabela in ("bee_agente_perguntas", "bee_agente_sessoes", "bee_acoes", "bee_chamadas", "bee_configuracao"):
            c.execute(text(f"DELETE FROM {tabela}"))
    return sessionmaker(bind=motor, autocommit=False, autoflush=False)


@pytest.fixture
def bee() -> ClienteBeeSimulado:
    return ClienteBeeSimulado()


@pytest.fixture
def relogio() -> Relogio:
    return Relogio()


@pytest.fixture
def clientes(bee) -> FabricaDeClientes:
    return FabricaDeClientes(bee)


@pytest.fixture
def ctx(fabrica, clientes, relogio):
    c = ContextoBee(fabrica=fabrica, criar_cliente=clientes, agora=relogio, dormir=Esperas())
    contexto_mod.trocar(c)
    yield c
    contexto_mod.trocar(None)


def configurar(fabrica, **campos) -> None:
    """Grava a linha de configuração direto no banco (a chave cifrada, como a tela faria)."""
    chave = campos.pop("chave", CHAVE)
    refresh = campos.pop("refresh", REFRESH)
    valores = dict(id=1, url=campos.pop("url", URL_MCP), timeout_segundos=15, disjuntor_falhas=5,
                   disjuntor_segundos=60, leituras_por_comando=3, leituras_com_ia=12, franquias_atendidas=[],
                   acoes_liberadas=[])
    if chave:
        valores.update(chave_cifrada=cifrar(chave), chave_dica=dica(chave))
    if refresh:
        valores.update(refresh_cifrado=cifrar(refresh), refresh_dica=dica(refresh))
    valores.update(campos)
    with fabrica() as s:
        s.merge(ConfiguracaoBee(**valores))
        s.commit()


@pytest.fixture
def configurada(fabrica, ctx):
    configurar(fabrica)


def criar_app() -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def autenticar(request: Request, call_next):
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else request.headers.get("api_access_token", "")
        if token in PESSOAS:
            request.state.user_context = dict(PESSOAS[token])
        elif token:
            return _nao_autorizado()
        return await call_next(request)

    app.include_router(rotas.router, prefix="/api/v1")
    return app


def _nao_autorizado():
    from fastapi.responses import JSONResponse  # noqa: PLC0415

    return JSONResponse({"error": "invalid token"}, status_code=401)


@pytest_asyncio.fixture
async def api(ctx):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=criar_app()), base_url="http://teste") as c:
        yield c


def dados(r: httpx.Response):
    corpo = r.json()
    assert corpo["success"] is True, corpo
    assert "meta" in corpo and "data" in corpo
    return corpo["data"]


def erro(r: httpx.Response, status: int, codigo: str) -> dict:
    assert r.status_code == status, r.text
    corpo = r.json()
    assert corpo["success"] is False and corpo["error"]["code"] == codigo, corpo
    assert set(corpo["error"]) == {"code", "message", "details"}
    return corpo["error"]


def sem_segredo(texto: str) -> bool:
    return all(s not in texto for s in (CHAVE, REFRESH))


def json_de(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
