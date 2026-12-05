from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from news_dashboard.body_fetch import fetch_and_cache_body, translate_body
from news_dashboard.db import connect
from news_dashboard.ingest.service import detect_and_translate_article


def test_detect_and_translate_article_english() -> None:
    # When source_lang is en, no translation API call should be made
    with patch("news_dashboard.ai_client.get_chat_model") as get_model:
        title, summary, lang, orig = detect_and_translate_article(
            "English Title", "English Summary", "en"
        )
    assert title == "English Title"
    assert summary == "English Summary"
    assert lang == "en"
    assert orig is None
    get_model.assert_not_called()


def test_detect_and_translate_article_japanese() -> None:
    from langchain_core.callbacks import BaseCallbackHandler

    # Mocking OpenAI response for Japanese translation
    content = (
        '{"detected_lang": "ja", "translated_title": "Translated Title", '
        '"translated_summary": "Translated Summary", "needs_translation": true}'
    )
    model = MagicMock()
    model.invoke.return_value = AIMessage(content=content)
    callback = BaseCallbackHandler()

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("news_dashboard.ai_client.get_chat_model", return_value=model) as get_model,
        patch("news_dashboard.ai_client.langfuse_enabled", return_value=True),
        patch("langfuse.langchain.CallbackHandler", return_value=callback),
        patch("langfuse.propagate_attributes") as attributes,
    ):
        title, summary, lang, orig = detect_and_translate_article(
            "日本語タイトル", "日本語サマリー", "ja"
        )

    assert title == "Translated Title"
    assert summary == "Translated Summary"
    assert lang == "ja"
    assert orig == "日本語タイトル"
    assert get_model.call_args.kwargs["max_tokens"] == 1024
    assert get_model.call_args.kwargs["temperature"] == 0.0
    assert get_model.call_args.kwargs["response_format"] == {"type": "json_object"}
    assert callback in model.invoke.call_args.kwargs["config"]["callbacks"]
    attributes.assert_called_once_with(tags=["translation"], trace_name="translate-article")


def test_translate_body_japanese() -> None:
    # Mocking OpenAI response for Japanese body translation
    calls: list[Any] = []

    def translate(value: Any) -> AIMessage:
        calls.append(value)
        return AIMessage(content="Translated Body Text")

    model: RunnableLambda[Any, AIMessage] = RunnableLambda(translate)

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("news_dashboard.ai_client.get_chat_model", return_value=model) as get_model,
    ):
        translated = translate_body("日本語の本文", "ja")

    assert translated == "Translated Body Text"
    assert len(calls) == 1
    get_model.assert_called_once_with(
        api_key="sk-test",
        base_url=None,
        model="gpt-4o-mini",
        max_tokens=2048,
        temperature=0.0,
    )


def test_translate_body_attaches_langfuse_callback_and_trace_attributes() -> None:
    from langchain_core.callbacks import BaseCallbackHandler

    captured: dict[str, Any] = {}

    def answer(prompt_value: Any, config: Any) -> AIMessage:
        captured["config"] = config
        return AIMessage(content="Translated Body")

    @contextmanager
    def attributes(**kwargs: Any) -> Generator[None]:
        captured["attributes"] = kwargs
        yield

    callback = BaseCallbackHandler()
    model: RunnableLambda[Any, AIMessage] = RunnableLambda(answer)
    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("news_dashboard.ai_client.get_chat_model", return_value=model),
        patch("news_dashboard.ai_client.langfuse_enabled", return_value=True),
        patch("langfuse.langchain.CallbackHandler", return_value=callback),
        patch("langfuse.propagate_attributes", side_effect=attributes),
    ):
        translated = translate_body("日本語の本文", "ja")

    assert translated == "Translated Body"
    assert captured["attributes"] == {
        "tags": ["translation"],
        "trace_name": "translate-body",
    }
    assert captured["config"]["callbacks"].handlers == [callback]


def test_fetch_and_cache_body_translates_non_english(pg_clean: str) -> None:
    # Insert an article with non-English language metadata
    with connect(database_url=pg_clean) as conn:
        conn.execute(
            """
            INSERT INTO sources(slug, name, url, category, kind, lang)
            VALUES ('ja-src', 'Japanese Source', 'https://ja.example.com', 'tech', 'rss_feed', 'ja')
            """
        )
        row = conn.execute(
            """
            INSERT INTO articles(
              url, canonical_url, title, source_slug, source_name,
              category, kind, summary, detected_lang, original_title
            )
            VALUES (
              'https://ja.example.com/a1', 'https://ja.example.com/a1',
              'Translated Title', 'ja-src', 'Japanese Source', 'tech', 'rss_feed',
              'Translated Summary', 'ja', '日本語タイトル'
            )
            RETURNING id
            """
        ).fetchone()
    article_id = int(row["id"])

    # Mock extract_public_content to return Japanese body text
    # Mock translate_body (or the OpenAI client it uses) to return English translated body
    model: RunnableLambda[Any, AIMessage] = RunnableLambda(
        lambda _value: AIMessage(content="Translated English Body")
    )

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("news_dashboard.ai_client.get_chat_model", return_value=model),
        patch(
            "news_dashboard.body_fetch.extract_public_content", return_value=("日本語の本文", "ok")
        ),
    ):
        article = fetch_and_cache_body(article_id, db_path=pg_clean)

    assert article is not None
    assert article["body"] == "Translated English Body"
    assert article["original_body"] == "日本語の本文"
    assert article["body_status"] == "ok"

    # Verify what is stored in the database
    with connect(database_url=pg_clean) as conn:
        db_row = conn.execute("SELECT * FROM articles WHERE id = %s", (article_id,)).fetchone()
    assert db_row["body"] == "Translated English Body"
    assert db_row["original_body"] == "日本語の本文"
    assert db_row["detected_lang"] == "ja"
    assert db_row["original_title"] == "日本語タイトル"


def test_translation_uses_auto_model_when_free_llm_gateway_configured() -> None:
    content = (
        '{"detected_lang": "ja", "translated_title": "Translated Title", '
        '"translated_summary": "Translated Summary", "needs_translation": true}'
    )
    model: RunnableLambda[Any, AIMessage] = RunnableLambda(lambda _v: AIMessage(content=content))
    body_model: RunnableLambda[Any, AIMessage] = RunnableLambda(
        lambda _v: AIMessage(content="Translated Body")
    )

    with (
        patch.dict(
            "os.environ",
            {
                "FREE_LLM_API_KEY": "sk-free",
                "FREE_LLM_BASE_URL": "https://llm.example/v1",
            },
            clear=True,
        ),
        patch(
            "news_dashboard.ai_client.get_chat_model", side_effect=[model, body_model]
        ) as get_model,
    ):
        detect_and_translate_article("日本語タイトル", "日本語サマリー", "ja")
        translate_body("日本語の本文", "ja")

    assert [call.kwargs["model"] for call in get_model.call_args_list] == ["auto", "auto"]
    assert [call.kwargs["base_url"] for call in get_model.call_args_list] == [
        "https://llm.example/v1",
        "https://llm.example/v1",
    ]
