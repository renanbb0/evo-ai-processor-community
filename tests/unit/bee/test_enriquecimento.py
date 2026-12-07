"""O que o contato disse nas mensagens (portado de `test_bia_enriquecimento` do operacional) e o "antes → depois"
do contato. Código puro: sem banco, sem Bee, sem CRM."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.bee import enriquecimento as e
from src.bee.leituras import Contato
from src.bee.normalizacao import Leitura

CPF = "529.982.247-25"
CNPJ = "11.222.333/0001-81"


@pytest.mark.parametrize("texto, esperado", [
    ("meu ID na Bee é 45218", "45218"),
    ("Id: 123", "123"),
    ("meu código de entregador 98765", "98765"),
    ("nº do cadastro 4521", "4521"),
    ("número do pedido 731904", None),       # é pedido, não cadastro
    ("meu telefone 85999990000", None),
    ("45218", None),                          # número solto: pode ser qualquer coisa
    ("oi, preciso de ajuda", None),
    ("o ID da loja onde peguei é 55", None),  # para entregador, loja é outra coisa
])
def test_extrair_id_do_entregador(texto, esperado):
    assert e.extrair_id(texto, tipo="entregador") == esperado


@pytest.mark.parametrize("texto, esperado", [
    ("o ID da minha loja é 482193", "482193"),
    ("aqui é a loja 482193", "482193"),
    ("somos a loja nº 482193", "482193"),
    ("Código: 7144", "7144"),
    ("o código do entregador é 18342", None),   # para loja, o entregador é outra coisa
    ("número do pedido 731904", None),
    ("meu CNPJ é 11.222.333/0001-81", None),
])
def test_extrair_id_da_loja(texto, esperado):
    assert e.extrair_id(texto, tipo="loja") == esperado


@pytest.mark.parametrize("texto, esperado", [
    ("sou o entregador 45218", "45218"),
    ("boa tarde, aqui é a entregadora nº 45218", "45218"),
    ("Sou motoboy 4521, tô sem receber corrida", "4521"),
    ("sou entregador 10 anos e nunca vi isso", None),        # tempo de casa, não é o ID
    ("sou entregador há 3 anos", None),
    ("sou o entregador do pedido 731904", None),
])
def test_sou_o_entregador_n(texto, esperado):
    assert e.extrair_id(texto, tipo="entregador") == esperado
    if esperado:
        assert e.tipo_dito(texto) == "entregador"


@pytest.mark.parametrize("resposta, nossa_pergunta, esperado", [
    ("45218", "Qual o seu ID na Bee?", "45218"),
    ("é 45218", "Me passa o seu código de entregador, por favor", "45218"),
    ("45218 obrigado", "Pode me confirmar o seu ID?", "45218"),
    ("45218", "Qual o número do pedido?", None),                     # pedimos outra coisa
    ("45218", "Me diga o código de confirmação que chegou por SMS", None),
    ("45218", "Qual o código para finalizar a entrega?", None),
    ("45218", None, None),                                           # ninguém perguntou
    ("85999990000", "Qual o seu ID na Bee?", None),                  # tamanho de telefone
    ("tenho 2 motos e 1 carro, qual cadastro vale?", "Qual o seu ID?", None),
])
def test_numero_solto_so_vale_como_resposta_a_nossa_pergunta_do_id(resposta, nossa_pergunta, esperado):
    assert e.extrair_id(resposta, nossa_pergunta, tipo="entregador") == esperado


@pytest.mark.parametrize("texto, anterior, esperado", [
    (f"meu cpf é {CPF}", None, "52998224725"),
    (CPF, None, "52998224725"),                      # formatado já basta
    ("cpf 52998224725", None, "52998224725"),
    ("52998224725", None, None),                     # 11 dígitos soltos podem ser telefone
    ("cpf 12345678901", None, None),                 # dígitos verificadores errados
    ("52998224725", "Me envia seu cpf , por favor", "52998224725"),
    ("52998224725", "Qual o seu ID?", None),
])
def test_extrair_cpf(texto, anterior, esperado):
    assert e.extrair_cpf(texto, anterior) == esperado


@pytest.mark.parametrize("texto, esperado", [
    (f"nosso CNPJ: {CNPJ}", "11222333000181"),
    (CNPJ, "11222333000181"),                         # formatado já basta
    ("cnpj 11222333000181", "11222333000181"),
    ("11222333000181", None),                         # 14 dígitos soltos: não arrisca
    ("cnpj 11.222.333/0001-80", None),                # dígito verificador errado
    ("cnpj 11.111.111/1111-11", None),
])
def test_extrair_cnpj(texto, esperado):
    assert e.extrair_cnpj(texto) == esperado


def test_tipo_da_mensagem_aceita_texto_e_numero():
    assert [e._tipo_da_mensagem({"message_type": t}) for t in ("incoming", 0, "outgoing", 1, "template", "activity", 2)] \
        == ["incoming", "incoming", "nossa", "nossa", "nossa", None, None]


def _leitura(tipo="loja", **extra) -> Leitura:
    return Leitura(tipo, "55", "Farmácia Vida", {"nome": "Farmácia Vida"}, "12", "Bee Fortaleza", "ativo", **extra)


def test_telefone_confere_pelos_oito_ultimos_digitos():
    com_fone = _leitura(bruto={"merchant": {"phone": "(85) 3222-0000", "cellphone": "85 9 8765-4321"}})
    assert e.telefone_confere("+5585987654321", com_fone) is True
    assert e.telefone_confere("+5585999990000", com_fone) is False
    assert e.telefone_confere(None, com_fone) is None
    assert e.telefone_confere("+5585987654321", _leitura(bruto={"merchant": {}})) is None
    assert e.telefone_confere("+5585987654321", _leitura("entregador", cadastro={"celular": "85987654321"})) is True


AGORA = datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc)


def test_montar_mostra_so_o_que_muda_e_a_empresa_so_quando_vazia():
    vazio = Contato(id="c1", nome="Mercadinho Sol")
    enr = e.montar(vazio, "loja", _leitura(), AGORA)
    assert {k: v for k, v in enr.items() if k != "mudancas"} == {
        "contact_id": "c1", "tipo": "loja", "id_bee": "55", "nome_na_bee": "Farmácia Vida", "aplicado": False}
    assert [(m["campo"], m["rotulo"], m["antes"], m["depois"]) for m in enr["mudancas"]] == [
        ("custom_attributes.bee_tipo", "Na Bee é", None, "loja"),
        ("custom_attributes.bee_id", "Nº na Bee", None, "55"),
        ("custom_attributes.bee_franquia", "Franquia", None, "Bee Fortaleza"),
        ("custom_attributes.bee_situacao", "Situação na Bee", None, "ativo"),
        ("custom_attributes.bee_conferido_em", "Conferido em", None, "2026-12-03T13:00:00+00:00"),
        ("additional_attributes.company_name", "Empresa", None, "Farmácia Vida"),
    ]
    ja_tem = Contato(id="c1", nome="Mercadinho Sol", custom={"bee_tipo": "loja", "bee_id": "55",
                                                             "bee_franquia": "Bee Fortaleza"},
                     additional={"company_name": "Mercadinho Sol LTDA"})
    campos = [m["campo"] for m in e.montar(ja_tem, "loja", _leitura(), AGORA)["mudancas"]]
    assert campos == ["custom_attributes.bee_situacao", "custom_attributes.bee_conferido_em"]
    entregador = e.montar(vazio, "entregador", _leitura("entregador"), AGORA)
    assert "additional_attributes.company_name" not in [m["campo"] for m in entregador["mudancas"]]


@pytest.mark.asyncio
async def test_aplicar_grava_os_atributos_e_a_empresa_so_se_vazia():
    class Cliente:
        def __init__(self):
            self.chamadas = []

        async def atualizar_contato(self, contact_id, custom, additional=None, *, additional_se_vazio=None):
            self.chamadas.append((contact_id, custom, additional, additional_se_vazio))

    c = Cliente()
    enr = e.montar(Contato(id="c1", nome="Mercadinho Sol"), "loja", _leitura(), AGORA)
    await e.aplicar(c, enr)
    contact_id, custom, additional, se_vazio = c.chamadas[0]
    assert contact_id == "c1" and additional is None and se_vazio == {"company_name": "Farmácia Vida"}
    assert custom == {"bee_tipo": "loja", "bee_id": "55", "bee_franquia": "Bee Fortaleza", "bee_situacao": "ativo",
                      "bee_conferido_em": "2026-12-03T13:00:00+00:00"}
