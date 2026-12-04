"""Como o Agente da Bee escreve para a equipe ler: dinheiro, distância, data e os blocos da resposta (portado do CRM
operacional).

Um bloco é um cartão que a tela desenha sem saber do que se trata: uma ficha (título, selo e campos), uma lista
(colunas e linhas) ou um aviso. Todas as chaves existem sempre (o contrato não tem campo que some).
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

FUSO = ZoneInfo("America/Fortaleza")   # "hoje", "ontem" e os horários da tela são de Fortaleza
TONS = ("verde", "amarelo", "vermelho", "azul", "cinza")

_DATA = re.compile(r"(?<![\d.])\d{1,2}/\d{1,2}(?:/\d{2,4})?(?!\d)")
_DOCUMENTO_OU_TELEFONE = re.compile(r"(?<!\d)\(?\d(?:[.\-/ ()]{0,2}\d){9,13}(?!\d)")
_GUARDADA = re.compile("\x00(\\d+)\x00")


def mascarar(texto: str | None) -> str:
    """Documento e telefone não ficam guardados nem voltam na resposta: 10 dígitos seguidos ou mais (com ponto,
    traço, barra, espaço ou parênteses no meio) viram •••. As datas ficam ("loja 7144 01/11/2026" não é um
    documento)."""
    datas: list[str] = []

    def guardar(m: re.Match) -> str:
        datas.append(m.group(0))
        return f"\x00{len(datas) - 1}\x00"

    limpo = _DOCUMENTO_OU_TELEFONE.sub("•••", _DATA.sub(guardar, texto or ""))
    return _GUARDADA.sub(lambda m: datas[int(m.group(1))], limpo)


def reais(centavos: Any) -> str | None:
    """1395 -> 'R$ 13,95'. A Bee manda o dinheiro dos pedidos e das colmeias em centavos (inteiro)."""
    if isinstance(centavos, bool) or not isinstance(centavos, (int, float)):
        return None
    inteiro, resto = divmod(round(abs(centavos)), 100)
    milhar = f"{inteiro:,}".replace(",", ".")
    return f"{'-' if centavos < 0 else ''}R$ {milhar},{resto:02d}"


def distancia(metros: Any) -> str | None:
    if isinstance(metros, bool) or not isinstance(metros, (int, float)) or metros < 0:
        return None
    if metros < 1000:
        return f"{round(metros)} m"
    return f"{metros / 1000:.1f}".replace(".", ",") + " km"


def instante(valor: Any) -> datetime | None:
    """Data da Bee (ISO, quase sempre UTC com Z) ou do CRM (segundos Unix) como momento com fuso. O que não der
    para ler vira None."""
    if isinstance(valor, datetime):
        return valor if valor.tzinfo else valor.replace(tzinfo=FUSO)
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        try:
            return datetime.fromtimestamp(valor, tz=FUSO)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(valor, str) or not valor.strip():
        return None
    try:
        d = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=FUSO)   # sem fuso: a Bee escreve no horário local


def dia_hora(valor: Any, hoje: date) -> str | None:
    """'hoje 11:43', 'ontem 22:10', '28/11 09:12' (com o ano quando não é o de hoje). Horário de Fortaleza."""
    d = instante(valor)
    if d is None:
        return None
    local = d.astimezone(FUSO)
    hora = local.strftime("%H:%M")
    dias = (hoje - local.date()).days
    if dias == 0:
        return f"hoje {hora}"
    if dias == 1:
        return f"ontem {hora}"
    if local.year == hoje.year:
        return f"{local.strftime('%d/%m')} {hora}"
    return f"{local.strftime('%d/%m/%Y')} {hora}"


def dia(valor: date) -> str:
    return valor.strftime("%d/%m/%Y")


def texto(v: Any) -> str | None:
    if v is None:
        return None
    t = str(v).strip()
    return t or None


def plural(n: int, um: str, varios: str) -> str:
    return f"{n} {um if n == 1 else varios}"


def juntar(partes: list[str]) -> str:
    """['a', 'b', 'c'] -> 'a, b e c'."""
    partes = [p for p in partes if p]
    if len(partes) <= 1:
        return "".join(partes)
    return ", ".join(partes[:-1]) + " e " + partes[-1]


# ====================================================================== blocos

def selo(rotulo: str | None, tom: str = "cinza") -> dict | None:
    return {"texto": rotulo, "tom": tom if tom in TONS else "cinza"} if rotulo else None


def campo(rotulo: str, valor: Any) -> dict | None:
    v = texto(valor)
    return {"rotulo": rotulo, "valor": v} if v else None


def _bloco(tipo: str, titulo: str, **extra: Any) -> dict:
    base = {"tipo": tipo, "titulo": titulo, "subtitulo": None, "selo": None, "campos": [], "colunas": [],
            "linhas": [], "rodape": None, "referencia": None}
    base.update(extra)
    return base


def ficha(titulo: str, *, subtitulo: str | None = None, selo: dict | None = None, campos: list[dict | None],
          rodape: str | None = None, referencia: dict | None = None) -> dict:
    return _bloco("ficha", titulo, subtitulo=subtitulo, selo=selo, campos=[c for c in campos if c], rodape=rodape,
                  referencia=referencia)


def linha(celulas: list[Any], *, pergunta: str | None = None, link: str | None = None) -> dict:
    return {"celulas": [texto(c) or "—" for c in celulas], "pergunta": pergunta, "link": link}


def lista(titulo: str, colunas: list[str], linhas: list[dict], *, subtitulo: str | None = None,
          rodape: str | None = None) -> dict:
    return _bloco("lista", titulo, subtitulo=subtitulo, colunas=colunas, linhas=linhas, rodape=rodape)


def aviso(titulo: str, mensagem: str, tom: str = "amarelo") -> dict:
    return _bloco("aviso", titulo, subtitulo=mensagem, selo=selo("Atenção", tom))
