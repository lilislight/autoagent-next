"""Six-node Agent loop. Only operators access live invocation bindings."""

import json
from collections.abc import AsyncIterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
from inspect import isawaitable
from math import ceil
from typing import Any, Literal

from pydantic import ValidationError

from autoagent.agent.context import (
    CompactionContext,
    CompactionResult,
    InjectionContext,
    MailboxMessage,
    TokenAnchor,
    estimate_item_tokens,
    format_mailbox_message,
    repair_dangling_tool_calls,
    request_fingerprint,
    run_context_injectors,
)
from autoagent.agent.models import (
    AudioContent,
    ImageContent,
    LLMItem,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    LLMStreamCompleted,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
    VideoContent,
)
from autoagent.agent.orchestration import events
from autoagent.agent.orchestration.models import (
    AgentDeps,
    AgentOutput,
    AgentState,
    OutputValidationError,
    PendingToolApproval,
    StopCheckContext,
    ToolApprovalRequest,
    ToolApprovalResponse,
)
from autoagent.agent.skills import render_skill_catalog
from autoagent.agent.tools import evaluate_tool_policy
from autoagent.core import (
    ConditionContext,
    ContextPatch,
    Edge,
    InputMappingContext,
    Map,
    Node,
    Operator,
    OutputBindingContext,
    RetryPolicy,
    RuntimeAPI,
    Stream,
    StreamContext,
    Suspension,
    TimeoutPolicy,
    Workflow,
)


@dataclass
class _Start:
    history: list[LLMItem]
    items: list[LLMItem]
    state: AgentState


@dataclass
class _Prepared:
    request: LLMRequest
    fingerprint: str
    ephemeral_tokens: int
    max_steps: int
    history: list[LLMItem] | None
    mailbox: list[MailboxMessage]
    compaction: CompactionResult | None


@dataclass
class _Reply:
    response: LLMResponse
    fingerprint: str
    ephemeral_tokens: int

    @property
    def tool_calls(self) -> list[LLMToolCall]:
        return self.response.tool_calls


class _AwaitingTools(AgentState):
    """Carry the authoritative response across the Map and approval checkpoints."""

    response: LLMResponse


@dataclass
class _Completion:
    response: LLMResponse
    steps: int
    reason: Literal["completed", "max_steps", "stop_checker"] | None = None
    parsed: Any = None
    feedback: list[LLMItem] = field(default_factory=list)
    repair: bool = False

    @property
    def should_stop(self) -> bool:
        return self.reason is not None


def _user(text: str) -> LLMMessage:
    return LLMMessage(role="user", content=[TextContent(text=text)])


def _error(call: LLMToolCall, text: str) -> LLMToolResult:
    return LLMToolResult(
        call_id=call.call_id,
        name=call.name,
        is_error=True,
        content=[TextContent(text=text)],
    )


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _definition_hash(definition: LLMToolDefinition) -> str:
    return sha256(_json(definition.model_dump(mode="json")).encode("utf-8")).hexdigest()


async def _execute(
    deps: AgentDeps, call: LLMToolCall, approved_hash: str | None = None
) -> LLMToolResult | Suspension:
    tool = deps.tools.get(call.name) if deps.tools is not None else None
    if tool is None:
        return _error(call, f"Unknown tool: {call.name}")
    if approved_hash is not None and _definition_hash(tool.definition) != approved_hash:
        return _error(
            call, "Tool definition changed after approval; authorization invalidated."
        )
    if tool.policies or getattr(tool, "default_policy", None) is not None:
        try:
            args = tool.parse_arguments(call)
        except Exception as exc:  # noqa: BLE001 - only model argument parsing is recoverable
            return _error(call, f"Invalid tool arguments: {exc}")
        decision = await evaluate_tool_policy(
            tool, call, context=deps.tool_policy_context, parsed_args=args
        )
        if decision.action == "deny":
            return _error(call, decision.reason or "Tool execution denied by policy.")
        if decision.action == "ask" and approved_hash is None:
            return RuntimeAPI.current().suspend(
                request=ToolApprovalRequest(call=call, decision=decision),
                output=PendingToolApproval(
                    call=call, definition_hash=_definition_hash(tool.definition)
                ),
                continuation="after_approval",
            )
    return await tool.ainvoke(call)


def _instructions(*parts: str | None) -> str | None:
    return "\n\n".join(part for part in parts if part) or None


async def _prepare(
    deps: AgentDeps,
    context: Mapping[str, Any],
    history: list[LLMItem],
    state: AgentState,
) -> _Prepared:
    mailbox = deps.mailbox
    peeked = await mailbox.peek() if mailbox is not None else []
    candidate = [*history, *(format_mailbox_message(msg) for msg in peeked)]
    base = _instructions(
        deps.instructions, render_skill_catalog(deps.skills) if deps.skills else None
    )
    # Keep the fingerprint and request aligned across awaits and model retries.
    tools = deepcopy(deps.tools.definitions) if deps.tools is not None else []
    contract = deps.output_contract
    schema = (
        deepcopy(contract.schema)
        if contract is not None and contract.send_schema
        else None
    )
    model = deps.model
    fingerprint = request_fingerprint(
        model=model, instructions=base, tools=tools, output_schema=schema
    )
    fixed = len(base or "")
    if tools:
        fixed += len(_json([tool.model_dump(mode="json") for tool in tools]))
    if schema is not None:
        fixed += len(_json(schema))
    injected = await run_context_injectors(
        deps.context_injectors, InjectionContext(candidate, state.step, context)
    )
    ephemeral = ceil(len(injected.instructions or "") / 4) + estimate_item_tokens(
        injected.items
    )
    compaction = None
    if deps.compactor is not None:
        result = await deps.compactor.compact(
            CompactionContext(
                history=candidate,
                model=model,
                provider=deps.provider,
                token_anchor=state.token_anchor,
                request_fingerprint=fingerprint,
                fixed_overhead_tokens=ceil(fixed / 4),
                ephemeral_tokens=ephemeral,
                protected_tail_items=len(peeked),
            )
        )
        if result.compacted:
            candidate = result.history
            compaction = result
    request = LLMRequest(
        model=model,
        input=[*candidate, *injected.items],
        instructions=_instructions(base, injected.instructions),
        tools=tools,
        output_schema=schema,
        provider_options=dict(deps.provider_options),
    )
    prepared = _Prepared(
        request,
        fingerprint,
        ephemeral,
        deps.max_steps,
        candidate if peeked or compaction else None,
        peeked,
        compaction,
    )
    if peeked:
        await mailbox.drain(limit=len(peeked))
    return prepared


class _Reducer:
    def initial(self, ctx: StreamContext) -> None:
        return None

    def add(
        self, ctx: StreamContext, state: LLMResponse | None, chunk: LLMStreamChunk
    ) -> LLMResponse | None:
        return chunk.response if isinstance(chunk, LLMStreamCompleted) else state

    def finish(self, ctx: StreamContext, state: LLMResponse | None) -> _Reply:
        if state is None:
            raise ValueError("Model stream ended without LLMStreamCompleted")
        return _Reply(state, ctx.input.fingerprint, ctx.input.ephemeral_tokens)


async def _evaluate(
    deps: AgentDeps, ctx: StopCheckContext, state: AgentState
) -> _Completion:
    response = ctx.response
    if state.step >= deps.max_steps:
        terminal = _Completion(response, state.step, "max_steps")
        if not ctx.from_tools:
            terminal.feedback = [
                _error(call, "[Not executed: maximum step limit reached]")
                for call in response.tool_calls
            ]
        return terminal
    if deps.mailbox is not None and await deps.mailbox.has_pending():
        return _Completion(response, state.step)
    contract = deps.output_contract
    if not ctx.from_tools and contract is not None:
        try:
            ctx.parsed = response.parse(contract.target_type)
        except ValidationError as exc:
            errors = "\n".join(
                f"{'.'.join(map(str, e['loc'])) or 'output'}: {e['msg']}"
                for e in exc.errors(include_input=False, include_url=False)
            )
            if state.output_repairs >= contract.max_repair_attempts:
                raise OutputValidationError(
                    errors, raw_text=response.text, attempts=state.output_repairs + 1
                ) from exc
            return _Completion(
                response,
                state.step,
                feedback=[_user("Please correct the JSON output:\n" + errors)],
                repair=True,
            )
    if deps.stop_checker is not None:
        decision = deps.stop_checker(ctx)
        if isawaitable(decision):
            decision = await decision
        if not decision.allow_stop:
            feedback = decision.feedback or []
            return _Completion(
                response,
                state.step,
                feedback=[_user(feedback)] if isinstance(feedback, str) else feedback,
            )
        if ctx.from_tools:
            return _Completion(response, state.step, "stop_checker")
    if ctx.from_tools:
        return _Completion(response, state.step)
    return _Completion(response, state.step, "completed", ctx.parsed)


def _finish(done: _Completion) -> AgentOutput:
    return AgentOutput(
        response=done.response,
        text=done.response.text,
        parsed=done.parsed,
        steps=done.steps,
        stop_reason=done.reason,
    )


def build_agent_workflow(
    *,
    workflow_id: str = "agent",
    version: str = "1",
    deps_key: str = "agent",
    history_key: str = "history",
    state_key: str = "agent_state",
    defaults: AgentDeps | None = None,
    streaming: bool = True,
    tool_max_concurrency: int = 8,
    llm_retry: RetryPolicy | None = None,
    llm_timeout: TimeoutPolicy | None = None,
    tool_timeout: TimeoutPolicy | None = None,
    user_events: bool = False,
) -> Workflow:
    """Build a reusable graph with a single completion gate and back edge."""

    def dependencies() -> AgentDeps:
        deps = RuntimeAPI.current().bindings.get(deps_key, defaults)
        if deps is None:
            raise RuntimeError(
                f"Missing AgentDeps binding for {deps_key!r} and no defaults provided"
            )
        return deps

    def start_input(ctx: InputMappingContext) -> tuple[Any, list[LLMItem], AgentState]:
        value = next(iter(ctx.incoming.values()), ctx.invocation_input)
        if ctx.incoming and isinstance(value, AgentOutput):
            # A preceding Agent already committed its output to the shared history.
            value = None
        return (
            value,
            ctx.context.get(history_key, []),
            ctx.context.get(state_key, AgentState()),
        )

    def start(data: tuple[Any, list[LLMItem], AgentState]) -> _Start:
        value, prior, previous = data
        history = repair_dangling_tool_calls(prior)
        items: list[LLMItem] = []
        if isinstance(value, str):
            items = [_user(value)]
        elif isinstance(value, list):
            if value and isinstance(
                value[0], (TextContent, ImageContent, AudioContent, VideoContent)
            ):
                items = [LLMMessage(role="user", content=value)]
            else:
                items = value
        elif value is not None:
            raise TypeError("Expected text, content blocks, history items or None")
        state = AgentState(
            max_steps=dependencies().max_steps,
            last_usage=previous.last_usage,
            token_anchor=previous.token_anchor if len(history) == len(prior) else None,
        )
        return _Start(history, items, state)

    def bind_start(ctx: OutputBindingContext) -> ContextPatch:
        turn = ctx.output
        return ContextPatch(
            set={history_key: [*turn.history, *turn.items], state_key: turn.state}
        )

    async def prepare_request(context: Mapping[str, Any]) -> _Prepared:
        return await _prepare(
            dependencies(), context, context[history_key], context[state_key]
        )

    def bind_prepare(ctx: OutputBindingContext) -> ContextPatch:
        prepared = ctx.output
        state = ctx.context[state_key]
        updates = {"max_steps": prepared.max_steps}
        if prepared.compaction is not None:
            updates["token_anchor"] = None
        patch = {state_key: state.model_copy(update=updates)}
        if prepared.history is not None:
            patch[history_key] = prepared.history
        return ContextPatch(set=patch)

    async def invoke(prepared: _Prepared) -> _Reply:
        response = await dependencies().provider.ainvoke(prepared.request)
        return _Reply(response, prepared.fingerprint, prepared.ephemeral_tokens)

    async def stream(prepared: _Prepared) -> AsyncIterator[LLMStreamChunk]:
        async for chunk in dependencies().provider.astream(prepared.request):
            yield chunk

    def bind_response(ctx: OutputBindingContext) -> ContextPatch:
        reply = ctx.output
        response = reply.response
        history = ctx.context[history_key]
        previous = ctx.context[state_key]
        state = previous.model_copy(update={"step": previous.step + 1})
        if response.usage is not None:
            state.last_usage = response.usage
            if response.usage.input_tokens is not None:
                state.token_anchor = TokenAnchor(
                    fingerprint=reply.fingerprint,
                    input_tokens=response.usage.input_tokens,
                    item_count=len(history),
                    ephemeral_tokens=reply.ephemeral_tokens,
                )
        if reply.tool_calls and state.step < state.max_steps:
            state = _AwaitingTools(**dict(state), response=response)
        return ContextPatch(
            set={history_key: [*history, *response.output], state_key: state}
        )

    def to_tools(ctx: ConditionContext) -> bool:
        state = ctx.context[state_key]
        return bool(ctx.output.tool_calls) and state.step < state.max_steps

    async def execute(call: LLMToolCall) -> LLMToolResult | Suspension:
        return await _execute(dependencies(), call)

    async def after_approval(
        pending: PendingToolApproval, response: ToolApprovalResponse
    ) -> LLMToolResult:
        approval = ToolApprovalResponse.model_validate(response)
        if not approval.approved:
            return _error(
                pending.call, approval.reason or "Tool execution rejected by user."
            )
        return await _execute(dependencies(), pending.call, pending.definition_hash)

    def bind_tools(ctx: OutputBindingContext) -> ContextPatch:
        return ContextPatch(set={history_key: [*ctx.context[history_key], *ctx.output]})

    def completion_input(ctx: InputMappingContext) -> StopCheckContext:
        state = ctx.context[state_key]
        from_tools = "tools_to_evaluate" in ctx.incoming
        response = (
            state.response if from_tools else ctx.incoming["llm_to_evaluate"].response
        )
        return StopCheckContext(
            response,
            None,
            ctx.context[history_key],
            state.step,
            dict(ctx.context),
            from_tools,
        )

    async def evaluate_completion(ctx: StopCheckContext) -> _Completion:
        return await _evaluate(dependencies(), ctx, ctx.context[state_key])

    def bind_completion(ctx: OutputBindingContext) -> ContextPatch:
        done = ctx.output
        state = ctx.context[state_key]
        patch = {}
        if isinstance(state, _AwaitingTools):
            state = AgentState(
                **{name: getattr(state, name) for name in AgentState.model_fields}
            )
            patch[state_key] = state
        if done.repair:
            patch[state_key] = state.model_copy(
                update={"output_repairs": state.output_repairs + 1}
            )
        if done.feedback:
            patch[history_key] = [*ctx.context[history_key], *done.feedback]
        return ContextPatch(set=patch)

    nodes = (
        Node(
            "start",
            Operator("start", start),
            input_mapping=start_input,
            output_binding=bind_start,
            user_events=events.START if user_events else None,
        ),
        Node(
            "prepare_request",
            Operator("prepare_request", prepare_request),
            input_mapping=lambda ctx: dict(ctx.context),
            output_binding=bind_prepare,
            user_events=events.PREPARE if user_events else None,
        ),
        Node(
            "llm_call",
            Operator("llm_call", stream if streaming else invoke),
            stream=Stream(_Reducer()) if streaming else None,
            retry=llm_retry,
            timeout=llm_timeout,
            output_binding=bind_response,
            user_events=events.LLM if user_events else None,
        ),
        Node(
            "tools_execute",
            Operator(
                "tools_execute",
                execute,
                continuations={"after_approval": after_approval},
            ),
            map=Map(max_concurrency=tool_max_concurrency),
            timeout=tool_timeout,
            input_mapping=lambda ctx: ctx.incoming["llm_to_tools"].tool_calls,
            output_binding=bind_tools,
            user_events=events.TOOLS if user_events else None,
        ),
        Node(
            "evaluate_completion",
            Operator("evaluate_completion", evaluate_completion),
            input_mapping=completion_input,
            output_binding=bind_completion,
        ),
        Node(
            "finish",
            Operator("finish", _finish),
            user_events=events.FINISH if user_events else None,
        ),
    )
    edges = (
        Edge("start_to_prepare", "start", "prepare_request"),
        Edge("prepare_to_llm", "prepare_request", "llm_call"),
        Edge("llm_to_tools", "llm_call", "tools_execute", to_tools),
        Edge(
            "llm_to_evaluate",
            "llm_call",
            "evaluate_completion",
            lambda ctx: not to_tools(ctx),
        ),
        Edge("tools_to_evaluate", "tools_execute", "evaluate_completion"),
        Edge(
            "evaluate_continue",
            "evaluate_completion",
            "prepare_request",
            lambda ctx: not ctx.output.should_stop,
        ),
        Edge(
            "evaluate_finish",
            "evaluate_completion",
            "finish",
            lambda ctx: ctx.output.should_stop,
        ),
    )
    return Workflow(workflow_id, nodes, edges, version=version)
