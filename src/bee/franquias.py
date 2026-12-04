"""As franquias que a chave do MCP atende (`list_active_franchises`), com os nomes de `list_available_franchises`.

- Guardadas em memória por 10 minutos, por credencial (hash do endereço e da chave; a chave nunca vira texto
  guardado). Chave trocada ou renovada = lista lida de novo.
- Uma leitura por vez: quem chega enquanto outra pessoa lê espera e usa a dela.
- Quem pergunta nunca vê dado de franquia fora da lista (o MCP já deveria filtrar; isto é defesa em profundidade):
  o item vira "não encontrado". Se a lista não puder ser lida, FALHA FECHADO (Bee indisponível).
- Com `franquias_atendidas` preenchida na configuração, vale só o que está nas duas listas.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from src.bee import chamadas, normalizacao
from src.bee.config import ConfigBee
from src.bee.contexto import assinatura
from src.bee.erros import BeeIndisponivel, BeeRecusou, ErroBee, NaoEncontradoNaBee, limpar

FERRAMENTA_ATIVAS = "list_active_franchises"
FERRAMENTA_NOMES = "list_available_franchises"


async def lista_da_chave(s: Session, ctx, cfg: ConfigBee, autor: dict, *, forcar: bool = False) -> list[dict]:
    """[{id, nome, cidade}] das franquias ativas da chave. `forcar` (o botão Testar) vai à Bee mesmo com a lista
    guardada e passa pelo disjuntor aberto."""
    if not forcar:
        guardada = _guardada(ctx, cfg)
        if guardada is not None:
            return guardada
    async with ctx.trava_franquias:
        if not forcar:
            guardada = _guardada(ctx, cfg)   # outra pessoa leu enquanto esta esperava
            if guardada is not None:
                return guardada
        try:
            bruto = await chamadas.chamar(s, ctx, cfg, ferramenta=FERRAMENTA_ATIVAS, argumentos={}, autor=autor,
                                          ignorar_disjuntor=forcar)
        except (BeeRecusou, NaoEncontradoNaBee) as e:
            raise BeeIndisponivel("Não consegui confirmar quais franquias a chave da Bee atende: "
                                  + limpar(e.mensagem, cfg.segredos)[:200]) from None
        lista = normalizacao.franquias(bruto)
        if lista and not all(f["nome"] for f in lista):
            # o MCP real só devolve os ids das ativas; os nomes vêm das disponíveis (uma leitura a mais, só aqui)
            try:
                nomes = {f["id"]: f for f in normalizacao.franquias(await chamadas.chamar(
                    s, ctx, cfg, ferramenta=FERRAMENTA_NOMES, argumentos={}, autor=autor, ignorar_disjuntor=forcar))}
                lista = [{"id": f["id"], "nome": f["nome"] or (nomes.get(f["id"]) or {}).get("nome", ""),
                          "cidade": f.get("cidade") or (nomes.get(f["id"]) or {}).get("cidade")} for f in lista]
            except ErroBee:
                pass  # sem nome não impede nada: o filtro usa só os ids
        # guardada na credencial que está valendo DEPOIS da leitura (a chave pode ter sido renovada no meio)
        ctx.franquias[assinatura(cfg.url, cfg.chave)] = (ctx.agora() + ctx.validade_franquias, lista)
        return [dict(f) for f in lista]


def _guardada(ctx, cfg: ConfigBee) -> list[dict] | None:
    guardada = ctx.franquias.get(assinatura(cfg.url, cfg.chave))
    if guardada and guardada[0] > ctx.agora():
        return [dict(f) for f in guardada[1]]
    return None


async def permitidas(s: Session, ctx, cfg: ConfigBee, autor: dict) -> set[str]:
    """Ids (texto) das franquias que o CRM pode mostrar: as da chave, cortadas pelas atendidas da configuração."""
    ids = {str(f["id"]) for f in await lista_da_chave(s, ctx, cfg, autor)}
    if cfg.franquias_atendidas:
        ids &= {str(i) for i in cfg.franquias_atendidas}
    return ids


async def atendidas(s: Session, ctx, cfg: ConfigBee, autor: dict) -> list[dict]:
    """As franquias com nome que o CRM pode mostrar (para a pergunta "franquias")."""
    permitidos = await permitidas(s, ctx, cfg, autor)
    return [f for f in await lista_da_chave(s, ctx, cfg, autor) if str(f["id"]) in permitidos]


def nome_de(ctx, cfg: ConfigBee, franquia_id: str | None) -> str | None:
    """O nome de uma franquia pela lista guardada (sem ir à Bee)."""
    if franquia_id is None:
        return None
    for f in _guardada(ctx, cfg) or []:
        if str(f["id"]) == str(franquia_id):
            return f["nome"] or None
    return None
