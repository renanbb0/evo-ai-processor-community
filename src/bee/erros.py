"""Erros do Agente da Bee: os da API (viram o envelope de erro do contrato) e os de falar com a Bee.

Nenhuma mensagem leva segredo: a chave da Bee só vai no cabeçalho Authorization, e todo texto vindo da Bee passa
por `limpar` antes de ser gravado, registrado ou devolvido.
"""
from __future__ import annotations

import re
from typing import Any

# código do contrato (§18) -> status HTTP
STATUS = {
    "VALIDATION_ERROR": 422,
    "NOT_FOUND": 404,
    "FORBIDDEN": 403,
    "UNAUTHORIZED": 401,
    "BEE_INDISPONIVEL": 502,
    "ESTADO_BEE_MUDOU": 409,
    "ACAO_INDISPONIVEL": 409,
    "ACAO_DESLIGADA": 422,
    # fora do contrato (avisados no relatório): a API do CRM não respondeu; defeito inesperado no processador
    "CRM_INDISPONIVEL": 502,
    "ERRO_INTERNO": 500,
}


class ErroApi(Exception):
    """Erro que a rota devolve no envelope `{success: false, error: {code, message, details}}`."""

    def __init__(self, codigo: str, mensagem: str, details: Any = None, *, status: int | None = None):
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem
        self.details = details
        self.status = status or STATUS.get(codigo, 400)


def corpo_de_erro(e: ErroApi) -> dict:
    """O corpo de erro do contrato (as chaves nulas presentes)."""
    return {"success": False, "error": {"code": e.codigo, "message": e.mensagem, "details": e.details}}


def validacao(mensagem: str, campos: dict[str, str]) -> ErroApi:
    return ErroApi("VALIDATION_ERROR", mensagem, campos)


# ====================================================================== erros ao falar com a Bee

class ErroBee(Exception):
    """Base dos erros ao falar com a Bee. A mensagem nunca leva segredo."""

    def __init__(self, mensagem: str):
        super().__init__(mensagem)
        self.mensagem = mensagem


class BeeIndisponivel(ErroBee):
    """A Bee não respondeu direito (rede, tempo esgotado, erro do servidor, credencial recusada, disjuntor).

    `incerto` = o pedido pode ter chegado à Bee (a resposta se perdeu depois de enviar). Numa escrita isso quer
    dizer "não sei se mudou": nunca repetir sozinho."""

    def __init__(self, mensagem: str, *, incerto: bool = False):
        super().__init__(mensagem)
        self.incerto = incerto


class BeeNaoConfigurada(BeeIndisponivel):
    """Sem endereço ou sem chave do MCP. Nada é chamado nem registrado."""


class CredencialRecusada(BeeIndisponivel):
    """A Bee respondeu 401: a chave venceu ou foi revogada. O pedido NÃO foi executado, então dá para renovar a
    chave e tentar de novo uma vez (inclusive numa escrita)."""


class LimiteDaBee(BeeIndisponivel):
    """A Bee respondeu 429 (muitas chamadas). `espera` é quanto ela pediu para aguardar, em segundos."""

    def __init__(self, mensagem: str, espera: float):
        super().__init__(mensagem)
        self.espera = espera


class NaoEncontradoNaBee(ErroBee):
    """A Bee respondeu que o entregador, a loja ou o pedido não existe (ou é de franquia que a chave não atende)."""


class BeeRecusou(ErroBee):
    """A Bee respondeu, mas recusou a operação (regra de negócio dela)."""


# ====================================================================== filtro de segredos

OCULTO = "•••"

_PADROES = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/=]+"), r"\1" + OCULTO),
    (re.compile(r"(?i)(\"?(?:access_token|refresh_token|token|authorization|api[_-]?key)\"?\s*[=:]\s*\"?)"
                r"[^\s&\"',}]+"), r"\1" + OCULTO),
]


def limpar(texto: str | None, segredos: list[str] | tuple[str, ...] | None = None) -> str:
    """Esconde os segredos conhecidos (6 caracteres ou mais) e o que tem forma de token. Do mais comprido para o
    mais curto: se um segredo é o começo de outro, esconder o curto antes deixaria o resto do comprido à mostra."""
    if not texto:
        return ""
    for s in sorted({s for s in (segredos or []) if s and len(s) >= 6}, key=len, reverse=True):
        texto = texto.replace(s, OCULTO)
    for padrao, troca in _PADROES:
        texto = padrao.sub(troca, texto)
    return texto
