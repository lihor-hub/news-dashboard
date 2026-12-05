from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import psycopg

from news_dashboard.article_visibility import get_visible_article_row
from news_dashboard.db import connect, init_db, insert_article_sql, placeholders, row_to_dict
from news_dashboard.ingest_events import ingest_events
from news_dashboard.prompt_catalog import get_chat_prompt
from news_dashboard.recommendations import COLD_START_MODEL_VERSION
from news_dashboard.social_posts import canonical_x_status_url
from news_dashboard.sources.service import DEFAULT_SOURCES, SourceDefinition
from news_dashboard.url_safety import (
    UnsafeUrlError,
    open_server_fetch_url,
)

_MEDIA_SUMMARY_PROMPT = get_chat_prompt("summarize-media-article")

try:
    from rapidfuzz.distance import Levenshtein

    def _title_similarity(a: str, b: str) -> float:
        a, b = a.lower().strip(), b.lower().strip()
        if not a or not b:
            return 0.0
        max_len = max(len(a), len(b))
        dist = Levenshtein.distance(a, b)
        return 1.0 - dist / max_len
except ImportError:

    def _title_similarity(a: str, b: str) -> float:
        # Fallback: simple token-overlap Jaccard similarity
        sa = set(a.lower().split())
        sb = set(b.lower().split())
        if not sa or not sb:
            return 0.0
        return len(sa & sb) / len(sa | sb)


logger = logging.getLogger(__name__)

DEDUP_TITLE_THRESHOLD = 0.85
VALID_STATUSES = frozenset({"new", "read", "saved", "skipped", "archived"})
VALID_STATES = frozenset({"today", "later", "done", "skipped", "archived"})

# (from_state, to_state) pairs that are permitted
_ALLOWED_TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("today", "done"),
        ("today", "later"),
        ("today", "skipped"),
        ("today", "archived"),
        ("later", "today"),
        ("later", "done"),
        ("later", "skipped"),
        ("later", "archived"),
        ("done", "archived"),
        ("done", "today"),
        ("skipped", "today"),
        ("skipped", "archived"),
        ("archived", "today"),
        ("archived", "done"),
    }
)
_INGEST_RUN_LOCK = threading.Lock()


class FeedFetchError(RuntimeError):
    """Raised when a feed could not be fetched or parsed."""


@dataclass(frozen=True)
class SourceIngestOutcome:
    source_name: str
    articles_found: int
    articles_new: int
    duration_seconds: float
    error_message: str | None = None


@dataclass(frozen=True)
class IngestResult:
    results: dict[str, int]
    run_id: int
    total_errors: int

    @property
    def failed_sources(self) -> list[str]:
        return [slug for slug, count in self.results.items() if count < 0]


TRACKING_PARAMS = {
    "ref",
    "fbclid",
    "gclid",
    "yclid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "spm",
    "ck_subscriber_id",
}

KEYWORD_TAGS = {
    "python": [
        "python",
        "typing",
        "mypy",
        "pyright",
        "ruff",
        "uv",
        "pypi",
        "scipy",
        "sklearn",
        "pytorch",
        "tensorflow",
        "pip",
    ],
    "agents": [
        "agent",
        "agents",
        "agentic",
        "langgraph",
        "langchain",
        "tool use",
        "workflow",
        "mcp",
        "multi-agent",
    ],
    "llm": [
        "llm",
        "language model",
        "openai",
        "anthropic",
        "claude",
        "gemini",
        "rag",
        "retrieval",
        "embeddings",
        "transformer",
    ],
    "infra": [
        "kubernetes",
        "k8s",
        "docker",
        "podman",
        "aws",
        "gcp",
        "azure",
        "container",
        "helm",
        "terraform",
    ],
    "data": ["data", "analytics", "observability", "evaluation", "benchmark", "metrics", "dataset"],
    "release": [
        "release",
        "v0.",
        "v1.",
        "v2.",
        "v3.",
        "v4.",
        "v5.",
        "changelog",
        "update",
        "new version",
    ],
    "security": ["security", "vulnerability", "cve", "exploit", "patch", "advisory"],
    "tutorial": ["tutorial", "how to", "guide", "getting started", "introduction", "deep dive"],
}

# Per-source noise-filter rules: (max_items_per_run, keyword_include_list)
# keyword_include_list: keep entry only if title/summary contains at least one keyword
# None keyword_include = no filter
NOISE_FILTERS: dict[str, dict[str, Any]] = {
    "hacker-news-best": {"max_items": 20, "keywords": None},
    "hacker-news-ai": {"max_items": 15, "keywords": None},
    "github-trending-all": {"max_items": 15, "keywords": None},
    "github-trending-python": {"max_items": 10, "keywords": None},
    "github-trending-typescript": {"max_items": 10, "keywords": None},
    "infoq-ai-ml": {"max_items": 10, "keywords": None},
    "import-ai": {"max_items": 5, "keywords": None},
    "latent-space": {"max_items": 5, "keywords": None},
}

# Sources whose RSS feeds carry no description/content — fetch a snippet from
# the article page for each new entry so summaries are non-empty from day one.
_SNIPPET_FETCH_SOURCES: frozenset[str] = frozenset({"huggingface-blog"})
_MEDIA_SOURCE_KINDS: frozenset[str] = frozenset({"youtube_channel", "podcast_feed"})

# Cap the number of page fetches per ingest run to keep ingest fast.
_MAX_SNIPPET_FETCHES_PER_RUN: int = 10


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def clean_html(value: str | None) -> str:
    if not value:
        return ""
    value = re.sub(r"<[^>]+>", " ", value)
    value = unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def canonicalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    )
    path = parsed.path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    # Note: canonical_url is also used to actually fetch/cite the article
    # (learn_from_link, export), so we only normalize scheme/host casing here
    # — never rewrite the scheme itself (e.g. http->https), which could break
    # real requests to an http-only source.
    parsed = parsed._replace(
        scheme=parsed.scheme.lower(),
        netloc=parsed.netloc.lower(),
        path=path,
        fragment="",
        query=urlencode(query, doseq=True),
    )
    return urlunparse(parsed)


def parse_date(entry: Any) -> str | None:
    for key in ("published", "updated", "created"):
        value = getattr(entry, key, None) or entry.get(key)
        if value:
            try:
                return (
                    parsedate_to_datetime(value)
                    .astimezone(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                )
            except Exception:
                return str(value)
    return None


def infer_tags(text: str) -> list[str]:
    lowered = text.lower()
    tags: list[str] = []
    for tag, keywords in KEYWORD_TAGS.items():
        if any(kw in lowered for kw in keywords):
            tags.append(tag)
    return tags


def make_reason(  # noqa: PLR0911 - a flat "first match wins" rule chain is clearest here
    title: str, source: SourceDefinition, tags: list[str]
) -> str:
    """Generate a meaningful 'why this matters' blurb from content signals."""
    # Release feeds: mention version if detectable
    if source.kind in ("github_release_feed",) or "release" in tags:
        # Try to extract a version number like v1.2.3
        m = re.search(r"\bv?(\d+\.\d+[\d.a-z-]*)\b", title, re.I)
        version = m.group(0) if m else None
        if version:
            return f"New release {version} from {source.name}."
        return f"New release from {source.name}."

    if "security" in tags:
        return f"Security update from {source.name} — review recommended."

    if "tutorial" in tags:
        cat_label = source.category.replace("-", "/")
        return f"How-to or deep-dive on {cat_label} from {source.name}."

    if source.kind == "trending_feed":
        if "hacker-news" in source.slug:
            return "Trending on Hacker News."
        if "github" in source.slug:
            lang = source.slug.split("-")[-1].title()
            return f"Trending {lang} repository on GitHub today."
        return f"Trending item from {source.name}."

    if "agents" in tags or "llm" in tags:
        return f"AI/agent development news from {source.name}."

    if "python" in tags:
        return f"Python ecosystem update from {source.name}."

    if "infra" in tags:
        return f"Cloud/infrastructure update from {source.name}."

    # Fallback: slightly more informative than before
    cat_label = source.category.replace("-", " ")
    return f"{cat_label.title()} — {source.name}."


def make_summary(
    title: str, description: str, source: SourceDefinition
) -> tuple[str, str, int, str]:
    text = clean_html(description)
    summary = text[:280] + ("…" if len(text) > 280 else "")
    tags = infer_tags(f"{title} {text} {source.category}")
    reason = make_reason(title, source, tags)
    score = min(100, source.priority + (10 if tags else 0))
    return summary, reason, score, ",".join(tags)


def _should_include(title: str, description: str, source_slug: str) -> bool:
    """Apply optional keyword include-filter for noisy sources."""
    rule = NOISE_FILTERS.get(source_slug)
    if not rule or rule.get("keywords") is None:
        return True
    haystack = (title + " " + description).lower()
    return any(kw in haystack for kw in rule["keywords"])


def _fetch_article_snippet(url: str) -> str:
    """Return the first ~280 chars of readable text from the article page.

    Falls back to an empty string on any fetch or parse failure so callers
    can treat a missing snippet as a no-op rather than an error.
    """
    try:
        from news_dashboard.body_fetch import extract_public_content  # lazy — optional dep
        from news_dashboard.content_extraction import ExtractionResult

        result: Any = extract_public_content(url, allow_ai=False)
        if isinstance(result, ExtractionResult):
            text, status = result.text, result.status
        else:
            text, status = result
        if status == "ok" and text:
            return text[:280] + ("…" if len(text) > 280 else "")
    except Exception:
        logger.debug("snippet fetch failed for %r", url, exc_info=True)
    return ""


def _find_canonical(
    conn: Any, canonical_url: str, title: str, owner_user_id: int | None = None
) -> int | None:
    """Return the id of an existing canonical article matching by URL or fuzzy title, or None.

    Source-visibility rules for canonical selection:
    - A global source (owner_user_id=None) may only canonicalize against other global canonicals.
    - A private source (owner_user_id!=None) may canonicalize against global canonicals or
      canonicals owned by the same user, but not private canonicals from a different owner.
    """
    if owner_user_id is None:
        # Global source: only match global canonical articles
        visibility_clause = "AND s.owner_user_id IS NULL"
        visibility_params: tuple[int, ...] = ()
    else:
        # Private source: match global or same-owner private canonical articles
        visibility_clause = "AND (s.owner_user_id IS NULL OR s.owner_user_id = %s)"
        visibility_params = (owner_user_id,)

    # Exact URL match (canonical_url already stripped of tracking params)
    row = conn.execute(
        f"""
        SELECT a.id FROM articles a
        JOIN sources s ON s.slug = a.source_slug
        WHERE a.canonical_url = %s AND (a.canonical_id IS NULL OR a.canonical_id = a.id)
        {visibility_clause}
        LIMIT 1
        """,
        (canonical_url, *visibility_params),
    ).fetchone()
    if row:
        return int(row["id"] if isinstance(row, dict) else row[0])

    # Fuzzy title match against recent articles (last 7 days) that are canonical
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    rows = conn.execute(
        f"""SELECT a.id, a.title FROM articles a
           JOIN sources s ON s.slug = a.source_slug
           WHERE a.canonical_id IS NULL
             AND a.discovered_at >= %s
             {visibility_clause}
           ORDER BY a.discovered_at DESC
           LIMIT 200""",
        (cutoff, *visibility_params),
    ).fetchall()
    for r in rows:
        existing_title = str(r["title"] if isinstance(r, dict) else r[1])
        existing_id = int(r["id"] if isinstance(r, dict) else r[0])
        if _title_similarity(title, existing_title) >= DEDUP_TITLE_THRESHOLD:
            return existing_id
    return None


def sync_sources(db_path: Path | str | None = None) -> None:
    init_db(db_path)
    with connect(db_path) as conn:
        for source in DEFAULT_SOURCES:
            conn.execute(
                """
                INSERT INTO sources(slug, name, url, category, kind, priority, enabled, lang)
                VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s)
                ON CONFLICT(slug) DO UPDATE SET
                  name=excluded.name,
                  url=excluded.url,
                  category=excluded.category,
                  kind=excluded.kind,
                  priority=excluded.priority,
                  lang=excluded.lang
                """,
                (
                    source.slug,
                    source.name,
                    source.url,
                    source.category,
                    source.kind,
                    source.priority,
                    source.lang,
                ),
            )


# Nitter instances tried in order; first success wins. Public instances are
# community-run and can go offline — update this list if the top one breaks.
# See https://github.com/zedeus/nitter/wiki/Instances for current options.
_NITTER_INSTANCES: tuple[str, ...] = (
    "xcancel.com",
    "nitter.poast.org",
    "nitter.privacydev.net",
    "nitter.net",
)

_FEED_AGENT = "news-dashboard/0.1 (personal; contact@lihor.ro)"
FEED_FETCH_TIMEOUT_SECS = 15
# RSS/Atom feeds are rarely more than a few hundred KB; 2 MiB leaves headroom
# for verbose feeds while bounding memory use and parse time for bad actors.
FEED_FETCH_MAX_BYTES = 2 * 1024 * 1024
# Some hosts (notably Reddit) rate-limit shared IPs and answer 429/503
# transiently; a couple of backed-off retries usually clears it.
_RETRYABLE_STATUS: frozenset[int] = frozenset({429, 503})
FEED_FETCH_MAX_RETRIES = 2
FEED_FETCH_RETRY_BACKOFF_SECS = 2.0
# Cap honored Retry-After so a hostile/huge value can't stall a run.
FEED_FETCH_RETRY_MAX_WAIT_SECS = 30.0


def _retry_after_seconds(exc: urllib.error.HTTPError) -> float | None:
    """Parse a numeric Retry-After header, capped; ignore HTTP-date form."""
    headers = getattr(exc, "headers", None)
    value = headers.get("Retry-After") if headers else None
    if not value:
        return None
    try:
        secs = float(value)
    except (TypeError, ValueError):
        return None
    if secs < 0:
        return None
    return min(secs, FEED_FETCH_RETRY_MAX_WAIT_SECS)


def _read_feed_response(url: str, req: urllib.request.Request) -> bytes:
    """Perform one feed fetch, enforcing the size cap. Raises on HTTP/network errors."""
    with open_server_fetch_url(req, timeout=FEED_FETCH_TIMEOUT_SECS) as resp:
        content_length = resp.headers.get("Content-Length")
        if content_length is not None:
            # Content-Length is attacker-controlled and may be non-numeric;
            # ignore malformed values rather than failing the fetch on them.
            with contextlib.suppress(ValueError):
                if int(content_length) > FEED_FETCH_MAX_BYTES:
                    msg = (
                        f"Feed response too large ({content_length} bytes, "
                        f"max {FEED_FETCH_MAX_BYTES}): {url}"
                    )
                    raise FeedFetchError(msg)
        content: bytes = resp.read(FEED_FETCH_MAX_BYTES + 1)
    if len(content) > FEED_FETCH_MAX_BYTES:
        msg = f"Feed response exceeded {FEED_FETCH_MAX_BYTES} byte limit: {url}"
        raise FeedFetchError(msg)
    return content


def _fetch_feed_content(url: str) -> bytes:
    """Fetch raw feed bytes with a timeout, size cap, and 429/503 retry.

    Raises FeedFetchError on failure.
    """
    try:
        req = urllib.request.Request(  # noqa: S310 - scheme validated by central opener
            url, headers={"User-Agent": _FEED_AGENT}
        )
    except ValueError as exc:
        raise FeedFetchError(str(exc)) from exc
    attempt = 0
    while True:
        try:
            return _read_feed_response(url, req)
        except UnsafeUrlError as exc:
            raise FeedFetchError(str(exc)) from exc
        except urllib.error.HTTPError as exc:
            if exc.code in _RETRYABLE_STATUS and attempt < FEED_FETCH_MAX_RETRIES:
                attempt += 1
                delay = _retry_after_seconds(exc)
                if delay is None:
                    delay = FEED_FETCH_RETRY_BACKOFF_SECS * attempt
                logger.warning(
                    "Feed %s returned HTTP %s; retry %d/%d in %.1fs",
                    url,
                    exc.code,
                    attempt,
                    FEED_FETCH_MAX_RETRIES,
                    delay,
                )
                time.sleep(delay)
                continue
            msg = f"Feed fetch network error: {exc.reason}"
            raise FeedFetchError(msg) from exc
        except TimeoutError as exc:
            msg = f"Feed fetch timed out after {FEED_FETCH_TIMEOUT_SECS}s: {url}"
            raise FeedFetchError(msg) from exc
        except urllib.error.URLError as exc:
            msg = f"Feed fetch network error: {exc.reason}"
            raise FeedFetchError(msg) from exc


def _parse_feed_url(url: str) -> list[dict[str, Any]]:
    """Fetch and normalize a single feed URL. Raises FeedFetchError on failure."""
    content = _fetch_feed_content(url)
    parsed = feedparser.parse(content)
    if parsed.bozo and not parsed.entries:
        exc = getattr(parsed, "bozo_exception", None)
        msg = f"Feed parse failed: {exc or 'no entries, bozo=True'}"
        raise FeedFetchError(msg)
    return [
        {
            "url": e.get("link") or e.get("id") or "",
            "title": e.get("title") or "Untitled",
            "description": e.get("summary") or e.get("description") or "",
            "date": parse_date(e),
        }
        for e in parsed.entries
    ]


def _entry_media_url(entry: Any) -> str:
    """Return the first enclosure/media URL from a feedparser entry."""
    enclosures = entry.get("enclosures") or entry.get("links") or []
    for enclosure in enclosures:
        href = enclosure.get("href") if hasattr(enclosure, "get") else None
        rel = enclosure.get("rel") if hasattr(enclosure, "get") else None
        if href and (rel in (None, "enclosure") or enclosure.get("type", "").startswith("audio/")):
            return str(href)
    return ""


def _entry_transcript(entry: Any) -> str:
    """Extract transcript-like text already present in the feed entry."""
    for key in ("transcript", "content", "summary", "description"):
        value = entry.get(key)
        if isinstance(value, list):
            text = " ".join(
                clean_html(item.get("value", "")) for item in value if hasattr(item, "get")
            )
        else:
            text = clean_html(str(value or ""))
        if text:
            return text
    return ""


def _parse_media_feed_url(url: str) -> list[dict[str, Any]]:
    """Fetch and normalize a media feed, preserving media links and feed transcripts."""
    content = _fetch_feed_content(url)
    parsed = feedparser.parse(content)
    if parsed.bozo and not parsed.entries:
        exc = getattr(parsed, "bozo_exception", None)
        msg = f"Feed parse failed: {exc or 'no entries, bozo=True'}"
        raise FeedFetchError(msg)
    return [
        {
            "url": e.get("link") or e.get("id") or "",
            "title": e.get("title") or "Untitled",
            "description": e.get("summary") or e.get("description") or "",
            "date": parse_date(e),
            "media_url": _entry_media_url(e),
            "transcript": _entry_transcript(e),
        }
        for e in parsed.entries
    ]


def _fetch_feed_entries(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch and normalize feed entries, surfacing fetch failures as FeedFetchError."""
    return _parse_feed_url(source.url)


def _nitter_handle(url: str) -> str:
    """Extract the bare handle from an x.com or twitter.com profile URL."""
    return url.rstrip("/").split("/")[-1]


def _nitter_feed_body(entry: dict[str, Any]) -> str:
    """Return complete post text already supplied by the Nitter RSS entry."""
    description = clean_html(str(entry.get("description") or ""))
    if description:
        return description
    return clean_html(str(entry.get("title") or ""))


def _fetch_nitter_feed(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch an X/Twitter account via Nitter RSS, trying instances in order."""
    handle = _nitter_handle(source.url)
    last_exc: Exception | None = None
    for instance in _NITTER_INSTANCES:
        try:
            entries = _parse_feed_url(f"https://{instance}/{handle}/rss")
        except FeedFetchError as exc:
            logger.warning("Nitter %s failed for @%s: %s", instance, handle, exc)
            last_exc = exc
            continue
        # Nitter tweet entries always link to /<user>/status/<id>. Some instances
        # answer with a placeholder item ("RSS reader not yet whitelisted!") or a
        # block page instead; those carry no status links, so treat the instance
        # as failed and try the next rather than ingesting the placeholder.
        tweets = [e for e in entries if "/status/" in (e.get("url") or "")]
        if tweets:
            for tweet in tweets:
                tweet["feed_body"] = _nitter_feed_body(tweet)
                tweet["url"] = canonical_x_status_url(str(tweet["url"]))
            return tweets
        msg = f"Nitter {instance} returned no tweets for @{handle} (placeholder or blocked)"
        logger.warning(msg)
        last_exc = FeedFetchError(msg)
    msg = f"All Nitter instances failed for @{handle}"
    raise FeedFetchError(msg) from last_exc


def _fetch_reddit_feed(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch a Reddit subreddit RSS feed."""
    url = source.url
    if not url.endswith(".rss") and not url.endswith(".rss/"):
        url = url.rstrip("/") + "/.rss"
    return _parse_feed_url(url)


def _fetch_lobsters_feed(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch a Lobsters RSS feed."""
    return _parse_feed_url(source.url)


def _mastodon_title(entry: Any) -> str:
    """Derive a title from the post body for Mastodon entries, which have no <title>."""
    raw = entry.get("summary") or entry.get("description") or ""
    text = clean_html(raw)
    if not text:
        return "Untitled"
    return text[:80].rstrip() + ("…" if len(text) > 80 else "")


def _fetch_mastodon_feed(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch a Mastodon user or hashtag RSS feed.

    Mastodon hashtag/user RSS entries have no <title> element, so the generic
    "Untitled" fallback in _parse_feed_url always fires; derive one from the body.
    """
    content = _fetch_feed_content(source.url)
    parsed = feedparser.parse(content)
    if parsed.bozo and not parsed.entries:
        exc = getattr(parsed, "bozo_exception", None)
        msg = f"Feed parse failed: {exc or 'no entries, bozo=True'}"
        raise FeedFetchError(msg)
    return [
        {
            "url": e.get("link") or e.get("id") or "",
            "title": e.get("title") or _mastodon_title(e),
            "description": e.get("summary") or e.get("description") or "",
            "date": parse_date(e),
        }
        for e in parsed.entries
    ]


def _fetch_media_feed(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch podcast and YouTube feed entries as media article candidates."""
    return _parse_media_feed_url(source.url)


def _media_tags(source: SourceDefinition) -> str:
    if source.kind == "youtube_channel":
        return "media,video"
    return "media,podcast"


def _media_reason(source: SourceDefinition) -> str:
    return f"Media episode from {source.name}."


def _media_summary(title: str, description: str, entry: dict[str, Any]) -> str:
    """Summarize media transcript text when configured, else use public metadata."""
    transcript = clean_html(str(entry.get("transcript") or ""))
    fallback = clean_html(description) or transcript or title
    summary = fallback

    from news_dashboard.ai_client import free_llm_config

    api_key, base_url = free_llm_config()
    if api_key and transcript:
        try:
            from langchain_core.messages import convert_to_messages
            from langchain_core.prompt_values import ChatPromptValue
            from langfuse import propagate_attributes

            from news_dashboard.ai_client import (
                get_chat_model,
                get_prompt,
                langfuse_enabled,
                resolve_chat_model,
                response_text,
            )

            model = resolve_chat_model(os.getenv("OPENAI_BRIEFING_MODEL"), default="gpt-4o-mini")
            chat_model = get_chat_model(
                api_key=api_key,
                base_url=base_url,
                model=model,
                max_tokens=500,
                temperature=0.2,
            )
            prompt = get_prompt(
                "summarize-media-article",
                fallback=_MEDIA_SUMMARY_PROMPT,
                prompt_type="chat",
                label="production",
                variables={
                    "title": title,
                    "description": description,
                    "transcript": transcript,
                },
            )
            callbacks: list[Any] = []
            if langfuse_enabled():
                from langfuse.langchain import CallbackHandler

                callbacks.append(CallbackHandler())
            with propagate_attributes(
                tags=["ingest", "media"],
                trace_name="summarize-media-article",
                prompt=prompt.langfuse_prompt,
            ):
                prompt_value = ChatPromptValue(messages=convert_to_messages(prompt.messages))
                response = chat_model.invoke(prompt_value, config={"callbacks": callbacks})
            generated = clean_html(response_text(response))
            if generated:
                summary = generated
        except Exception:
            logger.warning("Media summary generation failed for %r", title, exc_info=True)

    media_url = clean_html(str(entry.get("media_url") or entry.get("url") or ""))
    if media_url:
        summary = f"{summary}\n\nSource media: {media_url}"
    return summary


def detect_and_translate_article(
    title: str,
    summary: str,
    source_lang: str = "en",
) -> tuple[str, str, str, str | None]:
    """Detect language and translate title and summary to English if needed."""
    import json

    from langfuse import propagate_attributes

    from news_dashboard.ai_client import get_chat_model, langfuse_enabled, response_text

    is_non_eng = source_lang != "en"
    if not is_non_eng:
        combined = f"{title} {summary}"
        # Check CJK, Cyrillic, Arabic etc.
        if re.search(
            r"[\u4e00-\u9fff\u3040-\u309f\u30a0-\u30ff\uac00-\ud7af\u0400-\u04ff\u0600-\u06ff]",
            combined,
        ):
            is_non_eng = True
        else:
            non_ascii = sum(1 for c in combined if ord(c) > 127)
            if non_ascii > 5:
                is_non_eng = True

    if not is_non_eng:
        return title, summary, "en", None

    from news_dashboard.ai_client import free_llm_config, resolve_chat_model

    api_key, base_url = free_llm_config()
    if not api_key:
        return title, summary, source_lang, None

    try:
        chat_model = get_chat_model(
            api_key=api_key,
            base_url=base_url,
            model=resolve_chat_model(default="gpt-4o-mini"),
            max_tokens=1024,
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        prompt = (
            "You are a translation assistant. Detect the language of the following text. "
            "If it is not English, translate both the title and the "
            "summary/description to English. "
            "Return a JSON object with the following keys:\n"
            '- "detected_lang": the 2-letter ISO 639-1 language code '
            '(e.g. "ja", "zh", "ru", "fr", "de", "en")\n'
            '- "translated_title": the translated title in English\n'
            '- "translated_summary": the translated summary/description in English\n'
            '- "needs_translation": boolean indicating if it was translated\n'
        )

        callbacks: list[Any] = []
        if langfuse_enabled():
            from langfuse.langchain import CallbackHandler

            callbacks.append(CallbackHandler())
        with propagate_attributes(tags=["translation"], trace_name="translate-article"):
            result = chat_model.invoke(
                [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": f"Title: {title}\nSummary: {summary}"},
                ],
                config={"callbacks": callbacks},
            )

        data = json.loads(response_text(result) or "{}")
        detected_lang = data.get("detected_lang", source_lang)
        needs_translation = data.get("needs_translation", False)

        if needs_translation and detected_lang != "en":
            t_title = data.get("translated_title") or title
            t_summary = data.get("translated_summary") or summary
            return t_title, t_summary, detected_lang, title
    except Exception as exc:
        logger.warning("Failed to translate article %r: %s", title, exc)

    return title, summary, source_lang, None


def _fetch_entries_by_kind(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch entries based on the source kind."""
    from news_dashboard.scraper import scrape_source

    if source.kind == "scraped_page":
        return scrape_source(source)
    fetchers = {
        "nitter_feed": _fetch_nitter_feed,
        "reddit_feed": _fetch_reddit_feed,
        "lobsters_feed": _fetch_lobsters_feed,
        "mastodon_feed": _fetch_mastodon_feed,
        "youtube_channel": _fetch_media_feed,
        "podcast_feed": _fetch_media_feed,
    }
    if source.kind in fetchers:
        return fetchers[source.kind](source)
    return _fetch_feed_entries(source)


def preview_source_entries(source: SourceDefinition) -> list[dict[str, Any]]:
    """Fetch candidate entries for a source without writing run history or articles.

    Raises FeedFetchError on failure. Reuses the same fetch path as ingestion so a
    preview reflects what a real ingest run would find.
    """
    return _fetch_entries_by_kind(source)


def _persist_entry(  # noqa: PLR0913, PLR0917
    conn: Any,
    source: SourceDefinition,
    entry: dict[str, Any],
    url: str,
    translated_title: str,
    original_title: str | None,
    detected_lang: str | None,
    summary: str,
    reason: str,
    score: int,
    tags: str,
) -> int:
    """Insert one article (or its archived-duplicate form) and return rows added.

    Each entry's writes run in their own savepoint so one failing entry — e.g. a
    duplicate-key/unique violation the ``ON CONFLICT`` clauses don't cover, or
    any other DB error — rolls back only itself and is skipped, instead of
    aborting and losing every other article already staged for this source.
    Returns 0 for a deduped/archived entry, a URL that already exists, or a
    skipped entry.
    """
    try:
        with conn.transaction():
            # Deduplication: check if this article is a duplicate of an existing canonical
            canonical_id = _find_canonical(conn, url, translated_title, source.owner_user_id)
            if canonical_id is not None:
                # Insert as archived duplicate pointing to canonical
                conn.execute(
                    """INSERT INTO articles(
                         url, canonical_url, title, source_slug, source_name, category, kind,
                         published_at, summary, reason, importance_score, tags,
                         status, canonical_id, original_title, detected_lang
                       ) VALUES (
                         %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                         'archived', %s, %s, %s
                       )
                       ON CONFLICT (url) DO NOTHING""",
                    (
                        url,
                        url,
                        translated_title,
                        source.slug,
                        source.name,
                        source.category,
                        source.kind,
                        entry.get("date"),
                        summary,
                        reason,
                        score,
                        tags,
                        canonical_id,
                        original_title,
                        detected_lang,
                    ),
                )
                # Tag canonical article's source list (stored in reason prefix)
                conn.execute(
                    """
                    UPDATE articles
                       SET updated_at=%s
                     WHERE id=%s AND canonical_id IS NULL
                    """,
                    (now_iso(), canonical_id),
                )
                return 0
            cursor = conn.execute(
                insert_article_sql(),
                (
                    url,
                    url,
                    translated_title,
                    source.slug,
                    source.name,
                    source.category,
                    source.kind,
                    entry.get("date"),
                    summary,
                    reason,
                    score,
                    tags,
                    original_title,
                    None,
                    detected_lang,
                ),
            )
            feed_body = clean_html(str(entry.get("feed_body") or ""))
            if cursor.rowcount and feed_body:
                conn.execute(
                    """
                    UPDATE articles
                       SET body = %s, original_body = %s, body_status = 'ok'
                     WHERE url = %s
                    """,
                    (feed_body, entry.get("original_feed_body"), url),
                )
            return int(cursor.rowcount)
    except psycopg.Error as exc:
        logger.warning(
            "Skipping article %s for source %s after DB error: %s",
            url,
            source.slug,
            exc,
        )
        return 0


def _ingest_source(
    source: SourceDefinition, db_path: Path | str | None = None
) -> SourceIngestOutcome:
    """Fetch and insert articles for a single source. Returns count inserted."""
    checked_at = now_iso()
    inserted = 0
    fetched = 0
    started = time.perf_counter()

    try:
        entries = _fetch_entries_by_kind(source)
        # Apply per-source item limit; tweets are short/frequent so cap lower by default
        noise_rule = NOISE_FILTERS.get(source.slug, {})
        default_max = 15 if source.kind == "nitter_feed" else 50
        max_items = noise_rule.get(
            "max_items",
            len(entries)
            if source.owner_user_id is not None and source.kind == "rss_feed"
            else default_max,
        )
        entries = entries[:max_items]
        fetched = len(entries)

        snippet_fetches_remaining = _MAX_SNIPPET_FETCHES_PER_RUN
        with connect(db_path) as conn:
            for entry in entries:
                raw_url = entry.get("url", "")
                if not raw_url:
                    continue
                url = canonicalize_url(raw_url)
                title = clean_html(entry.get("title") or "Untitled")
                description = entry.get("description", "")

                # For sources that publish no feed content, fetch a snippet from
                # the article page — but only for URLs not already in the database
                # (avoids redundant HTTP requests on repeat runs).
                if (
                    not description
                    and source.slug in _SNIPPET_FETCH_SOURCES
                    and snippet_fetches_remaining > 0
                ):
                    already_stored = conn.execute(
                        "SELECT 1 FROM articles WHERE url = %s LIMIT 1", (url,)
                    ).fetchone()
                    if not already_stored:
                        snippet = _fetch_article_snippet(url)
                        if snippet:
                            description = snippet
                            snippet_fetches_remaining -= 1

                translated_title, translated_desc, detected_lang, original_title = (
                    detect_and_translate_article(title, description, source.lang)
                )
                feed_body = clean_html(str(entry.get("feed_body") or ""))
                if feed_body:
                    entry["feed_body"] = (
                        translated_desc if clean_html(description) else translated_title
                    )
                    entry["original_feed_body"] = (
                        feed_body if detected_lang not in {None, "en"} else None
                    )

                if not _should_include(translated_title, translated_desc, source.slug):
                    continue

                if source.kind in _MEDIA_SOURCE_KINDS:
                    summary = _media_summary(translated_title, translated_desc, entry)
                    reason = _media_reason(source)
                    score = min(100, source.priority + 10)
                    tags = _media_tags(source)
                else:
                    summary, reason, score, tags = make_summary(
                        translated_title, translated_desc, source
                    )

                inserted += _persist_entry(
                    conn,
                    source,
                    entry,
                    url,
                    translated_title,
                    original_title,
                    detected_lang,
                    summary,
                    reason,
                    score,
                    tags,
                )

            conn.execute(
                """UPDATE sources SET
                     last_checked_at=%s, last_success_at=%s, last_error=NULL,
                     last_fetched_count=%s, last_inserted_count=%s
                   WHERE slug=%s""",
                (checked_at, checked_at, fetched, inserted, source.slug),
            )

    except Exception as exc:
        error_msg = str(exc)[:500]
        with connect(db_path) as conn:
            conn.execute(
                """UPDATE sources SET
                     last_checked_at=%s, last_error=%s,
                     last_fetched_count=0, last_inserted_count=0
                   WHERE slug=%s""",
                (checked_at, error_msg, source.slug),
            )
        return SourceIngestOutcome(
            source_name=source.name,
            articles_found=fetched,
            articles_new=0,
            duration_seconds=time.perf_counter() - started,
            error_message=error_msg,
        )

    return SourceIngestOutcome(
        source_name=source.name,
        articles_found=fetched,
        articles_new=inserted,
        duration_seconds=time.perf_counter() - started,
    )


def ingest_source(source: SourceDefinition, db_path: Path | str | None = None) -> int:
    """Fetch and insert articles for a single source. Returns count inserted."""
    outcome = _ingest_source(source, db_path)
    if outcome.error_message is not None:
        raise RuntimeError(outcome.error_message)
    return outcome.articles_new


def _row_value(row: Any, key: str, index: int) -> Any:
    if isinstance(row, dict):
        return row[key]
    try:
        return row[key]
    except Exception:
        return row[index]


def _create_ingest_run(db_path: Path | str | None, started_at: str) -> int:
    init_db(db_path)
    with connect(db_path) as conn:
        row = conn.execute(
            "INSERT INTO ingest_runs(started_at) VALUES (%s) RETURNING id",
            (started_at,),
        ).fetchone()
    return int(_row_value(row, "id", 0))


def _record_ingest_source(
    run_id: int, outcome: SourceIngestOutcome, db_path: Path | str | None
) -> None:
    duration_ms = int(outcome.duration_seconds * 1000)
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO ingest_run_sources(
              run_id, source_name, articles_found, articles_new, error_message, duration_ms
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                outcome.source_name,
                outcome.articles_found,
                outcome.articles_new,
                outcome.error_message,
                duration_ms,
            ),
        )


def _finish_ingest_run(
    run_id: int,
    db_path: Path | str | None,
    finished_at: str,
    duration_ms: int,
    total_new: int,
    total_errors: int,
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            UPDATE ingest_runs
               SET finished_at=%s, duration_ms=%s, total_new=%s, total_errors=%s
             WHERE id=%s
            """,
            (finished_at, duration_ms, total_new, total_errors, run_id),
        )


def _format_source_log(outcome: SourceIngestOutcome) -> str:
    if outcome.error_message:
        return f"✗ {outcome.source_name} — {outcome.error_message}"
    article_word = "article" if outcome.articles_new == 1 else "articles"
    return (
        f"✓ {outcome.source_name} — {outcome.articles_new} new {article_word} "
        f"({outcome.duration_seconds:.1f}s)"
    )


def ingest_all(db_path: Path | str | None = None) -> IngestResult:
    with _INGEST_RUN_LOCK:
        sync_sources(db_path)
        run_started_at = now_iso()
        run_started = time.perf_counter()
        run_id = _create_ingest_run(db_path, run_started_at)
        ingest_events.start_run(run_id, f"Ingest run #{run_id} started at {run_started_at}")

        # Collect sources to ingest: DEFAULT_SOURCES + enabled user-owned private sources
        sources_to_ingest: list[SourceDefinition] = [s for s in DEFAULT_SOURCES if s.enabled]
        with connect(db_path) as conn:
            private_rows = conn.execute(
                "SELECT slug, name, url, category, kind, priority, lang, owner_user_id"
                " FROM sources WHERE owner_user_id IS NOT NULL AND enabled IS TRUE"
                " AND deleted_at IS NULL"
            ).fetchall()
        for row in private_rows:
            r = row_to_dict(row)
            sources_to_ingest.append(
                SourceDefinition(
                    slug=r["slug"],
                    name=r["name"],
                    url=r["url"],
                    category=r["category"],
                    kind=r["kind"],
                    priority=int(r["priority"] or 0),
                    lang=r.get("lang") or "en",
                    owner_user_id=int(r["owner_user_id"]),
                )
            )

        from news_dashboard.metrics import (
            ingest_articles_new_total,
            ingest_runs_total,
            source_health_checks_total,
        )

        results: dict[str, int] = {}
        total_new = 0
        total_errors = 0
        try:
            for source in sources_to_ingest:
                outcome = _ingest_source(source, db_path)
                _record_ingest_source(run_id, outcome, db_path)
                ingest_events.append_line(_format_source_log(outcome))
                if outcome.error_message is not None:
                    results[source.slug] = -1
                    total_errors += 1
                    source_health_checks_total.labels(status="error").inc()
                else:
                    results[source.slug] = outcome.articles_new
                    total_new += outcome.articles_new
                    source_health_checks_total.labels(status="ok").inc()
        finally:
            duration_seconds = time.perf_counter() - run_started
            duration_ms = int(duration_seconds * 1000)
            _finish_ingest_run(run_id, db_path, now_iso(), duration_ms, total_new, total_errors)
            ingest_runs_total.labels(status="failure" if total_errors else "success").inc()
            ingest_articles_new_total.inc(total_new)
            article_word = "article" if total_new == 1 else "articles"
            error_text = (
                f", {total_errors} error{'s' if total_errors != 1 else ''}" if total_errors else ""
            )
            ingest_events.complete_run(
                f"Summary — {total_new} new {article_word}{error_text} ({duration_seconds:.1f}s)"
            )
    return IngestResult(results=results, run_id=run_id, total_errors=total_errors)


_INTERNAL_ARTICLE_COLUMNS = frozenset({"embedding_vec", "fts_vector", "search_vector"})
_ARTICLE_LIST_COLUMNS = (
    "id, url, canonical_url, canonical_id, title, source_slug, source_name,"
    " category, kind, published_at, discovered_at, status, importance_score,"
    " summary, reason, tags, read_at, saved_at, skipped_at, archived_at,"
    " updated_at, body_status, state, starred, done_at, starred_at, later_until, restored_at,"
    " original_title, original_body, detected_lang"
)


def _apply_recommendation_fields(d: dict[str, Any]) -> None:
    """Resolve a feed row's recommendation score/model/signals in place.

    Falls back to the cold-start score the feed already *ranks* by when no
    personalized row has been persisted yet, so every candidate carries a
    score/label.  Without this, high-churn sources (e.g. Hacker News AI) whose
    fresh articles outpace the recompute sweep would show no recommendation
    insight at all.
    """
    rec_score = d.pop("_uar_recommendation_score", None)
    cold_start = d.pop("_cold_start_score", None)
    persisted_model = d.pop("_uar_recommendation_model", None)
    if rec_score is not None:
        d["recommendation_score"] = float(rec_score)
        d["recommendation_model"] = persisted_model
    elif cold_start is not None:
        d["recommendation_score"] = float(cold_start)
        d["recommendation_model"] = COLD_START_MODEL_VERSION
    else:
        d["recommendation_score"] = None
        d["recommendation_model"] = persisted_model
    # The signals JSONB carries the per-factor breakdown (affinity, semantic,
    # freshness, novelty) used to produce on-demand explanations; absent for
    # unranked articles.
    d["recommendation_signals"] = d.pop("_uar_recommendation_signals", None)
    # Natural language explanation of why this article was recommended; only
    # present for personalized (non-cold-start) scored articles.
    d["recommendation_explanation"] = d.pop("_uar_recommendation_explanation", None)


def _article_list_select(alias: str | None = None) -> str:
    if alias is None:
        return _ARTICLE_LIST_COLUMNS
    return ", ".join(f"{alias}.{column.strip()}" for column in _ARTICLE_LIST_COLUMNS.split(","))


def _search_tsquery(value: str) -> str | None:
    tokens = [
        token.lower()
        for token in re.findall(r"[A-Za-z0-9]+", value)
        if len(token) >= 2 and not token.isdigit()
    ]
    if not tokens:
        return None
    return " & ".join(f"{token}:*" for token in tokens)


_COLD_START_RECOMMENDATION_SCORE_SQL = """
    (
      LEAST(GREATEST(COALESCE(a.importance_score, 50), 0), 100)::double precision * 0.45
      + LEAST(GREATEST(COALESCE(src.priority, 50), 0), 100)::double precision * 0.25
      + CASE lower(COALESCE(a.category, ''))
          WHEN 'ai' THEN 8.0
          WHEN 'ai-ml' THEN 8.0
          WHEN 'ai-llm' THEN 8.0
          WHEN 'python' THEN 7.0
          WHEN 'security' THEN 6.0
          WHEN 'devtools' THEN 5.0
          WHEN 'tech' THEN 4.0
          ELSE 2.0
        END
      + CASE
          WHEN lower(COALESCE(a.tags, '')) ~ '(agents|llm|python|security|release)' THEN 8.0
          WHEN lower(COALESCE(a.title, '') || ' ' || COALESCE(a.summary, ''))
            ~ '(agent|llm|python|security|release)' THEN 5.0
          ELSE 0.0
        END
      + CASE
          WHEN a.discovered_at >= CURRENT_TIMESTAMP - INTERVAL '36 hours' THEN 12.0
          WHEN a.discovered_at >= CURRENT_TIMESTAMP - INTERVAL '7 days' THEN 7.0
          WHEN a.discovered_at >= CURRENT_TIMESTAMP - INTERVAL '30 days' THEN 3.0
          ELSE 0.0
        END
    )
"""


def _article_order_clause(*, state: str | None) -> str:
    if state == "today":
        return (
            "ORDER BY "
            f"COALESCE(uar.recommendation_score, {_COLD_START_RECOMMENDATION_SCORE_SQL}) DESC,"
            " a.discovered_at DESC, a.id DESC"
        )
    return "ORDER BY a.discovered_at DESC, a.id DESC"


def _bounded_today_candidate_limit(*, limit: int, offset: int) -> int:
    requested = max(limit, 0) + max(offset, 0)
    return max(requested, limit * 5, 100)


def _article_dict(row: Any) -> dict[str, Any]:
    """Convert a DB row to a dict, stripping internal-only columns.

    'embedding_vec' (pgvector) is a large internal-only field that must
    never be sent to the frontend.  'fts_vector' (Postgres GENERATED ALWAYS
    tsvector) is similarly internal.
    """
    d = row_to_dict(row)
    for col in _INTERNAL_ARTICLE_COLUMNS:
        d.pop(col, None)
    return d


def _merge_uas(article: dict[str, Any], uas: dict[str, Any] | None) -> dict[str, Any]:
    """Overlay per-user state from a user_article_state row onto an article dict.

    When uas is None the article is implicitly in the 'today' state for the user
    (the row doesn't exist yet because the user hasn't acted on it).
    """
    if uas is None:
        article["state"] = "today"
        article["starred"] = False
        for col in (
            "done_at",
            "starred_at",
            "skipped_at",
            "archived_at",
            "later_until",
            "restored_at",
        ):
            article[col] = None
    else:
        article["state"] = uas.get("state") or "today"
        article["starred"] = bool(uas.get("starred", False))
        article["done_at"] = uas.get("done_at")
        article["starred_at"] = uas.get("starred_at")
        article["skipped_at"] = uas.get("skipped_at")
        article["archived_at"] = uas.get("archived_at")
        article["later_until"] = uas.get("later_until")
        article["restored_at"] = uas.get("restored_at")
    return article


def _fetch_uas_map(conn: Any, article_ids: list[int], user_id: int) -> dict[int, dict[str, Any]]:
    """Return a map of article_id → UAS row dict for the given user and article IDs."""
    if not article_ids:
        return {}
    article_placeholders = placeholders(article_ids)
    rows = conn.execute(
        (
            "SELECT * FROM user_article_state"
            f" WHERE user_id = %s AND article_id IN ({article_placeholders})"
        ),
        [user_id, *article_ids],
    ).fetchall()
    return {row_to_dict(r)["article_id"]: row_to_dict(r) for r in rows}


def _get_uas_row(conn: Any, article_id: int, user_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM user_article_state WHERE user_id = %s AND article_id = %s",
        (user_id, article_id),
    ).fetchone()
    return row_to_dict(row) if row else None


def _upsert_uas(  # noqa: PLR0913
    conn: Any,
    user_id: int,
    article_id: int,
    *,
    state: str,
    starred: bool,
    done_at: str | None = None,
    starred_at: str | None = None,
    skipped_at: str | None = None,
    archived_at: str | None = None,
    later_until: str | None = None,
    restored_at: str | None = None,
    updated_at: str,
) -> None:
    # Callers hold the article-row lock before reading UAS, coordinating with
    # retention cleanup and preventing stale state/star values from being written.
    conn.execute(
        """
        INSERT INTO user_article_state(
          user_id, article_id, state, starred,
          done_at, starred_at, skipped_at, archived_at, later_until, restored_at, updated_at
        ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT(user_id, article_id) DO UPDATE SET
          state = excluded.state,
          starred = excluded.starred,
          done_at = COALESCE(excluded.done_at, user_article_state.done_at),
          starred_at = COALESCE(excluded.starred_at, user_article_state.starred_at),
          skipped_at = COALESCE(excluded.skipped_at, user_article_state.skipped_at),
          archived_at = COALESCE(excluded.archived_at, user_article_state.archived_at),
          later_until = excluded.later_until,
          restored_at = COALESCE(excluded.restored_at, user_article_state.restored_at),
          updated_at = excluded.updated_at
        """,
        (
            user_id,
            article_id,
            state,
            bool(starred),
            done_at,
            starred_at,
            skipped_at,
            archived_at,
            later_until,
            restored_at,
            updated_at,
        ),
    )
    # A workflow/star change reshapes this user's affinity + semantic profile, so
    # every stored score derived from it is now stale and eligible for a
    # background recalculation (see recommendation_jobs.recalculate_stale_recommendations).
    from news_dashboard.recommendation_jobs import mark_user_recommendations_stale

    mark_user_recommendations_stale(conn, user_id)


def list_articles(  # noqa: PLR0913, PLR0917
    status: str | None = None,
    state: str | None = None,
    category: str | None = None,
    starred: bool | None = None,
    limit: int = 100,
    offset: int = 0,
    db_path: Path | str | None = None,
    user_id: int | None = None,
    tag_id: int | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    now = now_iso()

    if user_id is not None:
        return _list_articles_for_user(
            user_id=user_id,
            status=status,
            state=state,
            category=category,
            starred=starred,
            limit=limit,
            offset=offset,
            db_path=db_path,
            now=now,
            tag_id=tag_id,
        )

    # ── Legacy path (no user context) ─────────────────────────────────────────
    # Exclude canonical-archived duplicates from results
    clauses: list[str] = ["(canonical_id IS NULL OR state != 'archived')"]
    params: list[object] = []
    if status:
        # Legacy compat: map old status filter to state
        legacy_map = {
            "new": "today",
            "read": "done",
            "saved": "today",
            "skipped": "skipped",
            "archived": "archived",
        }
        mapped = legacy_map.get(status, status)
        clauses.append("state = %s")
        params.append(mapped)
        if status == "saved":
            clauses.append("starred IS TRUE")
    if state:
        if state == "today":
            clauses.append(
                "(state = 'today'"
                " OR (state = 'later' AND later_until IS NOT NULL AND later_until <= %s))"
            )
            params.append(now)
        elif state == "later":
            # Hide snoozes that have already returned to the today feed.
            clauses.append("state = 'later' AND (later_until IS NULL OR later_until > %s)")
            params.append(now)
        else:
            clauses.append("state = %s")
            params.append(state)
    if starred is not None:
        clauses.append("starred = %s")
        params.append(bool(starred))
    if category:
        clauses.append("category = %s")
        params.append(category)
    where = f"WHERE {' AND '.join(clauses)}"
    params.extend([limit, offset])
    with connect(db_path) as conn:
        rows = conn.execute(
            (
                f"SELECT {_article_list_select()} FROM articles {where}"
                " ORDER BY discovered_at DESC, id DESC LIMIT %s OFFSET %s"
            ),
            params,
        ).fetchall()
        articles = [_article_dict(row) for row in rows]
        _attach_also_from(conn, articles)
        return articles


def _list_articles_for_user(  # noqa: PLR0913
    user_id: int,
    *,
    status: str | None,
    state: str | None,
    category: str | None,
    starred: bool | None,
    limit: int,
    offset: int,
    db_path: Path | str | None,
    now: str,
    tag_id: int | None = None,
) -> list[dict[str, Any]]:
    """Article listing scoped to a specific user via user_article_state."""
    # Map legacy status → state
    if status:
        legacy_map = {
            "new": "today",
            "read": "done",
            "saved": "today",
            "skipped": "skipped",
            "archived": "archived",
        }
        state = legacy_map.get(status, status)
        if status == "saved":
            starred = True

    # Build WHERE on articles
    not_archived = "(a.canonical_id IS NULL OR COALESCE(uas.state, 'today') != 'archived')"
    art_clauses: list[str] = [not_archived]
    where_params: list[object] = []  # params only for WHERE predicates

    # State filter on UAS
    if state:
        if state == "today":
            art_clauses.append(
                "(uas.state IS NULL OR uas.state = 'today'"
                " OR (uas.state = 'later' AND uas.later_until IS NOT NULL"
                " AND uas.later_until <= %s))"
            )
            where_params.append(now)
        elif state == "later":
            # Hide snoozes that have already returned to the today feed.
            art_clauses.append(
                "uas.state = 'later' AND (uas.later_until IS NULL OR uas.later_until > %s)"
            )
            where_params.append(now)
        else:
            art_clauses.append("COALESCE(uas.state, 'today') = %s")
            where_params.append(state)
    if starred is not None:
        art_clauses.append("COALESCE(uas.starred, false) = %s")
        where_params.append(bool(starred))
    if category:
        art_clauses.append("a.category = %s")
        where_params.append(category)
    if tag_id is not None:
        art_clauses.append(
            "EXISTS (SELECT 1 FROM article_tags at"
            " WHERE at.article_id = a.id AND at.user_id = %s AND at.tag_id = %s)"
        )
        where_params.extend([user_id, tag_id])

    where = f"WHERE {' AND '.join(art_clauses)}"

    if state == "today":
        return _list_today_articles_for_user(
            user_id=user_id,
            where=where,
            where_params=where_params,
            limit=limit,
            offset=offset,
            db_path=db_path,
        )

    # Final param order matches SQL left-to-right:
    # 1. us_src JOIN: user_id
    # 2. uas JOIN:    user_id
    # 3. uar JOIN:    user_id
    # 4. WHERE:       where_params
    # 5. owner check: user_id
    # 6. LIMIT/OFFSET
    all_params: list[object] = [user_id, user_id, user_id, *where_params, user_id, limit, offset]
    order_clause = _article_order_clause(state=state)

    sql = f"""
        SELECT {_article_list_select("a")},
          COALESCE(uas.state, 'today') AS _uas_state,
          COALESCE(uas.starred, false)  AS _uas_starred,
          uas.done_at     AS _uas_done_at,
          uas.starred_at  AS _uas_starred_at,
          uas.skipped_at  AS _uas_skipped_at,
          uas.archived_at AS _uas_archived_at,
          uas.later_until AS _uas_later_until,
          uas.restored_at AS _uas_restored_at,
          uar.recommendation_score AS _uar_recommendation_score,
          uar.model_version        AS _uar_recommendation_model,
          uar.signals              AS _uar_recommendation_signals,
          uar.explanation          AS _uar_recommendation_explanation,
          COALESCE(us_src.high_priority, false) AS _source_high_priority,
          {_COLD_START_RECOMMENDATION_SCORE_SQL} AS _cold_start_score
        FROM articles a
        LEFT JOIN sources src ON src.slug = a.source_slug
        LEFT JOIN user_sources us_src ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
        LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
        LEFT JOIN user_article_recommendations uar
          ON uar.article_id = a.id AND uar.user_id = %s
        {where}
          AND (
            (src.owner_user_id IS NULL AND COALESCE(us_src.enabled, true))
            OR src.owner_user_id = %s
          )
        {order_clause}
        LIMIT %s OFFSET %s
    """
    with connect(db_path) as conn:
        rows = conn.execute(sql, all_params).fetchall()
        articles = []
        for row in rows:
            d = _article_dict(row)
            # Apply UAS overrides from the prefixed columns
            d["state"] = d.pop("_uas_state", "today")
            d["starred"] = bool(d.pop("_uas_starred", 0))
            d["done_at"] = d.pop("_uas_done_at", None)
            d["starred_at"] = d.pop("_uas_starred_at", None)
            d["skipped_at"] = d.pop("_uas_skipped_at", None)
            d["archived_at"] = d.pop("_uas_archived_at", None)
            d["later_until"] = d.pop("_uas_later_until", None)
            d["restored_at"] = d.pop("_uas_restored_at", None)
            d["high_priority"] = bool(d.pop("_source_high_priority", False))
            _apply_recommendation_fields(d)
            articles.append(d)
        _attach_also_from(conn, articles, user_id=user_id)
        return articles


def _list_today_articles_for_user(
    *,
    user_id: int,
    where: str,
    where_params: list[object],
    limit: int,
    offset: int,
    db_path: Path | str | None,
) -> list[dict[str, Any]]:
    candidate_limit = _bounded_today_candidate_limit(limit=limit, offset=offset)
    branch_params: list[object] = [
        user_id,
        user_id,
        *where_params,
        user_id,
        user_id,
        candidate_limit,
        user_id,
        user_id,
        user_id,
        *where_params,
        user_id,
        candidate_limit,
        user_id,
        limit,
        offset,
    ]
    sql = f"""
        WITH persisted_candidates AS (
          SELECT {_article_list_select("a")},
            COALESCE(uas.state, 'today') AS _uas_state,
            COALESCE(uas.starred, false)  AS _uas_starred,
            uas.done_at     AS _uas_done_at,
            uas.starred_at  AS _uas_starred_at,
            uas.skipped_at  AS _uas_skipped_at,
            uas.archived_at AS _uas_archived_at,
            uas.later_until AS _uas_later_until,
            uas.restored_at AS _uas_restored_at,
            uar.recommendation_score AS _uar_recommendation_score,
            uar.model_version        AS _uar_recommendation_model,
            uar.signals              AS _uar_recommendation_signals,
            uar.explanation          AS _uar_recommendation_explanation,
            COALESCE(us_src.high_priority, false) AS _source_high_priority,
            NULL::double precision AS _cold_start_score
          FROM user_article_recommendations uar
          JOIN articles a ON a.id = uar.article_id
          LEFT JOIN sources src ON src.slug = a.source_slug
          LEFT JOIN user_sources us_src
            ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
          LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
          {where}
            AND uar.user_id = %s
            AND (
              (src.owner_user_id IS NULL AND COALESCE(us_src.enabled, true))
              OR src.owner_user_id = %s
            )
          ORDER BY uar.recommendation_score DESC, a.discovered_at DESC, a.id DESC
          LIMIT %s
        ),
        cold_candidate_ids AS (
          SELECT a.id, COALESCE(us_src.high_priority, false) AS high_priority
          FROM articles a
          LEFT JOIN sources src ON src.slug = a.source_slug
          LEFT JOIN user_sources us_src
            ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
          LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
          LEFT JOIN user_article_recommendations uar
            ON uar.article_id = a.id AND uar.user_id = %s
          {where}
            AND uar.article_id IS NULL
            AND (
              (src.owner_user_id IS NULL AND COALESCE(us_src.enabled, true))
              OR src.owner_user_id = %s
            )
          ORDER BY a.discovered_at DESC, a.id DESC
          LIMIT %s
        ),
        cold_candidates AS (
          SELECT {_article_list_select("a")},
            COALESCE(uas.state, 'today') AS _uas_state,
            COALESCE(uas.starred, false)  AS _uas_starred,
            uas.done_at     AS _uas_done_at,
            uas.starred_at  AS _uas_starred_at,
            uas.skipped_at  AS _uas_skipped_at,
            uas.archived_at AS _uas_archived_at,
            uas.later_until AS _uas_later_until,
            uas.restored_at AS _uas_restored_at,
            NULL::double precision AS _uar_recommendation_score,
            NULL::text             AS _uar_recommendation_model,
            NULL::jsonb            AS _uar_recommendation_signals,
            NULL::text             AS _uar_recommendation_explanation,
            c.high_priority        AS _source_high_priority,
            {_COLD_START_RECOMMENDATION_SCORE_SQL} AS _cold_start_score
          FROM cold_candidate_ids c
          JOIN articles a ON a.id = c.id
          LEFT JOIN sources src ON src.slug = a.source_slug
          LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
        ),
        ranked_candidates AS (
          SELECT * FROM persisted_candidates
          UNION ALL
          SELECT * FROM cold_candidates
        )
        SELECT *
        FROM ranked_candidates
        ORDER BY COALESCE(_uar_recommendation_score, _cold_start_score) DESC,
          discovered_at DESC, id DESC
        LIMIT %s OFFSET %s
    """
    with connect(db_path) as conn:
        rows = conn.execute(sql, branch_params).fetchall()
        articles = []
        for row in rows:
            d = _article_dict(row)
            d["state"] = d.pop("_uas_state", "today")
            d["starred"] = bool(d.pop("_uas_starred", 0))
            d["done_at"] = d.pop("_uas_done_at", None)
            d["starred_at"] = d.pop("_uas_starred_at", None)
            d["skipped_at"] = d.pop("_uas_skipped_at", None)
            d["archived_at"] = d.pop("_uas_archived_at", None)
            d["later_until"] = d.pop("_uas_later_until", None)
            d["restored_at"] = d.pop("_uas_restored_at", None)
            d["high_priority"] = bool(d.pop("_source_high_priority", False))
            _apply_recommendation_fields(d)
            articles.append(d)
        _attach_also_from(conn, articles, user_id=user_id)
        return articles


def _attach_also_from(
    conn: Any, articles: list[dict[str, Any]], user_id: int | None = None
) -> None:
    """Attach duplicate source names to canonical articles (in-place).

    When user_id is provided, only include duplicate sources visible to that user
    (global sources or sources owned by that user).
    """
    article_ids = [a["id"] for a in articles]
    if not article_ids:
        return
    article_placeholders = placeholders(article_ids)
    if user_id is not None:
        dup_rows = conn.execute(
            f"""
            SELECT a.canonical_id, a.source_name FROM articles a
            JOIN articles canonical ON canonical.id = a.canonical_id
            JOIN sources s ON s.slug = a.source_slug
            WHERE a.canonical_id IN ({article_placeholders}) AND a.state = 'archived'
              AND a.source_name IS DISTINCT FROM canonical.source_name
              AND (s.owner_user_id IS NULL OR s.owner_user_id = %s)
            GROUP BY a.canonical_id, a.source_name
            ORDER BY a.canonical_id, MIN(a.id)
            """,
            [*article_ids, user_id],
        ).fetchall()
    else:
        dup_rows = conn.execute(
            f"""
            SELECT a.canonical_id, a.source_name FROM articles a
            JOIN articles canonical ON canonical.id = a.canonical_id
            WHERE a.canonical_id IN ({article_placeholders}) AND a.state = 'archived'
              AND a.source_name IS DISTINCT FROM canonical.source_name
            GROUP BY a.canonical_id, a.source_name
            ORDER BY a.canonical_id, MIN(a.id)
            """,
            article_ids,
        ).fetchall()
    dupes_by_canonical: dict[int, list[str]] = defaultdict(list)
    for dr in dup_rows:
        d = row_to_dict(dr)
        dupes_by_canonical[d["canonical_id"]].append(d["source_name"])
    for article in articles:
        article["also_from"] = dupes_by_canonical.get(article["id"], [])


@dataclass(frozen=True)
class _UserSearchQuery:
    where: str
    where_params: list[Any]
    order_by: str
    rank_params: list[Any]


def _build_user_search_query(  # noqa: PLR0912, PLR0913
    *,
    user_id: int,
    q: str,
    states: list[str] | None,
    categories: list[str] | None,
    sources: list[str] | None,
    starred_only: bool,
    include_archived: bool,
    date_range: str,
    now_ts: str,
    tag_id: int | None = None,
) -> _UserSearchQuery:
    tsquery = _search_tsquery(q)
    clauses: list[str] = []
    where_params: list[Any] = []

    if tsquery:
        clauses.append("a.search_vector @@ to_tsquery('english', %s)")
        where_params.append(tsquery)

    if not include_archived:
        clauses.append("COALESCE(uas.state, 'today') != 'archived'")

    if states:
        state_placeholders = placeholders(states)
        clauses.append(f"COALESCE(uas.state, 'today') IN ({state_placeholders})")
        where_params.extend(states)
        if include_archived is False and "archived" in states:
            clauses.remove("COALESCE(uas.state, 'today') != 'archived'")

    if categories:
        category_placeholders = placeholders(categories)
        clauses.append(f"a.category IN ({category_placeholders})")
        where_params.extend(categories)

    if sources:
        source_placeholders = placeholders(sources)
        clauses.append(f"a.source_slug IN ({source_placeholders})")
        where_params.extend(sources)

    if starred_only:
        clauses.append("COALESCE(uas.starred, false) = true")

    if date_range == "today":
        clauses.append("a.discovered_at >= %s::timestamptz - interval '1 day'")
        where_params.append(now_ts)
    elif date_range == "week":
        clauses.append("a.discovered_at >= %s::timestamptz - interval '7 days'")
        where_params.append(now_ts)
    elif date_range == "month":
        clauses.append("a.discovered_at >= %s::timestamptz - interval '30 days'")
        where_params.append(now_ts)

    if tag_id is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM article_tags at"
            " WHERE at.article_id = a.id AND at.user_id = %s AND at.tag_id = %s)"
        )
        where_params.extend([user_id, tag_id])

    clauses.append(
        "((src.owner_user_id IS NULL AND COALESCE(us_src.enabled, true)) OR src.owner_user_id = %s)"
    )
    clauses.append("src.enabled IS TRUE")
    clauses.append("src.deleted_at IS NULL")
    where = f"WHERE {' AND '.join(clauses)}"

    if tsquery:
        order_by = (
            "ts_rank_cd(a.search_vector, to_tsquery('english', %s)) DESC,"
            " a.importance_score DESC, a.discovered_at DESC, a.id DESC"
        )
        rank_params: list[Any] = [tsquery]
    else:
        order_by = "a.importance_score DESC, a.discovered_at DESC, a.id DESC"
        rank_params = []

    return _UserSearchQuery(
        where=where,
        where_params=[*where_params, user_id],
        order_by=order_by,
        rank_params=rank_params,
    )


def _user_article_from_row(row: Any) -> dict[str, Any]:
    article = _article_dict(row)
    article.pop("_total", None)
    article["state"] = article.pop("_uas_state", "today")
    article["starred"] = bool(article.pop("_uas_starred", 0))
    article["done_at"] = article.pop("_uas_done_at", None)
    article["starred_at"] = article.pop("_uas_starred_at", None)
    article["skipped_at"] = article.pop("_uas_skipped_at", None)
    article["archived_at"] = article.pop("_uas_archived_at", None)
    article["later_until"] = article.pop("_uas_later_until", None)
    article["restored_at"] = article.pop("_uas_restored_at", None)
    return article


def search_articles(  # noqa: PLR0912, PLR0913, PLR0917
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    db_path: Path | str | None = None,
    states: list[str] | None = None,
    categories: list[str] | None = None,
    sources: list[str] | None = None,
    starred_only: bool = False,
    include_archived: bool = False,
    date_range: str = "all",
    user_id: int | None = None,
    tag_id: int | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    tsquery = _search_tsquery(q)
    now_ts = now_iso()

    if user_id is not None:
        return _search_articles_for_user(
            user_id=user_id,
            q=q,
            limit=limit,
            offset=offset,
            db_path=db_path,
            states=states,
            categories=categories,
            sources=sources,
            starred_only=starred_only,
            include_archived=include_archived,
            date_range=date_range,
            now_ts=now_ts,
            tag_id=tag_id,
        )

    clauses: list[str] = []
    params: list[Any] = []

    # Full-text search across title, summary, reason, tags, source name, and cached body.
    if tsquery:
        clauses.append("search_vector @@ to_tsquery('english', %s)")
        params.append(tsquery)

    # Archived exclusion — must come before state filter to avoid conflict
    if not include_archived:
        clauses.append("state != 'archived'")

    # State filter (multi-select; overrides archived exclusion for explicit archived selection)
    if states:
        state_placeholders = placeholders(states)
        clauses.append(f"state IN ({state_placeholders})")
        params.extend(states)
        if include_archived is False and "archived" in states:
            # User explicitly wants archived — remove the exclusion clause we just added
            clauses.remove("state != 'archived'")

    # Category filter
    if categories:
        category_placeholders = placeholders(categories)
        clauses.append(f"category IN ({category_placeholders})")
        params.extend(categories)

    # Source filter
    if sources:
        source_placeholders = placeholders(sources)
        clauses.append(f"source_slug IN ({source_placeholders})")
        params.extend(sources)

    # Starred filter
    if starred_only:
        clauses.append("starred IS TRUE")

    # Date range filter
    if date_range == "today":
        clauses.append("discovered_at >= %s::timestamptz - interval '1 day'")
        params.append(now_ts)
    elif date_range == "week":
        clauses.append("discovered_at >= %s::timestamptz - interval '7 days'")
        params.append(now_ts)
    elif date_range == "month":
        clauses.append("discovered_at >= %s::timestamptz - interval '30 days'")
        params.append(now_ts)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    if tsquery:
        params.append(tsquery)
        order_by = (
            "ts_rank_cd(search_vector, to_tsquery('english', %s)) DESC,"
            " importance_score DESC, discovered_at DESC, id DESC"
        )
    else:
        order_by = "importance_score DESC, discovered_at DESC, id DESC"

    params.extend([limit, offset])

    sql = f"""
        SELECT {_article_list_select()}
        FROM articles
        {where}
        ORDER BY {order_by}
        LIMIT %s OFFSET %s
    """

    with connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [_article_dict(row) for row in rows]


def search_articles_page(  # noqa: PLR0913, PLR0917
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    db_path: Path | str | None = None,
    states: list[str] | None = None,
    categories: list[str] | None = None,
    sources: list[str] | None = None,
    starred_only: bool = False,
    include_archived: bool = False,
    date_range: str = "all",
    user_id: int | None = None,
    tag_id: int | None = None,
) -> dict[str, Any]:
    init_db(db_path)
    now_ts = now_iso()
    if user_id is not None:
        return _search_articles_page_for_user(
            user_id=user_id,
            q=q,
            limit=limit,
            offset=offset,
            db_path=db_path,
            states=states,
            categories=categories,
            sources=sources,
            starred_only=starred_only,
            include_archived=include_archived,
            date_range=date_range,
            now_ts=now_ts,
            tag_id=tag_id,
        )

    items = search_articles(
        q=q,
        limit=limit,
        offset=offset,
        db_path=db_path,
        states=states,
        categories=categories,
        sources=sources,
        starred_only=starred_only,
        include_archived=include_archived,
        date_range=date_range,
        user_id=user_id,
        tag_id=tag_id,
    )
    total = count_search_articles(
        q=q,
        db_path=db_path,
        states=states,
        categories=categories,
        sources=sources,
        starred_only=starred_only,
        include_archived=include_archived,
        date_range=date_range,
        user_id=user_id,
        tag_id=tag_id,
    )
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }


def _search_articles_page_for_user(  # noqa: PLR0913
    *,
    user_id: int,
    q: str,
    limit: int,
    offset: int,
    db_path: Path | str | None,
    states: list[str] | None,
    categories: list[str] | None,
    sources: list[str] | None,
    starred_only: bool,
    include_archived: bool,
    date_range: str,
    now_ts: str,
    tag_id: int | None = None,
) -> dict[str, Any]:
    query = _build_user_search_query(
        user_id=user_id,
        q=q,
        states=states,
        categories=categories,
        sources=sources,
        starred_only=starred_only,
        include_archived=include_archived,
        date_range=date_range,
        now_ts=now_ts,
        tag_id=tag_id,
    )
    params: list[Any] = [
        *query.rank_params,
        user_id,
        user_id,
        *query.where_params,
        limit,
        offset,
    ]
    sql = f"""
        WITH filtered AS MATERIALIZED (
          SELECT
            a.id,
            COALESCE(uas.state, 'today') AS _uas_state,
            COALESCE(uas.starred, false) AS _uas_starred,
            uas.done_at AS _uas_done_at,
            uas.starred_at AS _uas_starred_at,
            uas.skipped_at AS _uas_skipped_at,
            uas.archived_at AS _uas_archived_at,
            uas.later_until AS _uas_later_until,
            uas.restored_at AS _uas_restored_at,
            ROW_NUMBER() OVER (ORDER BY {query.order_by}) AS _page_order,
            COUNT(*) OVER() AS _total
          FROM articles a
          LEFT JOIN sources src ON src.slug = a.source_slug
          LEFT JOIN user_sources us_src
            ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
          LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
          {query.where}
          ORDER BY _page_order
          LIMIT %s OFFSET %s
        )
        SELECT {_article_list_select("a")},
          f._uas_state,
          f._uas_starred,
          f._uas_done_at,
          f._uas_starred_at,
          f._uas_skipped_at,
          f._uas_archived_at,
          f._uas_later_until,
          f._uas_restored_at,
          f._total
        FROM filtered f
        JOIN articles a ON a.id = f.id
        ORDER BY f._page_order
    """
    with connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
        items = [_user_article_from_row(row) for row in rows]
        if rows:
            total = int(rows[0]["_total"])
        else:
            total = _count_search_articles_for_user_conn(
                conn=conn,
                user_id=user_id,
                q=q,
                states=states,
                categories=categories,
                sources=sources,
                starred_only=starred_only,
                include_archived=include_archived,
                date_range=date_range,
                now_ts=now_ts,
                tag_id=tag_id,
            )
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }


def count_search_articles(  # noqa: PLR0913, PLR0917
    q: str = "",
    db_path: Path | str | None = None,
    states: list[str] | None = None,
    categories: list[str] | None = None,
    sources: list[str] | None = None,
    starred_only: bool = False,
    include_archived: bool = False,
    date_range: str = "all",
    user_id: int | None = None,
    tag_id: int | None = None,
) -> int:
    init_db(db_path)
    tsquery = _search_tsquery(q)
    now_ts = now_iso()

    if user_id is not None:
        return _count_search_articles_for_user(
            user_id=user_id,
            q=q,
            db_path=db_path,
            states=states,
            categories=categories,
            sources=sources,
            starred_only=starred_only,
            include_archived=include_archived,
            date_range=date_range,
            now_ts=now_ts,
            tag_id=tag_id,
        )

    clauses: list[str] = []
    params: list[Any] = []

    if tsquery:
        clauses.append("search_vector @@ to_tsquery('english', %s)")
        params.append(tsquery)

    if not include_archived:
        clauses.append("state != 'archived'")

    if states:
        state_placeholders = placeholders(states)
        clauses.append(f"state IN ({state_placeholders})")
        params.extend(states)
        if include_archived is False and "archived" in states:
            clauses.remove("state != 'archived'")

    if categories:
        category_placeholders = placeholders(categories)
        clauses.append(f"category IN ({category_placeholders})")
        params.extend(categories)

    if sources:
        source_placeholders = placeholders(sources)
        clauses.append(f"source_slug IN ({source_placeholders})")
        params.extend(sources)

    if starred_only:
        clauses.append("starred IS TRUE")

    if date_range == "today":
        clauses.append("discovered_at >= %s::timestamptz - interval '1 day'")
        params.append(now_ts)
    elif date_range == "week":
        clauses.append("discovered_at >= %s::timestamptz - interval '7 days'")
        params.append(now_ts)
    elif date_range == "month":
        clauses.append("discovered_at >= %s::timestamptz - interval '30 days'")
        params.append(now_ts)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with connect(db_path) as conn:
        row = conn.execute(f"SELECT COUNT(*) AS total FROM articles {where}", params).fetchone()
    return int(row["total"] if row is not None else 0)


def _search_articles_for_user(  # noqa: PLR0913
    *,
    user_id: int,
    q: str,
    limit: int,
    offset: int,
    db_path: Path | str | None,
    states: list[str] | None,
    categories: list[str] | None,
    sources: list[str] | None,
    starred_only: bool,
    include_archived: bool,
    date_range: str,
    now_ts: str,
    tag_id: int | None = None,
) -> list[dict[str, Any]]:
    query = _build_user_search_query(
        user_id=user_id,
        q=q,
        states=states,
        categories=categories,
        sources=sources,
        starred_only=starred_only,
        include_archived=include_archived,
        date_range=date_range,
        now_ts=now_ts,
        tag_id=tag_id,
    )
    all_params: list[Any] = [
        user_id,
        user_id,
        *query.where_params,
        *query.rank_params,
        limit,
        offset,
    ]

    sql = f"""
        SELECT {_article_list_select("a")},
          COALESCE(uas.state, 'today') AS _uas_state,
          COALESCE(uas.starred, false)  AS _uas_starred,
          uas.done_at     AS _uas_done_at,
          uas.starred_at  AS _uas_starred_at,
          uas.skipped_at  AS _uas_skipped_at,
          uas.archived_at AS _uas_archived_at,
          uas.later_until AS _uas_later_until,
          uas.restored_at AS _uas_restored_at
        FROM articles a
        LEFT JOIN sources src ON src.slug = a.source_slug
        LEFT JOIN user_sources us_src ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
        LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
        {query.where}
        ORDER BY {query.order_by} LIMIT %s OFFSET %s
    """
    with connect(db_path) as conn:
        rows = conn.execute(sql, all_params).fetchall()
        return [_user_article_from_row(row) for row in rows]


def _count_search_articles_for_user(  # noqa: PLR0913
    *,
    user_id: int,
    q: str,
    db_path: Path | str | None,
    states: list[str] | None,
    categories: list[str] | None,
    sources: list[str] | None,
    starred_only: bool,
    include_archived: bool,
    date_range: str,
    now_ts: str,
    tag_id: int | None = None,
) -> int:
    with connect(db_path) as conn:
        return _count_search_articles_for_user_conn(
            conn=conn,
            user_id=user_id,
            q=q,
            states=states,
            categories=categories,
            sources=sources,
            starred_only=starred_only,
            include_archived=include_archived,
            date_range=date_range,
            now_ts=now_ts,
            tag_id=tag_id,
        )


def _count_search_articles_for_user_conn(  # noqa: PLR0913
    *,
    conn: Any,
    user_id: int,
    q: str,
    states: list[str] | None,
    categories: list[str] | None,
    sources: list[str] | None,
    starred_only: bool,
    include_archived: bool,
    date_range: str,
    now_ts: str,
    tag_id: int | None = None,
) -> int:
    query = _build_user_search_query(
        user_id=user_id,
        q=q,
        states=states,
        categories=categories,
        sources=sources,
        starred_only=starred_only,
        include_archived=include_archived,
        date_range=date_range,
        now_ts=now_ts,
        tag_id=tag_id,
    )
    sql = f"""
        SELECT COUNT(*) AS total
        FROM articles a
        LEFT JOIN sources src ON src.slug = a.source_slug
        LEFT JOIN user_sources us_src ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
        LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = %s
        {query.where}
    """
    row = conn.execute(sql, [user_id, user_id, *query.where_params]).fetchone()
    return int(row["total"] if row is not None else 0)


def set_article_status(
    article_id: int, status: str, db_path: Path | str | None = None
) -> dict[str, Any] | None:
    if status not in VALID_STATUSES:
        message = f"invalid status: {status!r} (expected one of {sorted(VALID_STATUSES)})"
        raise ValueError(message)
    timestamp_column = {
        "read": "read_at",
        "saved": "saved_at",
        "skipped": "skipped_at",
        "archived": "archived_at",
    }.get(status)
    init_db(db_path)
    with connect(db_path) as conn:
        if timestamp_column:
            conn.execute(
                f"UPDATE articles SET status=%s, {timestamp_column}=%s, updated_at=%s WHERE id=%s",
                (status, now_iso(), now_iso(), article_id),
            )
        else:
            conn.execute(
                "UPDATE articles SET status=%s, updated_at=%s WHERE id=%s",
                (status, now_iso(), article_id),
            )
        row = conn.execute("SELECT * FROM articles WHERE id=%s", (article_id,)).fetchone()
        result = _article_dict(row) if row else None

    # Lazily embed articles when they become saved/read (fire-and-forget; ignore errors)
    if result and status in {"saved", "read"}:
        try:
            from news_dashboard.embeddings import ensure_article_embedded

            ensure_article_embedded(article_id, db_path)
        except Exception:  # embedding is optional — don't break the status update
            logger.debug("Skipping embedding for article %d", article_id, exc_info=True)

    return result


def _get_article_row(conn: Any, article_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM articles WHERE id=%s", (article_id,)).fetchone()
    return _article_dict(row) if row else None


def _get_article_row_for_user(
    conn: Any, article_id: int, user_id: int | None
) -> dict[str, Any] | None:
    """Read and lock a visible article before a workflow mutation reads UAS."""
    row = get_visible_article_row(conn, article_id, user_id, for_update=True)
    return _article_dict(row) if row else None


def transition_article_state(
    article_id: int,
    new_state: str,
    db_path: Path | str | None = None,
    user_id: int | None = None,
    *,
    method: str = "manual",
) -> dict[str, Any] | None:
    """Apply a state transition, enforcing allowed-transition rules.

    Raises ValueError for invalid states, disallowed transitions, or
    the starred-cannot-skip rule.
    """
    init_db(db_path)
    with connect(db_path) as conn:
        return transition_article_state_on_connection(
            conn,
            article_id,
            new_state,
            user_id=user_id,
            method=method,
        )


def transition_article_state_on_connection(
    conn: Any,
    article_id: int,
    new_state: str,
    *,
    user_id: int | None = None,
    method: str = "manual",
) -> dict[str, Any] | None:
    from news_dashboard.reading_progress.credits import credit_article
    from news_dashboard.reading_progress.daily import lock_account

    if new_state not in VALID_STATES:
        message = f"invalid state: {new_state!r} (expected one of {sorted(VALID_STATES)})"
        raise ValueError(message)
    if method not in {"manual", "automatic", "legacy", "greader", "agent", "email", "audio_finish"}:
        msg = "invalid completion method"
        raise ValueError(msg)
    personal = False
    if user_id is not None:
        personal = not lock_account(conn, user_id, mutation=False)["is_guest"]
    base = _get_article_row_for_user(conn, article_id, user_id)
    if base is None:
        return None

    uas = _get_uas_row(conn, article_id, user_id) if user_id is not None else None
    current = _merge_uas(dict(base), uas) if user_id is not None else base
    current_state = str(current.get("state") or "today")
    current_starred = bool(current.get("starred", False))
    if current_state != new_state and (current_state, new_state) not in _ALLOWED_TRANSITIONS:
        message = f"transition {current_state!r} → {new_state!r} is not allowed"
        raise ValueError(message)
    if current_state != new_state and new_state == "skipped" and current_starred:
        message = "starred articles cannot be skipped"
        raise ValueError(message)
    if user_id is not None and personal and new_state == "done" and method != "audio_finish":
        credit_article(conn, user_id, base, method=method)
    if current_state == new_state:
        return current

    ts = now_iso()
    if user_id is not None:
        _upsert_uas(
            conn,
            user_id,
            article_id,
            state=new_state,
            starred=current_starred,
            done_at=ts if new_state == "done" else None,
            skipped_at=ts if new_state == "skipped" else None,
            archived_at=ts if new_state == "archived" else None,
            restored_at=ts if new_state == "today" else None,
            later_until=None if new_state == "today" else (uas or {}).get("later_until"),
            updated_at=ts,
        )
        return _merge_uas(dict(base), _get_uas_row(conn, article_id, user_id))

    timestamp_sets = ["state = %s", "updated_at = %s"]
    params: list[Any] = [new_state, ts]
    timestamp_column = {
        "done": "done_at",
        "skipped": "skipped_at",
        "archived": "archived_at",
        "today": "restored_at",
    }.get(new_state)
    if timestamp_column:
        timestamp_sets.append(f"{timestamp_column} = %s")
        params.append(ts)
    if new_state == "today":
        timestamp_sets.append("later_until = NULL")
    params.append(article_id)
    conn.execute(f"UPDATE articles SET {', '.join(timestamp_sets)} WHERE id = %s", params)
    return _get_article_row(conn, article_id)


def set_article_starred(
    article_id: int,
    starred: bool,
    db_path: Path | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any] | None:
    """Set the starred flag on an article. Raises ValueError if starring a skipped article."""
    init_db(db_path)
    with connect(db_path) as conn:
        base = _get_article_row_for_user(conn, article_id, user_id)
        if base is None:
            return None

        ts = now_iso()

        if user_id is not None:
            existing = _get_uas_row(conn, article_id, user_id)
            current_state = str((existing or {}).get("state") or "today")
            _upsert_uas(
                conn,
                user_id,
                article_id,
                state=current_state,
                starred=starred,
                starred_at=ts if starred else (existing or {}).get("starred_at"),
                updated_at=ts,
            )
            # Reuse `base` — article row didn't change; re-read UAS for post-write values.
            return _merge_uas(dict(base), _get_uas_row(conn, article_id, user_id))

        if starred:
            conn.execute(
                "UPDATE articles"
                " SET starred = TRUE, starred_at = %s, updated_at = %s"
                " WHERE id = %s",
                (ts, ts, article_id),
            )
        else:
            conn.execute(
                "UPDATE articles SET starred = FALSE, updated_at = %s WHERE id = %s",
                (ts, article_id),
            )

        return _get_article_row(conn, article_id)


def send_article_later(
    article_id: int,
    days: int = 1,
    db_path: Path | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any] | None:
    """Snooze an article to Later with an expiry of `days` days from now.

    Only articles in the today or later state can be snoozed.
    """
    if days < 1:
        message = "days must be >= 1"
        raise ValueError(message)

    init_db(db_path)
    with connect(db_path) as conn:
        base = _get_article_row_for_user(conn, article_id, user_id)
        if base is None:
            return None

        uas: dict[str, Any] | None = None
        if user_id is not None:
            uas = _get_uas_row(conn, article_id, user_id)
            current_state = str((uas or {}).get("state") or "today")
        else:
            current_state = str(base.get("state") or "today")

        if current_state not in {"today", "later"}:
            message = f"cannot snooze article in state {current_state!r}"
            raise ValueError(message)

        later_until = (
            (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()
        )
        ts = now_iso()

        if user_id is not None:
            # `uas` was fetched above for current_state — reuse it for starred.
            _upsert_uas(
                conn,
                user_id,
                article_id,
                state="later",
                starred=bool((uas or {}).get("starred", False)),
                later_until=later_until,
                updated_at=ts,
            )
            # Reuse `base` — article row didn't change; re-read UAS for post-write values.
            return _merge_uas(dict(base), _get_uas_row(conn, article_id, user_id))

        conn.execute(
            "UPDATE articles SET state = 'later', later_until = %s, updated_at = %s WHERE id = %s",
            (later_until, ts, article_id),
        )
        return _get_article_row(conn, article_id)


def get_user_summary(user_id: int, db_path: Path | str | None = None) -> dict[str, Any]:
    """Return per-user article counts by status and category.

    Maps the new (state, starred) model back to the legacy status keys the
    frontend expects: new, saved, read, skipped, archived.

    Single scan: groups by (state, starred, category) so state counts, starred
    count, and category counts are all derived from one table pass.
    """
    init_db(db_path)
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
              COALESCE(uas.state, 'today') AS state,
              COALESCE(uas.starred, false)  AS starred,
              a.category,
              COUNT(*)                      AS count
            FROM articles a
            LEFT JOIN sources src ON src.slug = a.source_slug
            LEFT JOIN user_sources us_src
                   ON us_src.user_id = %s AND us_src.source_slug = a.source_slug
            LEFT JOIN user_article_state uas
                   ON uas.article_id = a.id AND uas.user_id = %s
            WHERE (a.canonical_id IS NULL OR COALESCE(uas.state, 'today') != 'archived')
              AND (
                (src.owner_user_id IS NULL AND COALESCE(us_src.enabled, true))
                OR src.owner_user_id = %s
              )
            GROUP BY COALESCE(uas.state, 'today'), COALESCE(uas.starred, false), a.category
            """,
            (user_id, user_id, user_id),
        ).fetchall()

    state_counts: dict[str, int] = defaultdict(int)
    by_category: dict[str, int] = defaultdict(int)
    starred_count = 0

    for r in rows:
        d = row_to_dict(r)
        state = str(d["state"])
        count = int(d["count"])
        state_counts[state] += count
        by_category[str(d["category"])] += count
        if bool(d["starred"]):
            starred_count += count

    return {
        "byStatus": {
            "new": state_counts.get("today", 0),
            "saved": starred_count,
            "read": state_counts.get("done", 0),
            "skipped": state_counts.get("skipped", 0),
            "archived": state_counts.get("archived", 0),
        },
        "byCategory": dict(by_category),
    }
