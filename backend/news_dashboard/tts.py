"""Text-to-Speech generation for articles using the OpenAI TTS API.

Generates MP3 audio for an article and caches it at
DATA_DIR/audio/<article_id>.mp3.  Subsequent calls return the cached file
without hitting the API again.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_DATA_DIR = Path("/data")
_VOICE = "alloy"
_MODEL = "tts-1"
# Podcast audio uses the newer, more natural and steerable model and a pair of
# clearly distinct voices so the two co-hosts are easy to tell apart.
_PODCAST_MODEL = "gpt-4o-mini-tts"
_ALEX_VOICE = "onyx"
_TAYLOR_VOICE = "nova"
_MAX_CHARS = 4096


class TTSNotConfiguredError(Exception):
    """Raised when OPENAI_API_KEY is not set."""


def _tts_ai_config() -> tuple[str, str | None]:
    """Resolve the (api_key, base_url) for TTS audio synthesis.

    Routes through the free LLM gateway when configured, falling back to
    ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` for direct-OpenAI setups.
    """
    from news_dashboard.ai_client import free_llm_config

    api_key, base_url = free_llm_config()
    if not api_key:
        msg = "TTS requires FREE_LLM_API_KEY or OPENAI_API_KEY to be configured"
        raise TTSNotConfiguredError(msg)
    return api_key, base_url


def _script_ai_config() -> tuple[str, str | None]:
    """Resolve the (api_key, base_url) for podcast script (LLM chat) generation.

    Routes through the free LLM gateway when configured, falling back to
    ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` for direct-OpenAI setups.
    """
    from news_dashboard.ai_client import free_llm_config

    api_key, base_url = free_llm_config()
    if not api_key:
        msg = (
            "Podcast script generation requires an API key. Set FREE_LLM_API_KEY or OPENAI_API_KEY"
        )
        raise TTSNotConfiguredError(msg)
    return api_key, base_url


def _data_dir() -> Path:
    return Path(os.getenv("DATA_DIR", str(_DEFAULT_DATA_DIR)))


def article_audio_path(article_id: int, data_dir: Path | None = None) -> Path:
    """Return the trusted cache path for an article's generated audio."""
    base = data_dir if data_dir is not None else _data_dir()
    return base / "audio" / f"{article_id}.mp3"


def _build_text(article: dict[str, Any]) -> str:
    title = str(article.get("title") or "")
    body = str(article.get("body") or "")
    summary = str(article.get("summary") or "")
    # Prefer full body; fall back to summary when body is absent or too short.
    content = body if len(body) > len(summary) else summary
    text = f"{title}.\n\n{content}" if title else content
    return text[:_MAX_CHARS]


def generate_audio(
    article_id: int,
    article: dict[str, Any],
    data_dir: Path | None = None,
) -> Path:
    """Return path to cached MP3, generating it via OpenAI TTS if needed.

    Raises TTSNotConfiguredError when OPENAI_API_KEY is absent.
    Raises RuntimeError on API failure.
    """
    api_key, base_url = _tts_ai_config()

    path = article_audio_path(article_id, data_dir)

    if path.exists():
        logger.debug("TTS cache hit for article %d", article_id)
        return path

    text = _build_text(article)
    if not text.strip():
        msg = "article has no readable text"
        raise ValueError(msg)

    path.parent.mkdir(parents=True, exist_ok=True)

    from news_dashboard.ai_client import (
        get_openai_client,
        resolve_tts_model,
        tts_timeout_seconds,
    )

    client = get_openai_client(
        api_key=api_key, base_url=base_url, timeout_seconds=tts_timeout_seconds()
    )
    model = resolve_tts_model(default=_MODEL)
    logger.info("Generating TTS audio for article %d (%d chars)", article_id, len(text))
    # audio/speech does not accept Langfuse trace kwargs, so TTS calls are
    # intentionally untraced. The wrapped client still routes through the same
    # factory but no span metadata is attached.
    with client.audio.speech.with_streaming_response.create(
        model=model, voice=_VOICE, input=text
    ) as response:
        response.stream_to_file(path)
    logger.info("TTS audio cached at %s", path)
    return path


def _podcast_audio_path(briefing_id: int, data_dir: Path | None = None) -> Path:
    base = data_dir if data_dir is not None else _data_dir()
    # int() coerces briefing_id to a plain digit string, so it cannot carry
    # path-traversal or separator characters into the constructed path.
    return base / "audio" / f"podcast-{int(briefing_id)}.mp3"


def generate_podcast_audio(
    briefing_id: int,
    script: list[dict[str, str]],
    data_dir: Path | None = None,
) -> Path:
    """Return path to cached podcast MP3, generating it from script via OpenAI TTS if needed."""
    api_key, base_url = _tts_ai_config()

    path = _podcast_audio_path(briefing_id, data_dir)

    if path.exists():
        logger.debug("Podcast cache hit for briefing %d", briefing_id)
        return path

    if not script:
        msg = "podcast script is empty"
        raise ValueError(msg)

    path.parent.mkdir(parents=True, exist_ok=True)

    from news_dashboard.ai_client import (
        get_openai_client,
        resolve_tts_model,
        tts_timeout_seconds,
    )

    client = get_openai_client(
        api_key=api_key, base_url=base_url, timeout_seconds=tts_timeout_seconds()
    )
    model = resolve_tts_model(default=_PODCAST_MODEL)

    combined_bytes = bytearray()
    for idx, entry in enumerate(script):
        voice = entry.get("voice", _ALEX_VOICE)
        text = entry.get("text", "")
        if not text.strip():
            continue

        logger.info(
            "Generating podcast TTS chunk %d/%d (%d chars, voice=%s)",
            idx + 1,
            len(script),
            len(text),
            voice,
        )

        chunk_path = path.parent / f"podcast-{briefing_id}-chunk-{idx}.mp3"
        try:
            with client.audio.speech.with_streaming_response.create(
                model=model, voice=voice, input=text
            ) as response:
                response.stream_to_file(chunk_path)

            combined_bytes.extend(chunk_path.read_bytes())
        finally:
            if chunk_path.exists():
                chunk_path.unlink()

    path.write_bytes(combined_bytes)
    logger.info("Podcast audio cached at %s", path)
    return path


def _lesson_podcast_audio_path(lesson_id: int, data_dir: Path | None = None) -> Path:
    base = data_dir if data_dir is not None else _data_dir()
    # int() coerces lesson_id to a plain digit string, so it cannot carry
    # path-traversal or separator characters into the constructed path.
    return base / "audio" / f"lesson-podcast-{int(lesson_id)}.mp3"


def _build_lesson_podcast_text(title: str, lesson_detail: dict[str, Any]) -> str:
    gist = str(lesson_detail.get("gist") or "")
    explanation = str(lesson_detail.get("explanation") or "")
    why_it_matters = str(lesson_detail.get("why_it_matters") or "")
    key_claims = [str(claim) for claim in lesson_detail.get("key_claims") or []]

    parts = [title, gist, explanation]
    if key_claims:
        parts.append("Key takeaways: " + " ".join(key_claims))
    if why_it_matters:
        parts.append(f"Why it matters: {why_it_matters}")
    return "\n\n".join(part for part in parts if part.strip())


def generate_lesson_podcast_audio(
    lesson_id: int,
    title: str,
    lesson_detail: dict[str, Any],
    *,
    force: bool = False,
    data_dir: Path | None = None,
) -> Path:
    """Return path to cached lesson podcast MP3, generating it via OpenAI TTS if needed.

    Narration is built from the lesson's structured ``lesson_detail`` fields
    (gist, explanation, key claims, why it matters) so the audio stays
    consistent with what's shown on the lesson page, rather than
    re-summarizing the raw source article independently.

    Raises TTSNotConfiguredError when OPENAI_API_KEY is absent.
    """
    api_key, base_url = _tts_ai_config()

    path = _lesson_podcast_audio_path(lesson_id, data_dir)
    if force and path.exists():
        path.unlink()
    if path.exists():
        logger.debug("Lesson podcast cache hit for lesson %d", lesson_id)
        return path

    text = _build_lesson_podcast_text(title, lesson_detail)
    if not text.strip():
        msg = "lesson has no readable detail to narrate"
        raise ValueError(msg)

    path.parent.mkdir(parents=True, exist_ok=True)

    from news_dashboard.ai_client import (
        get_openai_client,
        resolve_tts_model,
        tts_timeout_seconds,
    )

    client = get_openai_client(
        api_key=api_key, base_url=base_url, timeout_seconds=tts_timeout_seconds()
    )
    model = resolve_tts_model(default=_PODCAST_MODEL)
    logger.info("Generating lesson podcast audio for lesson %d (%d chars)", lesson_id, len(text))
    with client.audio.speech.with_streaming_response.create(
        model=model, voice=_ALEX_VOICE, input=text[:_MAX_CHARS]
    ) as response:
        response.stream_to_file(path)
    logger.info("Lesson podcast audio cached at %s", path)
    return path


_PODCAST_SYSTEM_PROMPT = (
    "You are a podcast script writer. Given a news briefing containing a title, summary, "
    "and several sections, rewrite the content into a natural, conversational dialogue script "
    "between two co-hosts, Alex and Taylor. Alex is a friendly and curious host, and "
    "Taylor is an insightful co-host. They alternate talking, explaining the news "
    "in an engaging and lively way.\n"
    "Produce a JSON object with a single key 'script' containing a list of dialogue turns. "
    "Each turn MUST be an object with these exact keys:\n"
    "  speaker — either 'Alex' or 'Taylor'\n"
    "  voice   — 'onyx' for Alex, 'nova' for Taylor\n"
    "  text    — the spoken text for this turn\n"
    "Ensure they talk about all the main topics in the sections. "
    "Return valid JSON only, no markdown wrapper."
)


def generate_podcast_script(briefing_content: dict[str, Any]) -> list[dict[str, str]]:
    """Generate a conversational podcast script from briefing content using LLM."""
    api_key, base_url = _script_ai_config()

    from langchain_core.messages import convert_to_messages
    from langchain_core.prompt_values import ChatPromptValue
    from langfuse import propagate_attributes

    from news_dashboard.ai_client import (
        get_chat_model,
        get_prompt,
        langfuse_enabled,
        resolve_chat_model,
        response_text,
        strip_markdown_fence,
    )
    from news_dashboard.prompt_catalog import get_chat_prompt

    model = resolve_chat_model(os.getenv("OPENAI_BRIEFING_MODEL"), default="gpt-4o-mini")
    chat_model = get_chat_model(
        api_key=api_key,
        base_url=base_url,
        model=model,
        max_tokens=2048,
        response_format={"type": "json_object"},
    )

    title = briefing_content.get("title", "")
    summary = briefing_content.get("summary", "")
    sections = briefing_content.get("sections", [])

    content_str = f"Podcast Title: {title}\nSummary: {summary}\n\nSegments:\n"
    for idx, sec in enumerate(sections):
        content_str += f"\nSegment {idx + 1}: {sec.get('title', '')}\n{sec.get('body', '')}\n"

    prompt = get_prompt(
        "podcast-script-generation",
        fallback=get_chat_prompt("podcast-script-generation"),
        prompt_type="chat",
        variables={"content": content_str},
    )

    callbacks: list[Any] = []
    if langfuse_enabled():
        from langfuse.langchain import CallbackHandler

        callbacks.append(CallbackHandler())
    with propagate_attributes(
        tags=["podcast"],
        trace_name="podcast-script-generation",
        prompt=prompt.langfuse_prompt,
    ):
        prompt_value = ChatPromptValue(messages=convert_to_messages(prompt.messages))
        response = chat_model.invoke(prompt_value, config={"callbacks": callbacks})

    text = strip_markdown_fence(response_text(response) or "{}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        msg = f"AI returned invalid JSON: {exc}"
        raise ValueError(msg) from exc

    script = data.get("script", [])
    if not isinstance(script, list):
        msg = f"LLM returned invalid script format: {text}"
        raise TypeError(msg)

    valid_script = []
    for idx, item in enumerate(script):
        if not isinstance(item, dict):
            continue
        speaker = str(item.get("speaker") or "")
        txt = str(item.get("text") or "")

        if speaker.lower() == "alex":
            voice = _ALEX_VOICE
        elif speaker.lower() == "taylor":
            voice = _TAYLOR_VOICE
        else:
            speaker = "Alex" if idx % 2 == 0 else "Taylor"
            voice = _ALEX_VOICE if idx % 2 == 0 else _TAYLOR_VOICE

        if txt.strip():
            valid_script.append(
                {
                    "speaker": speaker,
                    "voice": voice,
                    "text": txt,
                }
            )

    if not valid_script:
        valid_script.append(
            {
                "speaker": "Alex",
                "voice": _ALEX_VOICE,
                "text": f"Welcome to the daily podcast. Today we are discussing: {summary}",
            }
        )

    return valid_script


def _lesson_recap_audio_path(recap_id: int, data_dir: Path | None = None) -> Path:
    base = data_dir if data_dir is not None else _data_dir()
    # int() coerces recap_id to a plain digit string, so it cannot carry
    # path-traversal or separator characters into the constructed path.
    return base / "audio" / f"lesson-recap-podcast-{int(recap_id)}.mp3"


def _build_lesson_recap_podcast_text(narrative: str, recap_data: dict[str, Any]) -> str:
    concepts = [str(c.get("concept")) for c in recap_data.get("key_concepts") or []]
    notable = [str(a.get("title")) for a in recap_data.get("notable_articles") or []]

    parts = [narrative]
    if concepts:
        parts.append("Key concepts this week: " + ", ".join(concepts))
    if notable:
        parts.append("Notable articles: " + ", ".join(notable))
    return "\n\n".join(part for part in parts if part.strip())


def generate_lesson_recap_podcast_audio(
    recap_id: int,
    narrative: str,
    recap_data: dict[str, Any],
    *,
    force: bool = False,
    data_dir: Path | None = None,
) -> Path:
    """Return path to cached lesson recap podcast MP3, generating it if needed.

    Narration is built from the recap's narrative plus key concepts and
    notable articles, so the audio stays consistent with what's shown on the
    recap page.

    Raises TTSNotConfiguredError when OPENAI_API_KEY is absent.
    """
    api_key, base_url = _tts_ai_config()

    path = _lesson_recap_audio_path(recap_id, data_dir)
    if force and path.exists():
        path.unlink()
    if path.exists():
        logger.debug("Lesson recap podcast cache hit for recap %d", recap_id)
        return path

    text = _build_lesson_recap_podcast_text(narrative, recap_data)
    if not text.strip():
        msg = "recap has no readable content to narrate"
        raise ValueError(msg)

    path.parent.mkdir(parents=True, exist_ok=True)

    from news_dashboard.ai_client import (
        get_openai_client,
        resolve_tts_model,
        tts_timeout_seconds,
    )

    client = get_openai_client(
        api_key=api_key, base_url=base_url, timeout_seconds=tts_timeout_seconds()
    )
    model = resolve_tts_model(default=_PODCAST_MODEL)
    logger.info(
        "Generating lesson recap podcast audio for recap %d (%d chars)", recap_id, len(text)
    )
    with client.audio.speech.with_streaming_response.create(
        model=model, voice=_ALEX_VOICE, input=text[:_MAX_CHARS]
    ) as response:
        response.stream_to_file(path)
    logger.info("Lesson recap podcast audio cached at %s", path)
    return path
