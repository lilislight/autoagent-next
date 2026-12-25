"""Context history, temporary injections and mailbox contracts."""

import json

import pytest

from autoagent.agent.context import (
    InjectionContext,
    InjectionResult,
    InMemoryMailbox,
    MailboxLimits,
    MailboxMessage,
    estimate_item_tokens,
    format_mailbox_message,
    repair_dangling_tool_calls,
    run_context_injectors,
    segment_atomic_units,
    validate_tool_history,
)
from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMMessage,
    LLMReasoning,
    LLMToolCall,
    LLMToolResult,
    TextContent,
    VideoContent,
)


def call(key):
    return LLMToolCall(name="read", call_id=key, arguments="{}")


def result(key):
    return LLMToolResult(call_id=key, content=[TextContent(text="done")])


def test_round_boundaries():
    user = LLMMessage(role="user", content=[])
    assistant = LLMMessage(role="assistant", content=[])
    reasoning = LLMReasoning(text="plan")
    units = [[user], *[[assistant, call(k), result(k)] for k in "abc"], [assistant]]
    assert segment_atomic_units([item for unit in units for item in unit]) == units
    batch = [reasoning, assistant, call("a"), call("b"), result("b"), result("a")]
    final = [reasoning, assistant]
    history = batch + final
    assert segment_atomic_units(history) == [batch, final]
    assert all(
        a is b
        for a, b in zip(history, repair_dangling_tool_calls(history), strict=True)
    )


def test_interleaved_reasoning_assistant_and_tool_calls_in_single_turn():
    user = LLMMessage(role="user", content=[TextContent(text="go")])
    r1 = LLMReasoning(text="think-1")
    r2 = LLMReasoning(text="think-2")
    r3 = LLMReasoning(text="final-think")
    a1 = LLMMessage(role="assistant", content=[TextContent(text="first")])
    a2 = LLMMessage(role="assistant", content=[TextContent(text="second")])
    af = LLMMessage(role="assistant", content=[TextContent(text="done")])
    interleaved = [
        r1,
        a1,
        call("a"),
        a2,
        r2,
        call("b"),
        result("a"),
        result("b"),
    ]
    history = [user, *interleaved, r3, af]
    validate_tool_history(history)
    assert segment_atomic_units(history) == [[user], interleaved, [r3, af]]
    repaired = repair_dangling_tool_calls(history)
    assert all(a is b for a, b in zip(history, repaired, strict=True))

    with pytest.raises(ValueError, match="Duplicate pending tool call"):
        validate_tool_history([r1, call("a"), r2, call("a"), result("a")])

    interrupted = [
        user,
        r1,
        call("a"),
        a1,
        r2,
        call("b"),
        call("c"),
        result("b"),
        user,
        call("d"),
        r3,
    ]
    with pytest.raises(ValueError, match="Unclosed tool calls"):
        validate_tool_history(interrupted)
    fixed = repair_dangling_tool_calls(interrupted, error_message="stopped")
    validate_tool_history(fixed)
    assert [
        (item.call_id, item.is_error)
        for item in fixed
        if isinstance(item, LLMToolResult)
    ] == [("b", False), ("a", True), ("c", True), ("d", True)]


@pytest.mark.parametrize(
    "history",
    [
        [result("a")],
        [call("a"), call("a")],
        [call("a"), result("a"), result("a")],
        [call("a"), LLMMessage(role="user", content=[]), result("a")],
        [call("a")],
    ],
)
def test_bad_history(history):
    with pytest.raises(ValueError):
        validate_tool_history(history)
    with pytest.raises(ValueError):
        segment_atomic_units(history)


def test_partial_and_interrupted_batches():
    user = LLMMessage(role="user", content=[])
    partial = [call("a"), call("b"), call("c"), result("b")]
    history = [*partial, user, call("d")]
    fixed = repair_dangling_tool_calls(history, error_message="cancelled")
    validate_tool_history(fixed)
    assert fixed[:4] == partial and fixed[6] is user
    assert [fixed[4], fixed[5], fixed[-1]] == [
        LLMToolResult(
            call_id=k,
            name="read",
            is_error=True,
            content=[TextContent(text="cancelled")],
        )
        for k in "acd"
    ]
    assert len(history) == 6
    assert (
        repair_dangling_tool_calls([call("x")])[-1].content[0].text
        == "[Interrupted: tool execution did not complete]"
    )


@pytest.mark.parametrize("kind", [ImageContent, AudioContent, VideoContent])
def test_estimator_omits_opaque_state_and_media_bytes(kind):
    item = LLMMessage(
        role="user",
        content=[TextContent(text="hello"), kind(data="QQ==", mime_type="media/test")],
    )
    tokens = estimate_item_tokens([item])
    assert 1000 < tokens < 1100
    opaque = {"secret": "x" * 30000}
    item.native = item.content[0].native = item.content[1].native = opaque
    item.content[1].data *= 10000
    assert estimate_item_tokens([item]) == tokens
    assert estimate_item_tokens([LLMReasoning(text="x" * 300, native=opaque)]) < 100


async def test_injectors_are_ordered_and_ephemeral():
    history = [call("a"), result("a")]
    ctx = InjectionContext(history, 2, {"history": history})
    seen = []

    def first(view):
        seen.append(view.step)
        return InjectionResult("one", [LLMReasoning(text="a")])

    async def last(view):
        seen.append(view.step + 1)
        return InjectionResult("two", [LLMReasoning(text="b")])

    added = await run_context_injectors([first, lambda _: None, last], ctx)
    assert seen == [2, 3] and added.instructions == "one\n\ntwo"
    assert [x.text for x in added.items] == ["a", "b"]
    assert ctx.context["history"] == [call("a"), result("a")]
    assert await run_context_injectors([], ctx) == InjectionResult()


async def test_peek_then_drain_with_later_arrivals():
    box = InMemoryMailbox()
    original = MailboxMessage(content=[TextContent(text="hi")])
    one = await box.put(original)
    two = await box.put_text("reply", channel="agent")
    assert original.accepted_sequence == 0
    assert await box.has_pending(channels=["agent"])
    assert not await box.has_pending(channels=["other"])
    peeked = await box.peek()
    assert peeked == [one, two]
    original.content.clear()
    one.content.clear()
    peeked[0].content.clear()
    three = await box.put_text("more")
    assert [one.accepted_sequence, two.accepted_sequence, three.accepted_sequence] == [
        1,
        2,
        3,
    ]
    assert await box.peek(channels=["user"], limit=1) == (await box.peek())[:1]
    assert await box.drain(limit=0) == []
    consumed = await box.drain(limit=len(peeked))
    assert consumed[0].content[0].text == "hi" and consumed[1] == two
    four = await box.put_text("other", channel="agent")
    assert await box.drain(channels=["agent"]) == [four]
    assert await box.drain() == [three]
    assert not await box.has_pending()


async def test_mailbox_limits_use_normalized_utf8_and_release_capacity():
    message = MailboxMessage(content=[TextContent(text="中文")])
    size = len(
        message.model_copy(update={"accepted_sequence": 1})
        .model_dump_json()
        .encode("utf-8")
    )
    with pytest.raises(ValueError, match="Message byte"):
        await InMemoryMailbox(MailboxLimits(max_message_bytes=size - 1)).put(message)
    for limits in (
        MailboxLimits(max_messages=1),
        MailboxLimits(max_mailbox_bytes=size),
    ):
        box = InMemoryMailbox(limits)
        await box.put(message)
        with pytest.raises(ValueError):
            await box.put(message)
        await box.drain()
        assert (await box.put(message)).accepted_sequence == 2
    with pytest.raises(ValueError):
        await box.put_text("a", channel="")
    with pytest.raises(ValueError):
        await box.put(MailboxMessage(content=[]))


def test_incoming_metadata_and_content_order():
    message = MailboxMessage(
        channel="agent",
        sender_id="worker",
        reply_requested=True,
        reply_to="abc",
        wait_timeout_seconds=0,
        content=[
            ImageContent(data="QQ==", mime_type="image/png"),
            TextContent(text="done"),
        ],
    )
    item = format_mailbox_message(message)
    assert item.role == "user" and item.content[1:] == message.content
    assert json.loads(item.content[0].text.removeprefix("Incoming message ")) == {
        "from": "worker",
        "message_id": message.message_id,
        "channel": "agent",
        "reply_requested": True,
        "reply_to": "abc",
        "wait_timeout_seconds": 0,
    }
