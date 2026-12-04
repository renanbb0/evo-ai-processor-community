"""A IA do Agente da Bee sem rede: as peças puras de `ia.py`, a chamada ao LiteLLM com um módulo de mentira e a
leitura da chave na tabela de chaves do processador (também de mentira: o módulo real puxa o ADK inteiro)."""
from __future__ import annotations

import json
import logging
import sys
import types
import uuid
from types import SimpleNamespace

import pytest

from src.bee import ia
from src.bee.config import ConfigBee


def bloco(titulo: str, tipo: str = "ficha", **extra) -> dict:
    return {"tipo": tipo, "titulo": titulo, "subtitulo": None, "selo": None, "campos": [], "colunas": [],
            "linhas": [], "rodape": None, "referencia": None, **extra}


# ====================================================================== peças puras

def test_compactar_cabe_no_limite_sem_cortar_o_json_e_diz_quantos_ficaram_de_fora():
    dados = {"resumo": "lista", "dados": {"pedidos": [{"codigo": str(i), "texto": "x" * 80} for i in range(200)]}}
    texto = ia.compactar(dados, limite=2000)
    assert len(texto) <= 2000
    lido = json.loads(texto)                       # continua JSON válido
    itens = lido["dados"]["pedidos"]
    assert itens[0]["codigo"] == "0"               # os primeiros ficam
    assert itens[-1].startswith("… mais ") and "omitidos" in itens[-1]
    fora = int(itens[-1].split()[2])
    assert fora + len(itens) - 1 == 200            # nenhum some sem ser contado


def test_compactar_nao_mexe_no_que_ja_cabe():
    assert ia.compactar({"a": [1, 2, 3]}) == json.dumps({"a": [1, 2, 3]})


def test_memoria_leva_as_ultimas_seis_perguntas_com_o_resumo_da_tela():
    anteriores = [(f"pergunta {i}", f"resposta {i}", [bloco(f"Pedido {i}", campos=[{"rotulo": "Status",
                                                                                   "valor": "Em rota"}])])
                  for i in range(9)]
    msgs = ia.memoria(anteriores)
    assert len(msgs) == 12 and [m["role"] for m in msgs[:2]] == ["user", "assistant"]
    assert msgs[0]["content"] == "pergunta 3"
    assert msgs[-1]["content"] == "resposta 8\n[A tela mostrou: Pedido 8: Status: Em rota]"


def test_resumo_dos_blocos_mostra_selo_campos_e_linhas():
    b = bloco("Pedidos da loja 55", tipo="lista", colunas=["Pedido", "Status"],
              linhas=[{"celulas": ["731", "Em rota"], "pergunta": None, "link": None}], rodape="Lido na Bee agora",
              selo={"texto": "Ativa", "tom": "verde"})
    assert ia.resumo_dos_blocos([b]) == "Pedidos da loja 55 [Ativa] (Pedido | Status): 731 | Em rota (Lido na Bee agora)"


def test_limpar_tira_markdown_e_padroniza_lista():
    assert ia._limpar("## Título\n**O pedido** está __em rota__.\n* um\n• dois") == \
        "Título\nO pedido está em rota.\n- um\n- dois"
    assert ia._limpar("   ") == "Não tenho o que responder a isso."
    assert len(ia._limpar("a" * 5000)) == ia.LIMITE_RESPOSTA


def test_unicos_fica_com_a_leitura_mais_nova_e_no_maximo_seis():
    lidos = [bloco("Pedido 1", subtitulo="velho"), bloco("Pedido 2"), bloco("Pedido 1", subtitulo="novo")]
    assert [(b["titulo"], b["subtitulo"]) for b in ia._unicos(lidos)] == [("Pedido 2", None), ("Pedido 1", "novo")]
    assert len(ia._unicos([bloco(f"P{i}") for i in range(10)])) == ia.MAX_BLOCOS


def test_ferramentas_de_acao_e_de_conversa_so_dentro_de_uma_conversa():
    fora = {d["name"] for d in ia.definicoes(False)}
    dentro = {d["name"] for d in ia.definicoes(True)}
    assert "bee_franquias" in fora and "crm_resumo" in fora and "bee_pedido" in fora
    assert not fora & {"propor_acao", "crm_ler_conversa"}
    assert dentro - fora == {"propor_acao", "crm_ler_conversa"}
    for d in ia.definicoes(True):
        assert d["parameters"]["type"] == "object" and isinstance(d["description"], str) and d["description"]
        assert set(d["parameters"]["required"]) <= set(d["parameters"]["properties"])


def test_descrever_progresso():
    assert ia.descrever("bee_pedido", {"codigo": "731"}) == "Lendo o pedido 731 na Bee"
    assert ia.descrever("bee_pedidos", {"loja_id": "55"}) == "Procurando pedidos da loja 55 na Bee"
    assert ia.descrever("bee_anotacoes", {"alvo": "loja", "id": "55"}) == "Lendo as anotações da loja 55"
    assert ia.descrever("qualquer", {}) == "Consultando"


# ====================================================================== a chamada ao LiteLLM (módulo de mentira)

class LiteLLMFalso(types.ModuleType):
    def __init__(self, resposta=None, erro: Exception | None = None):
        super().__init__("litellm")
        self.resposta, self.erro, self.pedidos = resposta, erro, []

    async def acompletion(self, **kw):
        self.pedidos.append(kw)
        if self.erro is not None:
            raise self.erro
        return self.resposta


def _resposta(conteudo=None, chamadas=()):
    tool_calls = [SimpleNamespace(id=i, function=SimpleNamespace(name=n, arguments=a)) for i, n, a in chamadas]
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=conteudo,
                                                                            tool_calls=tool_calls or None))])


@pytest.mark.asyncio
async def test_litellm_recebe_modelo_chave_e_ferramentas_e_devolve_os_pedidos_de_ferramenta(monkeypatch):
    falso = LiteLLMFalso(_resposta(None, [("c1", "bee_pedido", '{"codigo": "731"}'), ("c2", "bee_loja", "{quebrado")]))
    monkeypatch.setitem(sys.modules, "litellm", falso)
    modelo = ia.IALiteLLM("openrouter/openai/gpt-4o-mini", "sk-chave-da-ia", {"api_base": "https://x"},
                          nome="gpt-4o-mini")
    turno = await modelo.conversar("sistema", [{"role": "user", "content": "oi"}], ia.definicoes(False))
    kw = falso.pedidos[0]
    assert kw["model"] == "openrouter/openai/gpt-4o-mini" and kw["api_key"] == "sk-chave-da-ia"
    assert kw["api_base"] == "https://x" and kw["tool_choice"] == "auto"
    assert kw["messages"][0] == {"role": "system", "content": "sistema"}
    assert kw["tools"][0]["type"] == "function" and kw["tools"][0]["function"]["name"] == "bee_pedido"
    esperado = [("c1", "bee_pedido", {"codigo": "731"}), ("c2", "bee_loja", {})]
    assert [(u.id, u.nome, u.argumentos) for u in turno.usos] == esperado
    assert turno.mensagem["role"] == "assistant" and len(turno.mensagem["tool_calls"]) == 2
    assert "sk-chave-da-ia" not in repr(modelo)


@pytest.mark.asyncio
async def test_erro_do_provedor_vira_erro_curto_sem_a_chave(monkeypatch, caplog):
    class AuthenticationError(Exception):
        pass

    monkeypatch.setitem(sys.modules, "litellm",
                        LiteLLMFalso(erro=AuthenticationError("Incorrect API key provided: sk-chave-da-ia")))
    modelo = ia.IALiteLLM("gpt-4o-mini", "sk-chave-da-ia")
    with caplog.at_level(logging.WARNING, logger="src.bee"), pytest.raises(ia.ErroIA) as e:
        await modelo.conversar("sistema", [], [])
    assert e.value.mensagem == "a IA recusou a chave configurada"
    assert "sk-chave-da-ia" not in caplog.text and "AuthenticationError" in caplog.text


@pytest.mark.asyncio
async def test_resposta_que_nao_se_entende_vira_erro_da_ia(monkeypatch):
    monkeypatch.setitem(sys.modules, "litellm", LiteLLMFalso(SimpleNamespace(choices=[])))
    with pytest.raises(ia.ErroIA):
        await ia.IALiteLLM("gpt-4o-mini", "sk-chave-da-ia").conversar("sistema", [], [])


# ====================================================================== a chave da IA (tabela de chaves do processador)

class Sessao:
    def __init__(self):
        self.desfeitas = 0

    def rollback(self):
        self.desfeitas += 1


def _chaves(monkeypatch, linha=None, chave="sk-chave-da-ia", erro: Exception | None = None):
    mod = types.ModuleType("src.services.apikey_service")
    pedidos = []

    def get_api_key(db, key_id):
        pedidos.append(key_id)
        if erro is not None:
            raise erro
        return linha

    mod.get_api_key = get_api_key
    mod.get_decrypted_api_key = lambda db, key_id: chave
    monkeypatch.setitem(sys.modules, "src.services.apikey_service", mod)
    return pedidos


CHAVE_ID = str(uuid.uuid4())
CTX_SEM_IA = SimpleNamespace(ia=None)


def test_sem_chave_ou_modelo_nao_ha_ia(monkeypatch):
    pedidos = _chaves(monkeypatch, SimpleNamespace(provider="openai", is_active=True))
    assert ia.obter(Sessao(), CTX_SEM_IA, ConfigBee(ia_modelo="gpt-4o-mini")) is None
    assert ia.obter(Sessao(), CTX_SEM_IA, ConfigBee(ia_api_key_id=CHAVE_ID)) is None
    assert pedidos == []                       # nem consulta a tabela


def test_chave_ativa_vira_a_ia_com_o_modelo_normalizado_para_o_provedor(monkeypatch):
    pedidos = _chaves(monkeypatch, SimpleNamespace(provider="openrouter", is_active=True))
    modelo = ia.obter(Sessao(), CTX_SEM_IA, ConfigBee(ia_api_key_id=CHAVE_ID, ia_modelo="gpt-4o-mini"))
    assert isinstance(modelo, ia.IALiteLLM)
    assert modelo.modelo == "openrouter/openai/gpt-4o-mini" and modelo.nome == "gpt-4o-mini"
    assert "api_base" in modelo._extras and modelo._chave == "sk-chave-da-ia"
    assert pedidos == [uuid.UUID(CHAVE_ID)]


def test_chave_inativa_apagada_ou_tabela_com_erro_nao_ha_ia(monkeypatch):
    cfg = ConfigBee(ia_api_key_id=CHAVE_ID, ia_modelo="gpt-4o-mini")
    _chaves(monkeypatch, SimpleNamespace(provider="openai", is_active=False))
    assert ia.obter(Sessao(), CTX_SEM_IA, cfg) is None
    _chaves(monkeypatch, None)
    assert ia.obter(Sessao(), CTX_SEM_IA, cfg) is None
    _chaves(monkeypatch, SimpleNamespace(provider="openai", is_active=True), chave=None)
    assert ia.obter(Sessao(), CTX_SEM_IA, cfg) is None
    _chaves(monkeypatch, erro=RuntimeError("tabela fora"))
    s = Sessao()
    assert ia.obter(s, CTX_SEM_IA, cfg) is None and s.desfeitas == 1
    assert ia.obter(Sessao(), CTX_SEM_IA, ConfigBee(ia_api_key_id="não-é-uuid", ia_modelo="gpt-4o-mini")) is None


def test_contexto_pode_trocar_a_ia():
    falsa = object()
    ctx = SimpleNamespace(ia=lambda s, cfg: falsa)
    assert ia.obter(Sessao(), ctx, ConfigBee()) is falsa
