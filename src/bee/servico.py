"""O Agente da Bee: recebe a pergunta de uma pessoa da equipe e responde (portado do CRM operacional,
`agente/servico.py`).

Ordem de entendimento:
1. `comandos.py` (código puro, funciona sem IA): um pedido direto vira leitura, ação ou dúvida;
2. se não entendeu, ficou em dúvida ou a frase tem mais do que o pedido direto explica (`comandos.frase_livre`) e
   há IA configurada, a IA tenta com as mesmas leituras (`ia.py`); se ela falhar, vale o que o código achou;
3. senão, a resposta diz o que ele entende, com exemplos prontos para clicar.

Sessões (`bee_agente_sessoes`): cada pergunta pertence a uma conversa com o agente. Sem `sessao_id`, nasce uma
sessão nova; com ele, a IA recebe as perguntas e respostas anteriores da sessão e entende "e ontem?".

Progresso: `perguntar(..., aviso=)` recebe uma linha curta a cada passo ("Lendo o pedido 731904 na Bee"); a rota
em fluxo manda essas linhas para a tela enquanto a resposta não fica pronta.

O que nunca muda: o agente só LÊ a Bee, com teto de leituras por pergunta; mudança na Bee vira o cartão de
`acoes.py`, que só executa quando uma pessoa confirma; toda pergunta fica guardada com quem perguntou.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.bee import acoes, chamadas, comandos, config, crm, enriquecimento, ia, leituras
from src.bee import formato as f
from src.bee.config import iso
from src.bee.contexto import ContextoBee, Pessoa
from src.bee.erros import ErroApi, validacao
from src.bee.ferramentas import ROTULO_STATUS_PEDIDO
from src.bee.leituras import GRUPOS_DE_STATUS, Contato, Execucao, Falha, PedidoInvalido, Resultado
from src.bee.modelos import AcaoBee, PerguntaAgente, SessaoAgente

log = logging.getLogger("src.bee")

LIMITE_TITULO = 80
LIMITE_PERGUNTA = 1000
MAX_TURNOS_DE_MEMORIA = ia.MAX_TURNOS_DE_MEMORIA
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SEM_BEE = ("A ligação com a Bee ainda não foi feita. Quem administra o CRM configura em Configurações › "
           "Integrações › Bee Delivery; depois disso eu consigo consultar.")

# (pergunta, o que faz, só faz sentido dentro de uma conversa, pode ser clicada como está). Os números são de
# mentira de propósito: exemplo com número serve de modelo, não vira botão. Os mesmos do mock do front.
EXEMPLOS: tuple[tuple[str, str, bool, bool], ...] = (
    ("pedido 73190412", "Status, loja, franquia, entregador e horários de um pedido.", False, False),
    ("loja 482193", "O cadastro de uma loja: situação, se pode pedir entrega, pagamento e franquia.", False, False),
    ("pedidos da loja 482193 hoje", "Os pedidos de uma loja num período (hoje, ontem, esta semana, 28/11).",
     False, False),
    ("pedidos em andamento", "O que está rodando agora nas franquias atendidas (também: cancelados, finalizados).",
     False, True),
    ("entregador 18342", "O cadastro de um entregador: situação, veículo, franquia.", False, False),
    ("franquias", "As franquias que a chave do CRM atende.", False, True),
    ("cadastro da loja", "O cadastro na Bee da loja deste contato.", True, True),
    ("pedidos dela hoje", "Os pedidos de hoje da loja deste contato.", True, True),
    ("procurar o ID na conversa", "Lê as mensagens do contato, acha a loja na Bee e mostra o que muda na ficha.",
     True, True),
    ("liberar o pedido 73190477", "Prepara a liberação; só acontece na Bee depois que alguém confirma.", True, False),
)


@dataclass
class Desfecho:
    entendimento: str            # comando | ia | nenhum
    situacao: str                # respondida | acao_proposta | precisa_de_mais | nao_entendida | falhou
    resposta: str
    blocos: list[dict] = field(default_factory=list)
    sugestoes: list[str] = field(default_factory=list)


mascarar = f.mascarar   # documento e telefone não ficam guardados no texto da pergunta


def novo_id() -> str:
    return str(uuid.uuid4())


# ====================================================================== ferramentas

def _dia(v: Any) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except ValueError:
        raise PedidoInvalido("Data inválida: use AAAA-MM-DD.") from None


def _status(v: Any) -> list[str] | None:
    if v in (None, "", []):
        return None
    if isinstance(v, str):
        if v in GRUPOS_DE_STATUS:
            return list(GRUPOS_DE_STATUS[v])
        v = [v]
    codigos = [str(c) for c in v if str(c) in ROTULO_STATUS_PEDIDO]
    if not codigos:
        raise PedidoInvalido("Status de pedido desconhecido.")
    return codigos


def ajuda(x: Execucao) -> Resultado:
    na_conversa = x.conversa_id is not None
    linhas = [f.linha([p, o_que], pergunta=p if pronta else None)
              for p, o_que, so_conversa, pronta in EXEMPLOS if na_conversa or not so_conversa]
    bloco = f.lista("O que você pode me pedir", ["Escreva assim", "O que eu faço"], linhas,
                    rodape="Troque os números pelos seus. Eu só leio a Bee; para mudar algo, preparo a ação e "
                           "alguém confirma.")
    return Resultado("Eu consulto pedidos, lojas, entregadores e franquias na Bee e digo como está o atendimento no "
                     "CRM. Dentro de uma conversa também preparo ações na Bee, que só acontecem depois que alguém "
                     "confirma.", [bloco], [], None)


def fora_do_alcance(x: Execucao, assunto: Any) -> Resultado:
    """O que a chave do CRM não pode fazer na Bee: a resposta diz isso e aponta o painel da Bee."""
    texto = comandos.FORA_DO_ALCANCE.get(str(assunto or ""))
    if texto is None:
        raise PedidoInvalido("Assunto desconhecido.")
    sugestoes: list[str] = []
    c = x.contato
    if c is not None and c.id_bee and c.tipo in ("entregador", "loja"):
        sugestoes.append("cadastro dele" if c.tipo == "entregador" else "cadastro da loja")
    return Resultado(texto, [], sugestoes, {"pode_fazer": False, "motivo": texto})


async def executar(x: Execucao, nome: str, a: dict) -> Resultado:
    """Uma ferramenta do agente (leitura, ou a proposta de ação). É o mesmo caminho para o comando direto e
    para a IA. Levanta `Falha` (não deu agora) ou `PedidoInvalido` (faltou ou veio errado um dado)."""
    le_a_bee = nome.startswith("bee_") or nome in ("crm_ler_conversa", "crm_vincular", "propor_acao")
    if le_a_bee and not x.cfg.configurada:
        raise Falha(SEM_BEE)
    if nome == "ajuda":
        return ajuda(x)
    if nome == "fora_do_alcance":
        return fora_do_alcance(x, a.get("assunto"))
    if nome in ("bee_entregador", "bee_loja") and a.get("sugerir_vinculo"):
        r = await (leituras.entregador(x, a.get("id")) if nome == "bee_entregador" else leituras.loja(x, a.get("id")))
        if r.achou:
            alvo = "ao entregador" if nome == "bee_entregador" else "à loja"
            r.texto += " Se for o cadastro deste contato, confira o nome e vincule."
            r.sugestoes = [f"vincular {alvo} {a.get('id')}"] + r.sugestoes
        else:
            r.sugestoes = [f"pedido {a.get('id')}"] + r.sugestoes
        return r
    if nome == "bee_pedido":
        return await leituras.pedido(x, a.get("codigo"))
    if nome == "bee_pedidos":
        return await leituras.pedidos(x, entregador_id=a.get("entregador_id"), loja_id=a.get("loja_id"),
                                      de=_dia(a.get("de")), ate=_dia(a.get("ate")), status=_status(a.get("status")),
                                      pagina=a.get("pagina") or 1, franquia=a.get("franquia"),
                                      bairro_da_loja=a.get("bairro_da_loja"))
    if nome == "bee_entregador":
        return await leituras.entregador(x, a.get("id"))
    if nome == "bee_buscar_entregadores":
        return await leituras.buscar_entregadores(x, nome=a.get("nome"), cpf=a.get("cpf"),
                                                  pagina=a.get("pagina") or 1)
    if nome == "bee_loja":
        return await leituras.loja(x, a.get("id"))
    if nome == "bee_buscar_lojas":
        return await leituras.buscar_lojas(x, nome=a.get("nome"), documento=a.get("documento"),
                                           pagina=a.get("pagina") or 1)
    if nome == "bee_anotacoes":
        return await leituras.anotacoes(x, str(a.get("alvo")), a.get("id"), a.get("pagina") or 1)
    if nome == "bee_colmeias":
        return await leituras.colmeias(x, loja_id=a.get("loja_id"), pagina=a.get("pagina") or 1)
    if nome == "bee_franquias":
        return await leituras.franquias_atendidas(x)
    if nome == "crm_resumo":
        return await crm.resumo(x)
    if nome == "crm_buscar_contato":
        return await crm.buscar_contato(x, a.get("q"))
    if nome == "crm_ler_conversa":
        return await enriquecimento.ler_conversa(x)
    if nome == "crm_vincular":
        return await enriquecimento.vincular(x, a.get("id"), a.get("tipo"))
    if nome == "propor_acao":
        return await acoes.propor(x, a.get("tipo"), a.get("parametros"))
    raise PedidoInvalido(f"A ferramenta {nome} não existe.")


# ====================================================================== a pergunta

def validar_pergunta(corpo: Any) -> tuple[str, str | None, str | None]:
    """(texto, conversation_id, sessao_id) do corpo, ou 422 com os campos."""
    if not isinstance(corpo, dict):
        raise validacao("O corpo do pedido precisa ser um objeto JSON.", {"corpo": "objeto JSON"})
    erros: dict[str, str] = {}
    bruto = corpo.get("texto")
    texto = " ".join(bruto.split()) if isinstance(bruto, str) else ""
    if not texto:
        erros["texto"] = "obrigatório (de 1 a 1000 caracteres)"
    elif len(texto) > LIMITE_PERGUNTA:
        erros["texto"] = "no máximo 1000 caracteres"
    ids: dict[str, str | None] = {}
    for campo in ("conversation_id", "sessao_id"):
        v = corpo.get(campo)
        if v in (None, ""):
            ids[campo] = None
        elif not isinstance(v, str) or not _UUID.match(v.strip()):
            erros[campo] = "UUID"
        else:
            ids[campo] = v.strip().lower()
    if erros:
        raise validacao("Confira a pergunta.", erros)
    return texto, ids["conversation_id"], ids["sessao_id"]


def _exemplos(na_conversa: bool, quantos: int = 5) -> list[str]:
    """Sugestões que funcionam ao clicar (sem número para trocar)."""
    prontas = [p for p, _, so_conversa, pronta in EXEMPLOS if pronta and so_conversa == na_conversa]
    return (prontas + ["ajuda"])[:quantos]


def _aguardando(x: Execucao) -> bool:
    return x.acao is not None and getattr(x.acao, "situacao", None) == "aguardando_confirmacao"


def _de_resultado(entendimento: str, x: Execucao, r: Resultado) -> Desfecho:
    return Desfecho(entendimento, "acao_proposta" if _aguardando(x) else "respondida", r.texto, r.blocos, r.sugestoes)


def _ia_disponivel(s: Session, ctx: ContextoBee, cfg: config.ConfigBee) -> Any | None:
    """A IA do par da configuração (ou, sem par, da IA do CRM), com a chave ativa; ou None. Não chama a IA."""
    return ia.obter(s, ctx, cfg)


def _sessao_existente(s: Session, pessoa: Pessoa, sessao_id: str,
                      conversation_id: str | None) -> tuple[SessaoAgente, list[tuple[str, str, list | None]]]:
    sessao = s.get(SessaoAgente, sessao_id)
    if sessao is None or sessao.user_id != pessoa.id:
        raise validacao("Sessão do agente não encontrada.", {"sessao_id": "não existe"})
    if (sessao.conversation_id or None) != (conversation_id or None):
        raise validacao("Esta sessão do agente é de outra conversa.", {"sessao_id": "outra conversa"})
    linhas = s.execute(select(PerguntaAgente).where(PerguntaAgente.sessao_id == sessao.id)
                       .order_by(PerguntaAgente.pedida_em.desc(), PerguntaAgente.id.desc())
                       .limit(MAX_TURNOS_DE_MEMORIA)).scalars().all()
    return sessao, [(p.texto, p.resposta, p.blocos) for p in reversed(linhas)]


def _pedido_em_foco(s: Session, conversation_id: str | None) -> str | None:
    """O último pedido que o agente leu nesta conversa (de qualquer pessoa)."""
    if not conversation_id:
        return None
    ref = s.execute(select(PerguntaAgente.referencia)
                    .where(PerguntaAgente.conversation_id == conversation_id,
                           PerguntaAgente.referencia["alvo"].astext == "pedido")
                    .order_by(PerguntaAgente.pedida_em.desc()).limit(1)).scalar_one_or_none()
    return str(ref.get("id_bee")) if isinstance(ref, dict) and ref.get("id_bee") else None


async def _contato_da_conversa(cliente: crm.CrmEvo, conversation_id: str) -> Contato | None:
    try:
        conversa = await cliente.conversa(conversation_id)
    except ErroApi as e:
        if e.codigo == "NOT_FOUND":
            raise validacao("Conversa não encontrada.", {"conversation_id": "não existe"}) from None
        raise
    contato = conversa.get("contact") if isinstance(conversa.get("contact"), dict) else None
    return Contato.do_crm(contato) if contato and contato.get("id") else None


async def perguntar(s: Session, ctx: ContextoBee, pessoa: Pessoa, *, texto: str, conversation_id: str | None,
                    sessao_id: str | None = None, aviso: Callable[[str], None] | None = None) -> PerguntaAgente:
    """Responde e guarda a pergunta. Levanta ErroApi só para o que impede de perguntar (sessão ou conversa
    inválida, CRM fora do ar); tudo o mais vira a situação da pergunta (precisa_de_mais, falhou...)."""
    inicio = time.monotonic()
    avisar = aviso or (lambda _t: None)
    sessao, anteriores = (_sessao_existente(s, pessoa, sessao_id, conversation_id) if sessao_id else (None, []))
    cliente = crm.criar(ctx, pessoa)
    contato = await _contato_da_conversa(cliente, conversation_id) if conversation_id else None
    cfg = config.carregar(s)
    x = Execucao(s=s, ctx=ctx, cfg=cfg, pessoa=pessoa, crm=cliente, conversa_id=conversation_id, contato=contato,
                 limite=cfg.leituras_por_comando, instrucao=texto)
    cctx = comandos.Contexto(hoje=x.hoje, na_conversa=conversation_id is not None,
                             tipo_contato=contato.tipo if contato is not None else None,
                             id_bee=contato.id_bee if contato is not None else None,
                             pedido_em_foco=_pedido_em_foco(s, conversation_id))
    entendido = comandos.interpretar(texto, cctx)
    ia_agente = _ia_disponivel(s, ctx, cfg)
    # Havendo IA, o pedido direto só responde sozinho quando explica a frase inteira. Numa frase livre que apenas
    # contém "pedidos" ou "cadastro", o que o código achou é um palpite: a IA tenta primeiro.
    palpite = (ia_agente is not None and isinstance(entendido, comandos.Comando)
               and comandos.frase_livre(texto, entendido))
    # Numa sessão com perguntas anteriores, "e ontem?", "e o 731880?" continuam o assunto: havendo IA, ela decide
    # com a memória da sessão, mesmo que o código ache um pedido direto na frase.
    if ia_agente is not None and anteriores and isinstance(entendido, comandos.Comando) \
            and texto.lower().startswith(("e ", "e,")):
        palpite = True
    try:
        if isinstance(entendido, comandos.Acao):
            avisar(ia.descrever("propor_acao", {}))
            d = _de_resultado("comando", x, await acoes.propor(x, entendido.tipo, entendido.parametros))
        elif isinstance(entendido, comandos.Comando) and not palpite:
            avisar(ia.descrever(entendido.ferramenta, entendido.argumentos))
            d = _de_resultado("comando", x, await executar(x, entendido.ferramenta, entendido.argumentos))
        else:
            d = await _sem_comando(x, texto, cctx, entendido, ia_agente, anteriores, avisar)
    except PedidoInvalido as e:
        d = Desfecho("comando" if entendido is not None else "nenhum", "precisa_de_mais", e.mensagem, [],
                     _exemplos(cctx.na_conversa, 3) if not isinstance(entendido, comandos.Acao) else [])
    except Falha as e:
        d = Desfecho("comando" if entendido is not None else "nenhum", "falhou", e.mensagem)
    return _guardar(s, ctx, pessoa, sessao, x, texto, d, inicio)


async def _sem_comando(x: Execucao, texto: str, cctx: comandos.Contexto,
                       entendido: comandos.Comando | comandos.Esclarecer | None, ia_agente: Any | None,
                       anteriores: list[tuple[str, str, list[dict] | None]],
                       avisar: Callable[[str], None]) -> Desfecho:
    """O código não entendeu, ficou em dúvida ou só tem um palpite: a IA tenta, se houver; senão, vale o palpite
    ou o agente diz o que entende."""
    aviso = ""
    if ia_agente is not None:
        x.limite = x.cfg.leituras_com_ia
        try:
            resposta, blocos, sugestoes = await ia.responder(x, ia_agente, texto, cctx, executar,
                                                             anteriores=anteriores, aviso=avisar)
            return Desfecho("ia", "acao_proposta" if _aguardando(x) else "respondida", resposta, blocos, sugestoes)
        except ia.ErroIAParcial as e:
            # já havia leituras feitas: elas não se perdem, a pessoa vê o que foi lido
            log.warning("a IA parou no meio de uma pergunta do agente: %s", e.mensagem)
            return Desfecho("ia", "acao_proposta" if _aguardando(x) else "falhou",
                            f"A IA parou no meio ({e.mensagem}). Mostro abaixo o que eu já tinha lido; pergunte de "
                            "novo para eu terminar a análise.", e.blocos, e.sugestoes or _exemplos(cctx.na_conversa, 3))
        except ia.ErroIA as e:
            log.warning("o agente ficou sem a IA nesta pergunta: %s", e.mensagem)
            aviso = f" (A IA não respondeu agora: {e.mensagem})"
    if isinstance(entendido, comandos.Comando):   # a IA não respondeu: vale o que o código entendeu da frase
        avisar(ia.descrever(entendido.ferramenta, entendido.argumentos))
        return _de_resultado("comando", x, await executar(x, entendido.ferramenta, entendido.argumentos))
    if entendido is not None:
        return Desfecho("comando", "precisa_de_mais", entendido.texto, [], entendido.sugestoes)
    if ia_agente is not None:
        return Desfecho("nenhum", "falhou", "Não consegui responder agora." + aviso + " Os pedidos diretos "
                        "continuam funcionando; veja os exemplos.", [], _exemplos(cctx.na_conversa))
    return Desfecho("nenhum", "nao_entendida",
                    "Não entendi esse pedido. Sem a IA ligada eu entendo pedidos diretos, como os exemplos abaixo. "
                    "Quem administra o CRM liga a IA em Configurações › Integrações › Bee Delivery.",
                    [], _exemplos(cctx.na_conversa))


def _guardar(s: Session, ctx: ContextoBee, pessoa: Pessoa, sessao: SessaoAgente | None, x: Execucao, texto: str,
             d: Desfecho, inicio: float) -> PerguntaAgente:
    agora = ctx.agora()
    contato = x.contato
    if sessao is None:
        titulo = mascarar(texto)
        sessao = SessaoAgente(id=novo_id(), user_id=pessoa.id, conversation_id=x.conversa_id,
                              contact_id=contato.id if contato else None, contato_nome=contato.nome if contato else None,
                              titulo=titulo if len(titulo) <= LIMITE_TITULO else titulo[:LIMITE_TITULO - 1] + "…",
                              criada_em=agora, atualizada_em=agora, perguntas=0)
        s.add(sessao)
        s.flush()
    else:
        ultima = s.execute(select(func.max(PerguntaAgente.pedida_em))
                           .where(PerguntaAgente.sessao_id == sessao.id)).scalar_one_or_none()
        if ultima is not None and agora <= ultima:   # a ordem do chat é a de pedida_em: nunca empata
            agora = ultima + timedelta(microseconds=1)
        if contato is not None:
            sessao.contato_nome = contato.nome
    sessao.atualizada_em = agora
    sessao.perguntas = (sessao.perguntas or 0) + 1
    p = PerguntaAgente(
        id=novo_id(), sessao_id=sessao.id, texto=mascarar(texto), conversation_id=x.conversa_id,
        contact_id=contato.id if contato else None, contato_nome=contato.nome if contato else None,
        user_id=pessoa.id, pedida_por=pessoa.autor(), pedida_em=agora, entendimento=d.entendimento,
        situacao=d.situacao, resposta=d.resposta[:4000], blocos=d.blocos[:6], sugestoes=d.sugestoes[:6],
        acao_id=getattr(x.acao, "id", None), enriquecimento=x.enriquecimento, referencia=x.referencia,
        leituras_bee=x.leituras, duracao_ms=int((time.monotonic() - inicio) * 1000))
    s.add(p)
    s.commit()
    return p


# ====================================================================== saída (nenhuma chama a Bee nem o CRM)

def _contato(contact_id: str | None, nome: str | None) -> dict | None:
    return {"id": contact_id, "nome": nome or "Contato sem nome"} if contact_id else None


def serializar(s: Session, p: PerguntaAgente) -> dict:
    acao = s.get(AcaoBee, p.acao_id) if p.acao_id else None
    return {
        "id": p.id, "sessao_id": p.sessao_id, "texto": p.texto, "conversation_id": p.conversation_id,
        "contato": _contato(p.contact_id, p.contato_nome), "pedida_por": p.pedida_por, "pedida_em": iso(p.pedida_em),
        "entendimento": p.entendimento, "situacao": p.situacao, "resposta": p.resposta, "blocos": p.blocos or [],
        "sugestoes": p.sugestoes or [], "acao": acoes.serializar(acao) if acao is not None else None,
        "enriquecimento": p.enriquecimento or None,
        "leituras_bee": p.leituras_bee or 0, "duracao_ms": p.duracao_ms or 0,
    }


def listar(s: Session, *, conversation_id: str | None, user_id: str | None, pagina: int,
           por_pagina: int) -> tuple[list[dict], int]:
    cond = []
    if conversation_id:
        cond.append(PerguntaAgente.conversation_id == conversation_id)
    if user_id:
        cond.append(PerguntaAgente.user_id == user_id)
    total = s.execute(select(func.count()).select_from(PerguntaAgente).where(*cond)).scalar_one()
    linhas = s.execute(select(PerguntaAgente).where(*cond).order_by(PerguntaAgente.pedida_em.desc(), PerguntaAgente.id)
                       .limit(por_pagina).offset((pagina - 1) * por_pagina)).scalars().all()
    return [serializar(s, p) for p in linhas], total


def serializar_sessao(sessao: SessaoAgente) -> dict:
    return {"id": sessao.id, "titulo": sessao.titulo, "conversation_id": sessao.conversation_id,
            "contato": _contato(sessao.contact_id, sessao.contato_nome), "criada_em": iso(sessao.criada_em),
            "atualizada_em": iso(sessao.atualizada_em), "perguntas": sessao.perguntas or 0}


def listar_sessoes(s: Session, *, user_id: str, conversation_id: str | None, pagina: int,
                   por_pagina: int) -> tuple[list[dict], int]:
    """As sessões de quem pergunta, da mais recente para a mais antiga."""
    cond = [SessaoAgente.user_id == user_id]
    if conversation_id:
        cond.append(SessaoAgente.conversation_id == conversation_id)
    total = s.execute(select(func.count()).select_from(SessaoAgente).where(*cond)).scalar_one()
    linhas = s.execute(select(SessaoAgente).where(*cond).order_by(SessaoAgente.atualizada_em.desc(), SessaoAgente.id)
                       .limit(por_pagina).offset((pagina - 1) * por_pagina)).scalars().all()
    return [serializar_sessao(x) for x in linhas], total


def obter_sessao(s: Session, *, user_id: str, sessao_id: str) -> dict:
    """A sessão com as perguntas, da mais antiga para a mais nova (a ordem de um chat). De outra pessoa = 404."""
    sessao = s.get(SessaoAgente, sessao_id) if _UUID.match(sessao_id or "") else None
    if sessao is None or sessao.user_id != user_id:
        raise ErroApi("NOT_FOUND", "Sessão do agente não encontrada.")
    perguntas = s.execute(select(PerguntaAgente).where(PerguntaAgente.sessao_id == sessao.id)
                          .order_by(PerguntaAgente.pedida_em, PerguntaAgente.id)).scalars().all()
    return {**serializar_sessao(sessao), "itens": [serializar(s, p) for p in perguntas]}


async def aplicar_enriquecimento(s: Session, ctx: ContextoBee, pessoa: Pessoa, pergunta_id: str) -> dict:
    """Grava no contato o enriquecimento guardado na pergunta (relê o contato e mescla), com o token de quem
    pediu. Já aplicado devolve a mesma resposta; pergunta sem enriquecimento é 422. Não chama a Bee."""
    p = s.get(PerguntaAgente, pergunta_id.lower()) if _UUID.match(pergunta_id or "") else None
    if p is None:
        raise ErroApi("NOT_FOUND", "Pergunta do agente não encontrada.")
    if not p.enriquecimento:
        raise validacao("Esta pergunta não tem o que aplicar no contato.", {"enriquecimento": "não existe"})
    if not p.enriquecimento.get("aplicado"):
        await enriquecimento.aplicar(crm.criar(ctx, pessoa), p.enriquecimento)
        p.enriquecimento = {**p.enriquecimento, "aplicado": True}
        s.commit()
    return serializar(s, p)


def estado(s: Session, ctx: ContextoBee) -> dict:
    """O que o agente consegue fazer agora. Tirado da configuração e do registro de chamadas: não chama a Bee."""
    cfg = config.carregar(s)
    ia_agente = _ia_disponivel(s, ctx, cfg)
    tem_ia = ia_agente is not None
    modelo = (getattr(ia_agente, "nome", None) or cfg.ia_modelo) if tem_ia else None
    return {
        "bee": chamadas.estado(s, cfg, ctx.agora()),
        "ia": {"disponivel": tem_ia, "modelo": modelo},
        "leituras_por_pergunta": cfg.leituras_com_ia if tem_ia else cfg.leituras_por_comando,
        "acoes_liberadas": list(cfg.acoes_liberadas),
        "exemplos": [{"pergunta": p, "explicacao": o_que, "na_conversa": so_conversa, "pronta": pronta}
                     for p, o_que, so_conversa, pronta in EXEMPLOS],
    }
