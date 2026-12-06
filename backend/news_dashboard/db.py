from __future__ import annotations

import logging
import os
import struct
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

POSTGRES_PREFIXES = ("postgres:" + "//", "postgresql:" + "//")

# Dimension of the OpenAI text-embedding-3-small vectors stored in
# articles.embedding_vec (backend/news_dashboard/embeddings.py).
EMBEDDING_DIMENSIONS = 1536

logger = logging.getLogger(__name__)
_INIT_DB_LOCK = threading.Lock()
_INITIALIZED_DATABASES: set[tuple[str, str | None, str]] = set()
_POOL_LOCK = threading.Lock()
_POOL: ConnectionPool[Any] | None = None
_POOL_DSN: str | None = None
_PATH_TEST_SCHEMAS_LOCK = threading.Lock()
_PATH_TEST_SCHEMAS_CREATED: dict[str, set[str]] = {}


class SchemaInitializationError(RuntimeError):
    """Raised when PostgreSQL schema initialization cannot complete."""


class DatabasePoolConfigError(RuntimeError):
    """Raised when PostgreSQL pool settings are invalid."""


POSTGRES_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
      id            SERIAL PRIMARY KEY,
      username      TEXT NOT NULL UNIQUE,
      password_hash TEXT NOT NULL,
      email         TEXT,
      is_admin      BOOLEAN NOT NULL DEFAULT FALSE,
      created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      last_login_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sources (
      slug TEXT PRIMARY KEY,
      name TEXT NOT NULL,
      url TEXT NOT NULL,
      category TEXT NOT NULL,
      kind TEXT NOT NULL,
      priority INTEGER NOT NULL DEFAULT 50,
      enabled BOOLEAN NOT NULL DEFAULT TRUE,
      last_checked_at TEXT,
      last_success_at TEXT,
      last_error TEXT,
      last_fetched_count INTEGER NOT NULL DEFAULT 0,
      last_inserted_count INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS articles (
      id BIGSERIAL PRIMARY KEY,
      url TEXT NOT NULL UNIQUE,
      canonical_url TEXT NOT NULL,
      title TEXT NOT NULL,
      source_slug TEXT NOT NULL REFERENCES sources(slug),
      source_name TEXT NOT NULL,
      category TEXT NOT NULL,
      kind TEXT NOT NULL,
      published_at TEXT,
      discovered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
      status TEXT NOT NULL DEFAULT 'new'
        CHECK(status IN ('new','read','saved','skipped','archived')),
      importance_score INTEGER NOT NULL DEFAULT 50,
      summary TEXT NOT NULL DEFAULT '',
      reason TEXT NOT NULL DEFAULT '',
      tags TEXT NOT NULL DEFAULT '',
      read_at TEXT,
      saved_at TEXT,
      skipped_at TEXT,
      archived_at TEXT,
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    DO $$
    DECLARE
      legacy_article RECORD;
      parsed_discovered_at TIMESTAMPTZ;
    BEGIN
      IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'articles'
          AND column_name = 'discovered_at'
          AND data_type = 'text'
      ) THEN
        FOR legacy_article IN
          SELECT id, url, discovered_at
          FROM articles
          ORDER BY id
        LOOP
          BEGIN
            parsed_discovered_at := CAST(legacy_article.discovered_at AS TIMESTAMPTZ);
          EXCEPTION
            WHEN invalid_datetime_format OR datetime_field_overflow THEN
              RAISE EXCEPTION
                'Cannot migrate articles.discovered_at to TIMESTAMPTZ: '
                'article id %, url %, value % is not a valid timestamp',
                legacy_article.id,
                legacy_article.url,
                legacy_article.discovered_at
                USING ERRCODE = '22007';
          END;
        END LOOP;

        ALTER TABLE articles
          ALTER COLUMN discovered_at DROP DEFAULT,
          ALTER COLUMN discovered_at TYPE TIMESTAMPTZ
            USING CAST(discovered_at AS TIMESTAMPTZ),
          ALTER COLUMN discovered_at SET DEFAULT CURRENT_TIMESTAMP;
      END IF;
    END $$;
    """,
    "CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status)",
    "CREATE INDEX IF NOT EXISTS idx_articles_category ON articles(category)",
    "CREATE INDEX IF NOT EXISTS idx_articles_discovered ON articles(discovered_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_articles_source ON articles(source_slug)",
    """
    CREATE TABLE IF NOT EXISTS ingest_runs (
      id           SERIAL PRIMARY KEY,
      started_at   TIMESTAMPTZ NOT NULL,
      finished_at  TIMESTAMPTZ,
      duration_ms  INTEGER,
      total_new    INTEGER,
      total_errors INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingest_run_sources (
      id             SERIAL PRIMARY KEY,
      run_id         INTEGER REFERENCES ingest_runs(id),
      source_name    TEXT NOT NULL,
      articles_found INTEGER,
      articles_new   INTEGER,
      error_message  TEXT,
      duration_ms    INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
      key   TEXT PRIMARY KEY,
      value TEXT NOT NULL
    )
    """,
    "ALTER TABLE sources ADD COLUMN IF NOT EXISTS last_success_at TEXT",
    "ALTER TABLE sources ADD COLUMN IF NOT EXISTS last_error TEXT",
    "ALTER TABLE sources ADD COLUMN IF NOT EXISTS last_fetched_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sources ADD COLUMN IF NOT EXISTS last_inserted_count INTEGER NOT NULL DEFAULT 0",
    """
    DO $$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'sources'
          AND column_name = 'enabled'
          AND data_type = 'integer'
      ) THEN
        ALTER TABLE sources ALTER COLUMN enabled DROP DEFAULT;
        ALTER TABLE sources ALTER COLUMN enabled TYPE BOOLEAN USING enabled <> 0;
      END IF;
      ALTER TABLE sources ALTER COLUMN enabled SET DEFAULT TRUE;
    END $$;
    """,
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS canonical_id BIGINT REFERENCES articles(id)",
    f"ALTER TABLE articles ADD COLUMN IF NOT EXISTS embedding_vec vector({EMBEDDING_DIMENSIONS})",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS body TEXT",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS body_status TEXT NOT NULL DEFAULT 'missing'",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS insights TEXT",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS entities TEXT",
    """
    ALTER TABLE articles ADD COLUMN IF NOT EXISTS search_vector tsvector
      GENERATED ALWAYS AS (
        to_tsvector(
          'english',
          coalesce(title, '') || ' ' || coalesce(summary, '') || ' ' ||
          coalesce(reason, '') || ' ' || coalesce(tags, '') || ' ' ||
          coalesce(source_name, '') || ' ' || coalesce(body, '')
        )
      ) STORED
    """,
    "CREATE INDEX IF NOT EXISTS idx_articles_search ON articles USING gin(search_vector)",
    "DROP INDEX IF EXISTS idx_articles_fts",
    "ALTER TABLE articles DROP COLUMN IF EXISTS fts_vector",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS state TEXT NOT NULL DEFAULT 'today'",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS starred BOOLEAN NOT NULL DEFAULT FALSE",
    """
    DO $$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'articles'
          AND column_name = 'starred'
          AND data_type = 'integer'
      ) THEN
        ALTER TABLE articles ALTER COLUMN starred DROP DEFAULT;
        ALTER TABLE articles ALTER COLUMN starred TYPE BOOLEAN USING starred <> 0;
      END IF;
      ALTER TABLE articles ALTER COLUMN starred SET DEFAULT FALSE;
    END $$;
    """,
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS done_at TEXT",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS starred_at TEXT",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS later_until TEXT",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS restored_at TEXT",
    # Some rows in production already carry a duplicate `url` (see #1064),
    # predating this constraint being consistently enforced on every insert
    # path. `url` itself is never touched by the bulk UPDATEs below, but any
    # non-HOT update rewriting those rows re-inserts their index entries and
    # trips the articles_url_key UNIQUE constraint on the pre-existing
    # duplicate. Fold each duplicate into the lowest-id row using the same
    # canonical/duplicate shape as embedding_dedup._merge_duplicate (older
    # row stays canonical; the rest become archived with canonical_id set)
    # instead of deleting them: deleting would cascade away other users'
    # per-article state (user_article_state, ai_feedback, ...) on the
    # duplicate row, and this repo's one other duplicate-merge path never
    # does that. The url is suffixed to stay unique since, unlike that
    # embedding-similarity path, these rows share one literal url and can't
    # both keep it.
    (
        "UPDATE articles AS dup SET"
        " url = dup.url || '#dup-' || dup.id::text,"
        " state = 'archived', status = 'archived', canonical_id = ranked.keep_id"
        " FROM (SELECT id, MIN(id) OVER (PARTITION BY url) AS keep_id FROM articles) AS ranked"
        " WHERE dup.id = ranked.id AND dup.id != ranked.keep_id"
    ),
    """
    UPDATE articles SET state = CASE status
      WHEN 'new'      THEN 'today'
      WHEN 'read'     THEN 'done'
      WHEN 'saved'    THEN 'today'
      WHEN 'skipped'  THEN 'skipped'
      WHEN 'archived' THEN 'archived'
      ELSE 'today'
    END
    WHERE state = 'today' AND status != 'new'
    """,
    (
        "UPDATE articles SET starred = TRUE, starred_at = saved_at"
        " WHERE status = 'saved' AND NOT starred"
    ),
    (
        "UPDATE articles SET done_at = read_at"
        " WHERE status = 'read' AND done_at IS NULL AND read_at IS NOT NULL"
    ),
    "CREATE INDEX IF NOT EXISTS idx_articles_state ON articles(state)",
    "CREATE INDEX IF NOT EXISTS idx_articles_starred ON articles(starred)",
    """
    CREATE INDEX IF NOT EXISTS idx_articles_state_discovered_id
      ON articles(state, discovered_at DESC, id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_articles_category_discovered_id
      ON articles(category, discovered_at DESC, id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_articles_visible_discovered_id
      ON articles(discovered_at DESC, id DESC)
      WHERE canonical_id IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ingest_run_sources_source_run
      ON ingest_run_sources(source_name, run_id DESC)
    """,
    "CREATE INDEX IF NOT EXISTS idx_ingest_runs_started ON ingest_runs(started_at)",
    "CREATE INDEX IF NOT EXISTS idx_ingest_run_sources_run ON ingest_run_sources(run_id)",
    """
    CREATE TABLE IF NOT EXISTS briefings (
      id          SERIAL PRIMARY KEY,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      scope       TEXT NOT NULL DEFAULT 'since_last_briefing',
      since_at    TIMESTAMPTZ,
      until_at    TIMESTAMPTZ,
      status      TEXT NOT NULL DEFAULT 'complete',
      title       TEXT,
      summary     TEXT,
      content     JSONB,
      model       TEXT,
      error       TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_briefings_created ON briefings(created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS briefing_articles (
      briefing_id  INTEGER NOT NULL REFERENCES briefings(id) ON DELETE CASCADE,
      article_id   BIGINT  NOT NULL REFERENCES articles(id),
      section_index   INTEGER,
      citation_index  INTEGER,
      PRIMARY KEY (briefing_id, article_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_briefing_articles_briefing ON briefing_articles(briefing_id)",
    (
        "ALTER TABLE sources ADD COLUMN IF NOT EXISTS"
        " owner_user_id INTEGER REFERENCES users(id) ON DELETE CASCADE"
    ),
    "ALTER TABLE briefings ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id)",
    "CREATE INDEX IF NOT EXISTS idx_briefings_user ON briefings(user_id, created_at DESC)",
    "ALTER TABLE briefings ADD COLUMN IF NOT EXISTS script JSONB",
    "ALTER TABLE ingest_run_sources ADD COLUMN IF NOT EXISTS duration_ms INTEGER",
    "ALTER TABLE briefings ADD COLUMN IF NOT EXISTS focus_prompt TEXT",
    f"""
    CREATE TABLE IF NOT EXISTS article_embeddings (
      article_id    BIGINT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      model         TEXT NOT NULL,
      dimensions    INTEGER NOT NULL DEFAULT {EMBEDDING_DIMENSIONS},
      embedding_vec vector({EMBEDDING_DIMENSIONS}) NOT NULL,
      created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY (article_id, model)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_article_embeddings_model
      ON article_embeddings(model, article_id)
    """,
]

POSTGRES_MULTIUSER_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS user_sources (
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      source_slug TEXT    NOT NULL REFERENCES sources(slug) ON DELETE CASCADE,
      enabled     BOOLEAN NOT NULL DEFAULT TRUE,
      high_priority BOOLEAN NOT NULL DEFAULT FALSE,
      added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY (user_id, source_slug)
    )
    """,
    """
    DO $$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'user_sources'
          AND column_name = 'enabled'
          AND data_type = 'integer'
      ) THEN
        ALTER TABLE user_sources ALTER COLUMN enabled DROP DEFAULT;
        ALTER TABLE user_sources ALTER COLUMN enabled TYPE BOOLEAN USING enabled <> 0;
      END IF;
      ALTER TABLE user_sources ALTER COLUMN enabled SET DEFAULT TRUE;
    END $$;
    """,
    """
    ALTER TABLE user_sources
    ADD COLUMN IF NOT EXISTS high_priority BOOLEAN NOT NULL DEFAULT FALSE
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_sources_user ON user_sources(user_id, enabled)",
    """
    CREATE TABLE IF NOT EXISTS user_interest_profiles (
      user_id      INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      interests    JSONB NOT NULL DEFAULT '[]'::jsonb,
      completed_at TIMESTAMPTZ,
      updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_article_state (
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      article_id  BIGINT  NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      state       TEXT NOT NULL DEFAULT 'today'
                    CHECK(state IN ('today','done','skipped','archived','later')),
      starred     BOOLEAN NOT NULL DEFAULT FALSE,
      done_at     TIMESTAMPTZ,
      starred_at  TIMESTAMPTZ,
      skipped_at  TIMESTAMPTZ,
      archived_at TIMESTAMPTZ,
      later_until TIMESTAMPTZ,
      restored_at TIMESTAMPTZ,
      updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY (user_id, article_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_uas_user_state ON user_article_state(user_id, state)",
    (
        "CREATE INDEX IF NOT EXISTS idx_uas_user_starred"
        " ON user_article_state(user_id, starred) WHERE starred = TRUE"
    ),
    "CREATE INDEX IF NOT EXISTS idx_uas_article_id ON user_article_state(article_id)",
    """
    CREATE INDEX IF NOT EXISTS idx_uas_user_state_article
      ON user_article_state(user_id, state, article_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS user_article_recommendations (
      user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      article_id           BIGINT  NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      recommendation_score DOUBLE PRECISION NOT NULL,
      cold_start_score     DOUBLE PRECISION,
      signals              JSONB NOT NULL DEFAULT '{}'::jsonb,
      model_version        TEXT NOT NULL DEFAULT 'cold-start-v1',
      computed_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY (user_id, article_id),
      CHECK (recommendation_score >= 0 AND recommendation_score <= 100)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_uar_user_score
      ON user_article_recommendations(user_id, recommendation_score DESC, article_id)
    """,
    # `stale` flags scores whose inputs changed (preference history) and that need
    # a background recalculation; the partial index keeps the "find stale" sweep cheap.
    (
        "ALTER TABLE user_article_recommendations"
        " ADD COLUMN IF NOT EXISTS stale BOOLEAN NOT NULL DEFAULT FALSE"
    ),
    """
    CREATE INDEX IF NOT EXISTS idx_uar_user_stale
      ON user_article_recommendations(user_id) WHERE stale = TRUE
    """,
    ("ALTER TABLE user_article_recommendations ADD COLUMN IF NOT EXISTS explanation TEXT"),
    # Behavioral telemetry: every row is one client-emitted event. A single
    # table covers time-on-app (heartbeat), page popularity (route), per-article
    # dwell (article_open/article_close), and feature usage (feature). Sessions
    # are derived at query time from heartbeat gaps rather than stored.
    """
    CREATE TABLE IF NOT EXISTS user_events (
      id          BIGSERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      event_type  TEXT NOT NULL
                    CHECK(event_type IN ('heartbeat','route','article_open',
                                         'article_close','feature')),
      route       TEXT,
      article_id  BIGINT REFERENCES articles(id) ON DELETE SET NULL,
      feature     TEXT,
      duration_ms INTEGER,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_events_user_time ON user_events(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_user_events_type_time ON user_events(event_type, created_at)",
    """
    CREATE TABLE IF NOT EXISTS user_settings (
      user_id          INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      category_weights JSONB NOT NULL DEFAULT '{}'::jsonb,
      novelty_weight   DOUBLE PRECISION NOT NULL DEFAULT 1.0,
      updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      CHECK (novelty_weight >= 0 AND novelty_weight <= 3)
    )
    """,
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS briefing_time TEXT DEFAULT '09:00'",
    (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS briefing_push_enabled"
        " BOOLEAN NOT NULL DEFAULT FALSE"
    ),
    (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS briefing_email_enabled"
        " BOOLEAN NOT NULL DEFAULT FALSE"
    ),
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS briefing_timezone TEXT NOT NULL DEFAULT 'UTC'",
    (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS auto_ai_enrichment_enabled"
        " BOOLEAN NOT NULL DEFAULT FALSE"
    ),
    """
    CREATE TABLE IF NOT EXISTS briefing_email_deliveries (
      id                  BIGSERIAL PRIMARY KEY,
      user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      briefing_id         INTEGER REFERENCES briefings(id) ON DELETE SET NULL,
      local_delivery_date DATE NOT NULL,
      status              TEXT NOT NULL DEFAULT 'claimed'
        CHECK(status IN ('claimed', 'rendered', 'sending', 'sent',
                         'retryable_failed', 'permanent_failed', 'skipped',
                         'unsubscribed')),
      attempt_count       INTEGER NOT NULL DEFAULT 0,
      next_attempt_at     TIMESTAMPTZ,
      provider_message_id TEXT,
      error_code          TEXT,
      error_message       TEXT,
      claimed_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      sent_at             TIMESTAMPTZ,
      created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE(user_id, local_delivery_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS briefing_email_enrichments (
      id            BIGSERIAL PRIMARY KEY,
      user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      briefing_id   BIGINT NOT NULL REFERENCES briefings(id) ON DELETE CASCADE,
      status        TEXT NOT NULL CHECK(status IN ('running', 'complete', 'failed', 'skipped')),
      content       JSONB,
      model         TEXT,
      error_code    TEXT,
      attempt_count INTEGER NOT NULL DEFAULT 1,
      created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE(user_id, briefing_id)
    )
    """,
    (
        "ALTER TABLE briefing_email_enrichments DROP CONSTRAINT IF EXISTS"
        " briefing_email_enrichments_status_check"
    ),
    (
        "ALTER TABLE briefing_email_enrichments ADD CONSTRAINT"
        " briefing_email_enrichments_status_check"
        " CHECK(status IN ('running', 'complete', 'failed', 'skipped'))"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_briefing_email_enrichments_briefing"
        " ON briefing_email_enrichments(briefing_id)"
    ),
    """
    CREATE TABLE IF NOT EXISTS user_push_subscriptions (
      id          SERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      endpoint    TEXT NOT NULL UNIQUE,
      p256dh_key  TEXT NOT NULL,
      auth_key    TEXT NOT NULL,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_push_subs_user ON user_push_subscriptions(user_id)",
    """
    CREATE TABLE IF NOT EXISTS article_shares (
      id            BIGSERIAL PRIMARY KEY,
      article_id    BIGINT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      from_user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      to_user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      note          TEXT,
      created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      read_at       TIMESTAMPTZ
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_article_shares_recipient"
        " ON article_shares(to_user_id, created_at DESC)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_article_shares_unread"
        " ON article_shares(to_user_id) WHERE read_at IS NULL"
    ),
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS perspective_analysis JSONB",
    """
    CREATE TABLE IF NOT EXISTS user_goals (
      id          SERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      description TEXT NOT NULL,
      keywords    TEXT NOT NULL DEFAULT '',
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_goals_user ON user_goals(user_id)",
    """
    CREATE TABLE IF NOT EXISTS user_quizzes (
      id          SERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      questions   JSONB NOT NULL DEFAULT '[]'::jsonb,
      score       INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_quizzes_user ON user_quizzes(user_id, created_at DESC)",
    "ALTER TABLE article_shares ADD COLUMN IF NOT EXISTS context_summary TEXT",
    "ALTER TABLE sources ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ",
    """
    CREATE TABLE IF NOT EXISTS share_annotations (
      id              BIGSERIAL PRIMARY KEY,
      share_id        BIGINT NOT NULL REFERENCES article_shares(id) ON DELETE CASCADE,
      highlighted_text TEXT NOT NULL,
      offset_chars    INTEGER NOT NULL DEFAULT 0,
      note            TEXT,
      created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_share_annotations_share"
        " ON share_annotations(share_id, created_at)"
    ),
    """
    CREATE TABLE IF NOT EXISTS article_highlights (
      id               BIGSERIAL PRIMARY KEY,
      user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      article_id       BIGINT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      highlighted_text TEXT NOT NULL,
      offset_chars     INTEGER NOT NULL DEFAULT 0,
      note             TEXT,
      created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_article_highlights_user_article"
        " ON article_highlights(user_id, article_id, created_at)"
    ),
    """
    CREATE TABLE IF NOT EXISTS share_messages (
      id          BIGSERIAL PRIMARY KEY,
      share_id    BIGINT NOT NULL REFERENCES article_shares(id) ON DELETE CASCADE,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      message     TEXT NOT NULL,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_share_messages_share ON share_messages(share_id, created_at)",
    "ALTER TABLE sources ADD COLUMN IF NOT EXISTS lang VARCHAR(5) DEFAULT 'en'",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS original_title TEXT",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS original_body TEXT",
    "ALTER TABLE articles ADD COLUMN IF NOT EXISTS detected_lang VARCHAR(5) DEFAULT 'en'",
    """
    CREATE TABLE IF NOT EXISTS user_nudge_dismissals (
      id              SERIAL PRIMARY KEY,
      user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      nudge_kind      VARCHAR(20) NOT NULL,
      nudge_target    TEXT NOT NULL,
      dismissed_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      cooldown_until  TIMESTAMPTZ NOT NULL,
      UNIQUE(user_id, nudge_kind, nudge_target)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_nudge_dismissals_user"
        " ON user_nudge_dismissals(user_id, cooldown_until)"
    ),
    "ALTER TABLE user_quizzes ADD COLUMN IF NOT EXISTS submitted_answers JSONB",
    "ALTER TABLE user_quizzes ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ",
    """
    CREATE TABLE IF NOT EXISTS user_achievements (
      id               BIGSERIAL PRIMARY KEY,
      user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      achievement_key  TEXT NOT NULL,
      unlocked_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
      UNIQUE(user_id, achievement_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_read_credits (
      id BIGSERIAL PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      identity_version INTEGER NOT NULL DEFAULT 1 CHECK (identity_version = 1),
      identity_digest TEXT NOT NULL CHECK (identity_digest ~ '^[0-9a-f]{64}$'),
      article_id INTEGER REFERENCES articles(id) ON DELETE SET NULL,
      origin TEXT NOT NULL CHECK (origin IN ('live', 'historical', 'import')),
      method TEXT NOT NULL CHECK (method IN
        ('manual', 'automatic', 'legacy', 'greader', 'agent', 'email', 'import', 'historical')),
      recorded_at TIMESTAMPTZ NOT NULL,
      effective_at TIMESTAMPTZ,
      topics_finalized_version INTEGER,
      UNIQUE (user_id, identity_version, identity_digest),
      CHECK ((origin = 'live' AND effective_at IS NOT NULL)
        OR (origin <> 'live' AND effective_at IS NULL))
    )
    """,
    """ALTER TABLE user_read_credits ADD COLUMN IF NOT EXISTS topics_taxonomy_version INTEGER""",
    """CREATE INDEX IF NOT EXISTS user_read_credits_period
       ON user_read_credits(user_id, effective_at)""",
    """
    CREATE TABLE IF NOT EXISTS user_topic_credits (
      credit_id BIGINT NOT NULL REFERENCES user_read_credits(id) ON DELETE CASCADE,
      topic_id TEXT NOT NULL,
      taxonomy_version INTEGER NOT NULL CHECK (taxonomy_version > 0),
      rule_version INTEGER NOT NULL CHECK (rule_version > 0),
      evidence_code TEXT NOT NULL CHECK (evidence_code IN ('title', 'summary')),
      PRIMARY KEY (credit_id, topic_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_reader_evidence (
      user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      body_version TEXT NOT NULL,
      token UUID NOT NULL,
      lease_until TIMESTAMPTZ NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL,
      expires_at TIMESTAMPTZ NOT NULL,
      attentive_ms INTEGER NOT NULL DEFAULT 0 CHECK (attentive_ms BETWEEN 0 AND 120000),
      end_ms INTEGER NOT NULL DEFAULT 0 CHECK (end_ms BETWEEN 0 AND 2000),
      sequence INTEGER NOT NULL DEFAULT 0 CHECK (sequence >= 0),
      last_payload JSONB,
      last_result JSONB
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_activity_totals (
      user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      total_ms BIGINT NOT NULL DEFAULT 0 CHECK (total_ms >= 0),
      measured_since TIMESTAMPTZ,
      coverage_flags INTEGER NOT NULL DEFAULT 1 CHECK (coverage_flags BETWEEN 1 AND 31),
      recent_union JSONB NOT NULL DEFAULT '[]',
      union_updated_at TIMESTAMPTZ,
      rate_minute BIGINT NOT NULL DEFAULT 0,
      rate_count INTEGER NOT NULL DEFAULT 0 CHECK (rate_count >= 0)
    )
    """,
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS activity_revision BIGINT NOT NULL DEFAULT 0",
    """
    CREATE TABLE IF NOT EXISTS user_activity_windows (
      id UUID PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      issued_ms BIGINT NOT NULL,
      revision BIGINT NOT NULL,
      timezone TEXT NOT NULL,
      expires_at TIMESTAMPTZ NOT NULL,
      payload_hash TEXT,
      receipt JSONB,
      CHECK ((payload_hash IS NULL) = (receipt IS NULL))
    )
    """,
    "CREATE INDEX IF NOT EXISTS user_activity_windows_owner ON user_activity_windows(user_id)",
    "CREATE INDEX IF NOT EXISTS user_activity_windows_expiry ON user_activity_windows(expires_at)",
    """
    CREATE TABLE IF NOT EXISTS user_activity_days (
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      local_date DATE NOT NULL,
      timezone TEXT NOT NULL,
      active_ms BIGINT NOT NULL DEFAULT 0 CHECK (active_ms >= 0),
      coverage_flags INTEGER NOT NULL DEFAULT 1 CHECK (coverage_flags BETWEEN 1 AND 31),
      revision BIGINT NOT NULL DEFAULT 0,
      PRIMARY KEY(user_id,local_date,timezone)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_read_credit_sources (
      credit_id BIGINT PRIMARY KEY REFERENCES user_read_credits(id) ON DELETE CASCADE,
      title TEXT NOT NULL,
      summary TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_daily_visit_state (
      user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      last_credited_date DATE,
      current_streak_days INTEGER NOT NULL DEFAULT 0 CHECK (current_streak_days >= 0),
      best_streak_days INTEGER NOT NULL DEFAULT 0 CHECK (best_streak_days >= current_streak_days),
      next_credit_at TIMESTAMPTZ,
      CHECK ((last_credited_date IS NULL AND next_credit_at IS NULL AND current_streak_days = 0)
        OR (last_credited_date IS NOT NULL AND next_credit_at IS NOT NULL
            AND current_streak_days > 0))
    )
    """,
    """ALTER TABLE users ADD COLUMN IF NOT EXISTS progress_timezone TEXT
       CONSTRAINT progress_timezone_length
       CHECK (char_length(progress_timezone) BETWEEN 1 AND 255)""",
    """ALTER TABLE users ADD COLUMN IF NOT EXISTS
       daily_welcome_enabled BOOLEAN NOT NULL DEFAULT TRUE""",
    """ALTER TABLE users ADD COLUMN IF NOT EXISTS
       reward_animations_enabled BOOLEAN NOT NULL DEFAULT TRUE""",
    """
    CREATE TABLE IF NOT EXISTS user_daily_visits (
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      local_date DATE NOT NULL,
      timezone TEXT NOT NULL CHECK (char_length(timezone) BETWEEN 1 AND 255),
      first_visited_at TIMESTAMPTZ NOT NULL,
      credited BOOLEAN NOT NULL DEFAULT FALSE,
      visit_kind TEXT CHECK (visit_kind IN ('first', 'continuing', 'restart')),
      welcome_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (welcome_status IN ('pending', 'claimed', 'suppressed')),
      welcome_consumed_at TIMESTAMPTZ,
      PRIMARY KEY (user_id, local_date),
      CHECK (credited = (visit_kind IS NOT NULL)),
      CHECK ((welcome_status = 'pending' AND welcome_consumed_at IS NULL)
        OR (welcome_status IN ('claimed', 'suppressed') AND welcome_consumed_at IS NOT NULL)),
      CHECK (welcome_status <> 'claimed' OR credited)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_reward_groups (
      id UUID PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      source_key TEXT NOT NULL CHECK (char_length(source_key) BETWEEN 1 AND 200),
      kind TEXT NOT NULL CHECK (kind IN ('live', 'historical_intro')),
      recorded_at TIMESTAMPTZ NOT NULL,
      claimed_at TIMESTAMPTZ,
      acknowledged_at TIMESTAMPTZ,
      summary JSONB,
      UNIQUE (user_id, source_key), UNIQUE (user_id, id),
      CHECK (acknowledged_at IS NULL OR claimed_at IS NOT NULL),
      CHECK ((kind = 'live' AND summary IS NULL)
        OR (kind = 'historical_intro' AND summary IS NOT NULL AND jsonb_typeof(summary) = 'object'))
    )
    """,
    """CREATE INDEX IF NOT EXISTS user_reward_groups_pending
       ON user_reward_groups(user_id, recorded_at, id) WHERE claimed_at IS NULL""",
    """
    CREATE TABLE IF NOT EXISTS user_historical_credit_state (
      user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      policy_version TEXT NOT NULL CHECK (policy_version = 'historical-v1'),
      cutoff_at TIMESTAMPTZ NOT NULL,
      protection_ref TEXT NOT NULL CHECK (char_length(protection_ref) BETWEEN 1 AND 200),
      upper_article_id BIGINT NOT NULL CHECK (upper_article_id >= 0),
      cursor_article_id BIGINT NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running','complete')),
      scanned BIGINT NOT NULL DEFAULT 0 CHECK (scanned >= 0),
      eligible BIGINT NOT NULL DEFAULT 0 CHECK (eligible >= 0 AND eligible <= scanned),
      credited_reads BIGINT NOT NULL DEFAULT 0
        CHECK (credited_reads >= 0 AND credited_reads <= eligible),
      preserved_rewards BIGINT NOT NULL CHECK (preserved_rewards >= 0),
      completed_at TIMESTAMPTZ,
      CHECK (cursor_article_id BETWEEN 0 AND upper_article_id),
      CHECK ((status = 'complete') = (completed_at IS NOT NULL))
    )
    """,
    "ALTER TABLE user_achievements ADD COLUMN IF NOT EXISTS earned_at TIMESTAMPTZ",
    """ALTER TABLE user_achievements ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'legacy'
       CONSTRAINT user_achievements_origin
       CHECK (origin IN ('live', 'historical', 'import', 'legacy'))""",
    "ALTER TABLE user_achievements ADD COLUMN IF NOT EXISTS reward_group_id UUID",
    """DO $$ BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_constraint
          WHERE conrelid = 'user_achievements'::regclass
          AND conname = 'user_achievements_earned_time') THEN
        ALTER TABLE user_achievements ADD CONSTRAINT user_achievements_earned_time
          CHECK ((origin = 'live' AND earned_at IS NOT NULL)
              OR (origin <> 'live' AND earned_at IS NULL));
        ALTER TABLE user_achievements ADD CONSTRAINT user_achievements_live_group
          CHECK (reward_group_id IS NULL OR origin = 'live');
        ALTER TABLE user_achievements ADD CONSTRAINT user_achievements_group_owner
          FOREIGN KEY (user_id, reward_group_id) REFERENCES user_reward_groups(user_id, id)
          DEFERRABLE INITIALLY DEFERRED;
      END IF;
    END $$""",
    """CREATE INDEX IF NOT EXISTS user_achievements_group
       ON user_achievements(user_id, reward_group_id) WHERE reward_group_id IS NOT NULL""",
    """
    CREATE TABLE IF NOT EXISTS scheduled_job_runs (
      id           SERIAL PRIMARY KEY,
      job_name     TEXT NOT NULL,
      started_at   TIMESTAMPTZ NOT NULL,
      finished_at  TIMESTAMPTZ,
      duration_ms  INTEGER,
      status       TEXT NOT NULL,
      message      TEXT
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_scheduled_job_runs_job_started"
        " ON scheduled_job_runs(job_name, started_at DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS user_otps (
      id         SERIAL PRIMARY KEY,
      user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      otp_hash   TEXT NOT NULL,
      expires_at TIMESTAMPTZ NOT NULL,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_otps_user ON user_otps(user_id, expires_at DESC)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_guest BOOLEAN NOT NULL DEFAULT FALSE",
    (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS podcast_feed_token_version"
        " INTEGER NOT NULL DEFAULT 1"
    ),
    """
    CREATE TABLE IF NOT EXISTS user_tags (
      id         SERIAL PRIMARY KEY,
      user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      name       TEXT NOT NULL,
      color      TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE (user_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS article_tags (
      user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      article_id BIGINT  NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      tag_id     INTEGER NOT NULL REFERENCES user_tags(id) ON DELETE CASCADE,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY (user_id, article_id, tag_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_article_tags_user_tag ON article_tags(user_id, tag_id)",
    "CREATE INDEX IF NOT EXISTS idx_article_tags_article ON article_tags(article_id)",
    """
    CREATE TABLE IF NOT EXISTS user_saved_searches (
      id         SERIAL PRIMARY KEY,
      user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      name       TEXT NOT NULL,
      filters    JSONB NOT NULL DEFAULT '{}'::jsonb,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE (user_id, name)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_user_saved_searches_user"
        " ON user_saved_searches(user_id, updated_at DESC)"
    ),
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS recap_enabled BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS recap_day TEXT NOT NULL DEFAULT 'mon'",
    """
    CREATE TABLE IF NOT EXISTS user_weekly_recaps (
      id          SERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      week_start  DATE NOT NULL,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      data        JSONB NOT NULL DEFAULT '{}'::jsonb,
      narrative   TEXT,
      UNIQUE (user_id, week_start)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_user_weekly_recaps_user"
        " ON user_weekly_recaps(user_id, week_start DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS reading_list_items (
      id             BIGSERIAL PRIMARY KEY,
      user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      url            TEXT NOT NULL,
      normalized_url TEXT NOT NULL,
      title          TEXT,
      description    TEXT,
      image_url      TEXT,
      site_name      TEXT,
      kind           TEXT NOT NULL DEFAULT 'link'
        CHECK(kind IN ('article','video','channel','link')),
      fetch_status   TEXT NOT NULL DEFAULT 'pending'
        CHECK(fetch_status IN ('pending','ok','error')),
      fetch_error    TEXT,
      fetched_at     TIMESTAMPTZ,
      status         TEXT NOT NULL DEFAULT 'unread'
        CHECK(status IN ('unread','done','archived')),
      priority       INTEGER NOT NULL DEFAULT 0,
      note           TEXT,
      created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      done_at        TIMESTAMPTZ,
      UNIQUE (user_id, normalized_url)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_reading_list_items_user_status"
        " ON reading_list_items(user_id, status, priority)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_reading_list_items_fetch_status"
        " ON reading_list_items(fetch_status)"
    ),
    "ALTER TABLE reading_list_items ADD COLUMN IF NOT EXISTS summary TEXT",
    (
        "ALTER TABLE reading_list_items ADD COLUMN IF NOT EXISTS summary_status"
        " TEXT NOT NULL DEFAULT 'pending'"
    ),
    """
    CREATE TABLE IF NOT EXISTS lessons (
      id BIGSERIAL PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      original_url TEXT NOT NULL,
      normalized_url TEXT NOT NULL,
      title TEXT,
      source_name TEXT,
      author TEXT,
      published_at TEXT,
      source_content TEXT,
      lesson_detail JSONB,
      study_artifacts JSONB,
      personal_relevance JSONB,
      relevance_feedback BOOLEAN,
      generation_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(generation_status IN ('pending','complete','failed')),
      generation_error TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE(user_id, normalized_url)
    )
    """,
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS lesson_detail JSONB",
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS study_artifacts JSONB",
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS personal_relevance JSONB",
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS relevance_feedback BOOLEAN",
    "CREATE INDEX IF NOT EXISTS idx_lessons_user_created ON lessons(user_id, created_at DESC)",
    (
        "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS depth TEXT NOT NULL DEFAULT 'normal'"
        " CHECK(depth IN ('tiny','normal','deep','expert'))"
    ),
    (
        "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS persona TEXT NOT NULL DEFAULT 'developer'"
        " CHECK(persona IN ('developer','product_builder','new_to_ai','preparing_talk'))"
    ),
    (
        "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS podcast_status TEXT"
        " CHECK(podcast_status IN ('complete','failed'))"
    ),
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS podcast_error TEXT",
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS slide_deck JSONB",
    (
        "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS slide_deck_status TEXT"
        " CHECK(slide_deck_status IN ('complete','failed'))"
    ),
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS slide_deck_error TEXT",
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS infographic JSONB",
    (
        "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS infographic_status TEXT"
        " CHECK(infographic_status IN ('complete','failed'))"
    ),
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS infographic_error TEXT",
    """
    CREATE TABLE IF NOT EXISTS lesson_generations (
      id BIGSERIAL PRIMARY KEY,
      lesson_id BIGINT NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
      depth TEXT NOT NULL CHECK(depth IN ('tiny','normal','deep','expert')),
      persona TEXT NOT NULL
        CHECK(persona IN ('developer','product_builder','new_to_ai','preparing_talk')),
      lesson_detail JSONB,
      generation_status TEXT NOT NULL
        CHECK(generation_status IN ('complete','failed')),
      generation_error TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_lesson_generations_lesson_created"
        " ON lesson_generations(lesson_id, created_at DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS lesson_graph_nodes (
      id BIGSERIAL PRIMARY KEY,
      lesson_id BIGINT NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      node_key TEXT NOT NULL,
      name TEXT NOT NULL,
      node_type TEXT NOT NULL
        CHECK(node_type IN ('concept','entity','article','briefing')),
      source_field TEXT NOT NULL,
      related_article_id BIGINT REFERENCES articles(id) ON DELETE SET NULL,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE(lesson_id, node_key)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_lesson_graph_nodes_user"
        " ON lesson_graph_nodes(user_id, lesson_id)"
    ),
    """
    CREATE TABLE IF NOT EXISTS lesson_graph_edges (
      id BIGSERIAL PRIMARY KEY,
      lesson_id BIGINT NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      source_key TEXT NOT NULL,
      target_key TEXT NOT NULL,
      relationship_type TEXT NOT NULL,
      label TEXT NOT NULL,
      confidence REAL NOT NULL DEFAULT 1.0,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE(lesson_id, source_key, target_key, relationship_type)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_lesson_graph_edges_user"
        " ON lesson_graph_edges(user_id, lesson_id)"
    ),
    """
    CREATE TABLE IF NOT EXISTS user_lesson_suggestion_dismissals (
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      article_id  BIGINT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      dismissed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      PRIMARY KEY (user_id, article_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_action_runs (
      id          BIGSERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      query       TEXT NOT NULL,
      plan        JSONB NOT NULL DEFAULT '{}'::jsonb,
      status      TEXT NOT NULL DEFAULT 'proposed'
        CHECK(status IN ('proposed','approved','executed','cancelled','failed')),
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_agent_action_runs_user"
        " ON agent_action_runs(user_id, created_at DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS agent_action_steps (
      id             BIGSERIAL PRIMARY KEY,
      run_id         BIGINT NOT NULL REFERENCES agent_action_runs(id) ON DELETE CASCADE,
      ordinal        INTEGER NOT NULL,
      tool           TEXT NOT NULL,
      article_id     INTEGER REFERENCES articles(id) ON DELETE SET NULL,
      args           JSONB NOT NULL DEFAULT '{}'::jsonb,
      status         TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','executed','failed','skipped')),
      result_summary TEXT,
      created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE (run_id, ordinal)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_agent_action_steps_run ON agent_action_steps(run_id, ordinal)",
    """
    CREATE TABLE IF NOT EXISTS user_ai_watchlists (
      id           SERIAL PRIMARY KEY,
      user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      label        TEXT NOT NULL,
      query        TEXT NOT NULL,
      threshold    DOUBLE PRECISION NOT NULL DEFAULT 0.5,
      enabled      BOOLEAN NOT NULL DEFAULT TRUE,
      notify_push  BOOLEAN NOT NULL DEFAULT TRUE,
      created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      CHECK (threshold >= 0 AND threshold <= 1)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_user_ai_watchlists_user"
        " ON user_ai_watchlists(user_id, enabled)"
    ),
    """
    CREATE TABLE IF NOT EXISTS user_ai_nudges (
      id           BIGSERIAL PRIMARY KEY,
      user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      watchlist_id INTEGER NOT NULL REFERENCES user_ai_watchlists(id) ON DELETE CASCADE,
      article_id   BIGINT  NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
      score        DOUBLE PRECISION NOT NULL,
      explanation  TEXT,
      created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE (user_id, watchlist_id, article_id)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_user_ai_nudges_user"
        " ON user_ai_nudges(user_id, created_at DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS briefing_agent_runs (
      id           BIGSERIAL PRIMARY KEY,
      briefing_id  INTEGER REFERENCES briefings(id) ON DELETE CASCADE,
      user_id      INTEGER REFERENCES users(id) ON DELETE CASCADE,
      status       TEXT NOT NULL DEFAULT 'running'
        CHECK(status IN ('running','complete','failed')),
      failed_stage TEXT,
      error        TEXT,
      created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_briefing_agent_runs_briefing"
        " ON briefing_agent_runs(briefing_id)"
    ),
    """
    CREATE TABLE IF NOT EXISTS briefing_agent_steps (
      id           BIGSERIAL PRIMARY KEY,
      run_id       BIGINT NOT NULL REFERENCES briefing_agent_runs(id) ON DELETE CASCADE,
      stage        TEXT NOT NULL,
      ordinal      INTEGER NOT NULL,
      status       TEXT NOT NULL DEFAULT 'running'
        CHECK(status IN ('running','complete','failed')),
      model        TEXT,
      latency_ms   INTEGER,
      error        TEXT,
      created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE (run_id, ordinal)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_briefing_agent_steps_run"
        " ON briefing_agent_steps(run_id, ordinal)"
    ),
    """
    CREATE TABLE IF NOT EXISTS user_ai_memories (
      id          BIGSERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      memory_type TEXT NOT NULL DEFAULT 'preference',
      content     TEXT NOT NULL,
      source      TEXT NOT NULL DEFAULT 'explicit',
      confidence  DOUBLE PRECISION NOT NULL DEFAULT 1.0,
      active      BOOLEAN NOT NULL DEFAULT TRUE,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      CHECK (confidence >= 0 AND confidence <= 1)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_user_ai_memories_user_active"
        " ON user_ai_memories(user_id, active, updated_at DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS user_ai_memory_events (
      id          BIGSERIAL PRIMARY KEY,
      user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      memory_id   BIGINT REFERENCES user_ai_memories(id) ON DELETE SET NULL,
      event_type  TEXT NOT NULL,
      source      TEXT NOT NULL,
      content     TEXT NOT NULL,
      metadata    JSONB NOT NULL DEFAULT '{}'::jsonb,
      created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_user_ai_memory_events_user"
        " ON user_ai_memory_events(user_id, created_at DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS ai_eval_examples (
      id                  BIGSERIAL PRIMARY KEY,
      feature             TEXT NOT NULL,
      prompt_version      TEXT NOT NULL DEFAULT 'local',
      model_version       TEXT NOT NULL DEFAULT 'local',
      input               JSONB NOT NULL DEFAULT '{}'::jsonb,
      expected_properties JSONB NOT NULL DEFAULT '{}'::jsonb,
      source_trace_id     TEXT,
      feedback_helpful    BOOLEAN,
      created_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
      created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_eval_examples_feature ON ai_eval_examples(feature)",
    """
    CREATE TABLE IF NOT EXISTS ai_eval_runs (
      id             BIGSERIAL PRIMARY KEY,
      feature        TEXT,
      prompt_version TEXT NOT NULL DEFAULT 'local',
      model_version  TEXT NOT NULL DEFAULT 'local',
      status         TEXT NOT NULL DEFAULT 'running'
                       CHECK(status IN ('running','passed','failed')),
      total          INTEGER NOT NULL DEFAULT 0,
      passed         INTEGER NOT NULL DEFAULT 0,
      failed         INTEGER NOT NULL DEFAULT 0,
      started_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      finished_at    TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_eval_runs_started ON ai_eval_runs(started_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS ai_eval_results (
      id              BIGSERIAL PRIMARY KEY,
      run_id          BIGINT NOT NULL REFERENCES ai_eval_runs(id) ON DELETE CASCADE,
      example_id      BIGINT NOT NULL REFERENCES ai_eval_examples(id) ON DELETE CASCADE,
      output          JSONB NOT NULL DEFAULT '{}'::jsonb,
      score           DOUBLE PRECISION NOT NULL DEFAULT 0,
      passed          BOOLEAN NOT NULL DEFAULT FALSE,
      failure_reason  TEXT,
      created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_eval_results_run ON ai_eval_results(run_id)",
    """
    CREATE TABLE IF NOT EXISTS mcp_tokens (
      id            BIGSERIAL PRIMARY KEY,
      user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      name          TEXT NOT NULL,
      token_hash    TEXT NOT NULL UNIQUE,
      token_prefix  TEXT NOT NULL,
      scopes        TEXT NOT NULL DEFAULT 'search,read,ask,briefings',
      created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      last_used_at  TIMESTAMPTZ,
      revoked_at    TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mcp_tokens_user ON mcp_tokens(user_id, created_at DESC)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS analytics_enabled BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE article_shares ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ",
    (
        "CREATE INDEX IF NOT EXISTS idx_article_shares_sender"
        " ON article_shares(from_user_id, created_at DESC)"
    ),
    (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS briefing_include_reading_list"
        " BOOLEAN NOT NULL DEFAULT FALSE"
    ),
    (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS briefing_reading_list_limit"
        " INTEGER NOT NULL DEFAULT 3"
    ),
    """
    CREATE TABLE IF NOT EXISTS greader_tokens (
      id            BIGSERIAL PRIMARY KEY,
      user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      name          TEXT NOT NULL,
      token_hash    TEXT NOT NULL UNIQUE,
      token_prefix  TEXT NOT NULL,
      created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      last_used_at  TIMESTAMPTZ,
      revoked_at    TIMESTAMPTZ
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_greader_tokens_user"
        " ON greader_tokens(user_id, created_at DESC)"
    ),
    "ALTER TABLE briefings ADD COLUMN IF NOT EXISTS trace_id TEXT",
    """
    CREATE TABLE IF NOT EXISTS ai_feedback (
      id           BIGSERIAL PRIMARY KEY,
      user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      subject_type TEXT NOT NULL CHECK (subject_type IN ('briefing', 'recommendation')),
      subject_id   BIGINT NOT NULL,
      article_id   BIGINT REFERENCES articles(id) ON DELETE SET NULL,
      verdict      SMALLINT NOT NULL CHECK (verdict IN (-1, 1)),
      comment      TEXT,
      created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_feedback_subject ON ai_feedback(subject_type, subject_id)",
    # Two partial unique indexes instead of one plain UNIQUE constraint: Postgres
    # treats NULLs as distinct in a unique constraint, so a plain
    # UNIQUE(user_id, subject_type, subject_id, article_id) would let a user
    # insert unlimited duplicate whole-briefing rows (article_id IS NULL).
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_feedback_unique_item"
        " ON ai_feedback(user_id, subject_type, subject_id, article_id)"
        " WHERE article_id IS NOT NULL"
    ),
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_feedback_unique_subject"
        " ON ai_feedback(user_id, subject_type, subject_id) WHERE article_id IS NULL"
    ),
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS lesson_recap_enabled BOOLEAN NOT NULL DEFAULT TRUE",
    """
    CREATE TABLE IF NOT EXISTS user_lesson_recaps (
      id            SERIAL PRIMARY KEY,
      user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      week_start    DATE NOT NULL,
      created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      data          JSONB NOT NULL DEFAULT '{}'::jsonb,
      narrative     TEXT,
      podcast_status TEXT CHECK(podcast_status IN ('complete','failed')),
      podcast_error TEXT,
      UNIQUE (user_id, week_start)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_user_lesson_recaps_user"
        " ON user_lesson_recaps(user_id, week_start DESC)"
    ),
    "ALTER TABLE ai_feedback DROP CONSTRAINT IF EXISTS ai_feedback_subject_type_check",
    (
        "ALTER TABLE ai_feedback ADD CONSTRAINT ai_feedback_subject_type_check"
        " CHECK (subject_type IN ('briefing', 'recommendation', 'lesson'))"
    ),
    """
    CREATE TABLE IF NOT EXISTS learning_agent_runs (
      id               BIGSERIAL PRIMARY KEY,
      lesson_id        BIGINT REFERENCES lessons(id) ON DELETE CASCADE,
      user_id          INTEGER REFERENCES users(id) ON DELETE CASCADE,
      status           TEXT NOT NULL DEFAULT 'running'
        CHECK(status IN ('running','complete','failed')),
      prompt_version   TEXT NOT NULL DEFAULT 'local',
      model_version    TEXT NOT NULL DEFAULT 'local',
      config           JSONB NOT NULL DEFAULT '{}'::jsonb,
      retry_count      INTEGER NOT NULL DEFAULT 0,
      total_latency_ms INTEGER,
      total_tokens     INTEGER,
      cost_usd         DOUBLE PRECISION,
      failed_step      TEXT,
      error            TEXT,
      created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_learning_agent_runs_lesson"
        " ON learning_agent_runs(lesson_id, created_at DESC)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_learning_agent_runs_user"
        " ON learning_agent_runs(user_id, created_at DESC)"
    ),
    """
    CREATE TABLE IF NOT EXISTS learning_agent_steps (
      id                 BIGSERIAL PRIMARY KEY,
      run_id             BIGINT NOT NULL REFERENCES learning_agent_runs(id) ON DELETE CASCADE,
      step               TEXT NOT NULL
        CHECK(step IN ('fetch','extraction','synthesis','citation_verification','persistence')),
      ordinal            INTEGER NOT NULL,
      status             TEXT NOT NULL DEFAULT 'running'
        CHECK(status IN ('running','complete','failed','retry')),
      model              TEXT,
      latency_ms         INTEGER,
      prompt_tokens      INTEGER,
      completion_tokens  INTEGER,
      cost_usd           DOUBLE PRECISION,
      error              TEXT,
      created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      UNIQUE (run_id, ordinal)
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_learning_agent_steps_run"
        " ON learning_agent_steps(run_id, ordinal)"
    ),
]

# Runs after POSTGRES_SCHEMA/POSTGRES_MULTIUSER_SCHEMA and the embedding_vec
# backfill (see init_db): building the ANN index before backfill would make
# every backfill UPDATE pay index-maintenance cost, and dropping the legacy
# BLOB column before backfill would destroy the data it reads from.
POSTGRES_POST_BACKFILL_SCHEMA = [
    """
    CREATE INDEX IF NOT EXISTS idx_articles_embedding_vec_hnsw
      ON articles USING hnsw (embedding_vec vector_cosine_ops)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_article_embeddings_vec_hnsw
      ON article_embeddings USING hnsw (embedding_vec vector_cosine_ops)
    """,
    "ALTER TABLE articles DROP COLUMN IF EXISTS embedding",
]


def _validate_postgres_url(url: str) -> str:
    if not url.startswith(POSTGRES_PREFIXES):
        message = f"DATABASE_URL must start with 'postgresql://' or 'postgres://'; got: {url!r}"
        raise RuntimeError(message)
    return url


def active_database_url(database_url: str | None = None) -> str:
    """Resolve the PostgreSQL DSN from arguments or environment variables."""
    if database_url is not None:
        return _validate_postgres_url(database_url)
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        return _validate_postgres_url(env_url)
    host = os.getenv("POSTGRES_HOST")
    if not host:
        message = "Postgres is required: set DATABASE_URL or POSTGRES_HOST"
        raise RuntimeError(message)
    user = os.getenv("POSTGRES_USER", "news_dashboard")
    password = os.getenv("POSTGRES_PASSWORD", "")
    database = os.getenv("POSTGRES_DB", "news_dashboard")
    port = os.getenv("POSTGRES_PORT", "5432")
    encoded_user = quote(user, safe="")
    encoded_password = quote(password, safe="")
    encoded_database = quote(database, safe="")
    return f"postgresql://{encoded_user}:{encoded_password}@{host}:{port}/{encoded_database}"


def describe_database(database_url: str | None = None) -> str:
    url = active_database_url(database_url)
    parts = urlsplit(url)
    if parts.password:
        host = parts.hostname or ""
        netloc = f"{parts.username}:***@{host}"
        if parts.port:
            netloc += f":{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return url


def _pool_int_setting(name: str, default: int, *, minimum: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        message = f"{name} must be an integer"
        raise DatabasePoolConfigError(message) from exc
    if value < minimum:
        message = f"{name} must be at least {minimum}"
        raise DatabasePoolConfigError(message)
    return value


def _pool_float_setting(name: str, default: float, *, minimum: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        message = f"{name} must be a number"
        raise DatabasePoolConfigError(message) from exc
    if value < minimum:
        message = f"{name} must be at least {minimum:g}"
        raise DatabasePoolConfigError(message)
    return value


def _pool_settings() -> tuple[int, int, float, float]:
    min_size = _pool_int_setting("DB_POOL_MIN_SIZE", 1, minimum=0)
    max_size = _pool_int_setting("DB_POOL_MAX_SIZE", 8, minimum=1)
    if min_size > max_size:
        message = "DB_POOL_MIN_SIZE must be less than or equal to DB_POOL_MAX_SIZE"
        raise DatabasePoolConfigError(message)
    timeout = _pool_float_setting("DB_POOL_TIMEOUT_SECONDS", 5.0, minimum=0.1)
    max_lifetime = _pool_float_setting("DB_POOL_MAX_LIFETIME_SECONDS", 1800.0, minimum=1.0)
    return min_size, max_size, timeout, max_lifetime


def _connect_retry_window_seconds() -> float:
    try:
        max_attempts = max(1, int(os.getenv("DB_CONNECT_MAX_ATTEMPTS", "30")))
    except ValueError:
        max_attempts = 30
    try:
        delay = max(0.0, float(os.getenv("DB_CONNECT_RETRY_DELAY_SECONDS", "2.0")))
    except ValueError:
        delay = 2.0
    return max(1.0, max_attempts * delay)


def open_connection_pool(database_url: str | None = None) -> None:
    """Open the process-local runtime PostgreSQL connection pool."""
    global _POOL, _POOL_DSN  # noqa: PLW0603
    dsn = active_database_url(database_url)
    min_size, max_size, timeout, max_lifetime = _pool_settings()
    with _POOL_LOCK:
        if _POOL is not None and dsn == _POOL_DSN:
            return
        if _POOL is not None:
            _POOL.close(timeout=timeout)
        pool: ConnectionPool[Any] = ConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            max_lifetime=max_lifetime,
            kwargs={"row_factory": dict_row, "prepare_threshold": None},
            open=False,
        )
        pool.open(wait=True, timeout=_connect_retry_window_seconds())
        _POOL = pool
        _POOL_DSN = dsn


def close_connection_pool() -> None:
    """Close the process-local runtime PostgreSQL connection pool."""
    global _POOL, _POOL_DSN  # noqa: PLW0603
    with _POOL_LOCK:
        pool = _POOL
        _POOL = None
        _POOL_DSN = None
    if pool is not None:
        _timeout = _pool_float_setting("DB_POOL_CLOSE_TIMEOUT_SECONDS", 5.0, minimum=0.1)
        pool.close(timeout=_timeout)


def _runtime_pool(database_url: str | None) -> ConnectionPool[Any]:
    dsn = active_database_url(database_url)
    with _POOL_LOCK:
        pool = _POOL
        pool_dsn = _POOL_DSN
    if pool is None or pool_dsn != dsn:
        open_connection_pool(database_url)
        with _POOL_LOCK:
            pool = _POOL
    if pool is None:  # pragma: no cover
        message = "PostgreSQL connection pool was not opened"
        raise RuntimeError(message)
    return pool


def _reset_connection(conn: Any) -> None:
    conn.rollback()
    previous_autocommit = conn.autocommit
    conn.autocommit = True
    try:
        conn.execute(
            "RESET ALL; "
            "SET SESSION AUTHORIZATION DEFAULT; "
            "RESET ROLE; "
            "UNLISTEN *; "
            "SELECT pg_advisory_unlock_all()"
        )
    finally:
        conn.autocommit = previous_autocommit


def _direct_connection_required(db_path: Path | str | None, database_url: str | None) -> bool:
    return isinstance(db_path, Path) or database_url is not None


def _open_connection(database_url: str | None) -> Any:
    """Open a psycopg connection, retrying transient connection failures.

    PostgreSQL may not yet be accepting TCP connections when the app starts
    (a common race in containerized/Kubernetes deployments where the app pod
    comes up before the database). Retry ``OperationalError`` — the
    connection-level failure class — with a fixed backoff before giving up, so
    startup waits the database out instead of crashing. Non-connection errors
    are not retried. Tunable via ``DB_CONNECT_MAX_ATTEMPTS`` and
    ``DB_CONNECT_RETRY_DELAY_SECONDS``.
    """
    dsn = active_database_url(database_url)
    try:
        max_attempts = max(1, int(os.getenv("DB_CONNECT_MAX_ATTEMPTS", "30")))
    except ValueError:
        max_attempts = 30
    try:
        delay = max(0.0, float(os.getenv("DB_CONNECT_RETRY_DELAY_SECONDS", "2.0")))
    except ValueError:
        delay = 2.0
    for attempt in range(1, max_attempts + 1):
        try:
            # ty mis-resolves psycopg's overloaded connect() and infers the
            # default tuple row_factory; mypy and pyrefly both accept dict_row.
            return psycopg.connect(dsn, row_factory=dict_row)  # ty: ignore[invalid-argument-type]
        except psycopg.OperationalError as exc:
            if attempt >= max_attempts:
                raise
            logger.warning(
                "PostgreSQL connection attempt %d/%d failed (%s); retrying in %.1fs",
                attempt,
                max_attempts,
                exc,
                delay,
            )
            time.sleep(delay)
    # Unreachable: range starts at 1 and max_attempts >= 1, so the loop body
    # always runs and either returns or raises.
    message = "PostgreSQL connection retry loop exited without connecting"
    raise RuntimeError(message)  # pragma: no cover


@contextmanager
def connect(
    db_path: Path | str | None = None,
    database_url: str | None = None,
) -> Generator[Any]:
    """Open a PostgreSQL connection using psycopg-native SQL and parameters."""
    if isinstance(db_path, str) and db_path.startswith(POSTGRES_PREFIXES):
        database_url = db_path
        db_path = None
    use_direct_connection = _direct_connection_required(db_path, database_url)
    pool: ConnectionPool[Any] | None = None
    if use_direct_connection:
        conn = _open_connection(database_url)
    else:
        pool = _runtime_pool(database_url)
        try:
            conn = pool.getconn(timeout=_pool_settings()[2])
        except PoolTimeout:
            logger.exception("Timed out acquiring PostgreSQL connection from runtime pool")
            raise
    try:
        if isinstance(db_path, Path):
            schema = _schema_name(db_path)
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            _register_path_test_schema(schema, database_url)
            # `public` stays on the path (after the test schema) so extension
            # types/operators pgvector installs there — e.g. `vector`,
            # `<=>` — resolve even though tables/functions still isolate per
            # test schema.
            conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if pool is None:
            conn.close()
        else:
            try:
                _reset_connection(conn)
            finally:
                pool.putconn(conn)


def _unpack_embedding_blob(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"{n}f", blob))


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


def _backfill_embedding_vectors(
    db_path: Path | str | None,
    database_url: str | None,
    batch_size: int = 500,
) -> int:
    """Migrate pre-pgvector BLOB embeddings into the embedding_vec column.

    Runs on every init_db call; a no-op once every legacy BLOB has a vector
    (or the legacy `embedding` column has already been dropped). Batches so a
    large existing archive doesn't hold one long-running transaction.
    """
    total = 0
    while True:
        with connect(db_path, database_url=database_url) as conn:
            has_column = conn.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'articles' AND column_name = 'embedding'
                """
            ).fetchone()
            if not has_column:
                return total
            rows = conn.execute(
                """
                SELECT id, embedding FROM articles
                WHERE embedding IS NOT NULL AND embedding_vec IS NULL
                LIMIT %s
                """,
                (batch_size,),
            ).fetchall()
            if not rows:
                return total
            for row in rows:
                vector = _unpack_embedding_blob(bytes(row["embedding"]))
                conn.execute(
                    "UPDATE articles SET embedding_vec = %s::vector WHERE id = %s",
                    (_vector_literal(vector), row["id"]),
                )
            total += len(rows)


def _run_schema_statements(
    statements: list[str],
    db_path: Path | str | None,
    database_url: str | None,
) -> int:
    """Run each schema statement in its own transaction and return the count applied.

    Isolating each statement in its own transaction means one failure doesn't
    leave later attempts in an aborted transaction.
    """
    if not statements:
        return 0

    applied = 0
    with connect(db_path, database_url=database_url) as conn:
        for statement in statements:
            try:
                conn.execute(statement)
                conn.commit()
                applied += 1
            except Exception as exc:
                conn.rollback()
                statement_preview = " ".join(statement.split())[:240]
                logger.exception("Schema initialization failed on statement: %s", statement_preview)
                message = f"Schema initialization failed on statement: {statement_preview}"
                raise SchemaInitializationError(message) from exc
    return applied


def _ensure_vector_extension(db_path: Path | str | None, database_url: str | None) -> None:
    """Create the pgvector `vector` extension if it isn't already installed.

    Extensions are database-wide, not schema-scoped, so two concurrent
    init_db() calls against different schemas of the same database (e.g. the
    app Deployment and the ingest CronJob starting together) can both pass
    the "IF NOT EXISTS" check and race to create it; the loser gets a unique
    violation even though the extension now exists either way, so that race
    is treated as success rather than failure.
    """
    try:
        with connect(db_path, database_url=database_url) as conn:
            # Explicit SCHEMA public: db_path-based test connections put a
            # per-test schema first on search_path (see connect()), which
            # would otherwise become the implicit target schema here.
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector SCHEMA public")
    except (psycopg.errors.UniqueViolation, psycopg.errors.DuplicateObject):
        logger.debug("pgvector extension already created by a concurrent init_db call")
    except Exception as exc:
        message = (
            "PostgreSQL is missing the pgvector 'vector' extension. Use the "
            "pgvector/pgvector:pg16 image (or install the vector extension) "
            "instead of stock postgres:16."
        )
        raise SchemaInitializationError(message) from exc


def init_db(db_path: Path | str | None = None, database_url: str | None = None) -> None:
    if isinstance(db_path, str) and db_path.startswith(POSTGRES_PREFIXES):
        database_url = db_path
        db_path = None
    schema_fingerprint = sha256(
        "\0".join(
            POSTGRES_SCHEMA + POSTGRES_MULTIUSER_SCHEMA + POSTGRES_POST_BACKFILL_SCHEMA
        ).encode("utf-8")
    ).hexdigest()
    env_key = (
        database_url
        or os.getenv("DATABASE_URL")
        or "|".join(
            (
                os.getenv("POSTGRES_HOST", ""),
                os.getenv("POSTGRES_PORT", ""),
                os.getenv("POSTGRES_DB", ""),
                os.getenv("POSTGRES_USER", ""),
            )
        )
    )
    cache_key = (
        str(db_path or ""),
        env_key,
        schema_fingerprint,
    )
    with _INIT_DB_LOCK:
        if cache_key in _INITIALIZED_DATABASES:
            return

    lock_key = int.from_bytes(
        sha256(f"news-dashboard-schema:{cache_key!r}".encode()).digest()[:8],
        byteorder="big",
        signed=True,
    )
    use_advisory_lock = getattr(connect, "__module__", __name__) == __name__
    lock_context: Any | None = None
    lock_conn = None
    if use_advisory_lock:
        lock_context = connect(db_path, database_url=database_url)
        lock_conn = lock_context.__enter__()
        lock_conn.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
        lock_conn.commit()
    try:
        with _INIT_DB_LOCK:
            if cache_key in _INITIALIZED_DATABASES:
                return

        _ensure_vector_extension(db_path, database_url)

        # Each statement runs in its own transaction so one failed statement does
        # not leave later attempts in an aborted transaction.
        applied = _run_schema_statements(
            POSTGRES_SCHEMA + POSTGRES_MULTIUSER_SCHEMA, db_path, database_url
        )

        # Backfill embedding_vec from any pre-migration BLOB embeddings before
        # building the ANN index and dropping the legacy column, so no data
        # is lost and the index is built once, over final data.
        _backfill_embedding_vectors(db_path, database_url)

        applied += _run_schema_statements(POSTGRES_POST_BACKFILL_SCHEMA, db_path, database_url)
    finally:
        if lock_conn is not None:
            if lock_context is None:
                message = "Schema advisory lock context missing"
                raise RuntimeError(message)
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
            lock_context.__exit__(None, None, None)
    if applied > 0:
        with _INIT_DB_LOCK:
            _INITIALIZED_DATABASES.add(cache_key)


def _schema_name(token: Path) -> str:
    digest = sha256(str(token).encode("utf-8")).hexdigest()[:16]
    return f"test_{digest}"


def _path_test_schema_registry_key(database_url: str | None) -> str:
    dsn = database_url or os.environ.get("DATABASE_URL") or ""
    if not dsn:
        return ""
    parsed = urlsplit(dsn)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _register_path_test_schema(schema: str, database_url: str | None) -> None:
    registry_key = _path_test_schema_registry_key(database_url)
    with _PATH_TEST_SCHEMAS_LOCK:
        _PATH_TEST_SCHEMAS_CREATED.setdefault(registry_key, set()).add(schema)
    registry_file = os.environ.get("NEWS_DASHBOARD_PATH_TEST_SCHEMA_REGISTRY")
    if registry_file:
        with Path(registry_file).open("a", encoding="utf-8") as handle:
            handle.write(f"{registry_key}\t{schema}\n")


def drop_registered_path_test_schemas(database_url: str | None = None) -> None:
    """Drop hash-style schemas created by Path-backed test connections."""
    registry_key = _path_test_schema_registry_key(database_url)
    with _PATH_TEST_SCHEMAS_LOCK:
        schemas = sorted(_PATH_TEST_SCHEMAS_CREATED.pop(registry_key, set()))
    if not schemas:
        return

    drop_path_test_schemas(schemas, database_url)


def drop_path_test_schemas(schemas: Sequence[str], database_url: str | None = None) -> None:
    """Drop the given hash-style Path-backed test schemas."""
    if not schemas:
        return
    try:
        with _open_connection(database_url) as conn:
            for schema in schemas:
                conn.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
                )
                conn.commit()
    except Exception:
        with _PATH_TEST_SCHEMAS_LOCK:
            registry_key = _path_test_schema_registry_key(database_url)
            _PATH_TEST_SCHEMAS_CREATED.setdefault(registry_key, set()).update(schemas)
        raise


def get_setting(key: str, default: str | None = None) -> str | None:
    """Read a value from the settings table."""
    try:
        with connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
            if row:
                return str(row["value"])
    except Exception:
        logger.debug("Could not read setting %r; using default", key)
    return default


def set_setting(key: str, value: str) -> None:
    """Upsert a key/value pair in the settings table."""
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO settings(key, value) VALUES(%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            (key, value),
        )


def row_to_dict(row: Any) -> dict[str, Any]:
    """Convert a psycopg dict row into a plain dict."""
    if isinstance(row, Mapping):
        return dict(row)
    return {key: row[key] for key in row}


def placeholders(values: Sequence[Any]) -> str:
    """Return psycopg placeholders for a non-empty dynamic SQL list."""
    if not values:
        message = "placeholders() requires at least one value"
        raise ValueError(message)
    return ", ".join("%s" for _ in values)


def insert_article_sql() -> str:
    return """
        INSERT INTO articles(
          url, canonical_url, title, source_slug, source_name, category, kind,
          published_at, summary, reason, importance_score, tags,
          original_title, original_body, detected_lang
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (url) DO NOTHING
        """


def search_articles_sql(terms: list[str], limit: int) -> tuple[str, list[Any]]:
    if not terms:
        return "SELECT * FROM articles ORDER BY discovered_at DESC LIMIT %s", [limit]
    clauses = []
    params: list[Any] = []
    for term in terms:
        like = f"%{term}%"
        clauses.append(
            "(title ILIKE %s OR summary ILIKE %s OR tags ILIKE %s"
            " OR source_name ILIKE %s OR reason ILIKE %s)"
        )
        params.extend([like, like, like, like, like])
    params.append(limit)
    where = " AND ".join(clauses)
    sql = (
        f"SELECT * FROM articles WHERE {where} "
        "ORDER BY importance_score DESC, discovered_at DESC LIMIT %s"
    )
    return sql, params
