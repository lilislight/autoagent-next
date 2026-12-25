"""End-to-end Agent runs over Core and offline HTTP transports."""

import asyncio
import json
from dataclasses import is_dataclass, replace
from types import SimpleNamespace

import httpx
import pytest
from pydantic import BaseModel

import autoagent.agent.context as agent_context
import autoagent.agent.models as agent_models
import autoagent.agent.orchestration as agent_orchestration
import autoagent.agent.tools as agent_tools
from autoagent.agent.context import (
    DefaultContextCompactor,
    InjectionResult,
    InMemoryMailbox,
    estimate_item_tokens,
    validate_tool_history,
)
from autoagent.agent.models import (
    LLMMessage,
    LLMStreamDelta,
    LLMStreamItem,
    LLMToolCall,
    LLMToolResult,
    Model,
    TextContent,
)
from autoagent.agent.orchestration import (
    AgentDeps,
    AgentState,
    OutputContract,
    StopDecision,
    ToolApprovalRequest,
    ToolApprovalResponse,
    agent_initial_context,
    build_agent_workflow,
    extract_agent_history,
)
from autoagent.agent.providers import HTTPLLMProvider
from autoagent.agent.providers.adapters import ChatCompletionsAdapter, ResponsesAdapter
from autoagent.agent.tools import FunctionTool, ToolDecision, ToolSet
from autoagent.core import (
    Edge,
    ErrorInfo,
    Invocation,
    LoopIteration,
    Node,
    Operator,
    RetryPolicy,
    RuntimeAPI,
    SubWorkflow,
    TimeoutPolicy,
    Workflow,
    WorkflowCompiler,
)


def calls(*names, args='{"value":1}'):
    return [
        {
            "id": f"call-{i}",
            "type": "function",
            "function": {"name": name, "arguments": args},
        }
        for i, name in enumerate(names)
    ]


def chat(answer, stream):
    message = {"role": "assistant"}
    if isinstance(answer, str):
        message["content"] = answer
        reason = "stop"
    else:
        message["tool_calls"] = (
            [dict(call, index=i) for i, call in enumerate(answer)] if stream else answer
        )
        reason = "tool_calls"
    choice = {
        "index": 0,
        "delta" if stream else "message": message,
        "finish_reason": reason,
    }
    body = {
        "choices": [choice],
        "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
    }
    if stream:
        return httpx.Response(
            200,
            text="data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )
    return httpx.Response(200, json=body)


@pytest.fixture
async def server():
    clients = []

    def make(*answers, responses=False, **options):
        sent = []

        async def handle(request):
            body = json.loads(request.content)
            sent.append(body)
            answer = answers[len(sent) - 1]
            if callable(answer):
                answer = await answer(body)
            if isinstance(answer, httpx.Response):
                return answer
            if responses:
                return httpx.Response(
                    200,
                    json={
                        "status": "completed",
                        "model": body["model"],
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": answer}],
                            }
                        ],
                    },
                )
            return chat(answer, body.get("stream"))

        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handle), base_url="https://offline.test/"
        )
        clients.append(client)
        provider = HTTPLLMProvider(
            ResponsesAdapter() if responses else ChatCompletionsAdapter(), client=client
        )
        return AgentDeps(provider, "test", **options), sent

    yield make
    for client in clients:
        await client.aclose()


def workflow(**options):
    return WorkflowCompiler().compile(build_agent_workflow(**options))


def invoke(deps, *, ir=None, value="hello", context=None, events=None, **options):
    if ir is None:
        ir = workflow(user_events=events is not None, **options)
    return Invocation(
        ir,
        input=value,
        context=context,
        bindings={"agent": deps},
        user_event_handler=events.append if events is not None else None,
    )


def output(result):
    assert result.state.status == "completed", result.errors
    return result.outputs["finish"]


def results(result):
    history = result.context["history"]
    validate_tool_history(history)
    return [item for item in history if isinstance(item, LLMToolResult)]


def ask(ctx):
    return ToolDecision(action="ask", reason="confirm")


def deny(ctx):
    return ToolDecision(action="deny", reason="blocked")


def record(log, name="work", policy=ask, **kwargs):
    def work(value: int) -> str:
        log.append(name)
        return f"ran {value}"

    return FunctionTool(work, name=name, default_policy=policy, **kwargs)


@pytest.mark.parametrize("streaming", [True, False])
async def test_turns_and_events(server, streaming):
    deps, sent = server("first", "second")
    ir = workflow(defaults=deps, streaming=streaming, user_events=True)
    assert len(ir.nodes) == 6
    [region] = ir.loop_regions
    assert region.back_edge_ids == ("evaluate_continue",)
    assert region.node_ids == {
        "prepare_request",
        "llm_call",
        "tools_execute",
        "evaluate_completion",
    }
    events = []
    first = await Invocation(
        ir, input=[TextContent(text="hello")], user_event_handler=events.append
    ).run()
    assert output(first).text == "first"
    history, usage = extract_agent_history(first.context)
    assert usage.input_tokens == 100 and len(history) == 2
    assert [e.type for e in events if e.type != "agent.response.delta"] == [
        "agent.input",
        "agent.response",
        "agent.completed",
    ]
    deltas = [e.data for e in events if e.type == "agent.response.delta"]
    assert bool(deltas) == streaming
    assert all(isinstance(x, (LLMStreamDelta, LLMStreamItem)) for x in deltas)
    events.clear()
    next_turn = invoke(
        deps,
        value=[LLMMessage(role="user", content=[TextContent(text="again")])],
        context=agent_initial_context(history=history, last_usage=usage),
        events=events,
        ir=workflow(streaming=streaming),
    )
    assert output(await next_turn.run()).text == "second"
    assert not events and len(history) == 2 and len(sent[1]["messages"]) == 3


async def test_missing_and_overridden_bindings(server):
    result = await Invocation(workflow(), input="x").run()
    assert result.state.status == "failed" and "AgentDeps" in result.errors[0].message
    default, sent = server("wrong")
    bound, _ = server("bound")
    assert output(await invoke(bound, defaults=default).run()).text == "bound"
    assert not sent


async def test_parallel_approval_checkpoint_and_event_order(server):
    log = []
    tools = ToolSet(
        [record(log, "allowed", None), record(log, "blocked", deny), record(log)]
    )
    deps, sent = server(
        calls("allowed", "blocked", "work", "work"), "done", tools=tools
    )
    events = []
    ir = workflow(user_events=True)
    inv = invoke(deps, ir=ir, events=events)
    boundary = await inv.run()
    assert boundary.state.status == "suspended", boundary.errors
    assert log == ["allowed"]
    assert len(boundary.state.suspensions) == 2
    asked = [e.data for e in events if e.type == "agent.approval.requested"]
    assert len(asked) == 2 and all(
        isinstance(x["request"], ToolApprovalRequest) for x in asked
    )
    assert {e.data.call_id for e in events if e.type == "agent.tool.result"} == {
        "call-0",
        "call-1",
    }
    assert not any(isinstance(i, LLMToolResult) for i in boundary.context["history"])
    checkpoint = inv.checkpoint()
    inv.unload()
    assert "bindings" not in checkpoint
    state = checkpoint["context"]["agent_state"]
    assert type(state) is AgentState
    assert state.pending_response is not None
    restored_state = AgentState.model_validate_json(state.model_dump_json())
    assert restored_state == state
    checkpoint["context"]["agent_state"] = restored_state

    def check_next_request(ctx):
        assert ctx.context["agent_state"].pending_response is None

    restored = Invocation.from_checkpoint(
        ir,
        checkpoint,
        bindings={"agent": replace(deps, context_injectors=[check_next_request])},
        user_event_handler=events.append,
    )
    final = await restored.resume(
        {
            x["suspension_id"]: ToolApprovalResponse(approved=True)
            for x in reversed(asked)
        }
    )
    assert output(final).steps == 2 and log == ["allowed", "work", "work"]
    assert final.context["agent_state"].pending_response is None
    assert [x.call_id for x in results(final)] == [f"call-{i}" for i in range(4)]
    assert [x.is_error for x in results(final)] == [False, True, False, False]
    assert (
        len(sent) == 2
        and len([e for e in events if e.type == "agent.approval.resolved"]) == 2
    )
    assert len([e for e in events if e.type == "agent.tool.result"]) == 4


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("removed", "Unknown tool"),
        ("changed", "definition changed"),
        ("deny", "blocked"),
        ("reject", "no thanks"),
    ],
)
async def test_approval_is_not_blanket_authorization(server, change, reason):
    log = []
    tool = record(log)
    deps, _ = server(calls("work"), "end", tools=ToolSet([tool]))
    ir = workflow()
    inv = invoke(deps, ir=ir)
    boundary = await inv.run()
    [sid] = boundary.state.suspensions
    saved = inv.checkpoint()
    inv.unload()
    if change in ("removed", "changed"):
        deps.tools.remove("work")
    if change == "changed":

        def replacement(value: int, extra: int = 0) -> str:
            log.append("replacement")
            return "oops"

        deps.tools.add(FunctionTool(replacement, name="work"))
    if change == "deny":
        tool.default_policy = deny
    restored = Invocation.from_checkpoint(ir, saved, bindings={"agent": deps})
    final = await restored.resume(
        {sid: {"approved": change != "reject", "reason": "no thanks"}}
    )
    assert output(final).text == "end"
    [error] = results(final)
    assert not log and error.is_error and reason in error.content[0].text


@pytest.mark.parametrize("raw", ["{", "{}"])
async def test_bad_arguments_are_model_feedback(server, raw):
    log = []
    deps, _ = server(
        calls("work", "missing", args=raw), "corrected", tools=ToolSet([record(log)])
    )
    final = await invoke(deps).run()
    assert output(final).text == "corrected"
    bad, missing = results(final)
    assert bad.is_error and "Invalid tool arguments:" in bad.content[0].text
    assert missing.is_error and not log


@pytest.mark.parametrize("where", ["policy", "resolver", "default"])
async def test_policy_failures_are_not_tool_results(server, where):
    def fail(*args):
        raise ValueError(where)

    tool = record([])
    if where == "policy":
        tool.policies.append(fail)
    elif where == "resolver":
        tool.operation_resolver = fail
    else:
        tool.default_policy = fail
    deps, _ = server(calls("work"), tools=ToolSet([tool]))
    result = await invoke(deps).run()
    assert result.state.status == "failed"
    assert result.errors[0].type == "ValueError" and result.errors[0].message == where
    assert isinstance(result.context["history"][-1], LLMToolCall)


@pytest.mark.parametrize("stage", ["inject", "compact", "cancel"])
async def test_mailbox_survives_interrupted_preparation(server, stage):
    box = InMemoryMailbox()
    incoming = await box.put_text("first")
    entered = asyncio.Event()

    async def inject(ctx):
        assert "first" in str(ctx.history)
        if stage == "inject":
            raise RuntimeError("inject")
        if stage == "cancel":
            entered.set()
            await asyncio.Event().wait()

    async def compact(ctx):
        assert ctx.protected_tail_items == 1
        raise RuntimeError("compact")

    deps, sent = server(
        "done",
        mailbox=box,
        context_injectors=[inject],
        compactor=SimpleNamespace(compact=compact),
    )
    inv = invoke(deps)
    if stage == "cancel":
        async with asyncio.timeout(5):
            running = asyncio.create_task(inv.run())
            await entered.wait()
            assert (await inv.cancel()).state.status == "cancelled"
            await running
    else:
        failed = await inv.run()
        assert failed.state.status == "failed" and failed.errors[0].message == stage
    assert await box.peek() == [incoming] and not sent
    events = []
    recovered = await invoke(
        replace(deps, context_injectors=(), compactor=None), value=None, events=events
    ).run()
    assert output(recovered).text == "done" and not await box.has_pending()
    assert "first" in str(sent[0])
    assert [e.data for e in events if e.type == "agent.mailbox"] == [[incoming]]


async def test_arrival_during_injection_precedes_validation_and_checker(server):
    box = InMemoryMailbox()
    await box.put_text("original")

    async def inject(ctx):
        if ctx.step == 0:
            await box.put_text("late arrival", channel="agent")

    seen = []

    def checker(ctx):
        seen.append(ctx.step)
        return StopDecision(True)

    deps, sent = server(
        "invalid",
        '{"count":2}',
        mailbox=box,
        context_injectors=[inject],
        output_contract=OutputContract(Count, max_repair_attempts=0),
        stop_checker=checker,
    )
    final = await invoke(deps).run()
    assert output(final).parsed == Count(count=2) and seen == [2]
    assert "late arrival" not in str(sent[0]) and "late arrival" in str(sent[1])
    assert str(sent[1]).count("original") == 1 and not await box.has_pending()


async def test_tool_steering_precedes_stop_checker(server):
    box = InMemoryMailbox()

    async def notify(value: int) -> str:
        await box.put_text("change direction")
        return "ready"

    seen = []

    async def checker(ctx):
        seen.append(ctx.from_tools)
        return StopDecision(True)

    deps, sent = server(
        calls("notify"),
        "done",
        mailbox=box,
        tools=ToolSet([FunctionTool(notify)]),
        stop_checker=checker,
    )
    final = await invoke(deps).run()
    assert output(final).steps == 2 and seen == [False]
    assert "change direction" in str(sent[1])
    assert not results(final)[0].is_error


async def test_cancel_and_repair_in_next_turn(server):
    deps, sent = server(calls("work"), "resumed", tools=ToolSet([record([])]))
    inv = invoke(deps)
    assert (await inv.run()).state.status == "suspended"
    cancelled = await inv.cancel()
    history, usage = extract_agent_history(cancelled.context)
    assert isinstance(history[-1], LLMToolCall)
    anchor = cancelled.context["agent_state"].token_anchor
    assert anchor is not None
    seen = []

    def check(ctx):
        seen.append(ctx.context["agent_state"].token_anchor)

    resumed = await invoke(
        replace(deps, context_injectors=[check]),
        context=agent_initial_context(
            history=history, last_usage=usage, token_anchor=anchor
        ),
        value="continue",
    ).run()
    assert output(resumed).text == "resumed" and seen == [None]
    [error] = results(resumed)
    assert (
        error.is_error
        and error.content[0].text == "[Interrupted: tool execution did not complete]"
    )
    assert sent[1]["messages"][-2]["role"] == "tool"


async def test_anchor_tracks_ephemeral_not_catalog(server):
    seen = []
    compactor = DefaultContextCompactor()

    async def compact(ctx):
        outcome = await compactor.compact(ctx)
        seen.append((ctx, outcome))
        return outcome

    def inject(ctx):
        return InjectionResult(
            "clock" * (ctx.step + 1),
            [LLMMessage(role="user", content=[TextContent(text="transient")])],
        )

    skill = SimpleNamespace(
        name="guide", description="manual", location="/skills/guide"
    )
    deps, sent = server(
        "first",
        "last",
        instructions="stable",
        skills=[skill],
        context_injectors=[inject],
        compactor=SimpleNamespace(compact=compact),
        stop_checker=lambda ctx: StopDecision(ctx.step == 2),
    )
    final = await invoke(deps).run()
    assert output(final).steps == 2
    first, second = seen[0][0], seen[1][0]
    assert first.request_fingerprint == second.request_fingerprint
    assert first.fixed_overhead_tokens == second.fixed_overhead_tokens > 0
    assert second.token_anchor.ephemeral_tokens == first.ephemeral_tokens > 0
    assert second.token_anchor.item_count == 1
    assert (
        seen[1][1].estimated_tokens_before
        == 100
        - first.ephemeral_tokens
        + estimate_item_tokens(second.history[1:])
        + second.ephemeral_tokens
    )
    assert (
        final.context["agent_state"].token_anchor.ephemeral_tokens
        == second.ephemeral_tokens
    )
    assert "transient" not in str(final.context) and "clock" not in str(final.context)
    assert all(
        "transient" in str(body) and "guide" in str(body) and "clock" in str(body)
        for body in sent
    )


@pytest.mark.parametrize("level", ["prune", "summarize"])
async def test_compaction_is_committed_once_before_retry(server, level):
    box = InMemoryMailbox()

    async def read(value: int) -> str:
        await box.put_text("keep this")
        return "long data" * 1200

    requests = []

    def inject(ctx):
        requests.append(ctx.step)

    summary, notes = server("checkpoint")
    compactor = DefaultContextCompactor(
        context_window=None,
        compact_at_tokens=600,
        target_tokens=400,
        protect_recent_units=0 if level == "prune" else 2,
        summary_provider=summary.provider,
    )
    no_usage = httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"role": "assistant", "content": "final"},
                    "finish_reason": "stop",
                }
            ]
        },
    )
    deps, sent = server(
        calls("read"),
        httpx.Response(503, text="retry"),
        no_usage,
        tools=ToolSet([FunctionTool(read)]),
        mailbox=box,
        context_injectors=[inject],
        compactor=compactor,
    )
    events = []
    final = await invoke(
        deps, streaming=False, llm_retry=RetryPolicy(2), events=events
    ).run()
    assert output(final).steps == 2 and requests == [0, 1] and sent[1] == sent[2]
    assert len(notes) == int(level == "summarize") and not await box.has_pending()
    [change] = [e.data for e in events if e.type == "agent.compaction"]
    assert change["level"] == level and len(change["mailbox"]) == 1
    assert final.context["agent_state"].token_anchor is None
    history = final.context["history"]
    validate_tool_history(history)
    assert "long data" not in str(history) and "keep this" in str(history)
    assert (
        "Omitted tool output" if level == "prune" else "Conversation summary:"
    ) in str(history)


class Count(BaseModel):
    count: int


@pytest.mark.parametrize("bad", ["not-json", "{}"])
async def test_schema_repair_responses_adapter(server, bad):
    contract = OutputContract(Count)
    deps, sent = server(bad, '{"count":42}', responses=True, output_contract=contract)
    final = await invoke(deps, streaming=False).run()
    assert output(final).parsed == Count(count=42)
    assert sent[0]["text"]["format"]["schema"] == contract.schema
    assert final.context["agent_state"].output_repairs == 1
    feedback = final.context["history"][-2].content[0].text
    assert "Traceback" not in feedback and "JSON" in feedback


async def test_schema_repair_exhaustion(server):
    with pytest.raises(ValueError):
        OutputContract(Count, max_repair_attempts=-1)
    deps, sent = server(
        "{}",
        "{}",
        output_contract=OutputContract(Count, max_repair_attempts=1, send_schema=False),
    )
    final = await invoke(deps).run()
    assert (
        final.state.status == "failed"
        and final.errors[0].type == "OutputValidationError"
    )
    assert "count" in final.errors[0].message and len(sent) == 2
    assert all("response_format" not in x for x in sent)


@pytest.mark.parametrize("contract", [None, OutputContract(Count)])
async def test_max_steps_closes_unexecuted_calls_first(server, contract):
    log = []
    box = InMemoryMailbox()

    async def last(body):
        await box.put_text("next turn")
        return calls("work", "work")

    deps, _ = server(
        last,
        max_steps=1,
        tools=ToolSet([record(log, policy=None)]),
        output_contract=contract,
        mailbox=box,
        stop_checker=lambda ctx: pytest.fail("checker must not run"),
    )
    final = await invoke(deps).run()
    assert output(final).stop_reason == "max_steps" and output(final).parsed is None
    assert await box.has_pending() and not log
    errors = results(final)
    assert [x.call_id for x in errors] == ["call-0", "call-1"]
    assert all(
        x.is_error and x.content[0].text == "[Not executed: maximum step limit reached]"
        for x in errors
    )


async def test_checker_feedback_and_tool_stop(server):
    seen = []

    def check(ctx):
        seen.append((ctx.from_tools, ctx.response.model, ctx.step))
        return StopDecision(ctx.from_tools, "finish the todo")

    deps, sent = server(
        "draft",
        calls("work"),
        tools=ToolSet([record([], policy=None)]),
        stop_checker=check,
    )
    final = await invoke(deps).run()
    assert output(final).stop_reason == "stop_checker"
    assert "finish the todo" in str(sent[1]) and seen == [
        (False, "test", 1),
        (True, "test", 2),
    ]
    assert results(final)[0].content[0].text == "ran 1"


async def test_concurrent_ir_with_independent_bindings(server):
    ir = workflow()
    barrier = asyncio.Barrier(2)

    async def reply(body):
        await barrier.wait()
        return body["model"]

    async def run(name):
        box = InMemoryMailbox()
        await box.put_text("for " + name)
        deps, sent = server(reply, mailbox=box)
        deps.model = name
        final = await invoke(deps, ir=ir, value=name).run()
        assert output(final).text == name
        assert "for " + name in str(sent[0])
        return final.context["history"]

    async with asyncio.timeout(5):
        one, two = await asyncio.gather(run("alpha"), run("beta"))
    assert "alpha" not in str(two) and "beta" not in str(one)


async def test_parent_agents_share_history_and_forward_approval(server):
    first, _ = server(calls("work"), "draft", tools=ToolSet([record([])]))
    second, sent = server("reviewed")

    def child(key):
        return SubWorkflow(
            key,
            build_agent_workflow(
                deps_key=key,
                state_key=key + "_state",
                history_key="shared",
                user_events=True,
            ),
        )

    parent = Workflow(
        "parent",
        (child("writer"), child("reviewer")),
        (Edge("handoff", "writer", "reviewer"),),
    )
    events = []
    inv = Invocation(
        WorkflowCompiler().compile(parent),
        input="write",
        bindings={"writer": first, "reviewer": second},
        user_event_handler=events.append,
    )
    parked = await inv.run()
    assert parked.state.status == "suspended", parked.errors
    [sid] = parked.state.suspensions
    assert any(
        e.type == "agent.approval.requested" and e.data["suspension_id"] == sid
        for e in events
    )
    final = await inv.resume({sid: {"approved": True}})
    assert final.state.status == "completed", final.errors
    assert [e.data.text for e in events if e.type == "agent.completed"] == [
        "draft",
        "reviewed",
    ]
    assert any(e.type == "agent.response.delta" for e in events)
    assert "draft" in str(sent[0]) and "ran 1" in str(sent[0])
    assert (
        final.context["writer_state"].step == 2
        and final.context["reviewer_state"].step == 1
    )
    history, _ = extract_agent_history(
        final.context, history_key="shared", state_key="reviewer_state"
    )
    validate_tool_history(history)
    assert history[-1].content[0].text == "reviewed"


async def test_nested_agent_tool_bindings_are_isolated(server):
    observations = []

    def observe(ctx):
        observations.append(set(RuntimeAPI.current().bindings))

    inner, _ = server("child result", context_injectors=[observe])
    ir = workflow()

    async def delegate(value: int) -> str:
        observations.append(set(RuntimeAPI.current().bindings))
        child = Invocation(ir, input=str(value), bindings={"agent": inner, "child": 1})
        done = await child.run()
        observations.append(set(RuntimeAPI.current().bindings))
        return output(done).text

    deps, _ = server(
        calls("delegate"), "parent result", tools=ToolSet([FunctionTool(delegate)])
    )
    final = await Invocation(
        ir, input="start", bindings={"agent": deps, "outer": 1}
    ).run()
    assert output(final).text == "parent result"
    assert results(final)[0].content[0].text == "child result"
    assert observations == [{"agent", "outer"}, {"agent", "child"}, {"agent", "outer"}]


async def test_retries_keep_advertised_definition(server):
    tool = record([])

    async def update(body):
        tool.definition.description = "changed after first request"
        return httpx.Response(503, text="busy")

    deps, sent = server(update, "done", tools=ToolSet([tool]))
    final = await invoke(deps, streaming=False, llm_retry=RetryPolicy(2)).run()
    assert output(final).text == "done"
    assert sent[0] == sent[1]


async def test_map_runs_concurrently_but_commits_in_call_order(server):
    ready = asyncio.Event()

    async def slow(value: int) -> str:
        await ready.wait()
        return "first"

    async def fast(value: int) -> str:
        ready.set()
        return "second"

    deps, _ = server(
        calls("slow", "fast"),
        "done",
        tools=ToolSet([FunctionTool(slow), FunctionTool(fast)]),
    )
    async with asyncio.timeout(5):
        final = await invoke(deps, tool_max_concurrency=2).run()
    assert [item.content[0].text for item in results(final)] == ["first", "second"]


@pytest.mark.parametrize("step", ["llm", "tool"])
async def test_timeout_at_configured_node(server, step):

    async def stalled(value: int) -> str:
        await asyncio.Event().wait()
        return "unused"

    deps, _ = server(
        stalled if step == "llm" else calls("stalled"),
        tools=ToolSet([FunctionTool(stalled)]),
    )
    async with asyncio.timeout(5):
        final = await invoke(deps, **{step + "_timeout": TimeoutPolicy(0.05)}).run()
    assert final.state.status == "failed"
    assert final.errors[0].node_id == ("llm_call" if step == "llm" else "tools_execute")
    assert final.errors[0].type == "UnitTimeoutError"


async def test_resume_rechecks_rebound_policy_context(server):
    log = []

    def check(ctx):
        if ctx.context["phase"] == "restored":
            raise ValueError("policy unavailable")
        return ask(ctx)

    original, _ = server(
        calls("work"),
        tools=ToolSet([record(log, policy=check)]),
        tool_policy_context={"phase": "before"},
    )
    ir = workflow()
    inv = invoke(original, ir=ir)
    boundary = await inv.run()
    [sid] = boundary.state.suspensions
    checkpoint = inv.checkpoint()
    inv.unload()
    rebound = replace(original, tool_policy_context={"phase": "restored"})
    final = await Invocation.from_checkpoint(
        ir, checkpoint, bindings={"agent": rebound}
    ).resume({sid: {"approved": True}})
    assert not log and final.state.status == "failed"
    assert (
        final.errors[0].type == "ValueError"
        and final.errors[0].message == "policy unavailable"
    )


_PUBLIC_AGENT_MODELS = tuple(
    obj
    for module in (agent_models, agent_tools, agent_context, agent_orchestration)
    for name in module.__all__
    if isinstance(obj := getattr(module, name), type) and issubclass(obj, Model)
)


def _roundtrip_checkpoint(value):
    cls = type(value)
    assert not cls.__name__.startswith("_"), f"Private class in checkpoint: {cls!r}"
    if cls is dict:
        return {
            _roundtrip_checkpoint(key): _roundtrip_checkpoint(item)
            for key, item in value.items()
        }
    if cls in (list, tuple, set, frozenset):
        return cls(_roundtrip_checkpoint(item) for item in value)
    if cls in (str, int, float, bool, type(None)):
        return value
    if cls in (LoopIteration, ErrorInfo):
        return value
    assert not is_dataclass(value), f"Non-Model dataclass in checkpoint: {cls!r}"
    assert cls in _PUBLIC_AGENT_MODELS, f"Unexported model in checkpoint: {cls!r}"
    restored = cls.model_validate_json(value.model_dump_json())
    assert restored == value
    return restored


async def _pause_during(inv, entered: asyncio.Event, release: asyncio.Event, task):
    await entered.wait()
    pause_task = asyncio.create_task(inv.pause())
    await asyncio.sleep(0.01)
    release.set()
    parked = await task
    await pause_task
    assert parked.state.status == "paused", parked.errors
    return parked


async def test_checkpoints_contain_only_native_containers_and_public_models(server):
    prep_in, prep_out = asyncio.Event(), asyncio.Event()
    eval_in, eval_out = asyncio.Event(), asyncio.Event()
    llm_in, llm_out = asyncio.Event(), asyncio.Event()
    retry_failed = asyncio.Event()
    box = InMemoryMailbox()
    await box.put_text("steer-note")
    summary_deps, _ = server("summary-1", "summary-2")
    compactor = DefaultContextCompactor(
        context_window=None,
        compact_at_tokens=20,
        target_tokens=10,
        summary_provider=summary_deps.provider,
    )
    armed = {"prepare": True, "eval": False}

    async def gate_prepare(ctx):
        if armed["prepare"]:
            armed["prepare"] = False
            prep_in.set()
            await prep_out.wait()
        return InjectionResult("ephemeral")

    async def gate_eval(ctx):
        if armed["eval"]:
            armed["eval"] = False
            eval_in.set()
            await eval_out.wait()
        return StopDecision(not ctx.from_tools)

    async def first_503(body):
        retry_failed.set()
        return httpx.Response(503, text="busy")

    async def gated_final(body):
        llm_in.set()
        await llm_out.wait()
        return "final-answer"

    log = []
    tools = ToolSet(
        [record(log, "allowed", None), record(log, "blocked", deny), record(log)]
    )
    deps, _ = server(
        first_503,
        calls("allowed", "blocked", "work"),
        gated_final,
        tools=tools,
        mailbox=box,
        compactor=compactor,
        context_injectors=[gate_prepare],
        stop_checker=gate_eval,
    )
    ir = workflow(
        streaming=False,
        llm_retry=RetryPolicy(max_attempts=2, backoff_seconds=0.35),
        user_events=True,
    )
    prior = [
        LLMMessage(role="user", content=[TextContent(text="old " * 40)]),
        LLMMessage(role="assistant", content=[TextContent(text="reply " * 40)]),
    ]
    events = []

    # 1. created boundary
    inv = invoke(
        deps,
        ir=ir,
        value=[TextContent(text="start-task")],
        context=agent_initial_context(history=prior),
        events=events,
    )
    created_cp = _roundtrip_checkpoint(inv.checkpoint())
    assert created_cp["status"] == "created"
    inv.unload()

    # 2. paused boundary between prepare_request (with mailbox + compaction) and llm_call
    inv = Invocation.from_checkpoint(
        ir, created_cp, bindings={"agent": deps}, user_event_handler=events.append
    )
    run_task = asyncio.create_task(inv.run())
    await _pause_during(inv, prep_in, prep_out, run_task)
    paused_prep_cp = _roundtrip_checkpoint(inv.checkpoint())
    assert paused_prep_cp["status"] == "paused" and paused_prep_cp["outputs"]
    inv.unload()

    # 3. paused boundary during llm_call retry backoff
    inv = Invocation.from_checkpoint(
        ir, paused_prep_cp, bindings={"agent": deps}, user_event_handler=events.append
    )
    run_task = asyncio.create_task(inv.run())
    await retry_failed.wait()
    await asyncio.sleep(0.02)
    paused_retry = await inv.pause()
    await run_task
    assert paused_retry.state.status == "paused", paused_retry.errors
    retry_cp = _roundtrip_checkpoint(inv.checkpoint())
    assert retry_cp["retries"] and retry_cp["executions"]
    inv.unload()

    # 4. suspended boundary inside tools_execute
    inv = Invocation.from_checkpoint(
        ir, retry_cp, bindings={"agent": deps}, user_event_handler=events.append
    )
    suspended = await inv.run()
    assert suspended.state.status == "suspended", suspended.errors
    [sid] = suspended.state.suspensions
    suspended_cp = _roundtrip_checkpoint(inv.checkpoint())
    assert suspended_cp["waiting"] and suspended_cp["executions"]
    inv.unload()

    # 5. paused boundary right after evaluate_completion (before back-edge prepare_request)
    armed["eval"] = True
    inv = Invocation.from_checkpoint(
        ir, suspended_cp, bindings={"agent": deps}, user_event_handler=events.append
    )
    resume_task = asyncio.create_task(
        inv.resume({sid: ToolApprovalResponse(approved=True)})
    )
    await _pause_during(inv, eval_in, eval_out, resume_task)
    eval_cp = _roundtrip_checkpoint(inv.checkpoint())
    assert eval_cp["status"] == "paused" and eval_cp["outputs"]
    inv.unload()

    # 6. paused boundary right after llm_call (before evaluate_completion -> finish)
    inv = Invocation.from_checkpoint(
        ir, eval_cp, bindings={"agent": deps}, user_event_handler=events.append
    )
    run_task = asyncio.create_task(inv.run())
    await _pause_during(inv, llm_in, llm_out, run_task)
    llm_cp = _roundtrip_checkpoint(inv.checkpoint())
    assert llm_cp["status"] == "paused" and llm_cp["outputs"]
    inv.unload()

    # 7. paused boundary right after evaluate_completion (before finish)
    eval_in, eval_out = asyncio.Event(), asyncio.Event()
    armed["eval"] = True
    inv = Invocation.from_checkpoint(
        ir, llm_cp, bindings={"agent": deps}, user_event_handler=events.append
    )
    run_task = asyncio.create_task(inv.run())
    await _pause_during(inv, eval_in, eval_out, run_task)
    finish_cp = _roundtrip_checkpoint(inv.checkpoint())
    assert finish_cp["status"] == "paused" and finish_cp["outputs"]
    inv.unload()

    inv = Invocation.from_checkpoint(
        ir, finish_cp, bindings={"agent": deps}, user_event_handler=events.append
    )
    done = await inv.run()
    assert output(done).text == "final-answer"
    assert log == ["allowed", "work"]
    assert any(e.type == "agent.compaction" for e in events)
    assert any(e.type == "agent.completed" for e in events)


async def test_responses_interleaved_reasoning_and_tool_calls_across_turns(server):
    interleaved = httpx.Response(
        200,
        json={
            "status": "completed",
            "model": "test",
            "output": [
                {
                    "id": "rs_1",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "step 1"}],
                },
                {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "first",
                    "arguments": '{"value":1}',
                },
                {
                    "id": "rs_2",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "step 2"}],
                },
                {
                    "id": "fc_2",
                    "type": "function_call",
                    "call_id": "c2",
                    "name": "second",
                    "arguments": '{"value":2}',
                },
            ],
        },
    )
    log = []
    tools = ToolSet([record(log, "first", None), record(log, "second", None)])
    compactor = DefaultContextCompactor(
        context_window=None, compact_at_tokens=5000, target_tokens=2000
    )
    deps, sent = server(
        interleaved,
        "turn-1-done",
        "turn-2-done",
        responses=True,
        tools=tools,
        compactor=compactor,
    )
    ir = workflow(streaming=False)
    first = await invoke(deps, ir=ir, value="run both").run()
    assert output(first).text == "turn-1-done" and log == ["first", "second"]
    history, usage = extract_agent_history(first.context)
    validate_tool_history(history)

    second = await invoke(
        deps,
        ir=ir,
        value="follow up",
        context=agent_initial_context(
            history=history,
            last_usage=usage,
            token_anchor=first.context["agent_state"].token_anchor,
        ),
    ).run()
    assert output(second).text == "turn-2-done" and len(sent) == 3
    validate_tool_history(second.context["history"])


async def test_isolated_subworkflow_agents_reject_unbridged_handoff(server):
    writer, _ = server("draft-plan", "draft-plan-2", "draft-plan-3")
    reviewer, reviewer_sent = server("approved-plan")

    def isolated_pair():
        return (
            SubWorkflow(
                "writer",
                build_agent_workflow(
                    deps_key="writer",
                    history_key="writer_history",
                    state_key="writer_state",
                    streaming=False,
                ),
            ),
            SubWorkflow(
                "reviewer",
                build_agent_workflow(
                    deps_key="reviewer",
                    history_key="reviewer_history",
                    state_key="reviewer_state",
                    streaming=False,
                ),
            ),
        )

    direct = WorkflowCompiler().compile(
        Workflow("direct", isolated_pair(), (Edge("handoff", "writer", "reviewer"),))
    )
    for initial_ctx in (
        None,
        agent_initial_context(
            history=[LLMMessage(role="user", content=[TextContent(text="stale")])],
            history_key="reviewer_history",
            state_key="reviewer_state",
        ),
    ):
        failed = await Invocation(
            direct,
            input="design",
            context=initial_ctx,
            bindings={"writer": writer, "reviewer": reviewer},
        ).run()
        assert failed.state.status == "failed"
        assert failed.errors[0].type == "TypeError"
        assert "reviewer_history" in failed.errors[0].message
        assert not reviewer_sent

    w_sub, r_sub = isolated_pair()
    bridge = Node("bridge", Operator("bridge", lambda out: out.text))
    bridged = WorkflowCompiler().compile(
        Workflow(
            "bridged",
            (w_sub, bridge, r_sub),
            (
                Edge("to_bridge", "writer", "bridge"),
                Edge("to_reviewer", "bridge", "reviewer"),
            ),
        )
    )
    done = await Invocation(
        bridged,
        input="design",
        bindings={"writer": writer, "reviewer": reviewer},
    ).run()
    assert done.state.status == "completed", done.errors
    [final_out] = done.outputs.values()
    assert final_out.text == "approved-plan"
    assert len(reviewer_sent) == 1
    assert "draft-plan-3" in str(reviewer_sent[0])

    # Shared history_key handoff also succeeds when upstream closed trailing tool calls at max_steps.
    capped_writer, _ = server(
        calls("work"), max_steps=1, tools=ToolSet([record([], policy=None)])
    )
    shared_reviewer, shared_sent = server("recovered-from-shared")
    shared_flow = WorkflowCompiler().compile(
        Workflow(
            "shared_max_steps",
            (
                SubWorkflow(
                    "writer",
                    build_agent_workflow(
                        deps_key="writer",
                        history_key="shared",
                        state_key="writer_state",
                        streaming=False,
                    ),
                ),
                SubWorkflow(
                    "reviewer",
                    build_agent_workflow(
                        deps_key="reviewer",
                        history_key="shared",
                        state_key="reviewer_state",
                        streaming=False,
                    ),
                ),
            ),
            (Edge("handoff", "writer", "reviewer"),),
        )
    )
    shared_done = await Invocation(
        shared_flow,
        input="try-tool",
        bindings={"writer": capped_writer, "reviewer": shared_reviewer},
    ).run()
    assert shared_done.state.status == "completed", shared_done.errors
    assert len(shared_sent) == 1
    assert "maximum step limit reached" in str(shared_sent[0])
