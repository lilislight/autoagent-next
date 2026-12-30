"""Runtime dependencies and checkpointable turn data."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import JsonValue, TypeAdapter

from autoagent.agent.context import (
    ContextCompactor,
    ContextInjector,
    Mailbox,
    TokenAnchor,
)
from autoagent.agent.models import LLMItem, LLMResponse, LLMToolCall, LLMUsage, Model
from autoagent.agent.providers import LLMProvider
from autoagent.agent.skills import Skill
from autoagent.agent.tools import ToolDecision, ToolSet


@dataclass
class OutputContract:
    """Structured output validation and automatic repair contract."""

    target_type: Any
    schema: dict[str, JsonValue] | None = None
    send_schema: bool = True
    max_repair_attempts: int = 3

    def __post_init__(self) -> None:
        if self.max_repair_attempts < 0:
            raise ValueError("max_repair_attempts must be nonnegative")
        if self.schema is None:
            self.schema = TypeAdapter(self.target_type).json_schema()


class OutputValidationError(ValueError):
    """Raised when structured output validation fails after exhausting repair attempts."""

    def __init__(
        self,
        message: str,
        *,
        raw_text: str,
        attempts: int,
    ) -> None:
        super().__init__(message)
        self.raw_text = raw_text
        self.attempts = attempts


@dataclass
class StopCheckContext:
    """Read-only context passed to custom completion checkers."""

    response: LLMResponse
    parsed: Any
    history: Sequence[LLMItem]
    step: int
    context: Mapping[str, Any]
    from_tools: bool


@dataclass
class StopDecision:
    allow_stop: bool
    feedback: str | list[LLMItem] | None = None


StopChecker = Callable[
    [StopCheckContext],
    StopDecision | Awaitable[StopDecision],
]


@dataclass
class AgentDeps:
    """Mutable runtime capabilities injected via Core Runtime Bindings."""

    provider: LLMProvider
    model: str
    instructions: str | None = None
    provider_options: dict[str, JsonValue] = field(default_factory=dict)

    tools: ToolSet | None = None
    skills: Sequence[Skill] = ()
    tool_policy_context: Mapping[str, Any] = field(default_factory=dict)

    mailbox: Mailbox | None = None
    context_injectors: Sequence[ContextInjector] = ()
    compactor: ContextCompactor | None = None

    max_steps: int = 20
    output_contract: OutputContract | None = None
    stop_checker: StopChecker | None = None


class ToolApprovalRequest(Model):
    """Suspension request payload emitted when a tool policy returns 'ask'."""

    call: LLMToolCall
    decision: ToolDecision


class ToolApprovalResponse(Model):
    """External response payload used to resume a suspended tool approval."""

    approved: bool
    reason: str | None = None


class PendingToolApproval(Model):
    """Serializable Segment output binding an approval wait to its advertised tool definition."""

    call: LLMToolCall
    definition_hash: str


class AgentState(Model):
    """Internal per-turn loop state persisted in Invocation.context[state_key]."""

    step: int = 0
    max_steps: int = 20
    output_repairs: int = 0
    last_usage: LLMUsage | None = None
    token_anchor: TokenAnchor | None = None
    pending_response: LLMResponse | None = None


class AgentOutput(Model):
    """Final structured output produced by the 'finish' exit node."""

    response: LLMResponse
    text: str
    parsed: Any = None
    steps: int
    stop_reason: Literal["completed", "max_steps", "stop_checker"]


def agent_initial_context(
    *,
    history: Sequence[LLMItem] = (),
    last_usage: LLMUsage | None = None,
    token_anchor: TokenAnchor | None = None,
    history_key: str = "history",
    state_key: str = "agent_state",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Seed a turn without sharing the caller's history list."""
    return {
        **(extra or {}),
        history_key: list(history),
        state_key: AgentState(last_usage=last_usage, token_anchor=token_anchor),
    }


def extract_agent_history(
    context: Mapping[str, Any],
    *,
    history_key: str = "history",
    state_key: str = "agent_state",
) -> tuple[list[LLMItem], LLMUsage | None]:
    """Read working history and the last reported usage at a stable boundary."""
    state = context.get(state_key)
    return list(
        context.get(history_key, ())
    ), state.last_usage if state is not None else None
