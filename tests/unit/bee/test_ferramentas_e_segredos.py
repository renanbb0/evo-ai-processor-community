"""Lista fechada de ferramentas, argumentos das escritas e o filtro de segredos."""
from __future__ import annotations

import pytest

from src.bee.erros import limpar
from src.bee.ferramentas import (
    FERRAMENTA_POR_TIPO,
    FERRAMENTAS_ESCRITA,
    FERRAMENTAS_LEITURA,
    argumentos_de_escrita,
    id_para_mcp,
    natureza,
)


def test_lista_fechada():
    assert "find_orders_by_external_id" in FERRAMENTAS_LEITURA
    assert "set_active_franchises" not in FERRAMENTAS_LEITURA | FERRAMENTAS_ESCRITA
    assert set(FERRAMENTA_POR_TIPO.values()) == FERRAMENTAS_ESCRITA
    assert natureza("get_order") == "leitura" and natureza("release_order") == "escrita"
    assert natureza("tools/list") == "leitura"
    for fora in ("set_active_franchises", "list_payables", "delete_everything"):
        with pytest.raises(ValueError):
            natureza(fora)


def test_ids_inteiros_e_argumentos_das_escritas():
    assert id_para_mcp("731904") == 731904 and id_para_mcp(" 12 ") == 12 and id_para_mcp("AB-1") == "AB-1"
    assert argumentos_de_escrita("mudar_status_pedido", {"pedido_codigo": "9", "status_destino": "10"}) == {
        "order_ids": [9], "status": 10}
    assert argumentos_de_escrita("finalizar_pedido", {"pedido_codigo": "9", "recebedor_tipo": "porteiro",
                                                      "recebedor_nome": "Seu Zé"}) == {
        "order_id": 9, "receiver_type": "porteiro", "receiver_name": "Seu Zé"}
    assert argumentos_de_escrita("anotar_loja", {"loja_id_bee": "55", "texto": "oi"}) == {
        "merchant_id": 55, "description": "oi"}
    assert argumentos_de_escrita("atualizar_cadastro_entregador", {
        "entregador_id_bee": "7", "cadastro": {"cep": "60000000"}}) == {"deliveryman_id": 7, "zip_code": "60000000"}


def test_limpar_esconde_segredos_e_o_que_tem_forma_de_token():
    segredo = "chave-bee-123456789"
    texto = f"falhou com {segredo} e Bearer abc.def.ghi e \"refresh_token\": \"xyz987\""
    limpo = limpar(texto, [segredo, "curto"])
    assert segredo not in limpo and "abc.def.ghi" not in limpo and "xyz987" not in limpo
    assert limpar(None) == "" and limpar("nada a esconder") == "nada a esconder"
    # do mais comprido para o mais curto: o resto do comprido não fica à mostra
    assert limpar("aaaaaaBBBBBB", ["aaaaaa", "aaaaaaBBBBBB"]) == "•••"
