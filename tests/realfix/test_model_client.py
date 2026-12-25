"""Network-free tests for the RealFix model client and resource ledger."""

from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from experiments.realfix import RealFixError
from experiments.realfix.model_client import (
    ModelReply,
    ModelUsage,
    OpenAICompatibleClient,
    UsageLedger,
)


class FakeResponse:
    def __init__(self, text="diff --git a/a.py b/a.py\n", usage=(11, 5, 16)):
        self.choices = [SimpleNamespace(message=SimpleNamespace(content=text))]
        self.usage = (
            None
            if usage is None
            else SimpleNamespace(
                prompt_tokens=usage[0],
                completion_tokens=usage[1],
                total_tokens=usage[2],
            )
        )
        self.dump_modes = []
        self._raw_response = {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": "2026-01-01T00:00:00Z",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": (
                None
                if usage is None
                else {
                    "prompt_tokens": usage[0],
                    "completion_tokens": usage[1],
                    "total_tokens": usage[2],
                }
            ),
        }

    def model_dump(self, *, mode):
        self.dump_modes.append(mode)
        return json.loads(json.dumps(self._raw_response))


class FakeCompletions:
    def __init__(self, responses):
        self._responses = iter(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return next(self._responses)


class FakeSDK:
    def __init__(self, *responses):
        self.completions = FakeCompletions(responses)
        self.chat = SimpleNamespace(completions=self.completions)


def test_transient_connection_error_is_retried(monkeypatch):
    class APIConnectionError(Exception):
        pass

    class FlakyCompletions:
        def __init__(self):
            self.calls = 0

        def create(self, **kwargs):
            self.calls += 1
            if self.calls < 3:
                raise APIConnectionError("temporary")
            return FakeResponse(text="recovered")

    completions = FlakyCompletions()
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr("experiments.realfix.model_client.time.sleep", lambda _seconds: None)
    client = OpenAICompatibleClient(model="model-x", client=sdk)

    reply = client.generate([{"role": "user", "content": "x"}], seed=1)

    assert reply.text == "recovered"
    assert completions.calls == 3


def test_non_retryable_error_is_raised_immediately():
    class BadRequestError(Exception):
        pass

    class FailingCompletions:
        def __init__(self):
            self.calls = 0

        def create(self, **kwargs):
            self.calls += 1
            raise BadRequestError("bad request")

    completions = FailingCompletions()
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    client = OpenAICompatibleClient(model="model-x", client=sdk)

    with pytest.raises(BadRequestError):
        client.generate([{"role": "user", "content": "x"}], seed=1)
    assert completions.calls == 1


def test_extra_body_is_forwarded_only_when_configured():
    sdk = FakeSDK(FakeResponse())
    client = OpenAICompatibleClient(
        model="model-x",
        client=sdk,
        extra_body={"thinking": {"type": "disabled"}},
    )

    client.generate([{"role": "user", "content": "x"}], seed=1)

    assert sdk.completions.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}

    plain_sdk = FakeSDK(FakeResponse())
    OpenAICompatibleClient(model="model-x", client=plain_sdk).generate(
        [{"role": "user", "content": "x"}], seed=1
    )
    assert "extra_body" not in plain_sdk.completions.calls[0]


def test_extra_body_must_be_a_mapping():
    with pytest.raises(RealFixError, match="extra_body"):
        OpenAICompatibleClient(model="model-x", extra_body=["not", "a", "mapping"])


def test_generate_returns_fields_raw_json_and_stable_decoding():
    first_response = FakeResponse(text="first")
    second_response = FakeResponse(text="second", usage=(7, 3, 10))
    sdk = FakeSDK(first_response, second_response)
    client = OpenAICompatibleClient(
        model="model-x",
        base_url="https://example.invalid/v1",
        api_key="never-log-this-secret",
        timeout=12.5,
        temperature=0.2,
        top_p=0.8,
        max_tokens=128,
        client=sdk,
    )
    messages = [
        {"role": "system", "content": "Return a patch."},
        {"role": "user", "content": "Fix the bug."},
    ]

    reply = client.generate(messages, seed=23)

    assert isinstance(reply, ModelReply)
    assert reply.text == "first"
    assert reply.usage == ModelUsage(prompt_tokens=11, completion_tokens=5, total_tokens=16)
    assert reply.raw_response["id"] == "chatcmpl-fake"
    assert first_response.dump_modes == ["json"]
    json.dumps(reply.raw_response)
    assert sdk.completions.calls[0] == {
        "model": "model-x",
        "messages": messages,
        "seed": 23,
        "temperature": 0.2,
        "top_p": 0.8,
        "max_tokens": 128,
    }

    second_reply = client.generate(messages, seed=23, max_tokens=32)

    assert second_reply.text == "second"
    assert second_reply.usage.total_tokens == 10
    assert sdk.completions.calls[1] == {
        **sdk.completions.calls[0],
        "max_tokens": 32,
    }
    assert "never-log-this-secret" not in repr(client)


def test_generate_per_call_reasoning_effort_overrides_configured():
    sdk = FakeSDK(FakeResponse(), FakeResponse())
    client = OpenAICompatibleClient(
        model="model-x",
        reasoning_effort="max",
        client=sdk,
    )
    messages = [{"role": "user", "content": "Fix the bug."}]

    client.generate(messages, seed=1)
    client.generate(messages, seed=2, reasoning_effort="low")

    assert sdk.completions.calls[0]["reasoning_effort"] == "max"
    assert sdk.completions.calls[1]["reasoning_effort"] == "low"


def test_generate_rejects_invalid_per_call_reasoning_effort():
    sdk = FakeSDK(FakeResponse())
    client = OpenAICompatibleClient(model="model-x", client=sdk)
    messages = [{"role": "user", "content": "Fix the bug."}]

    with pytest.raises(RealFixError, match="reasoning_effort"):
        client.generate(messages, seed=1, reasoning_effort="medium")
    assert sdk.completions.calls == []


def test_production_sdk_is_lazy_and_receives_connection_settings(monkeypatch):
    sdk = FakeSDK(FakeResponse())
    constructor_calls = []

    class FakeOpenAI:
        def __init__(self, **kwargs):
            constructor_calls.append(kwargs)
            self.chat = sdk.chat

    fake_openai_module = ModuleType("openai")
    fake_openai_module.OpenAI = FakeOpenAI
    monkeypatch.setitem(sys.modules, "openai", fake_openai_module)
    client = OpenAICompatibleClient(
        model="model-x",
        base_url="https://example.invalid/v1",
        api_key="fake-key",
        timeout=9.5,
    )

    assert constructor_calls == []
    client.generate([{"role": "user", "content": "Fix it"}], seed=4)
    assert constructor_calls == [
        {
            "timeout": 9.5,
            "base_url": "https://example.invalid/v1",
            "api_key": "fake-key",
        }
    ]


@pytest.mark.parametrize("usage", [None, (11, 5, 99)])
def test_generate_rejects_missing_or_inconsistent_usage(usage):
    sdk = FakeSDK(FakeResponse(usage=usage))
    client = OpenAICompatibleClient(model="model-x", client=sdk)

    with pytest.raises(RealFixError, match="usage"):
        client.generate([{"role": "user", "content": "Fix it"}], seed=4)


def test_ledger_enforces_call_cap_and_records_each_call():
    ledger = UsageLedger(token_budget=100, model_call_budget=1)
    usage = ModelUsage(prompt_tokens=8, completion_tokens=4, total_tokens=12)

    ledger.assert_can_call()
    ledger.record(usage, wall_time=0.25)

    assert ledger.records == ((usage, 0.25),)
    assert ledger.summary() == {
        "calls": 1,
        "prompt_tokens": 8,
        "completion_tokens": 4,
        "total_tokens": 12,
        "wall_time": 0.25,
        "cost": None,
        "budget_exceeded": False,
    }
    with pytest.raises(RealFixError, match="call budget"):
        ledger.assert_can_call()


def test_ledger_preserves_token_overrun_and_blocks_the_next_call():
    ledger = UsageLedger(token_budget=20, model_call_budget=3)

    assert ledger.remaining_tokens == 20
    assert ledger.next_max_tokens(100) == 20
    ledger.record(ModelUsage(prompt_tokens=12, completion_tokens=9, total_tokens=21), 0.5)

    assert ledger.remaining_tokens == 0
    assert ledger.next_max_tokens(100) == 0
    assert ledger.summary()["total_tokens"] == 21
    assert ledger.summary()["budget_exceeded"] is True
    with pytest.raises(RealFixError, match="token budget"):
        ledger.assert_can_call()


def test_ledger_reaching_token_cap_exactly_is_not_an_overrun():
    ledger = UsageLedger(token_budget=12, model_call_budget=2)
    ledger.record(ModelUsage(prompt_tokens=8, completion_tokens=4, total_tokens=12), 0.1)

    assert ledger.summary()["budget_exceeded"] is False
    with pytest.raises(RealFixError, match="token budget"):
        ledger.assert_can_call()


@pytest.mark.parametrize(
    ("prompt_price", "completion_price"),
    [(None, None), (2.0, None), (None, 8.0)],
)
def test_ledger_cost_is_unknown_without_both_prices(prompt_price, completion_price):
    ledger = UsageLedger(
        token_budget=100,
        model_call_budget=2,
        prompt_cost_per_million=prompt_price,
        completion_cost_per_million=completion_price,
    )
    ledger.record(ModelUsage(prompt_tokens=8, completion_tokens=4, total_tokens=12), 0.1)

    assert ledger.cost is None
    assert ledger.summary()["cost"] is None


def test_ledger_aggregates_known_cost_usage_and_wall_time():
    ledger = UsageLedger(
        token_budget=1_000,
        model_call_budget=3,
        prompt_cost_per_million=2.0,
        completion_cost_per_million=8.0,
    )
    ledger.record(ModelUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150), 0.1)
    ledger.record(ModelUsage(prompt_tokens=200, completion_tokens=25, total_tokens=225), 0.2)

    summary = ledger.summary()
    assert summary["calls"] == 2
    assert summary["prompt_tokens"] == 300
    assert summary["completion_tokens"] == 75
    assert summary["total_tokens"] == 375
    assert summary["wall_time"] == pytest.approx(0.3)
    assert summary["cost"] == pytest.approx(0.0012)
    assert summary["budget_exceeded"] is False
    assert ledger.next_max_tokens(100) == 100
    assert ledger.next_max_tokens(1_000) == 625
    json.dumps(summary)
