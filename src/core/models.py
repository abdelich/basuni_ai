"""
Модели БД. Новые колонки добавляются в существующие таблицы автоматически при старте (см. db.async_init_db),
поэтому новые поля делаем nullable или с server_default.
"""
from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from .db import Base


# --- Старейшина: дела ---

class ElderCase(Base):
    """Дело старейшин: референдум, гражданская инициатива, законопроект, апелляция, «не установлено судом»."""
    __tablename__ = "elder_cases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_case_number = Column(Integer, nullable=True)  # «дело №N» для людей; id — внутренний
    guild_id = Column(BigInteger, nullable=False, index=True)
    case_type = Column(String(64), nullable=False)
    status = Column(String(64), nullable=False, default="open")  # open, closed (производное от stage)
    # Стадия дела (машина состояний — см. services/cases.py: STAGES, transition)
    stage = Column(String(32), nullable=True, index=True)
    stage_changed_at = Column(DateTime, nullable=True)

    author_id = Column(BigInteger, nullable=False, index=True)
    channel_id = Column(BigInteger, nullable=False)
    thread_id = Column(BigInteger, nullable=True)
    initial_content = Column(Text, nullable=True)

    meta = Column(Text, nullable=True)  # JSON

    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    # Первое решение старейшины по обращению (referendum_approved — передано в суд)
    elder_decided_at = Column(DateTime, nullable=True)
    elder_decision = Column(String(64), nullable=True)
    elder_reasoning = Column(Text, nullable=True)
    elder_already_decided = Column(Boolean, nullable=False, default=False)

    # Суд: отправка, срок, сообщение в канале суда (ответы на него = голоса по этому делу)
    sent_to_court_at = Column(DateTime, nullable=True)
    sent_to_court_content = Column(Text, nullable=True)
    court_message_id = Column(BigInteger, nullable=True)
    court_deadline_hours = Column(Integer, nullable=True)  # устаревшее; новые дела используют minutes
    court_deadline_minutes = Column(Integer, nullable=True)
    court_deadline_expired_at = Column(DateTime, nullable=True)
    deadline_escalation_at = Column(DateTime, nullable=True)  # когда последний раз запрошен голос старейшины
    last_reminder_at = Column(DateTime, nullable=True)

    # Решение суда
    court_decided_at = Column(DateTime, nullable=True)
    court_result = Column(String(32), nullable=True)  # approved | rejected | split

    # Дело возвращено старейшине (срок истёк / судьи разошлись) и его решение по возвращённому делу
    returned_to_elder_at = Column(DateTime, nullable=True)
    returned_to_elder_reason = Column(Text, nullable=True)
    returned_decision = Column(String(32), nullable=True)  # send_to_council | return_to_court | confirm_process
    returned_decided_at = Column(DateTime, nullable=True)
    returned_reasoning = Column(Text, nullable=True)
    returned_to_court_count = Column(Integer, nullable=True, server_default="0")

    # Передача в совет
    sent_to_council_at = Column(DateTime, nullable=True)


class ElderCaseCourtVote(Base):
    """Голос судьи по делу: один голос на судью на дело (повторный голос заменяет прежний до решения суда)."""
    __tablename__ = "elder_case_court_votes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    case_id = Column(Integer, nullable=False, index=True)  # ElderCase.id
    guild_id = Column(BigInteger, nullable=False, index=True)
    judge_id = Column(BigInteger, nullable=False, index=True)  # Discord user id судьи (человек или ИИ-судья)
    vote = Column(String(16), nullable=False)  # yes | no
    message_id = Column(BigInteger, nullable=True)
    voted_at = Column(DateTime, nullable=True)
    source = Column(String(16), nullable=True)  # human | ai | elder (старейшина вместо отсутствующего судьи)
    reasoning = Column(Text, nullable=True)

    __table_args__ = (UniqueConstraint("case_id", "judge_id", name="uq_elder_case_judge"),)


class CaseEvent(Base):
    """Журнал дела: каждая смена стадии и значимое событие (история дела для граждан и апелляций)."""
    __tablename__ = "case_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    case_id = Column(Integer, nullable=False, index=True)  # ElderCase.id
    at = Column(DateTime, nullable=False)
    event = Column(String(64), nullable=False)
    stage_from = Column(String(32), nullable=True)
    stage_to = Column(String(32), nullable=True)
    actor_id = Column(BigInteger, nullable=True)
    actor_kind = Column(String(16), nullable=True)  # citizen | elder | judge | ai_judge | council | system
    details = Column(Text, nullable=True)


class CaseAppeal(Base):
    """Апелляция по процедуре суда (ст. IV): одна на дело."""
    __tablename__ = "case_appeals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    case_id = Column(Integer, nullable=False, index=True)  # ElderCase.id
    appellant_id = Column(BigInteger, nullable=False)
    grounds = Column(Text, nullable=False)
    filed_at = Column(DateTime, nullable=False)
    decision = Column(String(32), nullable=True)  # confirm_process | return_to_court | send_to_council
    reasoning = Column(Text, nullable=True)
    decided_at = Column(DateTime, nullable=True)
    decision_requested_at = Column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("case_id", name="uq_case_appeal_case"),)


class Precedent(Base):
    """Судебный прецедент (статья в канале прецедентов), опубликованный по решению суда."""
    __tablename__ = "precedents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    number = Column(Integer, nullable=False)  # номер статьи (общая нумерация канала)
    kind = Column(String(16), nullable=True)  # law — статья закона; decision — запись решения суда
    case_id = Column(Integer, nullable=False, index=True)  # ElderCase.id
    outcome = Column(String(32), nullable=True)
    message_id = Column(BigInteger, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (UniqueConstraint("guild_id", "case_id", name="uq_precedent_case"),)


class ElderCourtLog(Base):
    """Журнал надзора старейшины: события в каналах суда/совета и их легитимность."""
    __tablename__ = "elder_court_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    channel_id = Column(BigInteger, nullable=False, index=True)
    message_id = Column(BigInteger, nullable=True)
    author_id = Column(BigInteger, nullable=True)
    event_type = Column(String(64), nullable=False)
    summary = Column(Text, nullable=True)
    meta = Column(Text, nullable=True)
    legitimacy = Column(String(16), nullable=True)  # approved | rejected | NULL
    legitimacy_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())


# --- Совет: дела и голоса ---

class CouncilCase(Base):
    """Дело совета: поручение старейшин или решение суда для исполнения."""
    __tablename__ = "council_cases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    source = Column(String(32), nullable=False)  # elder | court
    source_channel_id = Column(BigInteger, nullable=False, index=True)
    source_message_id = Column(BigInteger, nullable=False, index=True)
    elder_case_id = Column(Integer, nullable=True)  # ElderCase.id, если дело пришло от старейшины
    content = Column(Text, nullable=True)
    # open → approved | rejected; approved → executing → executed | execution_failed
    status = Column(String(32), nullable=False, default="open")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    result_at = Column(DateTime, nullable=True)
    result_announced_at = Column(DateTime, nullable=True)
    execution_at = Column(DateTime, nullable=True)
    nudge_1vote_sent_at = Column(DateTime, nullable=True)
    nudge_2votes_sent_at = Column(DateTime, nullable=True)
    deadline_at = Column(DateTime, nullable=True)  # срок голосования; после него недостающие голоса подаёт старейшина
    elder_vote_requested_at = Column(DateTime, nullable=True)
    execution_requested_at = Column(DateTime, nullable=True)
    executor_role = Column(String(32), nullable=True)
    plan = Column(Text, nullable=True)  # JSON: план исполнения
    report = Column(Text, nullable=True)  # итог исполнения

    __table_args__ = (UniqueConstraint("guild_id", "source_channel_id", "source_message_id", name="uq_council_case_source"),)


class CouncilVote(Base):
    """Голос члена совета: только За или Против."""
    __tablename__ = "council_votes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    case_id = Column(Integer, nullable=False, index=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    member_index = Column(Integer, nullable=False)  # место в совете: 1, 2 или 3
    voter_kind = Column(String(16), nullable=True)  # member | elder (старейшина вместо отсутствующего члена)
    vote = Column(String(16), nullable=False)  # yes | no
    deliberation_text = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (UniqueConstraint("case_id", "member_index", name="uq_council_vote_member"),)


# --- Память переписок агентов ---

class AgentConversationMessage(Base):
    """Сообщение переписки с агентом. У ответов ассистента author_id = id того, кому отвечали."""
    __tablename__ = "agent_conversation_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    role_key = Column(String(32), nullable=False, index=True)
    channel_id = Column(BigInteger, nullable=False, index=True)
    thread_id = Column(BigInteger, nullable=True, index=True)
    case_id = Column(Integer, nullable=True, index=True)

    discord_message_id = Column(BigInteger, nullable=True)
    author_id = Column(BigInteger, nullable=True, index=True)
    author_display_name = Column(String(255), nullable=True)

    role = Column(String(16), nullable=False)  # user | assistant
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, server_default=func.now())


class AgentConversationBranch(Base):
    """Память по ветке разговора: «о чём речь», текущее дело, последняя активность."""
    __tablename__ = "agent_conversation_branches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    guild_id = Column(BigInteger, nullable=False, index=True)
    role_key = Column(String(32), nullable=False, index=True)
    channel_id = Column(BigInteger, nullable=False, index=True)
    thread_id = Column(BigInteger, nullable=True, index=True)
    author_id = Column(BigInteger, nullable=True, index=True)

    summary = Column(Text, nullable=True)
    current_case_id = Column(Integer, nullable=True)
    last_activity_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
