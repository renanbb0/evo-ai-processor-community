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
from src.bee.crm import CrmEvo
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

# a conversa do `mundo`: com a loja 55 vinculada, e outra com um contato ainda sem vínculo
CONVERSA = "aaaaaaaa-0000-4000-8000-000000000001"
CONVERSA_SEM_VINCULO = "aaaaaaaa-0000-4000-8000-000000000002"
CONTATO = "cccccccc-0000-4000-8000-000000000001"
CONTATO_SEM_VINCULO = "cccccccc-0000-4000-8000-000000000002"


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


class CrmFalso:
    """A API do CRM de mentira, atrás de um `httpx.MockTransport`: conversas, contatos, mensagens e notas internas.
    Só atende quem manda um dos tokens de teste (como o CRM real, que vale a permissão de quem chamou)."""

    BASE = "http://crm.teste"

    def __init__(self):
        self.contatos: dict[str, dict] = {}
        self.conversas: dict[str, dict] = {}
        self.mensagens: dict[str, list[dict]] = {}
        self.pedidos: list[tuple[str, str, str]] = []    # (método, caminho, token)
        self.notas: list[tuple[str, str, str]] = []      # (conversa, texto, token)
        self.patches: list[tuple[str, dict]] = []
        self.fora = False
        self.notas_fora = False                            # só a nota interna falha (503)
        self.patch_fora = False                            # só a gravação no contato falha (503)
        self._seq = 1000

    def com_contato(self, id_: str, nome: str, telefone: str | None = "+5585987654321", custom: dict | None = None,
                    additional: dict | None = None) -> dict:
        c = {"id": id_, "name": nome, "email": None, "phone_number": telefone, "custom_attributes": dict(custom or {}),
             "additional_attributes": dict(additional or {})}
        self.contatos[id_] = c
        return c

    def com_conversa(self, id_: str, contato_id: str, status: str = "open", assignee_id: str | None = None,
                     inbox: str = "WhatsApp Comercial", ultima: int = 1764766800) -> dict:
        c = {"id": id_, "status": status, "assignee_id": assignee_id, "contact_id": contato_id,
             "inbox": {"id": 1, "name": inbox}, "last_activity_at": ultima}
        self.conversas[id_] = c
        self.mensagens.setdefault(id_, [])
        return c

    def com_mensagem(self, conversa_id: str, texto: str, tipo: str = "incoming", privada: bool = False) -> dict:
        self._seq += 1
        m = {"id": self._seq, "content": texto, "message_type": tipo, "private": privada,
             "created_at": 1764766800 + self._seq, "sender": {"type": "contact" if tipo == "incoming" else "user"}}
        self.mensagens.setdefault(conversa_id, []).append(m)
        return m

    def _conversa_json(self, c: dict) -> dict:
        contato = self.contatos[c["contact_id"]]
        return {**{k: v for k, v in c.items() if k != "contact_id"},
                "contact": {k: contato[k] for k in ("id", "name", "email", "phone_number", "custom_attributes")}}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        auth = req.headers.get("authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else req.headers.get("api_access_token", "")
        caminho = req.url.path.removeprefix("/api/v1")
        self.pedidos.append((req.method, caminho, token))
        if self.fora:
            return httpx.Response(503, json={"error": "fora"})
        if token not in PESSOAS:
            return httpx.Response(401, json={"error": "invalid token"})
        q = req.url.params
        partes = caminho.strip("/").split("/")
        if partes[0] == "conversations" and len(partes) == 1 and req.method == "GET":
            return self._listar_conversas(q, PESSOAS[token])
        if partes[0] == "conversations" and len(partes) >= 2:
            c = self.conversas.get(partes[1])
            if c is None:
                return httpx.Response(404, json={"success": False, "error": {"code": "NOT_FOUND"}})
            if len(partes) == 2 and req.method == "GET":
                return httpx.Response(200, json={"success": True, "data": self._conversa_json(c)})
            if partes[2:] == ["messages"] and req.method == "GET":
                todas = self.mensagens[c["id"]]
                antes = q.get("before")
                if antes:
                    todas = [m for m in todas if m["id"] < int(antes)]
                return httpx.Response(200, json={"success": True, "data": todas[-20:]})
            if partes[2:] == ["messages"] and req.method == "POST":
                if self.notas_fora:
                    return httpx.Response(503, json={"success": False})
                corpo = json.loads(req.content)
                assert corpo["private"] is True and corpo["message_type"] == "outgoing"
                self.notas.append((c["id"], corpo["content"], token))
                return httpx.Response(200, json={"success": True, "data": self.com_mensagem(
                    c["id"], corpo["content"], "outgoing", True)})
        if partes[:2] == ["contacts", "search"]:
            termo = (q.get("q") or "").lower()
            achados = [c for c in self.contatos.values()
                       if termo in c["name"].lower() or termo in (c["phone_number"] or "")]
            return httpx.Response(200, json={"success": True, "data": achados})
        if partes[0] == "contacts" and len(partes) == 2:
            c = self.contatos.get(partes[1])
            if c is None:
                return httpx.Response(404, json={"success": False, "error": {"code": "NOT_FOUND"}})
            if req.method == "PATCH":
                if self.patch_fora:
                    return httpx.Response(503, json={"success": False})
                corpo = json.loads(req.content)
                self.patches.append((c["id"], corpo))
                for chave in ("custom_attributes", "additional_attributes"):
                    if chave in corpo:
                        c[chave] = dict(corpo[chave])
            return httpx.Response(200, json={"success": True, "data": c})
        return httpx.Response(404, json={"error": "rota desconhecida no CRM falso"})

    def _listar_conversas(self, q, quem: dict) -> httpx.Response:
        status = q.get("status") or "open"
        da_vez = [c for c in self.conversas.values() if c["status"] == status]
        meu = quem.get("user_id")
        contagem = {"mine_count": sum(1 for c in da_vez if c["assignee_id"] == meu),
                    "unassigned_count": sum(1 for c in da_vez if c["assignee_id"] is None),
                    "assigned_count": sum(1 for c in da_vez if c["assignee_id"] is not None),
                    "all_count": len(da_vez)}
        tipo = q.get("assignee_type") or "all"
        if tipo == "unassigned":
            da_vez = [c for c in da_vez if c["assignee_id"] is None]
        elif tipo == "me":
            da_vez = [c for c in da_vez if c["assignee_id"] == meu]
        da_vez.sort(key=lambda c: c["last_activity_at"])
        return httpx.Response(200, json={"success": True, "data": [self._conversa_json(c) for c in da_vez[:25]],
                                         "meta": {"total_count": contagem, "current_page": 1}})


@pytest.fixture
def crm() -> CrmFalso:
    return CrmFalso()


@pytest.fixture
def ctx(fabrica, clientes, relogio, crm):
    c = ContextoBee(fabrica=fabrica, criar_cliente=clientes, agora=relogio, dormir=Esperas(),
                    crm=lambda p: CrmEvo(p, CrmFalso.BASE, transporte=httpx.MockTransport(crm)),
                    ia=lambda s, cfg: None)   # sem IA; os testes da IA trocam por uma de mentira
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


@pytest.fixture
def mundo(bee, crm, configurada):
    """Uma loja (55) e um entregador (123) na Bee, um pedido de hoje e a conversa com a loja vinculada no CRM."""
    bee.com_entregador("123")
    bee.com_loja("55")
    bee.com_pedido("73190412", status="25", created_at="2026-12-03T12:02:00.000000Z",
                   dates={"created_at": "2026-12-03T12:02:00.000000Z", "accepted_at": "2026-12-03T12:05:00.000000Z",
                          "arrival_at_origin": "2026-12-03T12:20:00.000000Z", "released_at": None},
                   total_merchant_value=1395, total_deliveryman_value=750, distance=3400,
                   waypoints=[{"position": 2, "type": "delivery", "client_name": "Cliente Final Secreto",
                               "client_phone": "85911112222", "description": "Rua Secreta, 99"},
                              {"position": 1, "type": "pickup", "arrival": "2026-12-03T12:20:00.000000Z"}],
                   customer_name="Cliente Final Secreto", customer_phone="85911112222",
                   codes={"finalization": "FIM-XQ7Z", "release": "LIB-XQ7Z"})
    crm.com_contato(CONTATO, "Farmácia Vida", custom={"bee_tipo": "loja", "bee_id": "55"})
    crm.com_conversa(CONVERSA, CONTATO, assignee_id=ANA["user_id"])
    crm.com_contato(CONTATO_SEM_VINCULO, "Mercadinho Sol", telefone="+5585999990000")
    crm.com_conversa(CONVERSA_SEM_VINCULO, CONTATO_SEM_VINCULO, ultima=1764760000)
    return bee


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
