"""Tabelas do Agente da Bee, todas com o prefixo `bee_` e numa base própria (não entram no `create_all` do
processador: quem as cria é a migração `migrations/versions/b7e3a9c41d20_bee_agente.py`).

Nenhuma chave estrangeira para tabelas da Evo: `conversation_id`, `contact_id` e `user_id` são os ids (UUID em
texto) do CRM, lidos pela API dele. A chave e o refresh da Bee só existem cifrados (`*_cifrado`).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class BaseBee(DeclarativeBase):
    pass


class ConfiguracaoBee(BaseBee):
    """Uma linha só (id = 1)."""
    __tablename__ = "bee_configuracao"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str | None] = mapped_column(Text)
    chave_cifrada: Mapped[str | None] = mapped_column(Text)
    chave_dica: Mapped[str | None] = mapped_column(String(16))
    refresh_cifrado: Mapped[str | None] = mapped_column(Text)
    refresh_dica: Mapped[str | None] = mapped_column(String(16))
    chave_expira_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    renovada_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timeout_segundos: Mapped[int] = mapped_column(Integer, default=15)
    disjuntor_falhas: Mapped[int] = mapped_column(Integer, default=5)
    disjuntor_segundos: Mapped[int] = mapped_column(Integer, default=60)
    leituras_por_comando: Mapped[int] = mapped_column(Integer, default=3)
    leituras_com_ia: Mapped[int] = mapped_column(Integer, default=12)
    franquias_atendidas: Mapped[list] = mapped_column(JSONB, default=list)
    acoes_liberadas: Mapped[list] = mapped_column(JSONB, default=list)
    ia_api_key_id: Mapped[str | None] = mapped_column(String(64))
    ia_modelo: Mapped[str | None] = mapped_column(String(200))
    teste: Mapped[dict | None] = mapped_column(JSONB)
    atualizada_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    atualizada_por: Mapped[dict | None] = mapped_column(JSONB)

    __table_args__ = (CheckConstraint("id = 1", name="ck_bee_configuracao_uma_linha"),)


class ChamadaBee(BaseBee):
    """Toda chamada à Bee (e toda recusa do disjuntor), sem token e sem corpo. O disjuntor sai daqui."""
    __tablename__ = "bee_chamadas"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    em: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ferramenta: Mapped[str] = mapped_column(String(80))
    natureza: Mapped[str] = mapped_column(String(10))
    resultado: Mapped[str] = mapped_column(String(20))
    duracao_ms: Mapped[int | None] = mapped_column(Integer)
    autor: Mapped[dict | None] = mapped_column(JSONB)
    alvo_id: Mapped[str | None] = mapped_column(String(80))
    acao_id: Mapped[str | None] = mapped_column(String(36))
    erro: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_bee_chamadas_resultado_id", "resultado", "id"),)


class AcaoBee(BaseBee):
    __tablename__ = "bee_acoes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tipo: Mapped[str] = mapped_column(String(40))
    titulo: Mapped[str] = mapped_column(Text)
    situacao: Mapped[str] = mapped_column(String(30))
    conversation_id: Mapped[str | None] = mapped_column(String(64))
    contact_id: Mapped[str | None] = mapped_column(String(64))
    parametros: Mapped[dict] = mapped_column(JSONB, default=dict)
    resumo: Mapped[dict | None] = mapped_column(JSONB)
    estado_esperado: Mapped[dict | None] = mapped_column(JSONB)
    erro: Mapped[str | None] = mapped_column(Text)
    pedida_por: Mapped[dict] = mapped_column(JSONB)
    pedida_em: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decidida_por: Mapped[dict | None] = mapped_column(JSONB)
    decidida_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    executada_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    chave_idempotencia: Mapped[str | None] = mapped_column(String(200))
    resposta_confirmacao: Mapped[dict | None] = mapped_column(JSONB)
    atualizada_em: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_bee_acoes_conversa", "conversation_id", "pedida_em"),)


class SessaoAgente(BaseBee):
    __tablename__ = "bee_agente_sessoes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64))
    conversation_id: Mapped[str | None] = mapped_column(String(64))
    contact_id: Mapped[str | None] = mapped_column(String(64))
    contato_nome: Mapped[str | None] = mapped_column(Text)
    titulo: Mapped[str] = mapped_column(Text)
    criada_em: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    atualizada_em: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    perguntas: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (Index("ix_bee_agente_sessoes_pessoa", "user_id", "atualizada_em"),)


class PerguntaAgente(BaseBee):
    __tablename__ = "bee_agente_perguntas"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    sessao_id: Mapped[str] = mapped_column(String(36), ForeignKey("bee_agente_sessoes.id", ondelete="CASCADE"))
    texto: Mapped[str] = mapped_column(Text)               # já mascarado
    conversation_id: Mapped[str | None] = mapped_column(String(64))
    contact_id: Mapped[str | None] = mapped_column(String(64))
    contato_nome: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[str] = mapped_column(String(64))
    pedida_por: Mapped[dict] = mapped_column(JSONB)
    pedida_em: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    entendimento: Mapped[str] = mapped_column(String(10))
    situacao: Mapped[str] = mapped_column(String(20))
    resposta: Mapped[str] = mapped_column(Text)
    blocos: Mapped[list] = mapped_column(JSONB, default=list)
    sugestoes: Mapped[list] = mapped_column(JSONB, default=list)
    acao_id: Mapped[str | None] = mapped_column(String(36))
    enriquecimento: Mapped[dict | None] = mapped_column(JSONB)
    referencia: Mapped[dict | None] = mapped_column(JSONB)   # {alvo, id_bee} do último cartão (pedido em foco)
    leituras_bee: Mapped[int] = mapped_column(Integer, default=0)
    duracao_ms: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (
        Index("ix_bee_agente_perguntas_sessao", "sessao_id", "pedida_em"),
        Index("ix_bee_agente_perguntas_conversa", "conversation_id", "pedida_em"),
    )


TABELAS: list[Any] = [ConfiguracaoBee.__table__, ChamadaBee.__table__, AcaoBee.__table__,
                      SessaoAgente.__table__, PerguntaAgente.__table__]
