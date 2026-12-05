"""AI-written weekly recap narrative (long form, for the recap page)."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def _fallback_narrative(recap: dict[str, Any]) -> str:
    articles_read = int(recap.get("articles_read") or 0)
    minutes_read = recap.get("minutes_read") or 0
    categories: list[dict[str, Any]] = recap.get("categories") or []
    top_category = categories[0].get("category") if categories else None

    if recap.get("snapshot_version") == 2:
        return f"Your reading list recorded {articles_read} completed articles in this period."
    if articles_read <= 0:
        return "You didn't read any articles this week — your next recap is a fresh start."
    if top_category:
        return (
            f"You read {articles_read} articles in {minutes_read} minutes this week, "
            f"mostly {top_category}."
        )
    return f"You read {articles_read} articles in {minutes_read} minutes this week."


def _legacy_fields(
    value: Any, *, strings: tuple[str, ...] = (), numbers: tuple[str, ...] = ()
) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    # Only scalar legacy leaves may cross the model and tracing boundary.
    return {
        key: value[key]
        for keys, types in ((strings, (str,)), (numbers, (int, float)))
        for key in keys
        if key in value and type(value[key]) in types
    }


def _legacy_metrics(recap: dict[str, Any]) -> dict[str, Any]:
    metrics = _legacy_fields(
        recap,
        strings=("week_start", "week_end"),
        numbers=("articles_read", "minutes_read", "current_streak_days"),
    )
    for key, fields in (
        ("saved", ("starred_this_week", "read_from_backlog", "backlog_total")),
        ("dwell", ("skims", "reads", "average_seconds")),
    ):
        if isinstance(recap.get(key), dict):
            metrics[key] = _legacy_fields(recap[key], numbers=fields)
    for key, strings, numbers in (
        ("categories", ("category",), ("count",)),
        ("sources", ("source",), ("count",)),
        (
            "nudges",
            ("id", "kind", "title", "message", "reason", "action", "target", "target_label"),
            ("skip_rate", "articles_last_30_days"),
        ),
    ):
        if isinstance(recap.get(key), list):
            metrics[key] = [
                _legacy_fields(item, strings=strings, numbers=numbers)
                for item in recap[key]
                if isinstance(item, dict)
            ]
    return metrics


def generate_recap_narrative(recap: dict[str, Any]) -> str:
    """Generate a 2-paragraph AI narrative for a weekly recap.

    Takes the recap dict from ``recaps.service.assemble_weekly_recap()`` and
    asks the chat model for a longer, second-person "week in reading" review
    grounded strictly in the given metrics. Falls back to a deterministic
    template sentence if the LLM is not configured or the call fails, matching
    the graceful-degradation contract of ``push.generate_recap_push_hook``.
    """
    fallback = _fallback_narrative(recap)

    try:
        from langchain_core.prompts import ChatPromptTemplate
        from langfuse import propagate_attributes

        from news_dashboard.ai_client import (
            free_llm_config,
            get_chat_model,
            langfuse_enabled,
            resolve_chat_model,
            response_text,
        )

        api_key, base_url = free_llm_config()
        if not api_key:
            return fallback

        model = resolve_chat_model(os.getenv("OPENAI_BRIEFING_MODEL"), default="gpt-4o-mini")

        metrics = _legacy_metrics(recap)

        prompt = (
            "Write a weekly reading review in the voice of 'here's your week in "
            "reading', addressed directly to the reader (second person). "
            "Write exactly 2 short paragraphs, roughly 60-120 words total. "
            "Ground everything strictly in the metrics below — do not invent "
            "facts, activity, or numbers that are not present in the data. "
            "minutes_read is a legacy app-activity estimate, NOT measured reading time. "
            "Do not infer reading duration from it. Article counts describe saved reading state, "
            "not provenance-verified live progress. Streak and backlog are context at generation. "
            "If 'saved' or 'dwell' data is present, mention their reading "
            "backlog and skim-vs-read balance.\n\n"
            f"Recap metrics (JSON):\n{json.dumps(metrics, default=str)}\n\n"
            "Reply with only the narrative text, as plain paragraphs separated "
            "by a blank line."
        )

        chat_model = get_chat_model(
            api_key=api_key,
            base_url=base_url,
            model=model,
            max_tokens=300,
            temperature=0.7,
        )
        template = ChatPromptTemplate.from_messages([("human", "{prompt}")])
        callbacks: list[Any] = []
        if langfuse_enabled():
            from langfuse.langchain import CallbackHandler

            callbacks.append(CallbackHandler())
        with propagate_attributes(tags=["recap", "narrative"], trace_name="recap-narrative"):
            response = (template | chat_model).invoke(
                {"prompt": prompt}, config={"callbacks": callbacks}
            )
        narrative = response_text(response).strip()
        if narrative:
            return narrative
    except Exception:
        logger.warning("Recap narrative LLM generation failed; using default message")

    return fallback
