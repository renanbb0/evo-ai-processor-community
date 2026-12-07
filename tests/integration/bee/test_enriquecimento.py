"""O vínculo do contato com a Bee pelo agente: "vincular à loja 55" e "procurar o ID na conversa", com o "antes →
depois" e o botão Aplicar (`POST /bee/agente/perguntas/:id/aplicar-enriquecimento`).

A Bee é o `ClienteBeeSimulado` e a API do CRM é o `CrmFalso`: nada sai para a rede."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from src.bee.modelos import ChamadaBee, PerguntaAgente
from src.bee.simulado import FRANQUIA_B

from .conftest import CONTATO_SEM_VINCULO, CONVERSA, CONVERSA_SEM_VINCULO, cab, dados, erro
from .test_agente import leituras_feitas, perguntar

pytestmark = pytest.mark.asyncio

PROCURAR = "procurar o ID na conversa"
CONVERSA_ENTREGADOR = "aaaaaaaa-0000-4000-8000-000000000003"
CONTATO_ENTREGADOR = "cccccccc-0000-4000-8000-000000000003"
CPF = "529.982.247-25"


def aplicar(api, pergunta_id, token="tok-ana"):
    return api.post(f"/api/v1/bee/agente/perguntas/{pergunta_id}/aplicar-enriquecimento", headers=cab(token))


def mensagens(crm, conversa, *trocas: tuple[str, str]):
    for tipo, texto in trocas:
        crm.com_mensagem(conversa, texto, tipo)


# ====================================================================== "procurar o ID na conversa"

async def test_id_dito_com_todas_as_letras_vincula_o_contato(api, mundo, crm, fabrica):
    mensagens(crm, CONVERSA_SEM_VINCULO, ("incoming", "oi, quero saber da minha entrega"),
              ("outgoing", "Claro! Qual o ID da sua loja na Bee?"), ("incoming", "o ID da loja é 55"))
    crm.com_mensagem(CONVERSA_SEM_VINCULO, "nota da equipe: ID 999", "outgoing", privada=True)
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert (r["entendimento"], r["situacao"]) == ("comando", "respondida")
    assert r["resposta"] == ("Pronto: liguei Mercadinho Sol ao cadastro nº 55 da Bee (Farmácia Vida), pelo ID 55 que "
                             "ele informou na conversa.")
    enr = r["enriquecimento"]
    assert set(enr) == {"contact_id", "tipo", "id_bee", "nome_na_bee", "mudancas", "aplicado"}   # JSONB reordena
    assert (enr["contact_id"], enr["tipo"], enr["id_bee"], enr["nome_na_bee"], enr["aplicado"]) == (
        CONTATO_SEM_VINCULO, "loja", "55", "Farmácia Vida", True)
    assert [m["campo"] for m in enr["mudancas"]] == [
        "custom_attributes.bee_tipo", "custom_attributes.bee_id", "custom_attributes.bee_franquia",
        "custom_attributes.bee_situacao", "custom_attributes.bee_conferido_em", "additional_attributes.company_name"]
    assert r["blocos"][0]["referencia"] == {"alvo": "loja", "id_bee": "55"}
    assert [f for f, _ in leituras_feitas(mundo)] == ["get_merchant"]
    (contato_id, corpo), = crm.patches
    assert contato_id == CONTATO_SEM_VINCULO
    assert {k: corpo["custom_attributes"][k] for k in ("bee_tipo", "bee_id", "bee_franquia", "bee_situacao")} == {
        "bee_tipo": "loja", "bee_id": "55", "bee_franquia": "Bee Fortaleza", "bee_situacao": "ativo"}
    assert corpo["additional_attributes"] == {"company_name": "Farmácia Vida"}
    # já aplicado: o botão devolve a mesma pergunta, sem gravar de novo
    de_novo = dados(await aplicar(api, r["id"]))
    assert de_novo == r and len(crm.patches) == 1


async def test_numero_solto_sem_o_mesmo_telefone_mostra_e_a_pessoa_aplica(api, mundo, crm, fabrica):
    mensagens(crm, CONVERSA_SEM_VINCULO, ("outgoing", "Qual o seu ID na Bee?"), ("incoming", "55"))
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert "Não vinculei sozinho" in r["resposta"] and r["enriquecimento"]["aplicado"] is False
    assert crm.patches == []
    aplicada = dados(await aplicar(api, r["id"], token="tok-bia"))
    assert aplicada["enriquecimento"]["aplicado"] is True and len(crm.patches) == 1
    assert crm.contatos[CONTATO_SEM_VINCULO]["custom_attributes"]["bee_id"] == "55"
    with fabrica() as s:
        assert s.get(PerguntaAgente, r["id"]).enriquecimento["aplicado"] is True
    dados(await aplicar(api, r["id"]))
    assert len(crm.patches) == 1


async def test_numero_solto_com_o_mesmo_telefone_vincula(api, mundo, crm):
    mundo.com_loja("56", nome="Mercadinho Sol", phone="(85) 99999-0000")
    mensagens(crm, CONVERSA_SEM_VINCULO, ("outgoing", "Me passa o código da loja na Bee, por favor"),
              ("incoming", "é 56"))
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert r["enriquecimento"]["aplicado"] is True and r["resposta"].startswith("Pronto: liguei Mercadinho Sol")
    assert len(crm.patches) == 1


async def test_cpf_do_entregador_acha_o_cadastro_e_nao_fica_guardado(api, mundo, crm, fabrica):
    mundo.com_entregador("123", document="52998224725")
    crm.com_contato(CONTATO_ENTREGADOR, "Eduardo", custom={"bee_tipo": "entregador"})
    crm.com_conversa(CONVERSA_ENTREGADOR, CONTATO_ENTREGADOR)
    mensagens(crm, CONVERSA_ENTREGADOR, ("incoming", f"meu cpf é {CPF}"))
    r = await perguntar(api, PROCURAR, CONVERSA_ENTREGADOR)
    assert r["resposta"].startswith("Pronto: liguei Eduardo ao cadastro nº 123 da Bee (Eduardo Nunes), pelo CPF")
    assert r["enriquecimento"]["tipo"] == "entregador" and r["enriquecimento"]["aplicado"] is True
    assert [f for f, _ in leituras_feitas(mundo)][:2] == ["search_deliverymen", "get_deliveryman"]
    with fabrica() as s:
        registro = json.dumps([(c.ferramenta, c.alvo_id, c.erro) for c in s.execute(select(ChamadaBee)).scalars()])
        pergunta = s.get(PerguntaAgente, r["id"])
        guardado = json.dumps([pergunta.texto, pergunta.resposta, pergunta.blocos, pergunta.enriquecimento],
                              ensure_ascii=False)
    for onde in (registro, guardado, json.dumps(r, ensure_ascii=False), json.dumps(crm.patches)):
        assert "52998224725" not in onde and CPF not in onde


async def test_cnpj_da_loja_acha_o_cadastro(api, mundo, crm):
    mundo.com_loja("57", nome="Pizzaria Boa", document="11222333000181")
    mensagens(crm, CONVERSA_SEM_VINCULO, ("incoming", "nosso CNPJ é 11.222.333/0001-81"))
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert r["resposta"].startswith("Pronto: liguei Mercadinho Sol ao cadastro nº 57 da Bee (Pizzaria Boa), pelo CNPJ")
    assert r["enriquecimento"]["aplicado"] is True


async def test_nome_da_empresa_so_propoe(api, mundo, crm):
    crm.contatos[CONTATO_SEM_VINCULO]["additional_attributes"] = {"company_name": "Farmácia Vida"}
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert r["resposta"].startswith("Pelo nome da empresa, Mercadinho Sol parece ser da loja Farmácia Vida (nº 55)")
    enr = r["enriquecimento"]
    campos = [m["campo"] for m in enr["mudancas"]]
    assert enr["aplicado"] is False and "additional_attributes.company_name" not in campos
    assert crm.patches == []


async def test_id_de_outra_franquia_nao_vincula(api, mundo, crm):
    mundo.com_loja("77", nome="Loja de Outra Franquia", franquia=FRANQUIA_B)
    mensagens(crm, CONVERSA_SEM_VINCULO, ("incoming", "meu ID na Bee é 77"))
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert r["resposta"].startswith("Mercadinho Sol disse o número 77, mas não achei esse cadastro da loja na Bee.")
    assert r["enriquecimento"] is None and crm.patches == []
    assert "Outra Franquia" not in json.dumps(r, ensure_ascii=False)


async def test_sem_nada_nas_mensagens_explica_sem_ler_a_bee(api, mundo, crm):
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert r["resposta"].startswith("Mercadinho Sol ainda não mandou mensagem nesta conversa.")
    mensagens(crm, CONVERSA_SEM_VINCULO, ("incoming", "bom dia"), ("incoming", "tudo bem?"))
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert r["resposta"].startswith("Li as últimas 2 mensagens de Mercadinho Sol e não achei o ID.")
    assert leituras_feitas(mundo) == [] and r["enriquecimento"] is None


async def test_contato_ja_vinculado_nem_le_as_mensagens(api, mundo, crm):
    r = await perguntar(api, PROCURAR, CONVERSA)
    assert r["resposta"] == "Farmácia Vida já está ligado ao nº 55 da Bee."
    assert leituras_feitas(mundo) == []
    assert not [p for p in crm.pedidos if p[1].endswith("/messages")]


async def test_le_paginas_antigas_ate_achar(api, mundo, crm):
    mensagens(crm, CONVERSA_SEM_VINCULO, ("incoming", "meu ID na Bee é 55"))
    for i in range(25):
        crm.com_mensagem(CONVERSA_SEM_VINCULO, f"mensagem {i}", "incoming")
    r = await perguntar(api, PROCURAR, CONVERSA_SEM_VINCULO)
    assert r["enriquecimento"]["id_bee"] == "55"
    assert len([p for p in crm.pedidos if p[0] == "GET" and p[1].endswith("/messages")]) == 2


# ====================================================================== "vincular à loja 55" (a pessoa diz qual é)

async def test_vincular_pela_pessoa(api, mundo, crm):
    r = await perguntar(api, "vincular à loja 55", CONVERSA_SEM_VINCULO)
    assert r["resposta"] == "Pronto: liguei Mercadinho Sol ao cadastro nº 55 da Bee (Farmácia Vida)."
    assert r["enriquecimento"]["aplicado"] is True and r["sugestoes"] == ["pedidos da loja 55 hoje"]
    assert crm.patches[0][1]["custom_attributes"]["bee_tipo"] == "loja"
    mundo.com_loja("77", nome="Loja de Outra Franquia", franquia=FRANQUIA_B)
    r = await perguntar(api, "vincular à loja 77", CONVERSA_SEM_VINCULO)
    assert r["resposta"] == "Não encontrei o cadastro nº 77 da loja na Bee. Não vinculei: confira o número."
    assert len(crm.patches) == 1


async def test_crm_recusa_a_gravacao_e_o_botao_tenta_depois(api, mundo, crm):
    crm.patch_fora = True
    r = await perguntar(api, "vincular à loja 55", CONVERSA_SEM_VINCULO)
    assert r["enriquecimento"]["aplicado"] is False and "Não consegui gravar no contato agora" in r["resposta"]
    e = erro(await aplicar(api, r["id"]), 502, "CRM_INDISPONIVEL")
    assert e["message"]


async def test_aplicar_sem_enriquecimento_ou_inexistente(api, mundo):
    r = await perguntar(api, "pedido 73190412", CONVERSA)
    falta = erro(await aplicar(api, r["id"]), 422, "VALIDATION_ERROR")
    assert falta["details"] == {"enriquecimento": "não existe"}
    erro(await aplicar(api, "bbbbbbbb-0000-4000-8000-000000000000"), 404, "NOT_FOUND")
    erro(await aplicar(api, "nao-e-uuid"), 404, "NOT_FOUND")
