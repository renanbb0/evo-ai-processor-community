"""Configuração do Agente da Bee: uma linha em `bee_configuracao`, editada na tela Configurações › Integrações ›
Bee Delivery (só quem administra o CRM).

A chave e o refresh token da Bee são cifrados com a `ENCRYPTION_KEY` do processador (a mesma das credenciais de
IA) e nunca saem daqui: a tela recebe só a dica (`…a1b2`). Não há variável de ambiente de reserva.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from src.bee.erros import ErroApi, ErroBee, limpar
from src.bee.ferramentas import FERRAMENTA_POR_TIPO, TIPOS_ACAO
from src.bee.modelos import ConfiguracaoBee

log = logging.getLogger("src.bee")

LIMITES = {
    "timeout_segundos": (3, 60),
    "disjuntor_falhas": (1, 20),
    "disjuntor_segundos": (10, 600),
    "leituras_por_comando": (1, 20),
    "leituras_com_ia": (1, 20),
}
PADROES = {"timeout_segundos": 15, "disjuntor_falhas": 5, "disjuntor_segundos": 60, "leituras_por_comando": 3,
           "leituras_com_ia": 12}
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HOSTS_LOCAIS = {"localhost", "127.0.0.1", "::1"}


# ====================================================================== cifra

def _fernet():
    from src.utils.crypto import fernet  # noqa: PLC0415 - exige ENCRYPTION_KEY, como o resto do processador

    return fernet


def cifrar(texto: str) -> str:
    return _fernet().encrypt(texto.encode()).decode()


def decifrar(cifrado: str | None) -> str:
    if not cifrado:
        return ""
    try:
        return _fernet().decrypt(cifrado.encode()).decode()
    except Exception:  # noqa: BLE001 - chave mestra trocada: segue como se não houvesse segredo gravado
        log.warning("não consegui decifrar um segredo da Bee (a ENCRYPTION_KEY mudou?)")
        return ""


def dica(segredo: str) -> str:
    return "…" + segredo[-4:]


# ====================================================================== o que vale agora (só em memória)

@dataclass
class ConfigBee:
    """A configuração decifrada, lida uma vez por pedido. A chave e o refresh só existem aqui, em memória."""
    url: str = ""
    chave: str = ""
    refresh: str = ""
    chave_expira_em: datetime | None = None
    renovada_em: datetime | None = None
    timeout_segundos: int = 15
    disjuntor_falhas: int = 5
    disjuntor_segundos: int = 60
    leituras_por_comando: int = 3
    leituras_com_ia: int = 12
    franquias_atendidas: list[int] = field(default_factory=list)
    acoes_liberadas: list[str] = field(default_factory=list)
    ia_api_key_id: str | None = None
    ia_modelo: str | None = None
    teste: dict | None = None
    segredos: list[str] = field(default_factory=list, repr=False)

    def __repr__(self) -> str:  # nunca mostra a chave, nem num traceback
        return f"ConfigBee(url={self.url!r}, configurada={self.configurada})"

    @property
    def configurada(self) -> bool:
        return bool(self.url and self.chave)

    def lembrar_segredos(self, *novos: str) -> None:
        for s in novos:
            if s and len(s) >= 6 and s not in self.segredos:
                self.segredos.append(s)


def carregar(s: Session) -> ConfigBee:
    linha = s.get(ConfiguracaoBee, 1)
    if linha is None:
        return ConfigBee()
    cfg = ConfigBee(
        url=(linha.url or "").strip(), chave=decifrar(linha.chave_cifrada), refresh=decifrar(linha.refresh_cifrado),
        chave_expira_em=_com_fuso(linha.chave_expira_em), renovada_em=_com_fuso(linha.renovada_em),
        timeout_segundos=linha.timeout_segundos or PADROES["timeout_segundos"],
        disjuntor_falhas=linha.disjuntor_falhas or PADROES["disjuntor_falhas"],
        disjuntor_segundos=linha.disjuntor_segundos or PADROES["disjuntor_segundos"],
        leituras_por_comando=linha.leituras_por_comando or PADROES["leituras_por_comando"],
        leituras_com_ia=linha.leituras_com_ia or PADROES["leituras_com_ia"],
        franquias_atendidas=[int(f) for f in (linha.franquias_atendidas or []) if str(f).isdigit()],
        acoes_liberadas=[t for t in (linha.acoes_liberadas or []) if t in FERRAMENTA_POR_TIPO],
        ia_api_key_id=linha.ia_api_key_id, ia_modelo=linha.ia_modelo, teste=linha.teste)
    cfg.lembrar_segredos(cfg.chave, cfg.refresh)
    return cfg


def _com_fuso(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def iso(d: datetime | None) -> str | None:
    return None if d is None else _com_fuso(d).isoformat()


def linha_ou_nova(s: Session, *, travar: bool = False) -> ConfiguracaoBee:
    linha = s.get(ConfiguracaoBee, 1, with_for_update=travar or None)
    if linha is None:
        linha = ConfiguracaoBee(id=1, franquias_atendidas=[], acoes_liberadas=[], **PADROES)
        s.add(linha)
        s.flush()
    return linha


# ====================================================================== tela

def serializar(s: Session) -> dict:
    linha = s.get(ConfiguracaoBee, 1)
    if linha is None:
        linha = ConfiguracaoBee(id=1, franquias_atendidas=[], acoes_liberadas=[], **PADROES)
    return {
        "url": linha.url or "",
        "chave": {"gravada": bool(linha.chave_cifrada), "dica": linha.chave_dica if linha.chave_cifrada else None},
        "refresh": {"gravado": bool(linha.refresh_cifrado),
                    "dica": linha.refresh_dica if linha.refresh_cifrado else None},
        "chave_expira_em": iso(linha.chave_expira_em),
        "renovada_em": iso(linha.renovada_em),
        "timeout_segundos": linha.timeout_segundos,
        "disjuntor_falhas": linha.disjuntor_falhas,
        "disjuntor_segundos": linha.disjuntor_segundos,
        "leituras_por_comando": linha.leituras_por_comando,
        "leituras_com_ia": linha.leituras_com_ia,
        "franquias_atendidas": [int(f) for f in (linha.franquias_atendidas or []) if str(f).isdigit()],
        "acoes_liberadas": [t for t in TIPOS_ACAO if t in (linha.acoes_liberadas or [])],
        "ia_api_key_id": linha.ia_api_key_id,
        "ia_modelo": linha.ia_modelo,
        "teste": _teste(linha.teste),
    }


def _teste(t: dict | None) -> dict | None:
    if not t:
        return None
    return {"em": t.get("em"), "ok": bool(t.get("ok")), "franquias": list(t.get("franquias") or []),
            "ferramentas": list(t.get("ferramentas") or []), "erro": t.get("erro")}


def _inteiro(corpo: dict, campo: str, erros: dict) -> int | None:
    v = corpo[campo]
    minimo, maximo = LIMITES[campo]
    if isinstance(v, bool) or not isinstance(v, int) or not minimo <= v <= maximo:
        erros[campo] = f"use um número inteiro de {minimo} a {maximo}"
        return None
    return v


def _data(v: Any) -> datetime | None:
    d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _url_valida(url: str) -> bool:
    partes = urlsplit(url)
    if not partes.netloc or not partes.hostname:
        return False
    if partes.scheme == "https":
        return True
    return partes.scheme == "http" and partes.hostname in HOSTS_LOCAIS


def gravar(s: Session, corpo: Any, autor: dict, agora: datetime) -> dict:
    """PUT parcial: o que não veio fica como está. Chave ou refresh em branco mantêm o gravado; trocar a chave sem
    mandar o vencimento apaga o vencimento gravado. Trocar o endereço ou a chave apaga o último teste (ele era da
    ligação antiga). Ação nova na lista de liberadas precisa estar entre as ferramentas do último teste."""
    if not isinstance(corpo, dict):
        raise ErroApi("VALIDATION_ERROR", "Mande os campos da configuração num objeto JSON.", {"corpo": "objeto"})
    erros: dict[str, str] = {}
    linha = linha_ou_nova(s, travar=True)
    novos: dict[str, Any] = {}

    if "url" in corpo:
        url = corpo["url"]
        if url is None or (isinstance(url, str) and not url.strip()):
            novos["url"] = None
        elif not isinstance(url, str) or not _url_valida(url.strip()):
            erros["url"] = "use o endereço https do MCP da Bee"
        else:
            novos["url"] = url.strip()

    chave = corpo.get("chave")
    if chave is not None and not isinstance(chave, str):
        erros["chave"] = "texto"
    chave = chave.strip() if isinstance(chave, str) else ""
    refresh = corpo.get("refresh_token")
    if refresh is not None and not isinstance(refresh, str):
        erros["refresh_token"] = "texto"
    refresh = refresh.strip() if isinstance(refresh, str) else ""

    if "chave_expira_em" in corpo:
        v = corpo["chave_expira_em"]
        if v in (None, ""):
            novos["chave_expira_em"] = None
        else:
            try:
                novos["chave_expira_em"] = _data(v)
            except (TypeError, ValueError):
                erros["chave_expira_em"] = "data e hora em ISO 8601"

    for campo in LIMITES:
        if campo in corpo:
            v = _inteiro(corpo, campo, erros)
            if v is not None:
                novos[campo] = v

    if "franquias_atendidas" in corpo:
        v = corpo["franquias_atendidas"]
        if v is None:
            novos["franquias_atendidas"] = []
        elif not isinstance(v, list) or not all(isinstance(f, int) and not isinstance(f, bool) and f > 0 for f in v):
            erros["franquias_atendidas"] = "lista de números de franquia"
        else:
            novos["franquias_atendidas"] = sorted(set(v))

    if "acoes_liberadas" in corpo:
        v = corpo["acoes_liberadas"]
        if v is None:
            novos["acoes_liberadas"] = []
        elif not isinstance(v, list) or not all(isinstance(t, str) and t in FERRAMENTA_POR_TIPO for t in v):
            erros["acoes_liberadas"] = "lista de tipos de ação conhecidos"
        else:
            novos["acoes_liberadas"] = [t for t in TIPOS_ACAO if t in v]

    for campo, tamanho in (("ia_api_key_id", 64), ("ia_modelo", 200)):
        if campo in corpo:
            v = corpo[campo]
            if v is None or (isinstance(v, str) and not v.strip()):
                novos[campo] = None
            elif not isinstance(v, str) or len(v.strip()) > tamanho:
                erros[campo] = "texto"
            elif campo == "ia_api_key_id" and not _UUID.match(v.strip()):
                erros[campo] = "id da credencial de IA (UUID)"
            else:
                novos[campo] = v.strip()

    if erros:
        raise ErroApi("VALIDATION_ERROR", "Confira os campos destacados.", erros)

    ia_id = novos.get("ia_api_key_id", linha.ia_api_key_id)
    ia_modelo = novos.get("ia_modelo", linha.ia_modelo)
    if bool(ia_id) != bool(ia_modelo):
        campo = "ia_modelo" if ia_id else "ia_api_key_id"
        raise ErroApi("VALIDATION_ERROR", "Escolha a credencial de IA e o modelo juntos (ou deixe os dois vazios).",
                      {campo: "obrigatório com o outro campo da IA"})

    url_mudou = "url" in novos and novos["url"] != linha.url
    chave_mudou = bool(chave) and chave != decifrar(linha.chave_cifrada)
    teste = None if (url_mudou or chave_mudou) else linha.teste

    if "acoes_liberadas" in novos:
        ja_liberadas = set(linha.acoes_liberadas or [])
        novas = [t for t in novos["acoes_liberadas"] if t not in ja_liberadas]
        if novas:
            ferramentas = set((teste or {}).get("ferramentas") or [])
            sem = [t for t in novas if FERRAMENTA_POR_TIPO[t] not in ferramentas]
            if sem:
                motivo = ("teste a ligação antes de liberar ações" if not teste else
                          "a chave não tem a ferramenta destas ações no último teste: " + ", ".join(sem))
                raise ErroApi("VALIDATION_ERROR", "Não dá para liberar uma ação que a chave da Bee não tem ("
                              + motivo + ").", {"acoes_liberadas": motivo})

    for campo, valor in novos.items():
        setattr(linha, campo, valor)
    if chave:
        linha.chave_cifrada, linha.chave_dica = cifrar(chave), dica(chave)
        if "chave_expira_em" not in corpo:
            linha.chave_expira_em = None
    if refresh:
        linha.refresh_cifrado, linha.refresh_dica = cifrar(refresh), dica(refresh)
    linha.teste = teste
    linha.atualizada_em, linha.atualizada_por = agora, autor
    s.commit()
    log.info("configuração da Bee gravada por %s", autor.get("id"))
    return serializar(s)


async def testar(s: Session, ctx, autor: dict) -> dict:
    """Lê as franquias e a lista de ferramentas da chave (só leitura) e guarda o resultado em `teste`. Passa pelo
    disjuntor aberto (é o jeito de a pessoa conferir se a Bee voltou), mas cada chamada fica no registro."""
    from src.bee import chamadas, franquias  # noqa: PLC0415

    inicio = time.monotonic()
    cfg = carregar(s)
    em = ctx.agora()
    lista: list[dict] = []
    ferramentas: list[str] = []
    erro: str | None = None
    if not cfg.configurada:
        erro = "Grave o endereço e a chave do MCP da Bee antes de testar."
    else:
        try:
            lido = await franquias.lista_da_chave(s, ctx, cfg, autor, forcar=True)
            lista = [{"id": int(f["id"]) if str(f["id"]).isdigit() else f["id"], "nome": f["nome"],
                      "cidade": f.get("cidade")} for f in lido]
            ferramentas = await chamadas.listar_ferramentas(s, ctx, cfg, autor=autor, ignorar_disjuntor=True)
        except ErroBee as e:
            erro = limpar(e.mensagem, cfg.segredos)[:300]
    teste = {"em": iso(em), "ok": erro is None, "franquias": lista, "ferramentas": ferramentas, "erro": erro}
    linha = linha_ou_nova(s, travar=True)
    linha.teste = teste
    s.commit()
    return {**teste, "duracao_ms": int((time.monotonic() - inicio) * 1000)}
