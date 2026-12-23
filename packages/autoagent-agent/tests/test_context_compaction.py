"""Offline budget and incremental summary tests."""

import json

import pytest

from autoagent.agent.context import (
    CompactionContext,
    ContextLimitExceeded,
    DefaultContextCompactor,
    TokenAnchor,
    estimate_item_tokens,
    request_fingerprint,
    validate_tool_history,
)
from autoagent.agent.models import (
    ImageContent,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    LLMUsage,
    TextContent,
)


def message(text, role="user"):
    return LLMMessage(role=role, content=[TextContent(text=text)])


class Recorder:
    def __init__(self, response=None):
        self.requests = []
        self.response = response

    async def ainvoke(self, request):
        self.requests.append(request)
        return self.response or LLMResponse(
            model=request.model,
            output=[message(f" note {len(self.requests)} ", "assistant")],
            usage=LLMUsage(input_tokens=3, output_tokens=1),
        )

    def astream(self, request):
        raise AssertionError("Unexpected streaming")

    async def aclose(self):
        pass


@pytest.mark.parametrize(
    "config",
    [
        {"context_window": 0},
        {"compact_at_tokens": False},
        {"target_tokens": -1},
        {"summary_max_output_tokens": None},
        {"summary_context_window": 0.5},
        {"compact_at_ratio": float("nan")},
        {"target_ratio": float("inf")},
        {"target_ratio": 0},
        {"target_ratio": 0.8},
        {"reserve_output_tokens": -1},
        {"protect_recent_units": -1},
        {"chars_per_token": 0},
        {"context_window": None, "compact_at_tokens": 1},
        {"compact_at_tokens": 6, "target_tokens": 6},
        {"context_window": 100, "target_tokens": 80},
    ],
)
def test_invalid_budgets(config):
    with pytest.raises(ValueError):
        DefaultContextCompactor(**config)


def test_fingerprint_uses_stable_prefix_and_normalizes_json_keys():
    prefix = {
        "model": "main",
        "instructions": "base + catalog",
        "tools": [],
        "output_schema": {"type": "object", "properties": {}},
    }
    expected = request_fingerprint(**prefix)
    assert (
        request_fingerprint(
            **(prefix | {"output_schema": {"properties": {}, "type": "object"}})
        )
        == expected
    )
    for change in (
        {"model": "small"},
        {"instructions": "new catalog"},
        {"tools": [LLMToolDefinition(name="read", parameters={})]},
        {"output_schema": None},
    ):
        assert request_fingerprint(**(prefix | change)) != expected


async def test_incremental_anchoring_replaces_ephemeral_cost():
    history = [message("old"), message("new")]
    scans = []

    def count(items):
        scans.append(list(items))
        return 10 * len(items)

    compactor = DefaultContextCompactor(token_estimator=count)
    anchor = TokenAnchor(
        fingerprint="base", item_count=1, input_tokens=120, ephemeral_tokens=20
    )
    ctx = CompactionContext(history, "model", Recorder(), anchor, "base", 60, 20)
    for ephemeral, expected in [(20, 130), (7, 117)]:
        ctx.ephemeral_tokens = ephemeral
        outcome = await compactor.compact(ctx)
        assert (
            outcome.estimated_tokens_before
            == outcome.estimated_tokens_after
            == expected
        )
        assert not outcome.compacted and scans.pop() == history[1:]
    anchor.ephemeral_tokens = 200
    assert (await compactor.compact(ctx)).estimated_tokens_before == 17
    for stale in [
        None,
        anchor.model_copy(update={"fingerprint": "changed"}),
        anchor.model_copy(update={"item_count": 3}),
    ]:
        ctx.token_anchor = stale
        assert (await compactor.compact(ctx)).estimated_tokens_before == 87
        assert scans.pop() == history


async def test_prune_only_old_batches_keeps_pairing_and_identity():
    history = [message("start")]
    for key in "abc":
        content = (
            [ImageContent(data="QQ==", mime_type="image/png")]
            if key == "a"
            else [TextContent(text="x" * 5000)]
        )
        history.extend(
            [
                message("run", "assistant"),
                LLMToolCall(name="read", call_id=key, arguments="{}"),
                LLMToolResult(name="read", call_id=key, content=content, is_error=True),
            ]
        )
    history.append(message("done", "assistant"))
    provider = Recorder()
    outcome = await DefaultContextCompactor(
        context_window=None, compact_at_tokens=3000, target_tokens=2000
    ).compact(CompactionContext(history, "test", provider))
    assert outcome.level == "prune" and outcome.compacted and not provider.requests
    validate_tool_history(outcome.history)
    for index in [3, 6]:
        replaced = outcome.history[index]
        assert replaced.name == "read" and replaced.is_error
        assert "Omitted tool output" in replaced.content[0].text
        assert replaced is not history[index]
    assert history[6].content[0].text == "x" * 5000
    assert outcome.history[9] is history[9]


async def test_rolling_summary_window_fallback_and_protected_tail():
    provider = Recorder()
    summary = Recorder()
    history = [message("x" * 200) for _ in range(3)]
    history[0].native = {"secret": "signature"}
    history[0].content.append(ImageContent(data="opaque", mime_type="image/png"))
    tail = [message("latest"), message("steer"), message("peer")]
    ctx = CompactionContext(
        history + tail, "main", provider, protected_tail_items=2, max_output_tokens=5
    )
    compactor = DefaultContextCompactor(
        context_window=145,
        summary_max_output_tokens=10,
        summary_model="small",
        summary_provider=summary,
        summary_prompt="summarize",
    )
    outcome = await compactor.compact(ctx)
    assert not provider.requests and len(summary.requests) == 3
    for i, request in enumerate(summary.requests):
        assert request.model == "small" and request.instructions == "summarize"
        assert request.tools == [] and request.max_output_tokens == 10
        body = request.input[0].content[0].text
        assert "signature" not in body and "opaque" not in body
        payload = json.loads(body)
        assert payload["previous_summary"] == (f"note {i}" if i else None)
        assert len(payload["new_history"]) == 1
    assert outcome.summary_usage == LLMUsage(input_tokens=9, output_tokens=3)
    assert outcome.level == "summarize" and outcome.compacted
    assert outcome.history == [message("Conversation summary:\nnote 3"), *tail]
    assert all(a is b for a, b in zip(outcome.history[1:], tail, strict=True))
    assert 43 < outcome.estimated_tokens_after <= 140


async def test_absolute_budget_and_maximal_complete_tail():
    provider = Recorder()
    history = [message("x" * 2000), message("old"), message("latest")]
    ctx = CompactionContext(history, "main", provider)
    assert not (
        await DefaultContextCompactor(context_window=None).compact(ctx)
    ).compacted
    compactor = DefaultContextCompactor(
        context_window=None, compact_at_tokens=240, summary_max_output_tokens=15
    )
    outcome = await compactor.compact(ctx)
    assert outcome.history[1:] == history[1:] and len(provider.requests) == 1
    ctx.fixed_overhead_tokens = 300
    outcome = await compactor.compact(ctx)
    assert outcome.history[1:] == history[-1:] and len(provider.requests) == 2
    assert (
        len(json.loads(provider.requests[-1].input[0].content[0].text)["new_history"])
        == 2
    )
    assert outcome.estimated_tokens_after == 300 + estimate_item_tokens(outcome.history)


async def test_soft_target_and_hard_limit_even_without_compressible_units():
    ctx = CompactionContext(
        [message("latest")],
        "main",
        Recorder(),
        fixed_overhead_tokens=80,
        max_output_tokens=1,
    )
    compactor = DefaultContextCompactor(context_window=110)
    outcome = await compactor.compact(ctx)
    assert outcome.level == "none" and not outcome.compacted
    for reserve in [30, 110]:
        ctx.max_output_tokens = reserve
        with pytest.raises(ContextLimitExceeded):
            await compactor.compact(ctx)
    ctx.history = [message("old"), message("latest")]
    ctx.max_output_tokens = 1
    compactor.summary_context_window = 4096
    with pytest.raises(ContextLimitExceeded, match="Summarized"):
        await compactor.compact(ctx)
    assert len(ctx.provider.requests) == 1


@pytest.mark.parametrize("window", [10, 100])
async def test_summary_cannot_split_oversized_unit(window):
    ctx = CompactionContext(
        [message("x" * 1000), message("latest")], "main", Recorder()
    )
    with pytest.raises(ContextLimitExceeded):
        await DefaultContextCompactor(
            context_window=None,
            compact_at_tokens=100,
            summary_context_window=window,
            summary_max_output_tokens=10,
            summary_prompt="go",
        ).compact(ctx)
    assert not ctx.provider.requests


@pytest.mark.parametrize("reason", ["length", "error", "tool_calls", "empty"])
async def test_reject_unusable_summary(reason):
    output = [message(" " if reason == "empty" else "partial", "assistant")]
    if reason == "tool_calls":
        output.append(LLMToolCall(name="read", call_id="a", arguments="{}"))
    provider = Recorder(LLMResponse(model="test", output=output, finish_reason=reason))
    with pytest.raises(ValueError, match="summary"):
        await DefaultContextCompactor(
            context_window=None, compact_at_tokens=10
        ).compact(CompactionContext([message("a"), message("b")], "test", provider))
