"""Central factory for OpenAI clients with optional Langfuse tracing.

Every AI interaction in the backend is created through :func:`get_openai_client`
so that, when Langfuse is configured, all chat/embedding/audio calls are traced
in one place. When Langfuse credentials are absent (local dev, CI), the factory
returns a plain ``openai.OpenAI`` client with zero tracing and no warnings — so
behaviour is unchanged wherever Langfuse is not wired up.

Tracing is enabled when both ``LANGFUSE_PUBLIC_KEY`` and ``LANGFUSE_SECRET_KEY``
are present in the environment. ``LANGFUSE_HOST`` selects the self-hosted
instance; ``LANGFUSE_BASE_URL`` is accepted as an alias (the Langfuse SDK only
reads ``LANGFUSE_HOST``, so we normalise it). The drop-in wrapper reads those
variables itself.
"""

from __future__ import annotations

import importlib
import logging
import os
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, cast, overload

if TYPE_CHECKING:
    from langchain_core.language_models import LanguageModelInput
    from langchain_core.messages import AIMessage
    from langchain_core.runnables import Runnable
    from openai import OpenAI
    from openai.types.chat import ChatCompletion

logger = logging.getLogger(__name__)

ScoreDataType = Literal["NUMERIC", "CATEGORICAL", "BOOLEAN"]
type PromptMessage = dict[str, str]
type PromptFallback = str | list[PromptMessage]
type PromptType = Literal["text", "chat"]
_DEFAULT_AI_REQUEST_TIMEOUT_SECONDS = 30.0
_DEFAULT_AI_TTS_TIMEOUT_SECONDS = 120.0
DEFAULT_FREE_LLM_MODEL = "auto"
DEFAULT_OPENAI_CHAT_MODEL = "gpt-4o-mini"
LEGACY_EMBEDDING_MODEL = "text-embedding-3-small"
OPENAI_EMBEDDING_MODELS = frozenset(
    {"text-embedding-3-small", "text-embedding-3-large", "text-embedding-ada-002"}
)
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class SafeAIObservation:
    """Metadata-only Langfuse observation for a provider operation."""

    operation: str
    as_type: Literal["generation", "embedding"]
    model: str
    model_parameters: dict[str, str | int | float | bool] = field(default_factory=dict)


def _timeout_seconds_from_env(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r; using %.1fs", name, value, default)
        return default
    if parsed <= 0:
        logger.warning("Ignoring non-positive %s=%r; using %.1fs", name, value, default)
        return default
    return parsed


def request_timeout_seconds() -> float:
    """Return the configured timeout for chat and embedding OpenAI-compatible calls."""
    return _timeout_seconds_from_env(
        "AI_REQUEST_TIMEOUT_SECONDS", _DEFAULT_AI_REQUEST_TIMEOUT_SECONDS
    )


def tts_timeout_seconds() -> float:
    """Return the configured timeout for OpenAI TTS/audio calls."""
    return _timeout_seconds_from_env("AI_TTS_TIMEOUT_SECONDS", _DEFAULT_AI_TTS_TIMEOUT_SECONDS)


def langfuse_enabled() -> bool:
    """Return True when Langfuse tracing credentials are configured."""
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


def _client() -> Any:
    """Return the configured Langfuse client (host normalised).

    Callers must guard with :func:`langfuse_enabled` first; this resolves the
    SDK dynamically so the module type-checks whether or not langfuse is
    installed.
    """
    _normalise_host_env()
    langfuse = importlib.import_module("langfuse")
    return langfuse.get_client()


def _normalise_host_env() -> None:
    """Map ``LANGFUSE_BASE_URL`` to ``LANGFUSE_HOST`` when only the former is set.

    The Langfuse SDK reads ``LANGFUSE_HOST`` exclusively; without this, an env
    that only defines ``LANGFUSE_BASE_URL`` would silently target the public
    cloud instead of the configured (self-hosted) endpoint.
    """
    if not os.getenv("LANGFUSE_HOST"):
        base_url = os.getenv("LANGFUSE_BASE_URL")
        if base_url:
            os.environ["LANGFUSE_HOST"] = base_url


def trace_params(
    name: str,
    *,
    tags: list[str] | None = None,
    user_id: int | str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Return per-call Langfuse trace kwargs for an OpenAI ``create`` call.

    Returns ``{}`` when tracing is disabled, so the plain OpenAI client (which
    rejects unknown kwargs) is never handed Langfuse-only arguments. When
    enabled, sets a descriptive observation ``name`` plus optional ``tags``,
    ``user_id`` and ``session_id`` so traces are filterable by feature, user
    and conversation in the Langfuse UI.
    """
    if not langfuse_enabled():
        return {}
    metadata: dict[str, Any] = {}
    if tags:
        metadata["langfuse_tags"] = tags
    if user_id is not None:
        metadata["langfuse_user_id"] = str(user_id)
    if session_id is not None:
        metadata["langfuse_session_id"] = session_id
    params: dict[str, Any] = {"name": name}
    if metadata:
        params["metadata"] = metadata
    return params


def chat_create(
    client: OpenAI,
    *,
    name: str,
    tags: list[str] | None = None,
    user_id: int | str | None = None,
    session_id: str | None = None,
    prompt: ManagedPrompt | None = None,
    **kwargs: Any,
) -> ChatCompletion:
    """Create a (non-streaming) chat completion, traced when Langfuse is on.

    Centralises the Langfuse trace name/tags/user/session so call sites stay
    clean and the overloaded ``create`` keeps resolving to a non-streaming
    ``ChatCompletion`` (unpacking ``**kwargs`` otherwise widens the return type
    to include ``Stream``).

    When *prompt* is a Langfuse-managed prompt, the generation is linked to its
    version (via the ``langfuse_prompt`` kwarg the wrapped client understands),
    so the Langfuse UI shows which prompt version produced each answer. The link
    is gated on tracing being enabled and on the prompt not being a local
    fallback, so the plain OpenAI client never receives Langfuse-only kwargs.
    """
    trace = trace_params(name, tags=tags, user_id=user_id, session_id=session_id)
    if langfuse_enabled() and prompt is not None and prompt.langfuse_prompt is not None:
        trace["langfuse_prompt"] = prompt.langfuse_prompt
    completion = client.chat.completions.create(**kwargs, **trace)
    return cast("ChatCompletion", completion)


def strip_markdown_fence(text: str) -> str:
    """Strip a wrapping ```json ... ``` or ``` ... ``` code fence, if present.

    Some model/gateway combinations ignore ``response_format={"type": "json_object"}``
    and wrap the JSON payload in a markdown code fence, which breaks a direct
    ``json.loads`` on the raw content. Only strips when the text actually starts
    with a fence, so already-clean JSON passes through unchanged.
    """
    stripped = text.strip()
    if not stripped.startswith("```"):
        return text
    lines = stripped.splitlines()
    lines = lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:]
    return "\n".join(lines)


def openai_config() -> tuple[str, str | None]:
    """Return (api_key, base_url) for the direct OpenAI endpoint.

    Uses ``OPENAI_API_KEY`` and ``OPENAI_BASE_URL``. The key may be an empty
    string when unconfigured — callers that require it must check and raise.
    """
    return os.getenv("OPENAI_API_KEY", ""), os.getenv("OPENAI_BASE_URL") or None


def using_free_llm_gateway() -> bool:
    """Return True when the free LLM gateway base URL is configured."""
    return bool((os.getenv("FREE_LLM_BASE_URL") or "").strip())


def openai_fallback_enabled() -> bool:
    """Return True only when runtime fallback to direct OpenAI is explicitly enabled.

    Fallback is disabled by default so deployments configured with
    ``FREE_LLM_BASE_URL`` never silently spill over onto a paid/exhausted
    ``OPENAI_API_KEY`` when the free gateway returns an error.
    """
    raw = (os.getenv("AI_OPENAI_FALLBACK_ENABLED") or "").strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def _resolve_model(
    override: str | None,
    free_llm_override: str | None,
    default: str,
) -> str:
    if override is not None and override.strip():
        return override.strip()
    if free_llm_override is not None and free_llm_override.strip():
        return free_llm_override.strip()
    if using_free_llm_gateway():
        return DEFAULT_FREE_LLM_MODEL
    return default


def is_openai_embedding_model(model: str) -> bool:
    """Return True when *model* is a concrete OpenAI-native embedding model."""
    return model.strip() in OPENAI_EMBEDDING_MODELS


def resolve_chat_model(
    override: str | None = None, *, default: str = DEFAULT_OPENAI_CHAT_MODEL
) -> str:
    """Resolve the chat model name for the active AI provider.

    Precedence: explicit per-feature *override* > ``FREE_LLM_MODEL`` >
    ``"auto"`` when ``FREE_LLM_BASE_URL`` is set > *default*.
    """
    return _resolve_model(override, os.getenv("FREE_LLM_MODEL"), default)


def resolve_openai_fallback_chat_model(
    primary_model: str,
    *,
    override: str | None = None,
    default: str = DEFAULT_OPENAI_CHAT_MODEL,
) -> str:
    """Resolve an OpenAI-supported chat model for runtime fallback.

    Never returns the free LLM gateway's ``"auto"`` alias so fallback requests
    to ``api.openai.com`` do not fail on gateway-only model names.
    """
    cleaned_default = default.strip()
    fallback_default = (
        cleaned_default
        if cleaned_default and cleaned_default.lower() != DEFAULT_FREE_LLM_MODEL
        else DEFAULT_OPENAI_CHAT_MODEL
    )
    if override is not None and override.strip():
        candidate = override.strip()
        if candidate.lower() == DEFAULT_FREE_LLM_MODEL:
            msg = "OpenAI fallback chat model cannot be 'auto'"
            raise ValueError(msg)
        return candidate
    env_override = (os.getenv("OPENAI_FALLBACK_MODEL") or "").strip()
    if env_override:
        if env_override.lower() == DEFAULT_FREE_LLM_MODEL:
            msg = "OPENAI_FALLBACK_MODEL cannot be 'auto'"
            raise ValueError(msg)
        return env_override
    cleaned_primary = primary_model.strip()
    free_model = (os.getenv("FREE_LLM_MODEL") or "").strip()
    if (
        not cleaned_primary
        or cleaned_primary.lower() == DEFAULT_FREE_LLM_MODEL
        or (free_model and cleaned_primary == free_model)
    ):
        return fallback_default
    return cleaned_primary


def resolve_embedding_model(
    override: str | None = None,
    *,
    default: str = LEGACY_EMBEDDING_MODEL,
) -> str:
    """Resolve a concrete embedding model name for the active AI provider.

    Embeddings never default to ``"auto"`` (even when ``FREE_LLM_BASE_URL`` is
    set) and explicitly reject ``"auto"`` so vector indexes remain pinned to one
    concrete model generation.

    Precedence: explicit per-feature *override* > ``FREE_LLM_EMBEDDING_MODEL`` >
    *default* (``"text-embedding-3-small"``).
    """
    if override is not None and override.strip():
        resolved = override.strip()
    else:
        free_override = (os.getenv("FREE_LLM_EMBEDDING_MODEL") or "").strip()
        resolved = free_override or default.strip()
    if not resolved or resolved.lower() == DEFAULT_FREE_LLM_MODEL:
        msg = (
            "Embedding model must be a concrete model name, not 'auto'. "
            "Set FREE_LLM_EMBEDDING_MODEL or OPENAI_EMBEDDING_MODEL explicitly."
        )
        raise ValueError(msg)
    return resolved


def resolve_tts_model(override: str | None = None, *, default: str = "tts-1") -> str:
    """Resolve the TTS model name for the active AI provider.

    Precedence: explicit per-feature *override* > ``FREE_LLM_TTS_MODEL`` >
    ``"auto"`` when ``FREE_LLM_BASE_URL`` is set > *default*.
    """
    return _resolve_model(override, os.getenv("FREE_LLM_TTS_MODEL"), default)


def free_llm_config() -> tuple[str, str | None]:
    """Return (api_key, base_url) for the free LLM gateway (chat, embeddings, TTS).

    Uses ``FREE_LLM_API_KEY`` / ``FREE_LLM_BASE_URL`` first, falling back to
    ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` so a single-key setup still works.
    The key may be an empty string when unconfigured — callers that require it
    must check and raise.
    """
    api_key = os.getenv("FREE_LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or ""
    base_url = os.getenv("FREE_LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or None
    return api_key, base_url


def get_openai_client(
    *,
    api_key: str,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
    enable_tracing: bool = True,
) -> OpenAI:
    """Return an OpenAI client, Langfuse-wrapped when tracing is configured.

    The returned object is API-compatible with ``openai.OpenAI`` in both cases,
    so call sites are identical whether or not tracing is active.
    """
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "timeout": request_timeout_seconds() if timeout_seconds is None else timeout_seconds,
    }
    if base_url is not None:
        kwargs["base_url"] = base_url

    if enable_tracing and langfuse_enabled():
        _normalise_host_env()
        # Langfuse's drop-in client subclasses openai.OpenAI and traces every
        # request. Resolve it dynamically so this module type-checks whether or
        # not langfuse is installed (it re-exports OpenAI without an __all__).
        langfuse_openai = importlib.import_module("langfuse.openai")
        client: OpenAI = langfuse_openai.OpenAI(**kwargs)
        return client

    from openai import OpenAI as PlainOpenAI

    return PlainOpenAI(**kwargs)


def get_chat_model(
    *,
    api_key: str,
    base_url: str | None,
    model: str,
    max_tokens: int | None = None,
    temperature: float | None = None,
    response_format: dict[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> Runnable[LanguageModelInput, AIMessage]:
    """Return a LangChain chat model with opt-in OpenAI fallback semantics."""
    from langchain_core.runnables import RunnableConfig, RunnableLambda
    from langchain_openai import ChatOpenAI
    from openai import OpenAIError

    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "model": model,
        "timeout": request_timeout_seconds() if timeout_seconds is None else timeout_seconds,
    }
    if base_url is not None:
        kwargs["base_url"] = base_url
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if temperature is not None:
        kwargs["temperature"] = temperature
    if response_format is not None:
        kwargs["model_kwargs"] = {"response_format": response_format}
    primary = ChatOpenAI(**kwargs)

    if not openai_fallback_enabled():
        return primary
    openai_key, openai_base = openai_config()
    if not openai_key or (openai_key, openai_base) == (api_key, base_url):
        return primary

    resolved_fallback_model = resolve_openai_fallback_chat_model(model)
    fallback_kwargs: dict[str, Any] = {
        "api_key": openai_key,
        "model": resolved_fallback_model,
        "timeout": request_timeout_seconds() if timeout_seconds is None else timeout_seconds,
    }
    if openai_base is not None:
        fallback_kwargs["base_url"] = openai_base
    if max_tokens is not None:
        fallback_kwargs["max_tokens"] = max_tokens
    if temperature is not None:
        fallback_kwargs["temperature"] = temperature
    if response_format is not None:
        fallback_kwargs["model_kwargs"] = {"response_format": response_format}

    def invoke_fallback(
        input: LanguageModelInput,  # noqa: A002 - LangChain runnable API terminology
        config: RunnableConfig,
    ) -> AIMessage:
        fallback = ChatOpenAI(**fallback_kwargs)
        return fallback.invoke(input, config=config)

    lazy_fallback = RunnableLambda(invoke_fallback)
    return primary.with_fallbacks([lazy_fallback], exceptions_to_handle=(OpenAIError,))


def response_text(message: AIMessage) -> str:
    """Return text content from a LangChain response, rejecting content blocks."""
    if isinstance(message.content, str):
        return message.content
    msg = "AI response must contain string content"
    raise TypeError(msg)


# ── Runtime free-LLM → OpenAI fallback ─────────────────────────────────────


def _invoke[T](
    primary: OpenAI,
    fallback: tuple[str, str | None, float | None, bool] | None,
    call: Callable[[OpenAI], T],
    observation: SafeAIObservation | None = None,
    request_attempt: int = 1,
    *,
    fallback_call: Callable[[OpenAI], T] | None = None,
    fallback_observation: SafeAIObservation | None = None,
) -> T:
    """Run *call* against *primary*; on OpenAIError retry once on the OpenAI fallback.

    When *fallback_call* is provided (e.g. to map a gateway ``"auto"`` model
    name onto an OpenAI-supported fallback model), the fallback uses it;
    otherwise *call* is replayed verbatim. The OpenAI fallback client is built
    lazily only when the primary provider fails.
    """
    if fallback is None:
        return _safe_provider_call(
            primary,
            call,
            observation,
            provider="primary",
            attempt=1,
            request_attempt=request_attempt,
        )

    from openai import OpenAIError  # lazy import — optional dep at import time

    try:
        return _safe_provider_call(
            primary,
            call,
            observation,
            provider="primary",
            attempt=1,
            request_attempt=request_attempt,
        )
    except OpenAIError as exc:
        api_key, base_url, timeout_seconds, enable_tracing = fallback
        if enable_tracing:
            logger.warning("free LLM request failed (%s); retrying on OpenAI fallback", exc)
        else:
            logger.warning("free LLM request failed; retrying on OpenAI fallback")
        kwargs: dict[str, Any] = {"api_key": api_key, "base_url": base_url}
        if timeout_seconds is not None:
            kwargs["timeout_seconds"] = timeout_seconds
        if not enable_tracing:
            kwargs["enable_tracing"] = False
        fallback_client = get_openai_client(**kwargs)
        return _safe_provider_call(
            fallback_client,
            fallback_call if fallback_call is not None else call,
            fallback_observation if fallback_observation is not None else observation,
            provider="fallback",
            attempt=2,
            request_attempt=request_attempt,
        )


def _usage_details(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return {}
    fields = {
        "input": getattr(usage, "prompt_tokens", None),
        "output": getattr(usage, "completion_tokens", None),
        "total": getattr(usage, "total_tokens", None),
    }
    return {name: value for name, value in fields.items() if isinstance(value, int)}


def _cost_details(response: Any) -> dict[str, float]:
    usage = getattr(response, "usage", None)
    cost = getattr(usage, "cost", None)
    return {"total": cost} if isinstance(cost, float) else {}


def _safe_provider_call[T](
    client: OpenAI,
    call: Callable[[OpenAI], T],
    observation: SafeAIObservation | None,
    *,
    provider: str,
    attempt: int,
    request_attempt: int,
) -> T:
    if observation is None or not langfuse_enabled():
        return call(client)
    metadata = {
        "operation": observation.operation,
        "provider": provider,
        "attempt": attempt,
        "retry": request_attempt - 1,
    }
    response: T | None = None
    failure: BaseException | None = None
    failure_traceback = None
    with _client().start_as_current_observation(
        name=f"{observation.operation}-{provider}",
        as_type=observation.as_type,
        input=None,
        model=observation.model,
        model_parameters=observation.model_parameters,
        metadata=metadata,
    ) as provider_observation:
        try:
            response = call(client)
        except BaseException as exc:
            provider_observation.update(
                output={"status": "error"},
                level="ERROR",
                status_message="provider request failed",
                metadata={**metadata, "outcome": "failure"},
            )
            response = None
            failure = exc
            failure_traceback = exc.__traceback__
        else:
            update: dict[str, Any] = {
                "output": {"status": "ok"},
                "usage_details": _usage_details(response),
                "metadata": {**metadata, "outcome": "success"},
            }
            cost_details = _cost_details(response)
            if cost_details:
                update["cost_details"] = cost_details
            provider_observation.update(**update)
    if failure is not None:
        raise failure.with_traceback(failure_traceback)
    if response is None:
        message = "Provider returned no response"
        raise RuntimeError(message)
    return response


class _FallbackCompletions:
    """``chat.completions`` shim that routes ``create`` through :func:`_invoke`."""

    def __init__(
        self,
        primary: OpenAI,
        fallback: tuple[str, str | None, float | None, bool] | None,
        observation: SafeAIObservation | None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._observation = observation
        self._request_attempt = 0

    def create(self, **kwargs: Any) -> Any:
        self._request_attempt += 1
        fallback_call: Callable[[OpenAI], Any] | None = None
        fallback_observation = self._observation
        if self._fallback is not None:
            fallback_kwargs = dict(kwargs)
            if isinstance(fallback_kwargs.get("model"), str):
                fallback_model = resolve_openai_fallback_chat_model(fallback_kwargs["model"])
                fallback_kwargs["model"] = fallback_model
                if self._observation is not None:
                    fallback_observation = SafeAIObservation(
                        operation=self._observation.operation,
                        as_type=self._observation.as_type,
                        model=fallback_model,
                        model_parameters=self._observation.model_parameters,
                    )

            def _fallback_create(client: OpenAI) -> Any:
                return client.chat.completions.create(**fallback_kwargs)

            fallback_call = _fallback_create
        return _invoke(
            self._primary,
            self._fallback,
            lambda c: c.chat.completions.create(**kwargs),
            self._observation,
            self._request_attempt,
            fallback_call=fallback_call,
            fallback_observation=fallback_observation,
        )


class _FallbackChat:
    """``chat`` namespace exposing a fallback-aware ``completions``."""

    def __init__(
        self,
        primary: OpenAI,
        fallback: tuple[str, str | None, float | None, bool] | None,
        observation: SafeAIObservation | None,
    ) -> None:
        self.completions = _FallbackCompletions(primary, fallback, observation)


class _FallbackEmbeddings:
    """``embeddings`` shim that only falls back to OpenAI for OpenAI embedding models."""

    def __init__(
        self,
        primary: OpenAI,
        fallback: tuple[str, str | None, float | None, bool] | None,
        observation: SafeAIObservation | None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._observation = observation
        self._request_attempt = 0

    def create(self, **kwargs: Any) -> Any:
        self._request_attempt += 1
        requested_model = str(kwargs.get("model") or "")
        # Never fall back to OpenAI for a non-OpenAI embedding model — mixing
        # embedding spaces corrupts cosine similarity across stored vectors.
        embedding_fallback = self._fallback if is_openai_embedding_model(requested_model) else None
        return _invoke(
            self._primary,
            embedding_fallback,
            lambda c: c.embeddings.create(**kwargs),
            self._observation,
            self._request_attempt,
        )


class _FallbackClient:
    """Chat/embedding client that prefers the free LLM gateway, then OpenAI.

    Exposes only the ``chat.completions.create`` and ``embeddings.create``
    surfaces the backend uses through it; each request prefers the primary (free
    LLM) client and falls back to OpenAI on failure (see :func:`get_chat_client`).
    """

    def __init__(
        self,
        primary: OpenAI,
        fallback: tuple[str, str | None, float | None, bool] | None,
        observation: SafeAIObservation | None,
    ) -> None:
        self.chat = _FallbackChat(primary, fallback, observation)
        self.embeddings = _FallbackEmbeddings(primary, fallback, observation)


def get_chat_client(
    *,
    api_key: str,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
    enable_tracing: bool = True,
    safe_observation: SafeAIObservation | None = None,
) -> OpenAI:
    """Return a chat/embedding client that prefers the free LLM gateway.

    *api_key* / *base_url* are the primary (free LLM) credentials, as resolved by
    :func:`free_llm_config`. When :func:`openai_fallback_enabled` is True and a
    distinct, configured OpenAI endpoint exists — a non-empty ``OPENAI_API_KEY``
    whose ``(key, base_url)`` differs from the primary — any chat or embedding
    request that raises ``openai.OpenAIError`` is retried once against OpenAI
    with the same model and arguments. By default fallback is disabled so errors
    from the free LLM gateway propagate without silently billing OpenAI.

    The returned object is API-compatible with ``openai.OpenAI`` for the
    ``chat.completions.create`` and ``embeddings.create`` calls made through it.
    The OpenAI fallback client is built lazily, only on the first failure.
    """
    client_kwargs: dict[str, Any] = {"api_key": api_key, "base_url": base_url}
    if timeout_seconds is not None:
        client_kwargs["timeout_seconds"] = timeout_seconds
    if not enable_tracing:
        client_kwargs["enable_tracing"] = False
    primary = get_openai_client(**client_kwargs)
    fallback: tuple[str, str | None, float | None, bool] | None = None
    if openai_fallback_enabled():
        openai_key, openai_base = openai_config()
        if openai_key and (openai_key, openai_base) != (api_key, base_url):
            fallback = (openai_key, openai_base, timeout_seconds, enable_tracing)
    return cast("OpenAI", _FallbackClient(primary, fallback, safe_observation))


def record_mcp_ask_result(
    trace_id: str,
    *,
    citation_count: int,
    truncated: bool,
    status: str,
) -> None:
    """Attach final MCP response-shaping metadata to an existing Ask trace."""
    if not langfuse_enabled():
        return
    try:
        observation = _client().start_observation(
            trace_context={"trace_id": trace_id},
            name="mcp-result",
            as_type="span",
            input=None,
            metadata={"surface": "mcp", "operation": "ask-result"},
        )
        observation.end(
            output={"citation_count": citation_count, "truncated": truncated, "status": status}
        )
    except Exception:
        logger.warning("Failed to record MCP result observation")


# ── Trace context ────────────────────────────────────────────────────────


@dataclass
class TraceHandle:
    """Handle to the current Langfuse trace, returned by :func:`observe`.

    ``trace_id`` is ``None`` when tracing is disabled, so callers can pass it
    through to API responses unconditionally (clients simply omit feedback when
    it is absent).
    """

    trace_id: str | None = None
    _span: Any = field(default=None, repr=False)

    def update_output(self, output: Any) -> None:
        """Attach the final pipeline output to the trace, if tracing is on."""
        if self._span is not None:
            try:
                self._span.update(output=output)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("langfuse span update failed: %s", exc)


@contextmanager
def observe(
    name: str,
    *,
    input: Any = None,  # noqa: A002 - mirrors the Langfuse SDK kwarg name
) -> Generator[TraceHandle]:
    """Group nested AI calls under a single Langfuse trace.

    Any wrapped-client calls made inside the ``with`` block (embeddings, chat
    completions) attach as child observations of one trace, instead of each
    creating its own. The yielded :class:`TraceHandle` exposes ``trace_id`` so
    the caller can return it to the frontend and later attach user feedback as a
    score. A no-op (``trace_id=None``) when tracing is disabled.
    """
    if not langfuse_enabled():
        yield TraceHandle()
        return
    try:
        client = _client()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("langfuse client unavailable, tracing skipped: %s", exc)
        yield TraceHandle()
        return
    with client.start_as_current_observation(name=name, as_type="span", input=input) as span:
        yield TraceHandle(trace_id=client.get_current_trace_id(), _span=span)


def create_score(
    trace_id: str,
    *,
    name: str,
    value: float | str,
    data_type: ScoreDataType = "NUMERIC",
    comment: str | None = None,
) -> bool:
    """Attach a score (e.g. user feedback) to a trace. Returns success.

    No-op returning ``False`` when tracing is disabled or the SDK is
    unavailable, so feedback endpoints degrade gracefully. Flushes immediately
    because the API request that triggers feedback is short-lived.
    """
    if not langfuse_enabled() or not trace_id:
        return False
    try:
        client = _client()
        client.create_score(
            trace_id=trace_id,
            name=name,
            value=value,
            data_type=data_type,
            comment=comment,
        )
        client.flush()
    except Exception as exc:
        logger.warning("langfuse score creation failed: %s", exc)
        return False
    return True


def get_trace_url(trace_id: str) -> str | None:
    """Return the Langfuse UI URL for *trace_id*, or ``None`` if unavailable."""
    if not langfuse_enabled() or not trace_id:
        return None
    try:
        url = _client().get_trace_url(trace_id=trace_id)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("langfuse trace url lookup failed: %s", exc)
        return None
    return cast("str | None", url)


# ── Prompt management ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class ManagedPrompt:
    """A prompt resolved from Langfuse, or a local fallback.

    Exactly one of ``text`` and ``messages`` contains compiled prompt content.
    ``langfuse_prompt`` is the exact underlying SDK object when the prompt was
    fetched from Langfuse (used to link generations to the prompt version), or
    ``None`` for a local fallback.
    """

    text: str | None
    messages: list[PromptMessage] | None = None
    langfuse_prompt: Any | None = None

    def __post_init__(self) -> None:
        if (self.text is None) == (self.messages is None):
            message = "exactly one of text and messages must be populated"
            raise ValueError(message)


@dataclass(frozen=True)
class _ManagedTextPrompt(ManagedPrompt):
    text: str
    messages: None = None


@dataclass(frozen=True)
class _ManagedChatPrompt(ManagedPrompt):
    text: None = None
    messages: list[PromptMessage] = field(default_factory=list)


@overload
def get_prompt(
    name: str,
    *,
    fallback: str,
    prompt_type: Literal["text"] = "text",
    label: str = "production",
    version: int | None = None,
    variables: dict[str, Any] | None = None,
) -> _ManagedTextPrompt: ...


@overload
def get_prompt(
    name: str,
    *,
    fallback: list[PromptMessage],
    prompt_type: Literal["chat"],
    label: str = "production",
    version: int | None = None,
    variables: dict[str, Any] | None = None,
) -> _ManagedChatPrompt: ...


def get_prompt(
    name: str,
    *,
    fallback: PromptFallback,
    prompt_type: PromptType = "text",
    label: str = "production",
    version: int | None = None,
    variables: dict[str, Any] | None = None,
) -> _ManagedTextPrompt | _ManagedChatPrompt:
    """Fetch a managed text or chat prompt, falling back to *fallback*.

    The default remains ``text`` for source compatibility with existing callers.
    Langfuse output is validated before it crosses this boundary; unavailable or
    malformed SDK output logs a warning and uses the locally compiled fallback.
    """
    variables = variables or {}
    fallback_prompt = _managed_fallback(fallback, prompt_type, variables)
    if not langfuse_enabled():
        return fallback_prompt
    try:
        client = _client()
        selector = {"version": version} if version is not None else {"label": label}
        prompt = client.get_prompt(name, **selector, type=prompt_type, fallback=fallback)
        compiled = prompt.compile(**variables)
        # A fallback-resolved prompt has no real version to link against.
        is_fallback = getattr(prompt, "is_fallback", False)
        langfuse_prompt = None if is_fallback else prompt
        if prompt_type == "text":
            return _managed_text_prompt(compiled, langfuse_prompt)
        return _managed_chat_prompt(compiled, langfuse_prompt)
    except Exception as exc:
        logger.warning("langfuse get_prompt(%s) failed, using fallback: %s", name, exc)
        return fallback_prompt


def _managed_fallback(
    fallback: PromptFallback,
    prompt_type: PromptType,
    variables: dict[str, Any],
) -> _ManagedTextPrompt | _ManagedChatPrompt:
    if prompt_type == "text":
        if not isinstance(fallback, str):
            message = "text prompts require a string fallback"
            raise TypeError(message)
        return _ManagedTextPrompt(text=_compile_fallback(fallback, variables))
    if isinstance(fallback, str):
        message = "chat prompts require a message-list fallback"
        raise TypeError(message)
    messages = [
        {key: _compile_fallback(value, variables) for key, value in message.items()}
        for message in fallback
    ]
    return _ManagedChatPrompt(messages=messages)


def _is_prompt_messages(value: object) -> TypeGuard[list[PromptMessage]]:
    return isinstance(value, list) and all(
        isinstance(message, dict)
        and isinstance(message.get("role"), str)
        and isinstance(message.get("content"), str)
        and all(isinstance(key, str) and isinstance(item, str) for key, item in message.items())
        for message in value
    )


def _managed_text_prompt(compiled: object, langfuse_prompt: Any | None) -> _ManagedTextPrompt:
    if not isinstance(compiled, str):
        message = "compiled text prompt must be a string"
        raise TypeError(message)
    return _ManagedTextPrompt(text=compiled, langfuse_prompt=langfuse_prompt)


def _managed_chat_prompt(compiled: object, langfuse_prompt: Any | None) -> _ManagedChatPrompt:
    if not _is_prompt_messages(compiled):
        message = "compiled chat prompt must contain role/content string messages"
        raise TypeError(message)
    return _ManagedChatPrompt(messages=compiled, langfuse_prompt=langfuse_prompt)


def _compile_fallback(template: str, variables: dict[str, Any]) -> str:
    """Substitute ``{{var}}`` placeholders locally (Langfuse-compatible syntax)."""
    parts: list[str] = []
    cursor = 0
    while (start := template.find("{{", cursor)) != -1:
        end = template.find("}}", start + 2)
        if end == -1:
            break
        placeholder_end = end + 2
        name = template[start + 2 : end].strip()
        parts.append(template[cursor:start])
        if name in variables:
            value = variables[name]
            parts.append("" if value is None else str(value))
        else:
            parts.append(template[start:placeholder_end])
        cursor = placeholder_end
    parts.append(template[cursor:])
    return "".join(parts)


# ── Metrics ────────────────────────────────────────────────────────────────


def _metrics_query(query: dict[str, Any]) -> list[dict[str, Any]]:
    """Run one Langfuse Metrics API query, returning its ``data`` rows."""
    import json

    response = _client().api.metrics.metrics(query=json.dumps(query))
    return [dict(row) for row in (response.data or [])]


def fetch_metrics(*, days: int = 30) -> dict[str, Any]:
    """Return aggregate AI usage metrics from Langfuse for the last *days*.

    Surfaces cost, latency and feedback aggregates in-app (e.g. an admin
    dashboard) so they are visible without opening the Langfuse UI. Degrades
    gracefully: returns ``{"enabled": False}`` when tracing is off, and
    per-section ``None`` when a query fails, so the endpoint never errors.
    """
    from datetime import datetime, timedelta, timezone

    if not langfuse_enabled():
        return {"enabled": False}

    to_ts = datetime.now(timezone.utc)
    from_ts = to_ts - timedelta(days=days)
    window = {
        "fromTimestamp": from_ts.isoformat(),
        "toTimestamp": to_ts.isoformat(),
        "filters": [],
        "dimensions": [{"field": "name"}],
    }
    result: dict[str, Any] = {"enabled": True, "window_days": days}

    try:
        result["usage"] = _metrics_query(
            {
                "view": "observations",
                "metrics": [
                    {"measure": "count", "aggregation": "count"},
                    {"measure": "totalCost", "aggregation": "sum"},
                    {"measure": "latency", "aggregation": "avg"},
                ],
                **window,
            }
        )
    except Exception as exc:
        logger.warning("langfuse usage metrics query failed: %s", exc)
        result["usage"] = None

    try:
        result["scores"] = _metrics_query(
            {
                "view": "scores-numeric",
                "metrics": [
                    {"measure": "value", "aggregation": "avg"},
                    {"measure": "count", "aggregation": "count"},
                ],
                **window,
            }
        )
    except Exception as exc:
        logger.warning("langfuse score metrics query failed: %s", exc)
        result["scores"] = None

    return result


def flush() -> None:
    """Flush buffered Langfuse traces.

    Langfuse sends spans asynchronously; short-lived processes (e.g. the ingest
    cron) must flush before exit or trailing traces are lost. No-op when tracing
    is disabled or the SDK is unavailable.
    """
    if not langfuse_enabled():
        return
    try:
        _normalise_host_env()
        langfuse = importlib.import_module("langfuse")
        langfuse.get_client().flush()
    except Exception as exc:
        logger.warning("langfuse flush failed: %s", exc)
