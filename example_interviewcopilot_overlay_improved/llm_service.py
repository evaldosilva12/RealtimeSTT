from __future__ import annotations

import asyncio
import http.client
import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

from config import settings


DeltaCallback = Callable[[str], Awaitable[None]]

# Own logger with its own level: RealtimeSTT forces the root logger to WARNING.
logger = logging.getLogger("interview_copilot.llm")
logger.setLevel(logging.INFO)


class LLMRequestError(RuntimeError):
    def __init__(self, message: str, *, retry_after: str = "", rate_limited: bool = False) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.rate_limited = rate_limited


class OpenAIConnections:
    """HTTPS connections to OpenAI that stay open between requests.

    Opening one costs a TCP and a TLS handshake before the request can even be sent. A connection
    that finished its request is kept here and the next request goes out on it at once. An answer
    and the entry picker run at the same time, so more than one is kept.

    The server closes a connection that sat idle for too long without telling us: the next request
    on it then fails before any reply arrives. That request is sent again on a new connection, and
    connections that have been idle longer than MAX_IDLE_SECONDS are not used at all.
    """

    HOST = "api.openai.com"
    PATH = "/v1/chat/completions"
    MAX_KEPT = 4
    MAX_IDLE_SECONDS = 240.0

    def __init__(self) -> None:
        self._idle: list[tuple[http.client.HTTPSConnection, float]] = []
        self._lock = threading.Lock()
        self.opened = 0  # connections made, for the log and the tests
        self.reused = 0  # requests that went out on a kept connection

    def _connect(self, timeout: float) -> http.client.HTTPSConnection:
        connection = http.client.HTTPSConnection(self.HOST, timeout=timeout)
        connection.connect()
        self.opened += 1
        return connection

    def _take(self) -> http.client.HTTPSConnection | None:
        now = time.monotonic()
        with self._lock:
            while self._idle:
                connection, since = self._idle.pop()  # the one used last is the least likely to be closed
                if now - since <= self.MAX_IDLE_SECONDS:
                    return connection
                connection.close()
        return None

    def _keep(self, connection: http.client.HTTPSConnection) -> None:
        with self._lock:
            self._idle.append((connection, time.monotonic()))
            extra = self._idle[: -self.MAX_KEPT]
            del self._idle[: -self.MAX_KEPT]
        for old, _ in extra:
            old.close()

    def idle(self) -> int:
        with self._lock:
            return len(self._idle)

    def prepare(self, count: int = 2, timeout: float = 10.0) -> None:
        """Have `count` connections open and waiting, so the next requests skip the handshake.
        Called every minute by the server: the ones that waited for half of the allowed time are
        replaced, so a request never finds only old connections."""
        now = time.monotonic()
        with self._lock:
            old = [item for item in self._idle if now - item[1] > self.MAX_IDLE_SECONDS / 2]
            self._idle = [item for item in self._idle if item not in old]
        for connection, _ in old:
            connection.close()
        for _ in range(max(0, count - self.idle())):
            try:
                self._keep(self._connect(timeout))
            except OSError as exc:
                logger.debug("could not open a connection to OpenAI ahead of time (%s)", exc)
                return

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for connection, _ in idle:
            connection.close()

    @contextmanager
    def post(self, payload: bytes, timeout: float) -> Iterator[http.client.HTTPResponse]:
        """Send one request and give its response. The connection is kept when the response was
        read to the end; after an error it is closed."""
        headers = {
            "Authorization": f"Bearer {settings.openai_api_key}",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        connection = self._take()
        kept = connection is not None
        while True:
            try:
                if connection is None:
                    connection = self._connect(timeout)
                elif connection.sock is not None:
                    connection.sock.settimeout(timeout)
                connection.request("POST", self.PATH, body=payload, headers=headers)
                response = connection.getresponse()
                break
            except (OSError, http.client.HTTPException) as exc:
                if connection is not None:
                    connection.close()
                # A kept connection that the server had closed: nothing was answered, send again.
                if not kept or isinstance(exc, TimeoutError):
                    raise
                logger.debug("kept OpenAI connection was closed (%s); opening a new one", exc)
                connection, kept = None, False
        if kept:
            self.reused += 1
        try:
            yield response
            response.read()  # what is left after the last event, so the connection is free again
        except BaseException:
            connection.close()
            raise
        if response.will_close:
            connection.close()
        else:
            self._keep(connection)


class LLMService:
    def __init__(self) -> None:
        self.enabled = bool(settings.groq_api_key)
        self.secondary_enabled = bool(settings.groq_api_key_2)
        self.openai_enabled = bool(settings.openai_api_key)
        self.openai_connections = OpenAIConnections()
        self._client = None
        self._secondary_client = None
        if self.enabled:
            from groq import Groq

            self._client = Groq(
                api_key=settings.groq_api_key,
                timeout=settings.llm_request_timeout_seconds,
            )
        if self.secondary_enabled:
            from groq import Groq

            self._secondary_client = Groq(
                api_key=settings.groq_api_key_2,
                timeout=settings.llm_request_timeout_seconds,
            )

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        on_delta: DeltaCallback,
        model: str | None = None,
        temperature: float = 0.6,
        max_tokens: int = 700,
    ) -> str:
        if not self.enabled or self._client is None:
            raise LLMRequestError("GROQ_API_KEY is not configured. Add it to the .env file in the app folder.")

        return await self._stream_groq_client(
            self._client,
            messages,
            on_delta,
            model or settings.groq_text_model,
            temperature,
            max_tokens,
            "Groq primary",
        )

    async def stream_secondary_chat(
        self,
        messages: list[dict[str, Any]],
        on_delta: DeltaCallback,
        model: str | None = None,
        temperature: float = 0.6,
        max_tokens: int = 700,
    ) -> str:
        if not self.secondary_enabled or self._secondary_client is None:
            raise LLMRequestError("GROQ_API_KEY_2 is not configured. Add it to enable the secondary Groq fallback.")

        return await self._stream_groq_client(
            self._secondary_client,
            messages,
            on_delta,
            model or settings.groq_text_model,
            temperature,
            max_tokens,
            "Groq secondary",
        )

    async def _stream_groq_client(
        self,
        client: Any,
        messages: list[dict[str, Any]],
        on_delta: DeltaCallback,
        model: str,
        temperature: float,
        max_tokens: int,
        provider_label: str,
    ) -> str:
        loop = asyncio.get_running_loop()
        output: list[str] = []

        def worker() -> str:
            try:
                stream = client.chat.completions.create(
                    messages=messages,
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    top_p=1,
                    stream=True,
                )
                finish_reason = ""
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    finish_reason = chunk.choices[0].finish_reason or finish_reason
                    delta = chunk.choices[0].delta.content or ""
                    if not delta:
                        continue
                    output.append(delta)
                    asyncio.run_coroutine_threadsafe(on_delta(delta), loop).result(timeout=10)
                if finish_reason == "length":
                    raise LLMRequestError(f"{provider_label} {model} stopped at the output limit (answer cut off).")
                return "".join(output)
            except LLMRequestError:
                raise
            except Exception as exc:
                raise self._friendly_groq_error(exc, model, provider_label) from exc

        return await asyncio.to_thread(worker)

    async def complete_openai_chat(
        self,
        messages: list[dict[str, Any]],
        on_delta: DeltaCallback,
        model: str | None = None,
        temperature: float = 0.35,
        max_tokens: int = 700,
    ) -> str:
        if not self.openai_enabled:
            raise LLMRequestError("OpenAI fallback is not configured. Add OPENAI_API_KEY to enable it.")

        loop = asyncio.get_running_loop()

        def emit_delta(delta: str) -> None:
            asyncio.run_coroutine_threadsafe(on_delta(delta), loop).result(timeout=10)

        return await asyncio.to_thread(
            self._stream_openai,
            messages,
            model or settings.openai_fallback_model,
            temperature,
            max_tokens,
            emit_delta,
        )

    async def complete_chat(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        temperature: float = 0.35,
        max_tokens: int = 1100,
        prefer_openai: bool = False,
    ) -> str:
        if prefer_openai and self.openai_enabled:
            return await asyncio.to_thread(
                self._complete_openai,
                messages,
                model or settings.openai_setup_model,
                temperature,
                max_tokens,
            )

        chunks: list[str] = []

        async def on_delta(delta: str) -> None:
            chunks.append(delta)

        await self.stream_chat(
            messages,
            on_delta,
            model=model or settings.groq_quality_model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return "".join(chunks)

    def _complete_openai(
        self,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
    ) -> str:
        payload_data = self._openai_payload(messages, model, temperature, max_tokens)
        payload = json.dumps(payload_data).encode("utf-8")
        started = time.perf_counter()
        try:
            with self.openai_connections.post(payload, 120) as response:
                text = response.read().decode("utf-8", errors="replace")
        except TimeoutError as exc:
            raise LLMRequestError("OpenAI request timed out.") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise LLMRequestError(f"OpenAI request failed: {exc}") from exc
        if response.status >= 400:
            raise LLMRequestError(f"OpenAI request failed: {self._extract_error_message(text)}")
        body = json.loads(text)

        self._log_openai_usage(model, started, None, body.get("usage") or {})
        return str(body["choices"][0]["message"]["content"]).strip()

    async def warm_openai(self, messages: list[dict[str, Any]], model: str) -> None:
        """Tiny request that makes OpenAI cache the stable prompt prefix."""
        if not self.openai_enabled:
            return
        await asyncio.to_thread(self._complete_openai, messages, model, 0.0, 16)

    def _stream_openai(
        self,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
        emit_delta: Callable[[str], None],
    ) -> str:
        """One more try when the connection drops before any text arrived (a broken TLS record,
        a closed keep-alive connection). After the first word is on screen, a failure is reported."""
        started_text = False

        def emit(text: str) -> None:
            nonlocal started_text
            started_text = True
            emit_delta(text)

        try:
            return self._stream_openai_once(messages, model, temperature, max_tokens, emit)
        except (LLMRequestError, OSError, http.client.HTTPException) as exc:
            cause = exc.__cause__ if isinstance(exc, LLMRequestError) else exc
            dropped = isinstance(cause, (OSError, http.client.HTTPException)) and not isinstance(cause, TimeoutError)
            if started_text or not dropped:
                if isinstance(exc, LLMRequestError):
                    raise
                raise LLMRequestError(f"OpenAI request failed: {exc}") from exc
            logger.warning("OpenAI connection dropped before the answer started (%s); trying once more", cause)
        try:
            return self._stream_openai_once(messages, model, temperature, max_tokens, emit)
        except (OSError, http.client.HTTPException) as exc:
            raise LLMRequestError(f"OpenAI request failed: {exc}") from exc

    def _stream_openai_once(
        self,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
        emit_delta: Callable[[str], None],
    ) -> str:
        payload_data = self._openai_payload(messages, model, temperature, max_tokens)
        payload_data["stream"] = True
        payload_data["stream_options"] = {"include_usage": True}
        payload = json.dumps(payload_data).encode("utf-8")
        chunks: list[str] = []
        started = time.perf_counter()
        first_delta_at: float | None = None
        usage: dict[str, Any] = {}
        finish_reason = ""
        try:
            with self.openai_connections.post(payload, settings.llm_request_timeout_seconds) as response:
                if response.status >= 400:
                    detail = response.read().decode("utf-8", errors="replace")
                    raise LLMRequestError(f"OpenAI request failed: {self._extract_error_message(detail)}")
                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line.removeprefix("data:").strip()
                    if data == "[DONE]":
                        break
                    try:
                        body = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    error = body.get("error")
                    if error:
                        raise LLMRequestError(f"OpenAI request failed: {self._format_provider_error(error)}")
                    if body.get("usage"):
                        usage = body["usage"]
                    choices = body.get("choices") or []
                    if not choices:
                        continue
                    finish_reason = choices[0].get("finish_reason") or finish_reason
                    delta = choices[0].get("delta", {}).get("content") or ""
                    if delta:
                        if first_delta_at is None:
                            first_delta_at = time.perf_counter() - started
                        text = str(delta)
                        chunks.append(text)
                        emit_delta(text)
        except TimeoutError as exc:
            raise LLMRequestError("OpenAI request timed out.") from exc

        self._log_openai_usage(model, started, first_delta_at, usage)
        if finish_reason == "length":
            # The provider says the answer hit the token cap: do not show a cut-off answer as complete.
            raise LLMRequestError(f"OpenAI {model} stopped at the output limit (answer cut off).")
        return "".join(chunks).strip()

    @staticmethod
    def _log_openai_usage(model: str, started: float, first_delta_at: float | None, usage: dict[str, Any]) -> None:
        prompt_tokens = usage.get("prompt_tokens", 0)
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
        logger.info(
            "OpenAI %s first_token=%.2fs total=%.2fs prompt=%s cached=%s completion=%s reasoning=%s",
            model,
            first_delta_at if first_delta_at is not None else -1,
            time.perf_counter() - started,
            prompt_tokens,
            cached,
            usage.get("completion_tokens", 0),
            reasoning,
        )

    def _openai_payload(
        self,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        payload_data: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if self._uses_max_completion_tokens(model):
            # Reasoning-style models: no temperature, token cap includes reasoning.
            effort = self._reasoning_effort(model)
            if effort:
                payload_data["reasoning_effort"] = effort
            headroom = 0 if effort == "none" else 700
            payload_data["max_completion_tokens"] = max_tokens + headroom
        else:
            payload_data["temperature"] = temperature
            payload_data["max_tokens"] = max_tokens
        return payload_data

    @staticmethod
    def _uses_max_completion_tokens(model: str) -> bool:
        normalized = (model or "").lower()
        return normalized.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))

    @staticmethod
    def _reasoning_effort(model: str) -> str:
        """GPT-6 Luna accepts "none"; Sol/Astra need at least "low"."""
        normalized = (model or "").lower()
        if settings.openai_reasoning_effort:
            return settings.openai_reasoning_effort
        if normalized.startswith("gpt-6-luna"):
            return "none"
        if normalized.startswith("gpt-6"):
            return "low"
        return ""

    @staticmethod
    def _format_provider_error(error: Any) -> str:
        if isinstance(error, dict):
            return str(error.get("message") or error)
        return str(error)

    @staticmethod
    def _extract_error_message(detail: str) -> str:
        try:
            body = json.loads(detail)
            error = body.get("error", {})
            message = error.get("message") if isinstance(error, dict) else error
            if message:
                return str(message)
        except Exception:
            pass
        return detail.strip() or "Unknown provider error."

    def _friendly_groq_error(self, exc: Exception, model: str, provider_label: str = "Groq") -> LLMRequestError:
        raw = str(exc)
        retry_after = ""
        retry_match = re.search(r"try again in ([^.]+(?:\.\d+)?s)", raw, flags=re.IGNORECASE)
        if retry_match:
            retry_after = retry_match.group(1)

        if "rate limit" in raw.lower() or "rate_limit" in raw.lower() or "429" in raw:
            message = (
                f"{provider_label} rate limit reached for {model}."
                f" Try again in {retry_after}." if retry_after else f"{provider_label} rate limit reached for {model}."
            )
            return LLMRequestError(message, retry_after=retry_after, rate_limited=True)

        if "timed out" in raw.lower() or "timeout" in raw.lower():
            return LLMRequestError(
                f"{provider_label} request to {model} timed out after {settings.llm_request_timeout_seconds:g}s."
            )

        return LLMRequestError(f"{provider_label} request to {model} failed: {raw}")

    async def analyze_image(
        self,
        image_base64: str,
        prompt: str,
        on_delta: DeltaCallback,
    ) -> str:
        if not self.enabled or self._client is None:
            raise RuntimeError("GROQ_API_KEY is not configured. Add it to the .env file in the app folder.")

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"},
                    },
                ],
            }
        ]
        return await self.stream_chat(
            messages,
            on_delta,
            model=settings.groq_vision_model,
            temperature=0.4,
            max_tokens=900,
        )
