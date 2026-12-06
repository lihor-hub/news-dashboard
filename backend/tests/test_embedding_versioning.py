"""Tests for OpenAI fallback model separation and versioned embedding storage (#1721)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import openai
import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from typer.testing import CliRunner

from news_dashboard import ai_client
from news_dashboard import embeddings as embeddings_mod
from news_dashboard.ai_stats.service import embedding_map
from news_dashboard.cli import app as cli_app
from news_dashboard.db import EMBEDDING_DIMENSIONS, connect, init_db
from news_dashboard.embedding_dedup import run_embedding_dedup
from news_dashboard.insights import load_recent_embedded_articles
from news_dashboard.recommendations import (
    BEHAVIORAL_MODEL_VERSION,
    NOVELTY_MODEL_VERSION,
    recompute_user_recommendations,
)


def _pad_vec(prefix: list[float]) -> list[float]:
    return prefix + [0.0] * (EMBEDDING_DIMENSIONS - len(prefix))


def _vec_literal(prefix: list[float]) -> str:
    return embeddings_mod.vector_literal(_pad_vec(prefix))


def _clear_ai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "FREE_LLM_API_KEY",
        "FREE_LLM_BASE_URL",
        "FREE_LLM_MODEL",
        "FREE_LLM_EMBEDDING_MODEL",
        "FREE_LLM_TTS_MODEL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_FALLBACK_MODEL",
        "OPENAI_EMBEDDING_MODEL",
        "OPENAI_ANSWER_MODEL",
        "OPENAI_BRIEFING_MODEL",
        "OPENAI_BRIEFING_ENRICHMENT_MODEL",
        "AI_OPENAI_FALLBACK_ENABLED",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "LANGFUSE_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)


def _seed_source(conn: Any, slug: str = "src-1") -> None:
    conn.execute(
        """
        INSERT INTO sources (slug, name, url, category, kind)
        VALUES (%s, %s, %s, 'tech', 'rss')
        ON CONFLICT (slug) DO NOTHING
        """,
        (slug, f"Source {slug}", f"https://{slug}.example/feed"),
    )


def _seed_article(
    conn: Any,
    *,
    url: str,
    title: str,
    status: str = "saved",
    state: str = "today",
    legacy_vec: list[float] | None = None,
) -> int:
    source_slug = "src-1"
    summary = "Summary text"
    _seed_source(conn, source_slug)
    ts = datetime.now(timezone.utc)
    row = conn.execute(
        """
        INSERT INTO articles (
            url, canonical_url, title, source_slug, source_name,
            category, kind, status, state, summary, embedding_vec, discovered_at
        )
        VALUES (%s, %s, %s, %s, %s, 'tech', 'rss', %s, %s, %s, %s::vector, %s)
        RETURNING id
        """,
        (
            url,
            url,
            title,
            source_slug,
            f"Source {source_slug}",
            status,
            state,
            summary,
            _vec_literal(legacy_vec) if legacy_vec is not None else None,
            ts,
        ),
    ).fetchone()
    assert row is not None
    return int(row["id"])


# ── 1. Separate OpenAI fallback chat model ───────────────────────────────────


def test_resolve_openai_fallback_chat_model_never_returns_auto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    assert ai_client.resolve_openai_fallback_chat_model("auto") == "gpt-4o-mini"
    assert ai_client.resolve_openai_fallback_chat_model("AUTO", default="gpt-4o") == "gpt-4o"

    monkeypatch.setenv("FREE_LLM_MODEL", "gemini-2.5-flash")
    assert ai_client.resolve_openai_fallback_chat_model("gemini-2.5-flash") == "gpt-4o-mini"

    monkeypatch.setenv("OPENAI_FALLBACK_MODEL", "gpt-4o")
    assert ai_client.resolve_openai_fallback_chat_model("auto") == "gpt-4o"
    assert ai_client.resolve_openai_fallback_chat_model("gemini-2.5-flash") == "gpt-4o"

    monkeypatch.setenv("OPENAI_FALLBACK_MODEL", "auto")
    with pytest.raises(ValueError, match="auto"):
        ai_client.resolve_openai_fallback_chat_model("auto")


def test_get_chat_model_fallback_replaces_auto_with_openai_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("FREE_LLM_API_KEY", "free-key")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "oa-key")
    monkeypatch.setenv("AI_OPENAI_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("OPENAI_FALLBACK_MODEL", "gpt-4o-mini")

    class _UpstreamError(openai.OpenAIError):
        pass

    def _fail(_input: object) -> AIMessage:
        msg = "gateway down"
        raise _UpstreamError(msg)

    primary = RunnableLambda(_fail)
    fallback: RunnableLambda[str, AIMessage] = RunnableLambda(
        lambda _input: AIMessage(content="ok-from-openai")
    )

    with patch("langchain_openai.ChatOpenAI", side_effect=[primary, fallback]) as constructor:
        model = ai_client.get_chat_model(
            api_key="free-key",
            base_url="https://llm.example/v1",
            model="auto",
        )
        result = model.invoke("hello")

    assert ai_client.response_text(result) == "ok-from-openai"
    assert constructor.call_args_list[0].kwargs["model"] == "auto"
    assert constructor.call_args_list[1].kwargs["model"] == "gpt-4o-mini"
    assert constructor.call_args_list[1].kwargs["api_key"] == "oa-key"


def test_get_chat_client_fallback_replaces_auto_with_openai_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("FREE_LLM_API_KEY", "free-key")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "oa-key")
    monkeypatch.setenv("AI_OPENAI_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("OPENAI_FALLBACK_MODEL", "gpt-4o")

    class _UpstreamError(openai.OpenAIError):
        pass

    primary = MagicMock()
    primary.chat.completions.create.side_effect = _UpstreamError("gateway down")
    fallback = MagicMock()
    fallback.chat.completions.create.return_value = "openai-ok"

    with patch("news_dashboard.ai_client.get_openai_client", side_effect=[primary, fallback]):
        client = ai_client.get_chat_client(
            api_key="free-key",
            base_url="https://llm.example/v1",
        )
        result: object = client.chat.completions.create(model="auto", messages=[])

    assert result == "openai-ok"
    assert primary.chat.completions.create.call_args.kwargs["model"] == "auto"
    assert fallback.chat.completions.create.call_args.kwargs["model"] == "gpt-4o"


def test_briefing_enrichment_fallback_uses_openai_supported_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from news_dashboard.briefing_email import enrichment

    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("AI_OPENAI_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("OPENAI_FALLBACK_MODEL", "gpt-4o")

    attempts = enrichment._enrichment_model_attempts()
    assert attempts == [
        ("sk-free", "https://llm.example/v1", "auto"),
        ("sk-openai", None, "gpt-4o"),
    ]


# ── 2. Safe embedding fallback & concrete model pinning ──────────────────────


def test_embedding_fallback_refuses_cross_model_openai_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("FREE_LLM_API_KEY", "free-key")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "oa-key")
    monkeypatch.setenv("AI_OPENAI_FALLBACK_ENABLED", "true")

    class _UpstreamError(openai.OpenAIError):
        pass

    primary = MagicMock()
    primary.embeddings.create.side_effect = _UpstreamError("gateway down")

    with patch("news_dashboard.ai_client.get_openai_client", side_effect=[primary]) as factory:
        client = ai_client.get_chat_client(
            api_key="free-key",
            base_url="https://llm.example/v1",
        )
        with pytest.raises(_UpstreamError, match="gateway down"):
            client.embeddings.create(model="gemini-embedding-001", input="hello")

    # Must NEVER construct the OpenAI fallback client for a non-OpenAI embedding model.
    assert factory.call_count == 1


def test_resolve_embedding_model_never_defaults_to_auto_and_rejects_auto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")

    # Even with FREE_LLM_BASE_URL set, embeddings default to concrete legacy model.
    assert ai_client.resolve_embedding_model() == "text-embedding-3-small"

    # Explicit concrete gateway model is accepted.
    monkeypatch.setenv("FREE_LLM_EMBEDDING_MODEL", "gemini-embedding-001")
    assert ai_client.resolve_embedding_model() == "gemini-embedding-001"

    # Explicit "auto" via env or override is rejected loudly.
    monkeypatch.setenv("FREE_LLM_EMBEDDING_MODEL", "auto")
    with pytest.raises(ValueError, match="auto"):
        ai_client.resolve_embedding_model()

    monkeypatch.delenv("FREE_LLM_EMBEDDING_MODEL", raising=False)
    with pytest.raises(ValueError, match="auto"):
        ai_client.resolve_embedding_model("AUTO")


def test_embed_verifies_response_model_and_dimensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("FREE_LLM_EMBEDDING_MODEL", "gemini-embedding-001")

    class _FakeEmbeddings:
        def __init__(self, resp_model: str, dims: int) -> None:
            self.resp_model = resp_model
            self.dims = dims

        def create(self, **_: Any) -> Any:
            return SimpleNamespace(
                model=self.resp_model,
                data=[SimpleNamespace(embedding=[0.25] * self.dims)],
            )

    # Matching model succeeds
    fake_ok = SimpleNamespace(
        embeddings=_FakeEmbeddings("gemini-embedding-001", EMBEDDING_DIMENSIONS)
    )
    monkeypatch.setattr("news_dashboard.ai_client.get_chat_client", lambda **_: fake_ok)
    vec = embeddings_mod._embed("hello")
    assert len(vec) == EMBEDDING_DIMENSIONS

    # Google "models/" prefix normalization succeeds
    fake_prefixed = SimpleNamespace(
        embeddings=_FakeEmbeddings("models/gemini-embedding-001", EMBEDDING_DIMENSIONS)
    )
    monkeypatch.setattr("news_dashboard.ai_client.get_chat_client", lambda **_: fake_prefixed)
    assert len(embeddings_mod._embed("hello")) == EMBEDDING_DIMENSIONS

    # Mismatched response.model raises EmbeddingModelMismatchError
    fake_wrong_model = SimpleNamespace(
        embeddings=_FakeEmbeddings("text-embedding-3-small", EMBEDDING_DIMENSIONS)
    )
    monkeypatch.setattr("news_dashboard.ai_client.get_chat_client", lambda **_: fake_wrong_model)
    with pytest.raises(embeddings_mod.EmbeddingModelMismatchError, match="text-embedding-3-small"):
        embeddings_mod._embed("hello")

    # Wrong dimensions raises EmbeddingModelMismatchError
    fake_wrong_dims = SimpleNamespace(embeddings=_FakeEmbeddings("gemini-embedding-001", 768))
    monkeypatch.setattr("news_dashboard.ai_client.get_chat_client", lambda **_: fake_wrong_dims)
    with pytest.raises(embeddings_mod.EmbeddingModelMismatchError, match="768"):
        embeddings_mod._embed("hello")


# ── 3. Versioned storage & anti-mixing across all consumers ──────────────────


@pytest.mark.postgres
def test_schema_creates_article_embeddings_table_and_hnsw_index(pg_clean: str) -> None:
    init_db(database_url=pg_clean)
    with connect(database_url=pg_clean) as conn:
        indexes = {
            row["indexname"]
            for row in conn.execute(
                """
                SELECT indexname FROM pg_indexes
                WHERE schemaname = current_schema() AND tablename = 'article_embeddings'
                """
            ).fetchall()
        }
    assert "article_embeddings_pkey" in indexes
    assert "idx_article_embeddings_model" in indexes
    assert "idx_article_embeddings_vec_hnsw" in indexes


@pytest.mark.postgres
def test_changing_embedding_model_does_not_mix_ask_ai_or_overwrite_legacy(
    pg_clean: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    init_db(database_url=pg_clean)

    # Seed 6 saved articles with legacy text-embedding-3-small vectors pointing along axis 0.
    with connect(database_url=pg_clean) as conn:
        legacy_ids = [
            _seed_article(
                conn,
                url=f"https://example.com/legacy-{i}",
                title=f"Legacy Article {i}",
                status="saved",
                legacy_vec=[1.0, 0.0],
            )
            for i in range(6)
        ]

    # Switch active embedding model to gemini-embedding-001.
    monkeypatch.setenv("FREE_LLM_EMBEDDING_MODEL", "gemini-embedding-001")
    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free")
    monkeypatch.setattr(embeddings_mod, "embed_all_eligible", lambda *_a, **_k: 0)
    monkeypatch.setattr(embeddings_mod, "_embed", lambda _q, **_k: _pad_vec([1.0, 0.0]))
    monkeypatch.setattr(embeddings_mod, "_answer", lambda *_a, **_k: "answered")

    # Because ZERO articles have gemini-embedding-001 vectors yet, Ask AI MUST NOT read
    # the 6 legacy articles.embedding_vec rows!
    res = embeddings_mod.ask("legacy topic?", pg_clean)
    assert res["sources"] == []
    assert "Not enough articles yet" in res["answer"]

    # Now embed 5 articles under gemini-embedding-001 (pointing along axis 1).
    monkeypatch.setattr(embeddings_mod, "_embed", lambda _q, **_k: _pad_vec([0.0, 1.0]))
    for aid in legacy_ids[:5]:
        embeddings_mod.ensure_article_embedded(aid, pg_clean)

    # Verify legacy articles.embedding_vec is untouched (still [1.0, 0.0]) while
    # article_embeddings holds the gemini-embedding-001 vectors ([0.0, 1.0]).
    with connect(database_url=pg_clean) as conn:
        legacy_row = conn.execute(
            "SELECT embedding_vec FROM articles WHERE id = %s", (legacy_ids[0],)
        ).fetchone()
        versioned_rows = conn.execute(
            "SELECT article_id, model, embedding_vec FROM article_embeddings WHERE model = %s",
            ("gemini-embedding-001",),
        ).fetchall()
    assert legacy_row is not None
    assert embeddings_mod.parse_vector(legacy_row["embedding_vec"])[:2] == pytest.approx([1.0, 0.0])
    assert len(versioned_rows) == 5
    assert embeddings_mod.parse_vector(versioned_rows[0]["embedding_vec"])[:2] == pytest.approx(
        [0.0, 1.0]
    )

    # Ask AI now answers using ONLY the 5 gemini-embedding-001 articles.
    res2 = embeddings_mod.ask("gemini topic?", pg_clean)
    assert res2["answer"] == "answered"
    returned_ids = {s["id"] for s in res2["sources"]}
    assert returned_ids == set(legacy_ids[:5])
    assert legacy_ids[5] not in returned_ids


@pytest.mark.postgres
def test_embedding_dedup_insights_ai_stats_and_recommendations_isolate_models(
    pg_clean: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    init_db(database_url=pg_clean)

    with connect(database_url=pg_clean) as conn:
        # Create user for recommendations
        user = conn.execute(
            "INSERT INTO users (username, password_hash) VALUES ('alice', 'hash') RETURNING id"
        ).fetchone()
        assert user is not None
        user_id = int(user["id"])

        # Seed two recent articles with IDENTICAL legacy text-embedding-3-small vectors.
        a1 = _seed_article(
            conn,
            url="https://example.com/a1",
            title="Story One",
            status="new",
            state="today",
            legacy_vec=[1.0, 0.0],
        )
        _seed_article(
            conn,
            url="https://example.com/a2",
            title="Story Two",
            status="new",
            state="today",
            legacy_vec=[1.0, 0.0],
        )
        # Seed a third starred history article with a legacy vector only.
        a_hist = _seed_article(
            conn,
            url="https://example.com/hist",
            title="History Story",
            status="saved",
            state="done",
            legacy_vec=[1.0, 0.0],
        )
        conn.execute(
            """
            INSERT INTO user_article_state (user_id, article_id, state, starred)
            VALUES (%s, %s, 'done', TRUE)
            """,
            (user_id, a_hist),
        )

    # Switch active model to gemini-embedding-001.
    monkeypatch.setenv("FREE_LLM_EMBEDDING_MODEL", "gemini-embedding-001")
    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free")

    # Insights & ai_stats MUST see 0 embedded articles under gemini-embedding-001
    # (never reading legacy articles.embedding_vec).
    assert load_recent_embedded_articles(database_url=pg_clean) == []
    emap = embedding_map(database_url=pg_clean)
    assert emap["embedded_count"] == 0
    assert emap["total_count"] == 3

    # Recommendations must not build a semantic profile from legacy vectors.
    recompute_user_recommendations(user_id, database_url=pg_clean)
    with connect(database_url=pg_clean) as conn:
        rec = conn.execute(
            (
                "SELECT model_version FROM user_article_recommendations "
                "WHERE user_id = %s AND article_id = %s"
            ),
            (user_id, a1),
        ).fetchone()
    assert rec is not None
    assert rec["model_version"] == BEHAVIORAL_MODEL_VERSION

    # Dedup under gemini-embedding-001 embeds orthogonal vectors and must not
    # merge a1/a2 based on their identical legacy vectors, nor overwrite legacy vectors.
    vectors = iter([_pad_vec([1.0, 0.0]), _pad_vec([0.0, 1.0]), _pad_vec([0.0, 0.0, 1.0])])
    monkeypatch.setattr("news_dashboard.embedding_dedup._embed", lambda _t, **_k: next(vectors))
    dedup_result = run_embedding_dedup(pg_clean)
    assert dedup_result["embedded"] == 3
    assert dedup_result["merged"] == 0

    # Now insights, ai_stats, and recommendations all see the gemini-embedding-001 rows!
    recent = load_recent_embedded_articles(database_url=pg_clean)
    assert len(recent) == 3
    assert embedding_map(database_url=pg_clean)["embedded_count"] == 3

    recompute_user_recommendations(user_id, database_url=pg_clean)
    with connect(database_url=pg_clean) as conn:
        rec2 = conn.execute(
            (
                "SELECT model_version FROM user_article_recommendations "
                "WHERE user_id = %s AND article_id = %s"
            ),
            (user_id, a1),
        ).fetchone()
    assert rec2 is not None
    assert rec2["model_version"] == NOVELTY_MODEL_VERSION


# ── 4. Resumable backfill & CLI ──────────────────────────────────────────────


@pytest.mark.postgres
def test_backfill_embeddings_resumable_and_handles_rate_limit(
    pg_clean: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ai_env(monkeypatch)
    init_db(database_url=pg_clean)

    with connect(database_url=pg_clean) as conn:
        saved_id = _seed_article(
            conn,
            url="https://example.com/saved",
            title="Saved Priority Article",
            status="saved",
            legacy_vec=[1.0, 0.0],
        )
        new_id = _seed_article(
            conn,
            url="https://example.com/new",
            title="Recent New Article",
            status="new",
            legacy_vec=None,
        )

    calls: list[str] = []

    def _flaky_embed(text: str, *, model: str | None = None, **_kwargs: Any) -> list[float]:
        assert model == "gemini-embedding-001"
        calls.append(text)
        if len(calls) == 2:
            msg = "quota exhausted"
            raise embeddings_mod.EmbeddingUnavailableError(msg)
        return _pad_vec([0.0, 1.0])

    monkeypatch.setattr(embeddings_mod, "_embed", _flaky_embed)

    # First run embeds saved article first, hits 429 on second article, stops cleanly.
    first = embeddings_mod.backfill_embeddings(
        pg_clean,
        model="gemini-embedding-001",
        scope="all",
    )
    assert first["model"] == "gemini-embedding-001"
    assert first["embedded"] == 1
    assert first["remaining"] == 1
    assert first["stopped_reason"] == "rate_limited"
    assert "Saved Priority Article" in calls[0]

    # Legacy column for saved_id is untouched; new_id stays NULL in legacy column.
    with connect(database_url=pg_clean) as conn:
        saved_legacy = conn.execute(
            "SELECT embedding_vec FROM articles WHERE id = %s", (saved_id,)
        ).fetchone()
        new_legacy = conn.execute(
            "SELECT embedding_vec FROM articles WHERE id = %s", (new_id,)
        ).fetchone()
    assert saved_legacy is not None
    assert embeddings_mod.parse_vector(saved_legacy["embedding_vec"])[:2] == pytest.approx(
        [1.0, 0.0]
    )
    assert new_legacy is not None
    assert new_legacy["embedding_vec"] is None

    # Second run resumes and embeds ONLY the remaining article.
    monkeypatch.setattr(embeddings_mod, "_embed", lambda _t, **_k: _pad_vec([0.0, 1.0]))
    second = embeddings_mod.backfill_embeddings(
        pg_clean,
        model="gemini-embedding-001",
        scope="all",
    )
    assert second["embedded"] == 1
    assert second["remaining"] == 0
    assert second["stopped_reason"] is None

    # Third run is an idempotent no-op.
    third = embeddings_mod.backfill_embeddings(
        pg_clean,
        model="gemini-embedding-001",
        scope="all",
    )
    assert third["embedded"] == 0
    assert third["remaining"] == 0


def test_cli_backfill_embeddings_command(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _fake_backfill(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "model": kwargs["model"] or "gemini-embedding-001",
            "embedded": 12,
            "skipped_empty": 0,
            "failed": 0,
            "remaining": 3,
            "stopped_reason": "rate_limited",
        }

    monkeypatch.setattr(embeddings_mod, "backfill_embeddings", _fake_backfill)
    monkeypatch.setattr("news_dashboard.db.close_connection_pool", lambda: None)
    monkeypatch.setattr("news_dashboard.ai_client.flush", lambda: None)

    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        [
            "backfill-embeddings",
            "--model",
            "gemini-embedding-001",
            "--scope",
            "saved_read",
            "--limit",
            "50",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["model"] == "gemini-embedding-001"
    assert captured["scope"] == "saved_read"
    assert captured["limit"] == 50
    assert "embedded: 12" in result.output
    assert "remaining: 3" in result.output
