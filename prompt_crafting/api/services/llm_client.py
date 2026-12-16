"""Unified async LLM API client supporting Claude and GPT providers.

Uses httpx.AsyncClient with connection pooling, retry logic, and
per-provider token counting and cost calculation.
"""

import os
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from prompt_crafting.utils.logging import logger

# Cost per 1K tokens by provider/model (input, output).
_COST_TABLE: dict[str, dict[str, tuple[float, float]]] = {
    "anthropic": {
        "claude-opus-5-5": (0.004, 0.020),
        "claude-sonnet-5-5": (0.002, 0.010),
        "claude-sonnet-4-6": (0.003, 0.015),
        "claude-opus-4-6": (0.005, 0.025),
        "claude-haiku-4-5": (0.001, 0.005),
    },
    "openai": {
        "gpt-4": (0.03, 0.06),
        "gpt-4-turbo": (0.01, 0.03),
        "gpt-4o": (0.005, 0.015),
    },
}

_DEFAULT_TIMEOUT: float = float(os.getenv("LLM_TIMEOUT", "30"))
_MAX_RETRIES: int = 3

# Smaller Claude model to try when the requested one is unavailable.
# Set ANTHROPIC_FALLBACK_MODEL to "" to turn the fallback off.
_DEFAULT_FALLBACK_MODEL: str = "claude-sonnet-5-5"

# Statuses that mean the model can't serve the request right now (or at
# all), so a different model may succeed: model not found, rate limited,
# server errors and 529 overloaded.
_FALLBACK_STATUSES: frozenset[int] = frozenset({404, 429, 500, 502, 503, 529})


def _fallback_model() -> str:
    """Return the configured Anthropic fallback model ("" disables it)."""
    return os.getenv("ANTHROPIC_FALLBACK_MODEL", _DEFAULT_FALLBACK_MODEL)


@dataclass
class LLMResponse:
    """Structured response from an LLM API call.

    Attributes:
        text: Generated response text.
        input_tokens: Number of input/prompt tokens.
        output_tokens: Number of output/completion tokens.
        total_tokens: Sum of input and output tokens.
        cost_usd: Estimated cost in USD.
        provider: LLM provider name.
        model: Model identifier used.
    """

    text: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float
    provider: str
    model: str


def calculate_cost(
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
) -> float:
    """Calculate the cost in USD for a given token usage.

    Args:
        provider: LLM provider name.
        model: Model identifier.
        input_tokens: Number of input tokens.
        output_tokens: Number of output tokens.

    Returns:
        Estimated cost in USD.
    """
    provider_costs = _COST_TABLE.get(provider, {})
    cost_pair = provider_costs.get(model)
    if cost_pair is None:
        return 0.0
    input_rate, output_rate = cost_pair
    return (input_tokens / 1000 * input_rate) + (
        output_tokens / 1000 * output_rate
    )


class LLMClient:
    """Unified async client for LLM API calls.

    Supports Anthropic Claude (primary) and OpenAI GPT (secondary)
    with retry logic and connection pooling.

    Args:
        timeout: Request timeout in seconds.
    """

    def __init__(self, timeout: Optional[float] = None) -> None:
        self._timeout = timeout or _DEFAULT_TIMEOUT
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout),
            limits=httpx.Limits(
                max_connections=20, max_keepalive_connections=5
            ),
        )

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def generate(
        self,
        prompt: str,
        provider: str = "anthropic",
        model: str = "claude-opus-5-5",
        max_tokens: int = 4096,
        temperature: float = 0.7,
    ) -> LLMResponse:
        """Send a prompt to an LLM and return the structured response.

        Retries up to 3 times with exponential backoff on transient errors.

        Args:
            prompt: The rendered prompt text to send.
            provider: LLM provider ("anthropic" or "openai").
            model: Specific model identifier.
            max_tokens: Maximum tokens in the response.
            temperature: Sampling temperature. Sent to OpenAI only;
                current Claude models reject sampling parameters.

        Returns:
            LLMResponse with text, token counts, and cost.

        Raises:
            httpx.HTTPStatusError: On non-retryable HTTP errors.
            ValueError: If the provider is unsupported.
        """
        if provider == "anthropic":
            return await self._call_anthropic_with_fallback(
                prompt, model, max_tokens
            )
        elif provider == "openai":
            return await self._call_openai(
                prompt, model, max_tokens, temperature
            )
        else:
            raise ValueError(f"Unsupported LLM provider: {provider}")

    async def _call_anthropic_with_fallback(
        self,
        prompt: str,
        model: str,
        max_tokens: int,
    ) -> LLMResponse:
        """Call Anthropic, retrying once on the fallback model.

        The fallback runs only after the primary model's own retries are
        used up and the last error is one in _FALLBACK_STATUSES. The
        returned LLMResponse names the model that actually answered, so
        cost and execution records stay accurate.

        Args:
            prompt: The prompt text.
            model: Requested Anthropic model identifier.
            max_tokens: Maximum response tokens.

        Returns:
            LLMResponse from whichever model answered.

        Raises:
            httpx.HTTPStatusError: If both models fail, or the error is
                not one the fallback covers.
        """
        try:
            return await self._call_anthropic(prompt, model, max_tokens)
        except httpx.HTTPStatusError as exc:
            fallback = _fallback_model()
            status = exc.response.status_code
            if (
                not fallback
                or fallback == model
                or status not in _FALLBACK_STATUSES
            ):
                raise
            logger.warning(
                "Anthropic model %s failed with HTTP %s; "
                "falling back to %s",
                model,
                status,
                fallback,
            )
            return await self._call_anthropic(prompt, fallback, max_tokens)

    async def _call_anthropic(
        self,
        prompt: str,
        model: str,
        max_tokens: int,
    ) -> LLMResponse:
        """Call the Anthropic Messages API.

        No temperature is sent: Claude Opus 5 and other current models
        return a 400 error for sampling parameters.

        Args:
            prompt: The prompt text.
            model: Anthropic model identifier.
            max_tokens: Maximum response tokens.

        Returns:
            LLMResponse from the Anthropic API.

        Raises:
            ValueError: If the model declines the request (refusal).
        """
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        data = await self._request_with_retry(url, headers, payload)
        if data.get("stop_reason") == "refusal":
            raise ValueError(f"Anthropic model {model} declined the request")
        # Thinking blocks come before the answer, so join the text blocks
        # rather than reading content[0].
        text = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if block.get("type") == "text"
        )
        usage = data.get("usage", {})
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        cost = calculate_cost(
            "anthropic", model, input_tokens, output_tokens
        )
        return LLMResponse(
            text=text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost_usd=cost,
            provider="anthropic",
            model=model,
        )

    async def _call_openai(
        self,
        prompt: str,
        model: str,
        max_tokens: int,
        temperature: float,
    ) -> LLMResponse:
        """Call the OpenAI Chat Completions API.

        Args:
            prompt: The prompt text.
            model: OpenAI model identifier.
            max_tokens: Maximum response tokens.
            temperature: Sampling temperature.

        Returns:
            LLMResponse from the OpenAI API.
        """
        api_key = os.getenv("OPENAI_API_KEY", "")
        url = "https://api.openai.com/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        data = await self._request_with_retry(url, headers, payload)
        choices = data.get("choices", [{}])
        text = choices[0].get("message", {}).get("content", "")
        usage = data.get("usage", {})
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)
        cost = calculate_cost(
            "openai", model, input_tokens, output_tokens
        )
        return LLMResponse(
            text=text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cost_usd=cost,
            provider="openai",
            model=model,
        )

    async def _request_with_retry(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Send a POST request with exponential backoff retries.

        Args:
            url: API endpoint URL.
            headers: HTTP headers.
            payload: JSON request body.

        Returns:
            Parsed JSON response dictionary.

        Raises:
            httpx.HTTPStatusError: After exhausting all retries.
        """
        import asyncio

        last_exc: Optional[Exception] = None
        for attempt in range(_MAX_RETRIES):
            try:
                response = await self._client.post(
                    url, headers=headers, json=payload
                )
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < _MAX_RETRIES - 1:
                    wait = 2 ** (attempt + 1)
                    await asyncio.sleep(wait)
        raise last_exc  # type: ignore[misc]
