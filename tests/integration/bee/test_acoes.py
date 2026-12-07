"""Ações na Bee em dois tempos: a pergunta propõe (uma leitura, nada muda), a rota confirma (relê, confere e
escreve uma vez, com `Idempotency-Key`) ou cancela. Cada mudança deixa uma nota interna na conversa.

A Bee é o `ClienteBeeSimulado` e a API do CRM é o `CrmFalso`: nada sai para a rede."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from src.bee.erros import BeeIndisponivel, BeeRecusou
from src.bee.modelos import AcaoBee, ChamadaBee
from src.bee.simulado import bee_fora_do_ar

from .conftest import CONVERSA, cab, configurar, dados, erro
from .test_agente import leituras_feitas, perguntar
from .test_agente_ia import IAFalsa, texto, usar

pytestmark = pytest.mark.asyncio

CHAVES_DA_ACAO = ["id", "tipo", "titulo", "situacao", "conversation_id", "contact_id", "parametros", "resumo", "erro",
                  "pedida_por", "pedida_em", "decidida_por", "decidida_em"]
TITULO = "Liberar o pedido 73190412 na Farmácia Vida"


@pytest.fixture
def liberada(fabrica, mundo):
    configurar(fabrica, acoes_liberadas=["liberar_pedido", "anotar_loja", "cancelar_pedido"])
    return mundo


async def propor(api, texto_="liberar o pedido 73190412"):
    r = await perguntar(api, texto_, CONVERSA)
    assert r["situacao"] == "acao_proposta", r["resposta"]
    return r["acao"]


async def confirmar(api, acao_id, chave="chave-1", token="tok-ana"):
    headers = {**cab(token), **({"Idempotency-Key": chave} if chave else {})}
    return await api.post(f"/api/v1/bee/acoes/{acao_id}/confirmar", headers=headers)


async def uma(api, acao_id):
    return dados(await api.get(f"/api/v1/bee/acoes/{acao_id}", headers=cab("tok-ana")))


# ====================================================================== propor

async def test_propor_le_uma_vez_nao_escreve_e_deixa_nota(api, liberada, fabrica, crm):
    r = await perguntar(api, "liberar o pedido 73190412", CONVERSA)
    assert (r["entendimento"], r["situacao"]) == ("comando", "acao_proposta")
    assert r["resposta"] == f"Preparei: {TITULO}. Nada mudou na Bee ainda: confira o resumo e confirme."
    acao = r["acao"]
    assert list(acao) == CHAVES_DA_ACAO
    assert (acao["tipo"], acao["titulo"], acao["situacao"]) == ("liberar_pedido", TITULO, "aguardando_confirmacao")
    assert acao["resumo"] == {"alvo": {"tipo": "pedido", "id_bee": "73190412"},
                              "mudancas": [{"campo": "Status", "antes": "Chegou na origem", "depois": "Liberado"}]}
    assert acao["parametros"] == {"pedido_codigo": "73190412"} and acao["conversation_id"] == CONVERSA
    assert acao["pedida_por"] == {"id": "33333333-3333-3333-3333-333333333333", "nome": "Ana"}
    assert acao["decidida_por"] is None and acao["decidida_em"] is None and acao["erro"] is None
    assert liberada.escritas == [] and [f for f, _ in leituras_feitas(liberada)] == ["get_order"]
    assert crm.notas == [(CONVERSA, f"Agente da Bee: preparou “{TITULO}” · pedido por Ana. Nada mudou na Bee ainda.",
                          "tok-ana")]
    with fabrica() as s:
        assert s.execute(select(ChamadaBee.acao_id).where(ChamadaBee.ferramenta == "get_order")).scalar_one() \
            == acao["id"]
    # as leituras de ação não chamam a Bee
    antes = len(liberada.chamadas)
    assert await uma(api, acao["id"]) == acao
    filtro = {"conversation_id": CONVERSA, "situacao": "aguardando_confirmacao"}
    lista = await api.get("/api/v1/bee/acoes", params=filtro, headers=cab("tok-bia"))
    corpo = lista.json()
    assert corpo["data"] == [acao] and corpo["meta"] == {"pagina": 1, "por_pagina": 20, "total": 1}
    assert len(liberada.chamadas) == antes


async def test_propor_com_dado_faltando_ou_pedido_encerrado_nao_cria_nada(api, liberada, fabrica):
    r = await perguntar(api, "cancelar o pedido 73190412", CONVERSA)
    assert r["situacao"] == "precisa_de_mais" and "o cancelamento pede um motivo" in r["resposta"]
    liberada.com_pedido("73190499", status="50")
    r = await perguntar(api, "liberar o pedido 73190499", CONVERSA)
    assert r["situacao"] == "respondida" and r["acao"] is None
    assert r["resposta"] == "Não preparei a ação. O pedido 73190499 já está finalizado. Nada mudou na Bee."
    r = await perguntar(api, "liberar o pedido 73190400", CONVERSA)
    assert r["resposta"].startswith("Não preparei a ação. Não encontrado na Bee.")
    with fabrica() as s:
        assert s.execute(select(func.count()).select_from(AcaoBee)).scalar_one() == 0
    assert liberada.escritas == []


async def test_bee_fora_do_ar_ao_propor_falha_sem_criar_nada(api, liberada, fabrica):
    liberada.falhas = [bee_fora_do_ar()]
    r = await perguntar(api, "liberar o pedido 73190412", CONVERSA)
    assert r["situacao"] == "falhou" and r["resposta"].endswith("Nada mudou na Bee.")
    with fabrica() as s:
        assert s.execute(select(func.count()).select_from(AcaoBee)).scalar_one() == 0


async def test_ia_propoe_a_anotacao_na_loja_do_contato(api, liberada, ctx):
    falsa = IAFalsa(usar(("propor_acao", {"tipo": "anotar_loja", "parametros": {"texto": "Pediu retorno amanhã"}})),
                    texto("Preparei a anotação; falta confirmar."))
    ctx.ia = lambda s, cfg: falsa
    r = await perguntar(api, "deixa anotado na ficha que ela pediu retorno amanhã", CONVERSA)
    assert (r["entendimento"], r["situacao"]) == ("ia", "acao_proposta")
    acao = r["acao"]
    assert (acao["tipo"], acao["titulo"]) == ("anotar_loja", "Anotar na ficha da loja Farmácia Vida")
    assert acao["parametros"] == {"texto": "Pediu retorno amanhã", "loja_id_bee": "55"}   # o nº veio do contato
    assert liberada.escritas == []


# ====================================================================== confirmar

async def test_confirmar_escreve_uma_vez_e_a_mesma_chave_devolve_a_mesma_resposta(api, liberada, crm):
    acao = await propor(api)
    r = await confirmar(api, acao["id"], "chave-1", token="tok-bia")
    assert r.status_code == 200
    feita = dados(r)
    assert (feita["situacao"], feita["decidida_por"]["nome"], feita["erro"]) == ("concluida", "Bia Atendente", None)
    assert feita["decidida_em"] is not None
    assert liberada.escritas == [("release_order", {"order_id": 73190412})]
    assert liberada.pedidos["73190412"]["status"] == "28"
    assert crm.notas[-1] == (CONVERSA, "Agente da Bee: liberar o pedido 73190412 na Farmácia Vida · confirmado por "
                                       "Bia Atendente. Feito na Bee.", "tok-bia")
    chamadas = len(liberada.chamadas)
    de_novo = await confirmar(api, acao["id"], "chave-1", token="tok-bia")
    assert (de_novo.status_code, de_novo.json()) == (200, r.json()) and len(liberada.chamadas) == chamadas
    outra = erro(await confirmar(api, acao["id"], "chave-2"), 409, "ACAO_INDISPONIVEL")
    assert outra["details"] == {"acao_id": acao["id"], "situacao": "concluida"}
    # a pergunta mostra a ação como está agora
    historico = dados(await api.get("/api/v1/bee/agente/perguntas", headers=cab("tok-ana")))
    assert historico[0]["acao"]["situacao"] == "concluida"


async def test_dois_cliques_um_executa_e_o_outro_recebe_409(api, liberada):
    acao = await propor(api)
    r1, r2 = await asyncio.gather(confirmar(api, acao["id"], "clique-1"), confirmar(api, acao["id"], "clique-2"))
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]
    assert len(liberada.escritas) == 1


async def test_sem_chave_acao_inexistente_ou_sem_login(api, liberada):
    acao = await propor(api)
    falta = erro(await confirmar(api, acao["id"], None), 422, "VALIDATION_ERROR")
    assert falta["details"] == {"Idempotency-Key": "obrigatório"}
    erro(await confirmar(api, "bbbbbbbb-0000-4000-8000-000000000000"), 404, "NOT_FOUND")
    erro(await confirmar(api, "nao-e-uuid"), 404, "NOT_FOUND")
    erro(await api.post(f"/api/v1/bee/acoes/{acao['id']}/confirmar", headers={"Idempotency-Key": "k"}), 401,
         "UNAUTHORIZED")
    erro(await api.get("/api/v1/bee/acoes", params={"situacao": "qualquer"}, headers=cab("tok-ana")), 422,
         "VALIDATION_ERROR")
    assert liberada.escritas == [] and (await uma(api, acao["id"]))["situacao"] == "aguardando_confirmacao"


async def test_bee_mudou_depois_do_resumo_409_nada_feito_e_volta_a_aguardar(api, liberada, crm):
    acao = await propor(api)
    liberada.pedidos["73190412"]["status"] = "10"
    e = erro(await confirmar(api, acao["id"]), 409, "ESTADO_BEE_MUDOU")
    assert e["details"] == {"acao_id": acao["id"], "diferencas": [
        {"campo": "Status", "antes": "Chegou na origem", "depois": "Buscando entregador"}]}
    assert liberada.escritas == []
    atual = await uma(api, acao["id"])
    assert atual["situacao"] == "aguardando_confirmacao" and atual["decidida_por"] is None
    assert "não foi feito: a Bee mudou depois do resumo (Status: Chegou na origem → Buscando entregador)" \
        in crm.notas[-1][1]
    cancelada = dados(await api.post(f"/api/v1/bee/acoes/{acao['id']}/cancelar", headers=cab("tok-ana")))
    assert cancelada["situacao"] == "cancelada" and cancelada["decidida_por"]["nome"] == "Ana"
    assert crm.notas[-1][1] == ("Agente da Bee: liberar o pedido 73190412 na Farmácia Vida · cancelado por Ana. "
                                "Nada mudou na Bee.")
    erro(await api.post(f"/api/v1/bee/acoes/{acao['id']}/cancelar", headers=cab("tok-ana")), 409,
         "ACAO_INDISPONIVEL")
    erro(await confirmar(api, acao["id"], "outra"), 409, "ACAO_INDISPONIVEL")


async def test_bee_recusa_a_escrita_200_com_falhou(api, liberada, crm):
    acao = await propor(api)

    def recusar(ferramenta, _args):
        if ferramenta == "release_order":
            raise BeeRecusou("Pedido travado pela operação.")
    liberada.antes_de_responder = recusar
    r = await confirmar(api, acao["id"])
    assert r.status_code == 200
    feita = dados(r)
    assert feita["situacao"] == "falhou"
    assert feita["erro"] == "A Bee recusou: Pedido travado pela operação. Nada mudou."
    assert "confirmado por Ana, mas não deu certo: A Bee recusou" in crm.notas[-1][1]


async def test_escrita_incerta_nao_repete_e_a_mesma_chave_devolve_o_mesmo_502(api, liberada, fabrica):
    acao = await propor(api)

    def cair(ferramenta, _args):
        if ferramenta == "release_order":
            raise BeeIndisponivel("A Bee não respondeu a tempo.", incerto=True)
    liberada.antes_de_responder = cair
    r = await confirmar(api, acao["id"], "k-incerta")
    e = erro(r, 502, "BEE_INDISPONIVEL")
    assert "Não sei se a mudança chegou à Bee" in e["message"] and e["details"] == {"acao_id": acao["id"]}
    assert [f for f, _ in liberada.escritas] == ["release_order"]              # uma tentativa, sem repetir
    chamadas = len(liberada.chamadas)
    de_novo = await confirmar(api, acao["id"], "k-incerta")
    assert (de_novo.status_code, de_novo.json()) == (502, r.json()) and len(liberada.chamadas) == chamadas
    atual = await uma(api, acao["id"])
    assert atual["situacao"] == "falhou" and "Não sei se a mudança chegou" in atual["erro"]
    with fabrica() as s:
        assert s.execute(select(ChamadaBee.resultado).where(ChamadaBee.ferramenta == "release_order")).scalar_one() \
            == "falha"


async def test_bee_fora_do_ar_na_releitura_nada_e_enviado_e_a_mesma_chave_tenta_de_novo(api, liberada):
    acao = await propor(api)
    liberada.falhas = [bee_fora_do_ar()]
    e = erro(await confirmar(api, acao["id"], "k-volta"), 502, "BEE_INDISPONIVEL")
    assert "Nada foi enviado à Bee" in e["message"] and liberada.escritas == []
    assert (await uma(api, acao["id"]))["situacao"] == "aguardando_confirmacao"
    r = await confirmar(api, acao["id"], "k-volta")
    assert r.status_code == 200 and dados(r)["situacao"] == "concluida" and len(liberada.escritas) == 1


async def test_acao_desligada_depois_de_proposta_e_recusada(api, liberada, fabrica):
    acao = await propor(api)
    configurar(fabrica, acoes_liberadas=["anotar_loja"])
    e = erro(await confirmar(api, acao["id"]), 422, "ACAO_DESLIGADA")
    assert e["details"] == {"acao_id": acao["id"], "tipo": "liberar_pedido"}
    assert liberada.escritas == [] and (await uma(api, acao["id"]))["situacao"] == "aguardando_confirmacao"


async def test_nota_que_o_crm_recusa_nao_impede_a_acao(api, liberada, crm):
    acao = await propor(api)
    crm.notas_fora = True
    r = await confirmar(api, acao["id"])
    assert r.status_code == 200 and dados(r)["situacao"] == "concluida" and len(liberada.escritas) == 1
