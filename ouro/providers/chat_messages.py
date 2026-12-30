"""SSE and single-response execution for chat message protocols."""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import aclosing
from dataclasses import replace
from typing import Any

from ouro.kernel.ports.provider import ModelMetadata, ProviderStreamEvent
from ouro.kernel.provider_input import ModelMessage
from ouro.providers.authentication import request_authentication, safe_response_event
from ouro.providers.http_provider import HTTPModelProvider


class ChatMessageProvider(HTTPModelProvider):
    @abstractmethod
    def _message_payload(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str,
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def _events_from_stream(
        self,
        chunks: AsyncIterator[Mapping[str, Any]],
        *,
        model: ModelMetadata,
        supports_tools: bool,
    ) -> AsyncGenerator[ProviderStreamEvent]: ...

    @abstractmethod
    def _events_from_response(
        self, response: Mapping[str, Any], *, model: ModelMetadata, supports_tools: bool
    ) -> AsyncGenerator[ProviderStreamEvent]: ...

    async def _stream_response(
        self,
        *,
        headers: Mapping[str, str],
        model: ModelMetadata,
        system_prompt: str,
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None,
    ) -> AsyncGenerator[ProviderStreamEvent]:
        stream_json = getattr(self.transport, "stream_json", None)
        payload = self._message_payload(
            model=model, system_prompt=system_prompt, messages=messages, tools=tools
        )
        url = f"{self.base_url}{self.api_path}"
        if model.supports_streaming and callable(stream_json):
            payload["stream"] = True
            chunks = stream_json(url=url, headers=headers, payload=payload, timeout=self.timeout)
            async with (
                aclosing(chunks),
                aclosing(
                    self._events_from_stream(
                        chunks, model=model, supports_tools=model.supports_tools
                    )
                ) as events,
            ):
                async for event in events:
                    yield event
        else:
            payload["stream"] = False
            response = await self.transport.post_json(
                url=url, headers=headers, payload=payload, timeout=self.timeout
            )
            async with aclosing(
                self._events_from_response(
                    response, model=model, supports_tools=model.supports_tools
                )
            ) as events:
                async for event in events:
                    yield event

    async def _stream_once(
        self,
        *,
        model: ModelMetadata,
        system_prompt: str,
        messages: list[ModelMessage],
        tools: list[dict[str, Any]] | None,
        headers: Mapping[str, str],
    ) -> AsyncGenerator[ProviderStreamEvent]:
        async with request_authentication(
            self.authenticator,
            url=f"{self.base_url}{self.api_path}",
            headers=headers,
            redact_errors=self.redact_errors,
            policy=self.request_policy,
        ) as snapshot:
            events = self._stream_response(
                model=model,
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                headers=snapshot.headers,
            )
            async with aclosing(events):
                async for event in events:
                    yield safe_response_event(event, snapshot, redact_errors=self.redact_errors)

    def _connection_check_request(self, model: ModelMetadata) -> tuple[ModelMetadata, str]:
        return (
            replace(model, supports_streaming=False, max_output_tokens=1),
            "ping",
        )
