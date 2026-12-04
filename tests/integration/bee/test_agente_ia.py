"""O Agente da Bee com a IA, pelas rotas. A IA é de mentira (`ctx.ia`): um roteiro de turnos que pede ferramentas
ou responde. A Bee é o `ClienteBeeSimulado` e a API do CRM é o `CrmFalso`: nada sai para a rede."""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from src.bee import ia
from src.bee.modelos import PerguntaAgente

from .conftest import CONVERSA, cab, configurar
from .test_agente import eventos, perguntar, sem_dado_do_cliente

pytestmark = pytest.mark.asyncio

ESTRANHA = "o pedido 73190412 atrasou muito?"   # tem um pedido direto dentro, mas é frase livre


class IAFalsa:
    """Responde com o roteiro, na ordem; guarda o que recebeu em cada volta."""

    def __init__(self, *roteiro):
        self.roteiro = list(roteiro)
        self.conversas: list[tuple[str, list[dict], list[str]]] = []

    async def conversar(self, sistema: str, mensagens: list[dict], ferramentas: list[dict]) -> ia.Turno:
        self.conversas.append((sistema, [dict(m) for m in mensagens], [d["name"] for d in ferramentas]))
        if not self.roteiro:
            raise ia.ErroIA("o roteiro do teste acabou")
        passo = self.roteiro.pop(0)
        if isinstance(passo, Exception):
            raise passo
        return passo


def usar(*pedidos: tuple[str, dict]) -> ia.Turno:
    usos = [ia.UsoDeFerramenta(f"c{i}", nome, args) for i, (nome, args) in enumerate(pedidos, 1)]
    return ia.Turno("", usos, {"role": "assistant", "content": None,
                               "tool_calls": [{"id": u.id, "type": "function",
                                               "function": {"name": u.nome, "arguments": json.dumps(u.argumentos)}}
                                              for u in usos]})


def texto(t: str) -> ia.Turno:
    return ia.Turno(t)


@pytest.fixture
def ligar(ctx):
    def _ligar(falsa: IAFalsa | None) -> IAFalsa | None:
        ctx.ia = lambda s, cfg: falsa
        return falsa
    return _ligar


def ferramentas_respondidas(falsa: IAFalsa, volta: int) -> list[dict]:
    return [m for m in falsa.conversas[volta][1] if m["role"] == "tool"]


# ====================================================================== quando a IA entra

async def test_frase_livre_vai_para_a_ia_que_le_a_bee_e_responde(api, mundo, fabrica, ligar):
    falsa = ligar(IAFalsa(usar(("bee_pedido", {"codigo": "73190412"})),
                          texto("**O pedido** chegou na loja às 09:20 e ainda não saiu.")))
    r = await perguntar(api, ESTRANHA, CONVERSA)
    assert (r["entendimento"], r["situacao"]) == ("ia", "respondida")
    assert r["resposta"] == "O pedido chegou na loja às 09:20 e ainda não saiu."     # sem markdown
    assert [b["titulo"] for b in r["blocos"]] == ["Pedido 73190412"] and r["leituras_bee"] == 1
    assert r["sugestoes"][:1] == ["entregador 123"]
    sistema, mensagens, ferramentas = falsa.conversas[1]
    assert sistema == ia.SISTEMA and {"propor_acao", "crm_ler_conversa"} <= set(ferramentas)
    pedido = mensagens[0]["content"]
    assert pedido.endswith(f"Pergunta da equipe:\n{ESTRANHA}")
    assert "Quem pergunta: Ana" in pedido and "conversa com Farmácia Vida (loja, nº 55 na Bee)" in pedido
    resposta_da_ferramenta = ferramentas_respondidas(falsa, 1)[0]
    assert resposta_da_ferramenta["tool_call_id"] == "c1"
    assert json.loads(resposta_da_ferramenta["content"])["dados"]["pedido"] == "73190412"
    sem_dado_do_cliente(falsa.conversas, r)       # nem a IA recebe o nome, o telefone ou o endereço do cliente
    with fabrica() as s:
        p = s.execute(select(PerguntaAgente)).scalar_one()
        assert p.referencia == {"alvo": "pedido", "id_bee": "73190412"}   # vira o pedido em foco da conversa


async def test_pedido_direto_responde_sem_chamar_a_ia(api, mundo, ligar):
    falsa = ligar(IAFalsa())
    r = await perguntar(api, "pedido 73190412", CONVERSA)
    assert r["entendimento"] == "comando" and r["resposta"].startswith("Pedido 73190412")
    assert (await perguntar(api, "franquias"))["entendimento"] == "comando"
    assert falsa.conversas == []


async def test_fora_de_conversa_a_ia_nao_recebe_as_ferramentas_de_acao(api, mundo, ligar):
    falsa = ligar(IAFalsa(texto("Bom dia! Pergunte por um pedido, loja ou entregador.")))
    r = await perguntar(api, "bom dia, tudo bem?")
    assert (r["entendimento"], r["situacao"], r["leituras_bee"]) == ("ia", "respondida", 0)
    _, mensagens, ferramentas = falsa.conversas[0]
    assert not {"propor_acao", "crm_ler_conversa"} & set(ferramentas) and "bee_franquias" in ferramentas
    assert "fora de uma conversa" in mensagens[0]["content"]


async def test_memoria_da_sessao_e_continuacao_com_e(api, mundo, relogio, ligar):
    falsa = ligar(IAFalsa(texto("É o mesmo pedido: continua na loja.")))
    primeira = await perguntar(api, "pedido 73190412", CONVERSA)        # direto: a IA não entra
    relogio.andar(minutes=1)
    segunda = await perguntar(api, "e o pedido 73190412?", CONVERSA, sessao=primeira["sessao_id"])
    assert segunda["entendimento"] == "ia" and segunda["resposta"] == "É o mesmo pedido: continua na loja."
    _, mensagens, _ = falsa.conversas[0]
    assert [m["role"] for m in mensagens] == ["user", "assistant", "user"]
    assert mensagens[0]["content"] == "pedido 73190412"
    assert mensagens[1]["content"].startswith(primeira["resposta"] + "\n[A tela mostrou: Pedido 73190412")
    assert "Pedido em foco nesta conversa: 73190412." in mensagens[2]["content"]
    # sem sessão anterior, o mesmo texto é pedido direto
    terceira = await perguntar(api, "e o pedido 73190412?", CONVERSA)
    assert terceira["entendimento"] == "comando" and len(falsa.conversas) == 1


# ====================================================================== quando a IA falha

async def test_ia_fora_do_ar_vale_o_palpite_do_codigo(api, mundo, ligar):
    ligar(IAFalsa(ia.ErroIA("a IA não respondeu agora")))
    r = await perguntar(api, ESTRANHA, CONVERSA)
    assert (r["entendimento"], r["situacao"]) == ("comando", "respondida")
    assert r["resposta"].startswith("Pedido 73190412") and r["leituras_bee"] == 1


async def test_ia_fora_do_ar_sem_palpite_falha_com_o_motivo(api, mundo, ligar):
    ligar(IAFalsa(ia.ErroIA("a IA demorou demais para responder")))
    r = await perguntar(api, "bom dia, tudo bem?")
    assert (r["entendimento"], r["situacao"]) == ("nenhum", "falhou")
    assert "(A IA não respondeu agora: a IA demorou demais para responder)" in r["resposta"]
    assert r["sugestoes"] and r["blocos"] == []


async def test_ia_que_cai_no_meio_mostra_o_que_ja_leu(api, mundo, ligar):
    ligar(IAFalsa(usar(("bee_pedido", {"codigo": "73190412"})), ia.ErroIA("a IA limitou os pedidos agora")))
    r = await perguntar(api, ESTRANHA, CONVERSA)
    assert (r["entendimento"], r["situacao"]) == ("ia", "falhou")
    assert r["resposta"].startswith("A IA parou no meio (a IA limitou os pedidos agora).")
    assert [b["titulo"] for b in r["blocos"]] == ["Pedido 73190412"] and r["leituras_bee"] == 1


async def test_ia_que_nao_conclui_para_em_poucas_voltas(api, mundo, ligar):
    falsa = ligar(IAFalsa(*[usar(("bee_nada", {}))] * (ia.MAX_VOLTAS + 3)))
    r = await perguntar(api, "bom dia, tudo bem?")
    assert len(falsa.conversas) == ia.MAX_VOLTAS
    assert r["situacao"] == "falhou" and "a IA não concluiu a resposta em poucas voltas" in r["resposta"]


# ====================================================================== limites e erros que voltam para a IA

async def test_teto_de_leituras_com_ia(api, mundo, fabrica, ligar):
    configurar(fabrica, leituras_com_ia=2)
    mundo.com_pedido("73190413")
    mundo.com_pedido("73190414")
    falsa = ligar(IAFalsa(usar(("bee_pedido", {"codigo": "73190412"}), ("bee_pedido", {"codigo": "73190413"}),
                               ("bee_pedido", {"codigo": "73190414"})), texto("Li dois dos três.")))
    r = await perguntar(api, "compare os pedidos 73190412, 73190413 e 73190414")
    assert r["leituras_bee"] == 2 and len(r["blocos"]) == 2 and r["resposta"] == "Li dois dos três."
    terceira = ferramentas_respondidas(falsa, 1)[2]["content"]
    assert terceira.startswith("Erro: Esta pergunta já leu a Bee 2 vezes")
    assert terceira.endswith("Não tente esta leitura de novo: responda com o que já tem.")


async def test_ferramenta_desconhecida_e_dado_faltando_voltam_como_erro_para_a_ia(api, mundo, ligar):
    falsa = ligar(IAFalsa(usar(("bee_apagar_tudo", {}), ("crm_buscar_contato", {"q": ""}),
                               ("propor_acao", {"tipo": "liberar_pedido", "parametros": {}})),
                          texto("Não consegui.")))
    r = await perguntar(api, "quero resolver uma coisa estranha")
    assert r["situacao"] == "respondida" and r["leituras_bee"] == 0
    respostas = [m["content"] for m in ferramentas_respondidas(falsa, 1)]
    assert respostas[0] == "Erro: A ferramenta bee_apagar_tudo não existe."   # fora da conversa nem existe
    assert respostas[1].startswith("Erro: Diga o nome ou o telefone do contato")
    assert respostas[2] == "Erro: A ferramenta propor_acao não existe."


# ====================================================================== estado e fluxo

async def test_estado_mostra_a_ia_e_o_teto_com_ia(api, mundo, fabrica, ligar):
    configurar(fabrica, ia_api_key_id=str(uuid.uuid4()), ia_modelo="gpt-4o-mini", leituras_com_ia=9)
    ligar(IAFalsa())
    d = (await api.get("/api/v1/bee/agente", headers=cab("tok-ana"))).json()["data"]
    assert d["ia"] == {"disponivel": True, "modelo": "gpt-4o-mini"} and d["leituras_por_pergunta"] == 9
    ligar(None)    # chave apagada ou inativa: sem IA
    d = (await api.get("/api/v1/bee/agente", headers=cab("tok-ana"))).json()["data"]
    assert d["ia"] == {"disponivel": False, "modelo": None} and d["leituras_por_pergunta"] == 3


async def test_fluxo_com_ia_manda_cada_passo(api, mundo, ligar):
    ligar(IAFalsa(usar(("bee_pedido", {"codigo": "73190412"})), texto("Chegou na loja.")))
    r = await api.post("/api/v1/bee/agente/perguntas/fluxo", json={"texto": ESTRANHA, "conversation_id": CONVERSA},
                       headers=cab("tok-ana"))
    lista = eventos(r.text)
    assert [d["texto"] for nome, d in lista if nome == "passo"] == [
        "Entendendo a pergunta", "Lendo o pedido 73190412 na Bee", "Juntando o que li"]
    nome, pergunta = lista[-1]
    assert nome == "resposta" and pergunta["entendimento"] == "ia" and pergunta["resposta"] == "Chegou na loja."
