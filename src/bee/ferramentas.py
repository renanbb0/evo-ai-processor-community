"""A lista fechada de ferramentas do MCP da Bee e o mapa entre o que o CRM pede e os argumentos de cada uma.

Os argumentos das escritas foram conferidos com os esquemas do MCP real (17/11/2026, no CRM operacional): ids são
inteiros, `change_order_status` recebe uma lista (`order_ids`) e o status como número, `finalize_order` pede quem
recebeu e as anotações vão em `description`. Se a Bee mudar, muda aqui (e em `simulado.py`, que repete os nomes).

O que não estiver nas duas listas é recusado antes de sair (`chamadas.chamar`). `set_active_franchises` fica de
fora de propósito: ela muda as franquias da chave.
"""
from __future__ import annotations

from typing import Any

# Ferramentas que SÓ LEEM: as perguntas ao agente e o teste da configuração podem chamar.
FERRAMENTAS_LEITURA = frozenset({
    "get_deliveryman", "search_deliverymen", "get_merchant", "search_merchants", "get_order", "search_orders",
    "find_orders_by_external_id", "list_active_franchises", "list_available_franchises",
    "list_deliveryman_notes", "list_merchant_notes", "list_hives",
})
# Ferramentas que ALTERAM a Bee: só a confirmação de uma ação (`acoes/:id/confirmar`) chama.
FERRAMENTAS_ESCRITA = frozenset({
    "release_order", "return_order_to_searching", "start_order_delivery", "change_order_status", "cancel_order",
    "finalize_order", "add_deliveryman_note", "add_merchant_note", "update_deliveryman",
    "block_deliveryman_for_merchant", "unblock_deliveryman_from_merchant",
})
# Método do protocolo (não é ferramenta) que o teste da configuração usa para saber o que a chave tem.
LISTAR_FERRAMENTAS = "tools/list"

LEITURA_POR_ALVO = {"entregador": "get_deliveryman", "loja": "get_merchant", "pedido": "get_order"}
ARGUMENTO_DE_LEITURA = {"entregador": "deliveryman_id", "loja": "merchant_id", "pedido": "order_id"}

# tipo de ação do agente -> ferramenta de escrita (a ordem é a do contrato)
FERRAMENTA_POR_TIPO = {
    "liberar_pedido": "release_order",
    "voltar_para_busca": "return_order_to_searching",
    "iniciar_entrega": "start_order_delivery",
    "mudar_status_pedido": "change_order_status",
    "cancelar_pedido": "cancel_order",
    "finalizar_pedido": "finalize_order",
    "anotar_entregador": "add_deliveryman_note",
    "anotar_loja": "add_merchant_note",
    "atualizar_cadastro_entregador": "update_deliveryman",
    "bloquear_entregador_loja": "block_deliveryman_for_merchant",
    "desbloquear_entregador_loja": "unblock_deliveryman_from_merchant",
}
TIPOS_ACAO = tuple(FERRAMENTA_POR_TIPO)
# como a resposta fala de cada tipo ("A ação liberar pedido está desligada neste CRM.")
ROTULO_ACAO = {
    "liberar_pedido": "liberar pedido", "voltar_para_busca": "voltar pedido para a busca",
    "iniciar_entrega": "iniciar entrega", "mudar_status_pedido": "mudar o status do pedido",
    "cancelar_pedido": "cancelar pedido", "finalizar_pedido": "finalizar pedido",
    "anotar_entregador": "anotar no cadastro do entregador", "anotar_loja": "anotar na ficha da loja",
    "atualizar_cadastro_entregador": "atualizar o cadastro do entregador",
    "bloquear_entregador_loja": "bloquear entregador na loja", "desbloquear_entregador_loja": "desbloquear entregador na loja",
}
TIPOS_DE_PEDIDO = {"liberar_pedido", "voltar_para_busca", "iniciar_entrega", "mudar_status_pedido",
                   "cancelar_pedido", "finalizar_pedido"}

# nomes do cadastro do entregador: contrato (português) -> argumento do MCP
CAMPOS_CADASTRO = {
    "nome": "name", "email": "email", "telefone": "phone", "celular": "cellphone", "nascimento": "birth_date",
    "cep": "zip_code", "rua": "street", "numero": "number", "complemento": "complement", "bairro": "neighborhood",
    "cidade": "city", "uf": "state",
}
ROTULO_CAMPO_CADASTRO = {
    "nome": "Nome", "email": "E-mail", "telefone": "Telefone", "celular": "Celular", "nascimento": "Nascimento",
    "cep": "CEP", "rua": "Rua", "numero": "Número", "complemento": "Complemento", "bairro": "Bairro",
    "cidade": "Cidade", "uf": "UF",
}

ROTULO_STATUS_PEDIDO = {
    "05": "Aguardando preparo", "07": "Agendado", "10": "Buscando entregador", "20": "Indo para a origem",
    "25": "Chegou na origem", "28": "Liberado", "30": "Indo para o destino", "32": "Paradas feitas",
    "35": "Chegou no destino", "40": "Retornando", "50": "Finalizado", "60": "Cancelado",
}
DESTINO_DE_MUDANCA = {"10", "20", "25", "28", "30", "35", "40"}

# finalize_order: quem recebeu a entrega (valores do MCP real)
RECEBEDORES = ("cliente", "porteiro", "vizinho", "outro")
LIMITE_ANOTACAO_LOJA = 256      # add_merchant_note: description com no máximo 256 caracteres
STATUS_ENCERRADOS = {"50", "60"}


def natureza(ferramenta: str) -> str:
    """'leitura' ou 'escrita'. Ferramenta fora da lista fechada não sai do CRM."""
    if ferramenta in FERRAMENTAS_ESCRITA:
        return "escrita"
    if ferramenta in FERRAMENTAS_LEITURA or ferramenta == LISTAR_FERRAMENTAS:
        return "leitura"
    raise ValueError(f"ferramenta fora da lista conhecida da Bee: {ferramenta}")


def id_para_mcp(valor: Any) -> Any:
    """O MCP real tipa os ids como inteiros; o CRM guarda texto. Só converte o que é número."""
    texto = str(valor).strip()
    return int(texto) if texto.isdigit() else valor


def argumentos_de_escrita(tipo: str, p: dict[str, Any]) -> dict[str, Any]:
    """Argumentos da ferramenta de escrita, a partir dos parâmetros já validados da ação."""
    if tipo in TIPOS_DE_PEDIDO:
        pedido = id_para_mcp(p["pedido_codigo"])
        if tipo == "mudar_status_pedido":
            return {"order_ids": [pedido], "status": int(p["status_destino"])}
        base: dict[str, Any] = {"order_id": pedido}
        if tipo == "cancelar_pedido":
            base["cancellation_reason"] = p["motivo"]
        if tipo == "finalizar_pedido":
            base["receiver_type"] = p["recebedor_tipo"]
            base["receiver_name"] = p["recebedor_nome"]
        return base
    if tipo == "anotar_entregador":
        return {"deliveryman_id": id_para_mcp(p["entregador_id_bee"]), "description": p["texto"]}
    if tipo == "anotar_loja":
        return {"merchant_id": id_para_mcp(p["loja_id_bee"]), "description": p["texto"]}
    if tipo == "atualizar_cadastro_entregador":
        campos = {CAMPOS_CADASTRO[k]: v for k, v in p["cadastro"].items()}
        return {"deliveryman_id": id_para_mcp(p["entregador_id_bee"]), **campos}
    if tipo == "bloquear_entregador_loja":
        return {"deliveryman_id": id_para_mcp(p["entregador_id_bee"]), "merchant_id": id_para_mcp(p["loja_id_bee"]),
                "reason": p["motivo"]}
    if tipo == "desbloquear_entregador_loja":
        return {"deliveryman_id": id_para_mcp(p["entregador_id_bee"]), "merchant_id": id_para_mcp(p["loja_id_bee"])}
    raise ValueError(f"tipo de ação desconhecido: {tipo}")
