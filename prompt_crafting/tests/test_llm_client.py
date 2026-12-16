"""Tests for the unified LLM client.

Covers cost calculation, provider validation, and response parsing.
All API calls are mocked — no real LLM requests.
"""

import httpx
import pytest

from prompt_crafting.api.services.llm_client import (
    LLMClient,
    LLMResponse,
    calculate_cost,
)


def _status_error(status: int) -> httpx.HTTPStatusError:
    """Build an HTTPStatusError with the given status code."""
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


def _fake_response(model: str) -> LLMResponse:
    """Build a minimal successful LLMResponse for the given model."""
    return LLMResponse(
        text="ok",
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        cost_usd=0.0,
        provider="anthropic",
        model=model,
    )


class TestCalculateCost:
    """Tests for per-provider token cost calculation."""

    @pytest.mark.parametrize(
        ("input_tokens", "output_tokens", "expected"),
        [(1_000, 0, 0.004), (0, 1_000, 0.020), (1_000, 500, 0.014)],
    )
    def test_anthropic_opus_5_5_cost(
        self, input_tokens: int, output_tokens: int, expected: float
    ) -> None:
        """Check the published Opus 5.5 input and output rates."""
        cost = calculate_cost(
            "anthropic", "claude-opus-5-5", input_tokens, output_tokens
        )
        assert cost == pytest.approx(expected)

    def test_openai_gpt4_cost(self) -> None:
        """OpenAI gpt-4 cost is calculated correctly."""
        cost = calculate_cost("openai", "gpt-4", 1000, 1000)
        # 1000/1000 * 0.03 + 1000/1000 * 0.06 = 0.03 + 0.06 = 0.09
        assert abs(cost - 0.09) < 1e-6

    def test_unknown_model_returns_zero(self) -> None:
        """Unknown model returns zero cost."""
        cost = calculate_cost("anthropic", "unknown-model", 1000, 500)
        assert cost == 0.0

    def test_unknown_provider_returns_zero(self) -> None:
        """Unknown provider returns zero cost."""
        cost = calculate_cost("unknown", "gpt-4", 1000, 500)
        assert cost == 0.0

    def test_zero_tokens_returns_zero(self) -> None:
        """Zero tokens returns zero cost."""
        cost = calculate_cost(
            "anthropic", "claude-opus-5-5", 0, 0
        )
        assert cost == 0.0


class TestLLMClient:
    """Tests for the LLM client class."""

    @pytest.mark.asyncio
    async def test_unsupported_provider_raises(self) -> None:
        """Unsupported provider raises ValueError."""
        client = LLMClient()
        with pytest.raises(ValueError, match="Unsupported"):
            await client.generate(
                prompt="test", provider="unsupported"
            )
        await client.close()

    @pytest.mark.asyncio
    async def test_client_close(self) -> None:
        """Client can be closed without error."""
        client = LLMClient(timeout=5.0)
        await client.close()


class TestAnthropicFallback:
    """Tests for falling back to a smaller Claude model."""

    @pytest.mark.asyncio
    async def test_falls_back_on_overload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 529 on the primary model retries on the fallback model."""
        monkeypatch.delenv("ANTHROPIC_FALLBACK_MODEL", raising=False)
        calls: list[str] = []

        async def fake_call(
            self: LLMClient, prompt: str, model: str, max_tokens: int
        ) -> LLMResponse:
            calls.append(model)
            if model == "claude-opus-5-5":
                raise _status_error(529)
            return _fake_response(model)

        monkeypatch.setattr(LLMClient, "_call_anthropic", fake_call)
        client = LLMClient()
        result = await client.generate(prompt="hi", model="claude-opus-5-5")
        await client.close()
        assert calls == ["claude-opus-5-5", "claude-sonnet-5-5"]
        assert result.model == "claude-sonnet-5-5"

    @pytest.mark.asyncio
    async def test_no_fallback_on_bad_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 400 is the caller's error, so it is raised, not retried."""
        monkeypatch.delenv("ANTHROPIC_FALLBACK_MODEL", raising=False)

        async def fake_call(
            self: LLMClient, prompt: str, model: str, max_tokens: int
        ) -> LLMResponse:
            raise _status_error(400)

        monkeypatch.setattr(LLMClient, "_call_anthropic", fake_call)
        client = LLMClient()
        with pytest.raises(httpx.HTTPStatusError):
            await client.generate(prompt="hi", model="claude-opus-5-5")
        await client.close()

    @pytest.mark.asyncio
    async def test_fallback_can_be_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty ANTHROPIC_FALLBACK_MODEL turns the fallback off."""
        monkeypatch.setenv("ANTHROPIC_FALLBACK_MODEL", "")
        calls: list[str] = []

        async def fake_call(
            self: LLMClient, prompt: str, model: str, max_tokens: int
        ) -> LLMResponse:
            calls.append(model)
            raise _status_error(529)

        monkeypatch.setattr(LLMClient, "_call_anthropic", fake_call)
        client = LLMClient()
        with pytest.raises(httpx.HTTPStatusError):
            await client.generate(prompt="hi", model="claude-opus-5-5")
        await client.close()
        assert calls == ["claude-opus-5-5"]
