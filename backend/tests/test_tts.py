"""Unit tests for news_dashboard.tts.

All OpenAI calls are mocked so these run without a live API key or network.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from news_dashboard.tts import (
    _PODCAST_SYSTEM_PROMPT,
    TTSNotConfiguredError,
    _build_lesson_podcast_text,
    _build_text,
    _lesson_podcast_audio_path,
    _script_ai_config,
    _tts_ai_config,
    generate_audio,
    generate_lesson_podcast_audio,
    generate_podcast_audio,
    generate_podcast_script,
)

_LESSON_DETAIL: dict[str, Any] = {
    "gist": "The gist of the lesson.",
    "explanation": "A longer explanation of the source article.",
    "key_claims": ["Claim one.", "Claim two."],
    "why_it_matters": "It matters because of reasons.",
}

# ── Fixtures ──────────────────────────────────────────────────────────────────

_ARTICLE: dict[str, Any] = {
    "id": 42,
    "title": "Test Article Title",
    "body": "This is the full article body text.",
    "summary": "Short summary.",
}

_ARTICLE_NO_BODY: dict[str, Any] = {
    "id": 43,
    "title": "No Body Article",
    "body": None,
    "summary": "Only a summary here.",
}

_ARTICLE_EMPTY: dict[str, Any] = {
    "id": 44,
    "title": "",
    "body": None,
    "summary": "",
}


# ── _build_text ───────────────────────────────────────────────────────────────


def test_build_text_prefers_body_over_summary() -> None:
    text = _build_text(_ARTICLE)
    assert "full article body text" in text
    assert "Short summary" not in text


def test_build_text_falls_back_to_summary_when_no_body() -> None:
    text = _build_text(_ARTICLE_NO_BODY)
    assert "Only a summary here" in text


def test_build_text_includes_title() -> None:
    text = _build_text(_ARTICLE)
    assert "Test Article Title" in text


def test_build_text_truncates_to_max_chars() -> None:
    long_article = {
        "id": 1,
        "title": "T",
        "body": "x" * 10_000,
        "summary": "",
    }
    text = _build_text(long_article)
    assert len(text) <= 4096


# ── generate_audio — no API key ───────────────────────────────────────────────


def test_generate_audio_raises_when_no_api_key(tmp_path: Path) -> None:
    with patch.dict("os.environ", {}, clear=False):
        import os

        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("FREE_LLM_API_KEY", None)
        with pytest.raises(TTSNotConfiguredError):
            generate_audio(42, _ARTICLE, data_dir=tmp_path)


def test_article_audio_path_uses_integer_identifier(tmp_path: Path) -> None:
    from news_dashboard.tts import article_audio_path

    assert article_audio_path(42, tmp_path) == tmp_path / "audio" / "42.mp3"


def test_tts_ai_config_uses_openai_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://openai-base/v1")

    api_key, base_url = _tts_ai_config()

    assert api_key == "sk-openai"
    assert base_url == "http://openai-base/v1"


def test_tts_ai_config_uses_shared_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-shared")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://shared-gateway:9130/v1")

    api_key, base_url = _tts_ai_config()

    assert api_key == "sk-shared"
    assert base_url == "http://shared-gateway:9130/v1"


def test_tts_ai_config_no_base_url_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-shared")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    api_key, base_url = _tts_ai_config()

    assert api_key == "sk-shared"
    assert base_url is None


# ── generate_audio — cache miss (calls API) ───────────────────────────────────


def test_generate_audio_calls_openai_and_writes_file(tmp_path: Path) -> None:
    mock_response = MagicMock()

    def fake_stream(path: Path) -> None:
        path.write_bytes(b"fake-mp3-data")

    mock_response.stream_to_file.side_effect = fake_stream
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)

    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=mock_client) as mock_factory,
    ):
        path = generate_audio(42, _ARTICLE, data_dir=tmp_path)

    assert path.exists()
    assert path.read_bytes() == b"fake-mp3-data"
    mock_client.audio.speech.with_streaming_response.create.assert_called_once()
    call_kwargs = mock_client.audio.speech.with_streaming_response.create.call_args
    assert call_kwargs.kwargs["model"] == "tts-1"
    assert call_kwargs.kwargs["voice"] == "alloy"
    assert "Test Article Title" in call_kwargs.kwargs["input"]
    mock_factory.assert_called_once_with(api_key="sk-test", timeout=120.0)


def test_generate_audio_uses_configured_gateway_base_url(tmp_path: Path) -> None:
    mock_response = MagicMock()

    def fake_stream(path: Path) -> None:
        path.write_bytes(b"fake-mp3-data")

    mock_response.stream_to_file.side_effect = fake_stream
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)

    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    with (
        patch.dict(
            "os.environ",
            {
                "OPENAI_API_KEY": "sk-test",
                "OPENAI_BASE_URL": "http://shared-gateway:9130/v1",
            },
        ),
        patch("openai.OpenAI", return_value=mock_client) as mock_factory,
    ):
        path = generate_audio(42, _ARTICLE, data_dir=tmp_path)

    assert path.exists()
    mock_factory.assert_called_once_with(
        api_key="sk-test", base_url="http://shared-gateway:9130/v1", timeout=120.0
    )


# ── generate_audio — cache hit (skips API) ────────────────────────────────────


def test_generate_audio_returns_cached_file_without_api_call(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    cached = audio_dir / "42.mp3"
    cached.write_bytes(b"cached-mp3")

    mock_client = MagicMock()

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=mock_client),
    ):
        path = generate_audio(42, _ARTICLE, data_dir=tmp_path)

    assert path == cached
    mock_client.audio.speech.with_streaming_response.create.assert_not_called()


# ── generate_audio — empty article ────────────────────────────────────────────


def test_generate_audio_raises_for_empty_article(tmp_path: Path) -> None:
    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        pytest.raises(ValueError, match="no readable text"),
    ):
        generate_audio(44, _ARTICLE_EMPTY, data_dir=tmp_path)


# ── generate_audio — creates audio directory if needed ───────────────────────


def test_generate_audio_creates_audio_directory(tmp_path: Path) -> None:
    mock_response = MagicMock()

    def fake_stream(path: Path) -> None:
        path.write_bytes(b"mp3")

    mock_response.stream_to_file.side_effect = fake_stream
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)
    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    data_dir = tmp_path / "nonexistent"
    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=mock_client),
    ):
        path = generate_audio(42, _ARTICLE, data_dir=data_dir)

    assert path.parent.is_dir()
    assert path.exists()


# ── _script_ai_config ─────────────────────────────────────────────────────────


def test_script_ai_config_uses_free_llm_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free-llm")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "http://free-gw:9130/v1")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    api_key, base_url = _script_ai_config()

    assert api_key == "sk-free-llm"
    assert base_url == "http://free-gw:9130/v1"


def test_script_ai_config_falls_back_to_openai_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-shared")
    monkeypatch.delenv("FREE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("FREE_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    api_key, base_url = _script_ai_config()

    assert api_key == "sk-shared"
    assert base_url is None


def test_script_ai_config_raises_when_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FREE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(TTSNotConfiguredError):
        _script_ai_config()


# ── generate_podcast_script ───────────────────────────────────────────────────


def test_generate_podcast_script() -> None:
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.messages import AIMessage

    mock_response = MagicMock()
    mock_response.choices = [
        MagicMock(
            message=MagicMock(
                content=(
                    '{"script": ['
                    '{"speaker": "Alex", "voice": "alloy", "text": "Hello!"}, '
                    '{"speaker": "Taylor", "voice": "shimmer", "text": "Hi Alex!"}'
                    "]}"
                )
            )
        )
    ]
    model = MagicMock()
    model.invoke.return_value = AIMessage(content=mock_response.choices[0].message.content)
    callback = BaseCallbackHandler()
    with (
        patch.dict(
            "os.environ",
            {
                "FREE_LLM_API_KEY": "sk-free-llm",
                "OPENAI_FREE_MODEL": "gpt-4o-mini",
                "OPENAI_BRIEFING_MODEL": "gpt-4o-mini",
            },
        ),
        patch("news_dashboard.ai_client.get_chat_model", return_value=model) as get_model,
        patch("news_dashboard.ai_client.langfuse_enabled", return_value=True),
        patch("langfuse.langchain.CallbackHandler", return_value=callback),
        patch("langfuse.propagate_attributes") as attributes,
    ):
        script = generate_podcast_script(
            {
                "title": "Briefing",
                "summary": "Briefing Summary",
                "sections": [{"title": "S1", "body": "Body 1"}],
            }
        )
    assert len(script) == 2
    assert script[0]["speaker"] == "Alex"
    assert script[0]["voice"] == "onyx"
    assert script[0]["text"] == "Hello!"
    assert script[1]["speaker"] == "Taylor"
    assert script[1]["voice"] == "nova"
    assert script[1]["text"] == "Hi Alex!"
    assert get_model.call_args.kwargs["max_tokens"] == 2048
    assert get_model.call_args.kwargs["response_format"] == {"type": "json_object"}
    assert get_model.call_args.kwargs["model"] == "gpt-4o-mini"
    assert get_model.call_args.kwargs["base_url"] is None
    assert callback in model.invoke.call_args.kwargs["config"]["callbacks"]
    attributes.assert_called_once_with(
        tags=["podcast"], trace_name="podcast-script-generation", prompt=None
    )


def test_generate_podcast_script_uses_native_chat_prompt() -> None:
    from langchain_core.messages import AIMessage

    managed = MagicMock(
        messages=[{"role": "system", "content": "managed"}], langfuse_prompt=object()
    )
    with (
        patch.dict("os.environ", {"FREE_LLM_API_KEY": "fake-key"}),
        patch("news_dashboard.ai_client.get_prompt", return_value=managed) as get_prompt,
        patch("news_dashboard.ai_client.get_chat_model") as get_model,
    ):
        get_model.return_value.invoke.return_value = AIMessage(content='{"script": []}')
        generate_podcast_script({"title": "Briefing", "summary": "Summary", "sections": []})

    get_prompt.assert_called_once_with(
        "podcast-script-generation",
        fallback=[
            {"role": "system", "content": _PODCAST_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "Please generate a podcast script for the following news:\n\n{{content}}"
                ),
            },
        ],
        prompt_type="chat",
        variables={"content": "Podcast Title: Briefing\nSummary: Summary\n\nSegments:\n"},
    )
    assert get_model.return_value.invoke.called


def test_generate_podcast_script_strips_markdown_fence() -> None:
    """Response wrapped in ```json ... ``` is parsed correctly."""
    mock_response = MagicMock()
    mock_response.choices = [
        MagicMock(
            message=MagicMock(
                content=(
                    "```json\n"
                    '{"script": [{"speaker": "Alex", "voice": "alloy", "text": "Hello!"}]}\n'
                    "```"
                )
            )
        )
    ]
    with (
        patch.dict("os.environ", {"FREE_LLM_API_KEY": "sk-free-llm"}),
        patch("news_dashboard.ai_client.get_chat_model") as get_model,
    ):
        get_model.return_value.invoke.return_value = __import__(
            "langchain_core.messages", fromlist=["AIMessage"]
        ).AIMessage(content=mock_response.choices[0].message.content)
        script = generate_podcast_script(
            {
                "title": "Briefing",
                "summary": "Briefing Summary",
                "sections": [{"title": "S1", "body": "Body 1"}],
            }
        )
    assert len(script) == 1
    assert script[0]["text"] == "Hello!"


def test_generate_podcast_script_raises_when_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FREE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(TTSNotConfiguredError):
        generate_podcast_script({"title": "T", "summary": "S", "sections": []})


def test_generate_podcast_audio(tmp_path: Path) -> None:
    mock_response = MagicMock()
    written_chunks = []

    def fake_stream(path: Path) -> None:
        written_chunks.append(path.name)
        path.write_bytes(f"fake-mp3-chunk-{len(written_chunks)}".encode())

    mock_response.stream_to_file.side_effect = fake_stream
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)

    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    script = [
        {"speaker": "Alex", "voice": "onyx", "text": "Chunk 1 text"},
        {"speaker": "Taylor", "voice": "nova", "text": "Chunk 2 text"},
    ]

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=mock_client),
    ):
        path = generate_podcast_audio(123, script, data_dir=tmp_path)

    assert path.exists()
    assert path.read_bytes() == b"fake-mp3-chunk-1fake-mp3-chunk-2"
    assert len(written_chunks) == 2
    for idx in range(2):
        chunk_file = tmp_path / "audio" / f"podcast-123-chunk-{idx}.mp3"
        assert not chunk_file.exists()

    create = mock_client.audio.speech.with_streaming_response.create
    assert create.call_count == 2
    models = {call.kwargs["model"] for call in create.call_args_list}
    voices = [call.kwargs["voice"] for call in create.call_args_list]
    assert models == {"gpt-4o-mini-tts"}
    assert voices == ["onyx", "nova"]


def test_generate_podcast_script_fallback_uses_alex_onyx() -> None:
    """When the LLM returns an empty script, the fallback turn is Alex/onyx."""
    mock_response = MagicMock()
    mock_response.choices = [MagicMock(message=MagicMock(content='{"script": []}'))]
    with (
        patch.dict("os.environ", {"FREE_LLM_API_KEY": "sk-free-llm"}),
        patch("news_dashboard.ai_client.get_chat_model") as get_model,
    ):
        get_model.return_value.invoke.return_value = __import__(
            "langchain_core.messages", fromlist=["AIMessage"]
        ).AIMessage(content=mock_response.choices[0].message.content)
        script = generate_podcast_script({"title": "T", "summary": "Summary text", "sections": []})
    assert len(script) == 1
    assert script[0]["speaker"] == "Alex"
    assert script[0]["voice"] == "onyx"


# ── _build_lesson_podcast_text ────────────────────────────────────────────────


def test_build_lesson_podcast_text_uses_structured_fields_not_raw_source() -> None:
    text = _build_lesson_podcast_text("Lesson Title", _LESSON_DETAIL)
    assert "Lesson Title" in text
    assert "The gist of the lesson." in text
    assert "A longer explanation of the source article." in text
    assert "Claim one." in text
    assert "Claim two." in text
    assert "It matters because of reasons." in text


def test_build_lesson_podcast_text_skips_missing_key_claims() -> None:
    detail = {**_LESSON_DETAIL, "key_claims": []}
    text = _build_lesson_podcast_text("Lesson Title", detail)
    assert "Key takeaways" not in text


# ── generate_lesson_podcast_audio — no API key ────────────────────────────────


def test_generate_lesson_podcast_audio_raises_when_no_api_key(tmp_path: Path) -> None:
    with patch.dict("os.environ", {}, clear=False):
        import os

        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("FREE_LLM_API_KEY", None)
        with pytest.raises(TTSNotConfiguredError):
            generate_lesson_podcast_audio(1, "Lesson Title", _LESSON_DETAIL, data_dir=tmp_path)


# ── generate_lesson_podcast_audio — cache miss (calls API) ───────────────────


def test_generate_lesson_podcast_audio_calls_openai_and_writes_file(tmp_path: Path) -> None:
    mock_response = MagicMock()

    def fake_stream(path: Path) -> None:
        path.write_bytes(b"fake-mp3-data")

    mock_response.stream_to_file.side_effect = fake_stream
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)

    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=mock_client),
    ):
        path = generate_lesson_podcast_audio(7, "Lesson Title", _LESSON_DETAIL, data_dir=tmp_path)

    assert path.exists()
    assert path.read_bytes() == b"fake-mp3-data"
    assert path == _lesson_podcast_audio_path(7, tmp_path)
    call_kwargs = mock_client.audio.speech.with_streaming_response.create.call_args
    assert call_kwargs.kwargs["model"] == "gpt-4o-mini-tts"
    assert call_kwargs.kwargs["voice"] == "onyx"
    assert "The gist of the lesson." in call_kwargs.kwargs["input"]


# ── generate_lesson_podcast_audio — cache hit (skips API) ─────────────────────


def test_generate_lesson_podcast_audio_returns_cached_file_without_api_call(
    tmp_path: Path,
) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    cached = audio_dir / "lesson-podcast-7.mp3"
    cached.write_bytes(b"cached-mp3")

    mock_client = MagicMock()

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=mock_client),
    ):
        path = generate_lesson_podcast_audio(7, "Lesson Title", _LESSON_DETAIL, data_dir=tmp_path)

    assert path == cached
    assert path.read_bytes() == b"cached-mp3"
    mock_client.audio.speech.with_streaming_response.create.assert_not_called()


def test_generate_lesson_podcast_audio_force_regenerates_cached_file(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    cached = audio_dir / "lesson-podcast-7.mp3"
    cached.write_bytes(b"stale-mp3")

    mock_response = MagicMock()

    def fake_stream(path: Path) -> None:
        path.write_bytes(b"fresh-mp3-data")

    mock_response.stream_to_file.side_effect = fake_stream
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)

    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=mock_client),
    ):
        path = generate_lesson_podcast_audio(
            7, "Lesson Title", _LESSON_DETAIL, force=True, data_dir=tmp_path
        )

    assert path.read_bytes() == b"fresh-mp3-data"
    mock_client.audio.speech.with_streaming_response.create.assert_called_once()


def test_generate_lesson_podcast_audio_raises_on_empty_detail(tmp_path: Path) -> None:
    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        pytest.raises(ValueError, match="no readable detail"),
    ):
        generate_lesson_podcast_audio(7, "", {}, data_dir=tmp_path)


def test_tts_ai_config_prefers_free_llm_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")

    api_key, base_url = _tts_ai_config()

    assert api_key == "sk-free"
    assert base_url == "https://llm.example/v1"


def test_generate_audio_routes_to_free_llm_gateway_with_auto_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_response = MagicMock()

    def fake_stream(path: Path) -> None:
        path.write_bytes(b"free-mp3")

    mock_response.stream_to_file.side_effect = fake_stream
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)

    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.delenv("FREE_LLM_TTS_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with patch("openai.OpenAI", return_value=mock_client) as mock_factory:
        path = generate_audio(99, _ARTICLE, data_dir=tmp_path)

    assert path.read_bytes() == b"free-mp3"
    mock_factory.assert_called_once_with(
        api_key="sk-free", base_url="https://llm.example/v1", timeout=120.0
    )
    call_kwargs = mock_client.audio.speech.with_streaming_response.create.call_args.kwargs
    assert call_kwargs["model"] == "auto"
    assert call_kwargs["voice"] == "alloy"


def test_generate_podcast_audio_routes_to_free_llm_gateway_with_auto_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_response = MagicMock()
    mock_response.stream_to_file.side_effect = lambda path: path.write_bytes(b"chunk")
    mock_response.__enter__ = MagicMock(return_value=mock_response)
    mock_response.__exit__ = MagicMock(return_value=False)

    mock_client = MagicMock()
    mock_client.audio.speech.with_streaming_response.create.return_value = mock_response

    monkeypatch.setenv("FREE_LLM_API_KEY", "sk-free")
    monkeypatch.setenv("FREE_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.delenv("FREE_LLM_TTS_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    script = [{"speaker": "Alex", "voice": "onyx", "text": "Hello"}]
    with patch("openai.OpenAI", return_value=mock_client) as mock_factory:
        path = generate_podcast_audio(555, script, data_dir=tmp_path)

    assert path.read_bytes() == b"chunk"
    mock_factory.assert_called_once_with(
        api_key="sk-free", base_url="https://llm.example/v1", timeout=120.0
    )
    call_kwargs = mock_client.audio.speech.with_streaming_response.create.call_args.kwargs
    assert call_kwargs["model"] == "auto"
    assert call_kwargs["voice"] == "onyx"
