"""PostgreSQL-backed briefings storage, read API, and generation.

Runtime SQL uses psycopg %s parameter style. No SQLite fallback.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, cast

from langchain_core.messages import convert_to_messages
from langchain_core.prompt_values import ChatPromptValue
from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from typing_extensions import TypedDict

from news_dashboard import briefing_agent
from news_dashboard.article_visibility import visible_article_sql
from news_dashboard.db import connect, row_to_dict
from news_dashboard.reading_list import service as reading_list_service

CANDIDATE_LIMIT = 40
DEFAULT_BRIEFING_MODEL = "gpt-4o-mini"
IDEMPOTENCY_WINDOW_MINUTES = 10
CURRENT_DAY_SCOPE = "current_day"

# Generation retries: transient upstream failures (gateway hiccup, rate limit,
# a flaky JSON response) often clear on a quick second attempt, so retry the AI
# call a few times with a short, growing backoff before persisting a failed row.
BRIEFING_MAX_ATTEMPTS = 3
BRIEFING_RETRY_BASE_DELAY_SECONDS = 0.5

# Local fallback for the briefing system prompt. The live prompt is managed in
# Langfuse (name "briefing-system", label "production"); this string is used
# verbatim when Langfuse is disabled or unreachable.
_BRIEFING_SYSTEM_PROMPT = (
    "You are a briefing editor. Given a list of news articles (each with a numeric ID), "
    "produce a JSON object with these exact keys:\n"
    "  title     — short, punchy headline for the briefing (max 10 words)\n"
    "  summary   — 1-2 sentence overview of the day's themes\n"
    "  sections  — array of section objects, each with:\n"
    "                title     — section heading\n"
    "                body      — 2-4 sentence narrative\n"
    "                citations — array of integer article IDs cited in body\n"
    "  worth_opening — flat array of integer article IDs most worth reading in full\n"
    "Only use IDs from the provided list. Return valid JSON only, no markdown wrapper."
)

logger = logging.getLogger(__name__)

# ── Error types ───────────────────────────────────────────────────────────────


class BriefingAINotConfiguredError(RuntimeError):
    """Raised when OPENAI_API_KEY is absent and generation is attempted."""


class BriefingGenerationError(RuntimeError):
    """Raised when the AI returns a structurally invalid or unparseable briefing."""


class BriefingNotFoundError(KeyError):
    """Raised when a requested briefing does not exist for the current user."""


# ── Type alias for the injectable AI function ─────────────────────────────────

AiFn = Callable[[list[dict[str, Any]], str], dict[str, Any]]


class BriefingState(TypedDict, total=False):
    """Mutable values passed between the five briefing graph stages."""

    candidates: list[dict[str, Any]]
    candidate_ids: set[int]
    raw_content: dict[str, Any]
    content: dict[str, Any]
    result: dict[str, Any]
    trace_id: str | None


BriefingNode = Callable[[BriefingState], BriefingState]


def _compile_briefing_graph(
    nodes: Mapping[str, BriefingNode],
) -> CompiledStateGraph[  # pyrefly: ignore[bad-specialization]  # pyrefly lacks LangGraph TypedDict support
    BriefingState, None, BriefingState, BriefingState  # ty: ignore[invalid-type-arguments]  # ty lacks LangGraph TypedDict support
]:
    """Compile the fixed five-stage briefing topology without a checkpointer."""
    # pyrefly: ignore[bad-specialization]  # pyrefly lacks LangGraph TypedDict support
    graph = StateGraph(BriefingState)  # ty: ignore[invalid-argument-type]  # ty lacks TypedDict support here
    for stage in briefing_agent.STAGE_ORDER:
        # pyrefly: ignore[no-matching-overload]  # upstream LangGraph typing mismatch
        graph.add_node(  # ty: ignore[no-matching-overload]  # upstream LangGraph typing mismatch
            stage,
            RunnableLambda(nodes[stage]),
            input_schema=BriefingState,
        )
    graph.add_edge(START, briefing_agent.STAGE_CANDIDATE_SELECTION)
    graph.add_conditional_edges(
        briefing_agent.STAGE_CANDIDATE_SELECTION,
        lambda state: "continue" if state["candidates"] else "done",
        {"continue": briefing_agent.STAGE_THEME_CLUSTERING, "done": END},
    )
    graph.add_edge(briefing_agent.STAGE_THEME_CLUSTERING, briefing_agent.STAGE_DRAFTING)
    graph.add_edge(briefing_agent.STAGE_DRAFTING, briefing_agent.STAGE_CITATION_VERIFICATION)
    graph.add_edge(briefing_agent.STAGE_CITATION_VERIFICATION, briefing_agent.STAGE_ASSEMBLY)
    graph.add_edge(briefing_agent.STAGE_ASSEMBLY, END)
    return graph.compile()


# ── SQL constants ─────────────────────────────────────────────────────────────

_CITED_ARTICLES_SQL = """
    SELECT
        a.id,
        a.title,
        a.url,
        a.canonical_url,
        a.source_name,
        a.category,
        a.kind,
        a.published_at,
        a.summary,
        a.importance_score,
        ba.section_index,
        ba.citation_index
    FROM briefing_articles ba
    JOIN articles a ON a.id = ba.article_id
    WHERE ba.briefing_id = %s
    ORDER BY ba.section_index NULLS LAST, ba.citation_index NULLS LAST, a.id
"""

_CITED_ARTICLES_SQL_USER = f"""
    SELECT
        a.id,
        a.title,
        a.url,
        a.canonical_url,
        a.source_name,
        a.category,
        a.kind,
        a.published_at,
        a.summary,
        a.importance_score,
        ba.section_index,
        ba.citation_index
    FROM briefing_articles ba
    JOIN articles a ON a.id = ba.article_id
    JOIN sources a_src ON a_src.slug = a.source_slug
    LEFT JOIN user_sources a_us
      ON a_us.source_slug = a.source_slug AND a_us.user_id = %s
    WHERE ba.briefing_id = %s
      AND ({visible_article_sql("a")})
      AND a_src.enabled IS TRUE
      AND a_src.deleted_at IS NULL
    ORDER BY ba.section_index NULLS LAST, ba.citation_index NULLS LAST, a.id
"""

_CANDIDATES_SQL = """
    SELECT id, title, url, source_name, category, summary, importance_score, discovered_at
    FROM articles
    WHERE discovered_at >= %s
      AND discovered_at < %s
      AND (canonical_id IS NULL OR state != 'archived')
    ORDER BY importance_score DESC NULLS LAST, discovered_at DESC
    LIMIT %s
"""

_CANDIDATES_SQL_USER = """
    SELECT a.id, a.title, a.url, a.source_name, a.category,
           a.summary, a.importance_score, a.discovered_at
    FROM articles a
    LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
    LEFT JOIN sources src ON src.slug = a.source_slug
    LEFT JOIN user_sources us_src ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
    WHERE a.discovered_at >= %s
      AND a.discovered_at < %s
      AND (a.canonical_id IS NULL OR a.state != 'archived')
      AND (
        (src.owner_user_id IS NULL AND COALESCE(us_src.enabled, TRUE) IS TRUE)
        OR src.owner_user_id = %s
      )
    ORDER BY a.importance_score DESC NULLS LAST, a.discovered_at DESC
    LIMIT %s
"""


# ── Internal helpers ──────────────────────────────────────────────────────────


def _fetch_cited_articles(
    conn: Any, briefing_id: int, user_id: int | None = None
) -> list[dict[str, Any]]:
    if user_id is None:
        rows = conn.execute(_CITED_ARTICLES_SQL, (briefing_id,)).fetchall()
    else:
        rows = conn.execute(
            _CITED_ARTICLES_SQL_USER,
            (user_id, briefing_id, user_id),
        ).fetchall()
    return [row_to_dict(row) for row in rows]


def _coerce_content(value: Any) -> Any:
    """Normalise content from JSONB rows and tolerate older string payloads."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
    return value


def _filter_content_citations(value: Any, visible_ids: set[int]) -> Any:
    """Return a copy whose citation collections contain only visible article IDs."""
    content = _coerce_content(value)
    if not isinstance(content, Mapping):
        return content

    filtered = cast("dict[str, Any]", deepcopy(dict(content)))
    sections = filtered.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if not isinstance(section, dict):
                continue
            citations = section.get("citations")
            if isinstance(citations, list):
                section["citations"] = [
                    citation for citation in citations if citation in visible_ids
                ]

    worth_opening = filtered.get("worth_opening")
    if isinstance(worth_opening, list):
        filtered["worth_opening"] = [
            article_id for article_id in worth_opening if article_id in visible_ids
        ]
    return filtered


def _get_since_at(
    database_url: str | None = None,
    user_id: int | None = None,
) -> datetime:
    """Return the previous briefing's until_at for this user, or now() - 24h if none exists."""
    with connect(database_url=database_url) as conn:
        if user_id is not None:
            row = conn.execute(
                """
                SELECT until_at FROM briefings
                WHERE status = 'complete' AND until_at IS NOT NULL AND user_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT until_at FROM briefings
                WHERE status = 'complete' AND until_at IS NOT NULL AND user_id IS NULL
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
            ).fetchone()
    if row is not None:
        val = row_to_dict(row)["until_at"]
        if val is not None:
            # psycopg returns TIMESTAMPTZ as an aware datetime; normalise just in case
            if isinstance(val, datetime):
                return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
            # fallback: parse ISO string
            return datetime.fromisoformat(str(val))
    return datetime.now(timezone.utc) - timedelta(hours=24)


def _current_day_since_at(until_at: datetime) -> datetime:
    """Return the current-day briefing lower bound using the app's rolling 24-hour convention."""
    return until_at - timedelta(hours=24)


def _briefing_ai_config() -> tuple[str, str | None]:
    """Resolve the (api_key, base_url) for briefing generation via the free LLM gateway."""
    from news_dashboard.ai_client import free_llm_config

    api_key, base_url = free_llm_config()
    if not api_key:
        msg = (
            "Briefing generation requires an API key. Set FREE_LLM_API_KEY "
            "(or OPENAI_API_KEY) in the app environment."
        )
        raise BriefingAINotConfiguredError(msg)
    return api_key, base_url


def _call_openai(
    candidates: list[dict[str, Any]],
    model: str,
    *,
    user_id: int | None = None,
    focus_prompt: str | None = None,
) -> dict[str, Any]:
    """Call an OpenAI-compatible API to generate structured briefing JSON."""

    api_key, base_url = _briefing_ai_config()

    article_lines = []
    for a in candidates:
        snippet = (a.get("summary") or "")[:200]
        article_lines.append(
            f"[{a['id']}] {a['title']} "
            f"({a.get('source_name', '')} / {a.get('category', '')})\n  {snippet}"
        )

    from langchain_core.prompts import ChatPromptTemplate
    from langfuse import propagate_attributes
    from openai import OpenAIError  # lazy import — optional dep at import time

    from news_dashboard.ai_client import (
        get_chat_model,
        get_prompt,
        langfuse_enabled,
        observe,
        response_text,
    )
    from news_dashboard.ai_memory.service import format_memories_for_prompt

    prompt = get_prompt("briefing-system", fallback=_BRIEFING_SYSTEM_PROMPT)
    system = prompt.text
    memory_text = format_memories_for_prompt(user_id)
    if memory_text:
        system += f"\n\n{memory_text}"
    if focus_prompt:
        system += (
            f"\n\nFocus the briefing on the following user-directed topic/style: {focus_prompt}"
        )
    user = "Articles:\n\n" + "\n\n".join(article_lines)

    chat_model = get_chat_model(
        api_key=api_key,
        base_url=base_url,
        model=model,
        max_tokens=2048,
        response_format={"type": "json_object"},
    )
    template = ChatPromptTemplate.from_messages([("system", "{system}"), ("human", "{articles}")])
    callbacks: list[Any] = []
    if langfuse_enabled():
        from langfuse.langchain import CallbackHandler

        callbacks.append(CallbackHandler())
    # Grouped under one Langfuse trace so its id can carry user thumbs feedback
    # (see the ``ai_feedback`` module) even though this helper only returns JSON.
    with observe("briefing-generation", input={"model": model}) as trace:
        try:
            with propagate_attributes(
                user_id=str(user_id) if user_id is not None else None,
                tags=["briefing"],
                trace_name="briefing-generation",
                prompt=prompt.langfuse_prompt,
            ):
                response = (template | chat_model).invoke(
                    {"system": system, "articles": user},
                    config={"callbacks": callbacks, "metadata": {"max_tokens": 2048}},
                )
        except OpenAIError as exc:
            # Connection refused, auth failure, or the model/gateway rejecting the
            # request (e.g. an endpoint that does not support JSON response_format).
            # Surface the upstream reason instead of an opaque 500.
            endpoint = base_url or "the default OpenAI endpoint"
            msg = f"Briefing AI request to {endpoint} failed: {exc}"
            raise BriefingGenerationError(msg) from exc
        from news_dashboard.ai_client import strip_markdown_fence

        text = strip_markdown_fence(response_text(response) or "{}")
        try:
            parsed: dict[str, Any] = json.loads(text)
        except json.JSONDecodeError as exc:
            msg = f"AI returned invalid JSON: {exc}"
            raise BriefingGenerationError(msg) from exc
        trace.update_output(parsed)
    parsed["_trace_id"] = trace.trace_id
    return parsed


def _validate_content(raw: dict[str, Any], candidate_ids: set[int]) -> dict[str, Any]:
    """Validate structure and strip citations that reference unknown article IDs.

    Thin backward-compatible wrapper around the citation-verification stage in
    ``briefing_agent`` (kept as its own module so it can be unit tested, and
    reused, without a network-calling AI client).
    """
    try:
        content, _unsupported_sections = briefing_agent.verify_citations(raw, candidate_ids)
    except (ValueError, TypeError) as exc:
        raise BriefingGenerationError(str(exc)) from exc
    return content


_READING_LIST_FIELDS = ("id", "url", "title", "site_name", "image_url")


def _reading_list_section(
    user_id: int | None,
    database_url: str | None = None,
) -> list[dict[str, Any]]:
    """Return the opted-in "saved for later" items for a briefing, or [] if disabled.

    Marking an item done stays a manual, separate action — surfacing it here
    never mutates reading_list_items.status.
    """
    if user_id is None:
        return []
    with connect(database_url=database_url) as conn:
        row = conn.execute(
            "SELECT briefing_include_reading_list, briefing_reading_list_limit"
            " FROM users WHERE id = %s",
            (user_id,),
        ).fetchone()
    if row is None or not row["briefing_include_reading_list"]:
        return []
    limit = int(row["briefing_reading_list_limit"] or 0)
    if limit <= 0:
        return []
    items = reading_list_service.list_items(user_id, status="unread", database_url=database_url)
    return [{field: item.get(field) for field in _READING_LIST_FIELDS} for item in items[:limit]]


def _save_briefing(  # noqa: PLR0913, PLR0917
    since_at: datetime,
    until_at: datetime,
    content: dict[str, Any],
    candidate_ids: set[int],
    model: str,
    database_url: str | None = None,
    user_id: int | None = None,
    focus_prompt: str | None = None,
    reading_list_items: list[dict[str, Any]] | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Insert briefing + article links; return the full briefing dict."""
    title = content.get("title") or ""
    summary = content.get("summary") or ""
    content_blob = {
        "sections": content.get("sections", []),
        "worth_opening": content.get("worth_opening", []),
    }
    if reading_list_items:
        content_blob["reading_list"] = reading_list_items

    with connect(database_url=database_url) as conn:
        row = conn.execute(
            """
            INSERT INTO briefings(
                scope, since_at, until_at, status,
                title, summary, content, model, user_id, focus_prompt, trace_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                CURRENT_DAY_SCOPE,
                since_at,
                until_at,
                "complete",
                title,
                summary,
                json.dumps(content_blob),
                model,
                user_id,
                focus_prompt,
                trace_id,
            ),
        ).fetchone()
        if row is None:
            msg = "INSERT INTO briefings returned no row"
            raise BriefingGenerationError(msg)
        briefing_id = int(row_to_dict(row)["id"])

        cited_ids: set[int] = set()
        for s_idx, section in enumerate(content.get("sections", [])):
            for c_idx, article_id in enumerate(section.get("citations", [])):
                aid = int(article_id)
                if aid in candidate_ids:
                    conn.execute(
                        """
                        INSERT INTO briefing_articles(
                            briefing_id, article_id, section_index, citation_index
                        )
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        """,
                        (briefing_id, aid, s_idx, c_idx),
                    )
                    cited_ids.add(aid)

        for article_id in content.get("worth_opening", []):
            aid = int(article_id)
            if aid in candidate_ids and aid not in cited_ids:
                conn.execute(
                    """
                    INSERT INTO briefing_articles(briefing_id, article_id)
                    VALUES (%s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (briefing_id, aid),
                )

    result = get_briefing(briefing_id, database_url=database_url, user_id=user_id)
    if result is None:
        msg = f"Could not re-read briefing {briefing_id} after insert"
        raise BriefingGenerationError(msg)
    return result


def _find_recent_briefing(
    window_minutes: int,
    database_url: str | None = None,
    user_id: int | None = None,
    focus_prompt: str | None = None,
) -> dict[str, Any] | None:
    """Return the most recent complete briefing if created within window_minutes, else None."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=window_minutes)
    with connect(database_url=database_url) as conn:
        if user_id is not None:
            row = conn.execute(
                """
                SELECT id FROM briefings
                WHERE status = 'complete' AND created_at >= %s AND user_id = %s
                  AND focus_prompt IS NOT DISTINCT FROM %s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (cutoff, user_id, focus_prompt),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id FROM briefings
                WHERE status = 'complete' AND created_at >= %s AND user_id IS NULL
                  AND focus_prompt IS NOT DISTINCT FROM %s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (cutoff, focus_prompt),
            ).fetchone()
    if row is None:
        return None
    return get_briefing(int(row_to_dict(row)["id"]), database_url=database_url, user_id=user_id)


def _save_failed_briefing(
    since_at: datetime,
    until_at: datetime,
    exc: Exception,
    model: str,
    database_url: str | None = None,
    user_id: int | None = None,
    focus_prompt: str | None = None,
) -> None:
    """Persist a failed-status row for observability; DB errors are swallowed."""
    try:
        with connect(database_url=database_url) as conn:
            conn.execute(
                """
                INSERT INTO briefings(
                    scope, since_at, until_at, status, model, error, user_id, focus_prompt
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    CURRENT_DAY_SCOPE,
                    since_at,
                    until_at,
                    "failed",
                    model,
                    str(exc),
                    user_id,
                    focus_prompt,
                ),
            )
    except Exception:
        logger.exception("Failed to persist failed-briefing row — original error follows")


# ── Public API ────────────────────────────────────────────────────────────────


def select_candidates(
    since_at: datetime,
    until_at: datetime | None = None,
    database_url: str | None = None,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    """Return up to CANDIDATE_LIMIT current-day articles discovered within the window.

    Workflow state is intentionally ignored so generated reports can include news
    the user has already opened, starred, postponed, skipped, or marked done.
    When user_id is provided, source subscriptions still scope the article pool.
    """
    resolved_until_at = until_at if until_at is not None else datetime.now(timezone.utc)
    with connect(database_url=database_url) as conn:
        if user_id is not None:
            rows = conn.execute(
                _CANDIDATES_SQL_USER,
                (user_id, user_id, since_at, resolved_until_at, user_id, CANDIDATE_LIMIT),
            ).fetchall()
        else:
            rows = conn.execute(
                _CANDIDATES_SQL, (since_at, resolved_until_at, CANDIDATE_LIMIT)
            ).fetchall()
        return [row_to_dict(r) for r in rows]


def _keyword_score(article: dict[str, Any], keywords: list[str]) -> float:
    if not keywords:
        return 0.0
    title = (article.get("title") or "").lower()
    category = (article.get("category") or "").lower()
    summary = (article.get("summary") or "").lower()

    score = 0.0
    for kw in keywords:
        if kw in title:
            score += 10.0
        if kw in category:
            score += 5.0
        if kw in summary:
            score += 2.0
    return score


def generate_briefing(  # noqa: PLR0913, PLR0915
    database_url: str | None = None,
    *,
    model: str | None = None,
    ai_fn: AiFn | None = None,
    idempotency_window_minutes: int = IDEMPOTENCY_WINDOW_MINUTES,
    user_id: int | None = None,
    max_attempts: int = BRIEFING_MAX_ATTEMPTS,
    retry_base_delay_seconds: float = BRIEFING_RETRY_BASE_DELAY_SECONDS,
    focus_prompt: str | None = None,
    langfuse_session_id: str | None = None,
    langfuse_tags: list[str] | None = None,
) -> dict[str, Any]:
    """Generate and persist a briefing from eligible Today articles.

    If a complete briefing already exists within ``idempotency_window_minutes``,
    return it immediately without calling the AI again.

    The AI call is retried up to ``max_attempts`` times on transient
    ``BriefingGenerationError`` failures, waiting ``retry_base_delay_seconds``
    after the first failure and doubling the delay on each subsequent retry
    (short exponential backoff). A missing-API-key error is never retried, and
    a failed-status row is persisted only once, after the final attempt fails.

    Returns the saved briefing dict on success, or ``{"status": "no_candidates"}``
    when no eligible articles are found.

    Raises:
        BriefingAINotConfiguredError: FREE_LLM_API_KEY (or OPENAI_API_KEY) is not set.
        BriefingGenerationError: AI returned an invalid or unparseable response
            on every attempt.
    """
    recent = _find_recent_briefing(
        idempotency_window_minutes, database_url, user_id=user_id, focus_prompt=focus_prompt
    )
    if recent is not None:
        return recent

    from news_dashboard.ai_client import resolve_chat_model

    _env_model = resolve_chat_model(
        os.getenv("OPENAI_BRIEFING_MODEL"), default=DEFAULT_BRIEFING_MODEL
    )
    resolved_model = model if model is not None else _env_model
    until_at = datetime.now(timezone.utc)
    since_at = _current_day_since_at(until_at)

    run_id = briefing_agent.start_run(database_url, user_id)
    stage_ordinal = {stage: i for i, stage in enumerate(briefing_agent.STAGE_ORDER)}

    def _record(stage: str, status: str, **kwargs: Any) -> None:
        briefing_agent.record_step(
            database_url, run_id, stage, stage_ordinal[stage], status=status, **kwargs
        )

    def _fail_run(stage: str, exc: Exception) -> None:
        briefing_agent.finish_run(
            database_url, run_id, status="failed", failed_stage=stage, error=str(exc)
        )

    keywords = []
    if focus_prompt:
        cleaned = "".join(c if c.isalnum() else " " for c in focus_prompt.lower())
        keywords = [w for w in cleaned.split() if len(w) >= 3]

    call_ai: AiFn = (
        ai_fn
        if ai_fn is not None
        else partial(_call_openai, user_id=user_id, focus_prompt=focus_prompt)
    )

    def candidate_selection(_state: BriefingState) -> BriefingState:
        t0 = time.monotonic()
        candidates = select_candidates(
            since_at, until_at=until_at, database_url=database_url, user_id=user_id
        )
        _record(
            briefing_agent.STAGE_CANDIDATE_SELECTION,
            "complete",
            latency_ms=int((time.monotonic() - t0) * 1000),
        )
        if not candidates:
            briefing_agent.finish_run(database_url, run_id, status="complete")
        elif keywords:
            candidates = sorted(
                candidates,
                key=lambda article: (
                    _keyword_score(article, keywords),
                    -float(article["importance_score"])
                    if article.get("importance_score") is not None
                    else -50.0,
                ),
                reverse=True,
            )
        return {"candidates": candidates}

    def theme_clustering(state: BriefingState) -> BriefingState:
        t0 = time.monotonic()
        candidates = briefing_agent.flatten_themes(
            briefing_agent.cluster_themes(state["candidates"])
        )
        _record(
            briefing_agent.STAGE_THEME_CLUSTERING,
            "complete",
            latency_ms=int((time.monotonic() - t0) * 1000),
        )
        return {"candidates": candidates, "candidate_ids": {int(a["id"]) for a in candidates}}

    def drafting(state: BriefingState) -> BriefingState:
        attempts = max(1, max_attempts)
        t0 = time.monotonic()
        for attempt in range(1, attempts + 1):
            try:
                raw_content = call_ai(state["candidates"], resolved_model)
                _record(
                    briefing_agent.STAGE_DRAFTING,
                    "complete",
                    model=resolved_model,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
                return {
                    "raw_content": raw_content,
                    "trace_id": raw_content.pop("_trace_id", None),
                }
            except (BriefingAINotConfiguredError, BriefingGenerationError) as exc:
                terminal = isinstance(exc, BriefingAINotConfiguredError) or attempt >= attempts
                if terminal:
                    _record(
                        briefing_agent.STAGE_DRAFTING,
                        "failed",
                        model=resolved_model,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        error=str(exc),
                    )
                    _fail_run(briefing_agent.STAGE_DRAFTING, exc)
                    _save_failed_briefing(
                        since_at,
                        until_at,
                        exc,
                        resolved_model,
                        database_url,
                        user_id=user_id,
                        focus_prompt=focus_prompt,
                    )
                    raise
                delay = retry_base_delay_seconds * (2 ** (attempt - 1))
                logger.warning(
                    "Briefing generation attempt %d/%d failed (%s); retrying in %.2fs",
                    attempt,
                    attempts,
                    exc,
                    delay,
                )
                if delay > 0:
                    time.sleep(delay)
        msg = "Briefing generation produced no content"
        raise BriefingGenerationError(msg)

    def citation_verification(state: BriefingState) -> BriefingState:
        try:
            content = _validate_content(state["raw_content"], state["candidate_ids"])
        except BriefingGenerationError as exc:
            _record(briefing_agent.STAGE_CITATION_VERIFICATION, "failed", error=str(exc))
            _fail_run(briefing_agent.STAGE_CITATION_VERIFICATION, exc)
            _save_failed_briefing(
                since_at,
                until_at,
                exc,
                resolved_model,
                database_url,
                user_id=user_id,
                focus_prompt=focus_prompt,
            )
            raise
        _record(briefing_agent.STAGE_CITATION_VERIFICATION, "complete")
        return {"content": content}

    def assembly(state: BriefingState) -> BriefingState:
        try:
            result = _save_briefing(
                since_at,
                until_at,
                state["content"],
                state["candidate_ids"],
                resolved_model,
                database_url,
                user_id=user_id,
                focus_prompt=focus_prompt,
                reading_list_items=_reading_list_section(user_id, database_url=database_url),
                trace_id=state.get("trace_id"),
            )
        except Exception as exc:
            _record(briefing_agent.STAGE_ASSEMBLY, "failed", error=str(exc))
            _fail_run(briefing_agent.STAGE_ASSEMBLY, exc)
            raise
        _record(briefing_agent.STAGE_ASSEMBLY, "complete")
        briefing_agent.finish_run(
            database_url, run_id, status="complete", briefing_id=int(result["id"])
        )
        return {"result": result}

    compiled = _compile_briefing_graph(
        {
            briefing_agent.STAGE_CANDIDATE_SELECTION: candidate_selection,
            briefing_agent.STAGE_THEME_CLUSTERING: theme_clustering,
            briefing_agent.STAGE_DRAFTING: drafting,
            briefing_agent.STAGE_CITATION_VERIFICATION: citation_verification,
            briefing_agent.STAGE_ASSEMBLY: assembly,
        }
    )

    from langfuse import propagate_attributes

    from news_dashboard.ai_client import langfuse_enabled

    callbacks: list[Any] = []
    if langfuse_enabled():
        from langfuse.langchain import CallbackHandler

        callbacks.append(CallbackHandler())
    with propagate_attributes(
        user_id=str(user_id) if user_id is not None else None,
        session_id=(
            langfuse_session_id if langfuse_session_id is not None else f"briefing-run:{run_id}"
        ),
        tags=langfuse_tags if langfuse_tags is not None else ["briefing"],
        trace_name="briefing-generation",
    ):
        final_state = compiled.invoke(
            BriefingState(),
            config={"callbacks": callbacks},
        )
    return cast("dict[str, Any]", final_state.get("result", {"status": "no_candidates"}))


def get_latest_briefing(
    db_path: Path | str | None = None,
    database_url: str | None = None,
    user_id: int | None = None,
) -> dict[str, Any] | None:
    """Return the most recent briefing with cited articles, or None if none exist."""
    with connect(db_path, database_url) as conn:
        if user_id is not None:
            row = conn.execute(
                """
                SELECT id, created_at, scope, since_at, until_at, status,
                       title, summary, content, model, error, script, focus_prompt
                FROM briefings
                WHERE user_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                (user_id, 1),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id, created_at, scope, since_at, until_at, status,
                       title, summary, content, model, error, script, focus_prompt
                FROM briefings
                WHERE user_id IS NULL
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                (1,),
            ).fetchone()
        if row is None:
            return None
        briefing = row_to_dict(row)
        articles = _fetch_cited_articles(conn, briefing["id"], user_id)
        visible_ids = {int(article["id"]) for article in articles}
        briefing["content"] = _filter_content_citations(briefing.get("content"), visible_ids)
        briefing["script"] = _coerce_content(briefing.get("script"))
        briefing["articles"] = articles
        return briefing


def list_briefings(
    limit: int = 50,
    offset: int = 0,
    db_path: Path | str | None = None,
    database_url: str | None = None,
    user_id: int | None = None,
    *,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Return briefing history (no content blob, no articles)."""
    with connect(db_path, database_url) as conn:
        if user_id is not None:
            rows = conn.execute(
                """
                SELECT id, created_at, scope, since_at, until_at, status,
                       title, summary, model, error, focus_prompt
                FROM briefings
                WHERE user_id = %s AND (%s::text IS NULL OR status = %s)
                ORDER BY created_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                (user_id, status, status, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, created_at, scope, since_at, until_at, status,
                       title, summary, model, error, focus_prompt
                FROM briefings
                WHERE user_id IS NULL AND (%s::text IS NULL OR status = %s)
                ORDER BY created_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                (status, status, limit, offset),
            ).fetchall()
        return [row_to_dict(r) for r in rows]


def get_briefing(
    briefing_id: int,
    db_path: Path | str | None = None,
    database_url: str | None = None,
    user_id: int | None = None,
    *,
    status: str | None = None,
) -> dict[str, Any] | None:
    """Return one briefing with full content and cited article metadata."""
    with connect(db_path, database_url) as conn:
        if user_id is not None:
            row = conn.execute(
                """
                SELECT id, created_at, scope, since_at, until_at, status,
                       title, summary, content, model, error, script, focus_prompt
                FROM briefings
                WHERE id = %s AND user_id = %s AND (%s::text IS NULL OR status = %s)
                """,
                (briefing_id, user_id, status, status),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id, created_at, scope, since_at, until_at, status,
                       title, summary, content, model, error, script, focus_prompt
                FROM briefings
                WHERE id = %s AND user_id IS NULL AND (%s::text IS NULL OR status = %s)
                """,
                (briefing_id, status, status),
            ).fetchone()
        if row is None:
            return None
        briefing = row_to_dict(row)
        articles = _fetch_cited_articles(conn, briefing["id"], user_id)
        visible_ids = {int(article["id"]) for article in articles}
        briefing["content"] = _filter_content_citations(briefing.get("content"), visible_ids)
        briefing["script"] = _coerce_content(briefing.get("script"))
        briefing["articles"] = articles
        return briefing


def update_briefing_script(
    briefing_id: int,
    script: list[dict[str, str]],
    database_url: str | None = None,
) -> None:
    """Update the script JSONB column for the given briefing."""
    with connect(database_url=database_url) as conn:
        conn.execute(
            "UPDATE briefings SET script = %s::jsonb WHERE id = %s",
            (json.dumps(script), briefing_id),
        )


def list_briefings_with_script(
    user_id: int,
    limit: int = 50,
    db_path: Path | str | None = None,
    database_url: str | None = None,
) -> list[dict[str, Any]]:
    """Return the user's most recent briefings that already have a podcast script.

    Used by the podcast RSS feed: only briefings a user has already generated a
    script for are eligible episodes, so serving the feed never triggers new
    (costly) AI script generation.
    """
    with connect(db_path, database_url) as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, title, summary, script
            FROM briefings
            WHERE user_id = %s AND script IS NOT NULL
            ORDER BY created_at DESC, id DESC
            LIMIT %s
            """,
            (user_id, limit),
        ).fetchall()
        briefings = [row_to_dict(r) for r in rows]
        for briefing in briefings:
            briefing["script"] = _coerce_content(briefing.get("script"))
        return briefings


_CHAT_SYSTEM_PROMPT = """\
You are the Briefing Q&A Assistant. Your job is to answer follow-up questions \
about the daily briefing provided below. Ground every answer in the briefing \
summary and the full article texts supplied. If information is not present in \
the provided context, say so clearly rather than guessing.

--- BRIEFING ---
{briefing_context}

--- CITED ARTICLES ---
{articles_context}
"""


def chat_with_briefing(
    briefing_id: int,
    message: str,
    history: list[dict[str, str]],
    *,
    user_id: int | None = None,
    database_url: str | None = None,
) -> str:
    """Answer a follow-up question grounded in the cited articles of a briefing."""
    from news_dashboard.ai_client import resolve_chat_model

    api_key, base_url = _briefing_ai_config()
    model = resolve_chat_model(os.getenv("OPENAI_BRIEFING_MODEL"), default=DEFAULT_BRIEFING_MODEL)

    briefing = get_briefing(briefing_id, database_url=database_url, user_id=user_id)
    if briefing is None:
        msg = f"briefing {briefing_id} not found"
        raise BriefingNotFoundError(msg)

    briefing_context = f"Title: {briefing.get('title', '')}\nSummary: {briefing.get('summary', '')}"

    articles = briefing.get("articles") or []
    if articles:
        article_parts: list[str] = []
        with connect(database_url=database_url) as conn:
            for a in articles:
                row = conn.execute("SELECT body FROM articles WHERE id = %s", (a["id"],)).fetchone()
                body = (row_to_dict(row).get("body") or "") if row else ""
                article_parts.append(
                    f"[{a['id']}] {a['title']} ({a.get('source_name', '')})\n{body[:3000]}"
                )
        articles_context = "\n\n".join(article_parts)
    else:
        articles_context = "(No articles cited — answer from the briefing summary only.)"

    from langfuse import propagate_attributes

    from news_dashboard.ai_client import (
        get_chat_model,
        get_prompt,
        langfuse_enabled,
        response_text,
    )
    from news_dashboard.prompt_catalog import get_chat_prompt

    chat_model = get_chat_model(api_key=api_key, base_url=base_url, model=model)
    prompt = get_prompt(
        "briefing-chat",
        fallback=get_chat_prompt("briefing-chat"),
        prompt_type="chat",
        variables={
            "briefing_context": briefing_context,
            "articles_context": articles_context,
            "question": message,
        },
    )
    messages = [*prompt.messages[:-1], *history, prompt.messages[-1]]
    prompt_value = ChatPromptValue(messages=convert_to_messages(messages))
    callbacks: list[Any] = []
    if langfuse_enabled():
        from langfuse.langchain import CallbackHandler

        callbacks.append(CallbackHandler())
    with propagate_attributes(
        user_id=str(user_id),
        session_id=f"briefing:{user_id}:{briefing_id}",
        tags=["briefing", "chat"],
        trace_name="briefing-chat",
        prompt=prompt.langfuse_prompt,
    ):
        response = chat_model.invoke(prompt_value, config={"callbacks": callbacks})
    return response_text(response)
