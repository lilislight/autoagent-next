"""Core package for AutoAgent."""

from .compiler import WorkflowCompiler, WorkflowIR
from .contract import OperatorContract, ValueContract
from .errors import (
    AutoAgentError,
    ContractError,
    ErrorInfo,
    LoopControlError,
    UnitTimeoutError,
    WorkflowCompileError,
    WorkflowNoOutput,
    WorkflowStalled,
)
from .operator import Operator
from .runtime import InvocationResult, Runtime
from .values import JsonValue, deserialize_value, serialize_value
from .workflow import (
    Aggregation,
    AggregationContext,
    Condition,
    ConditionContext,
    Edge,
    FailurePolicy,
    InputMapping,
    InputMappingContext,
    InvocationContext,
    Map,
    Node,
    OutputBinding,
    OutputBindingContext,
    RetryPolicy,
    Stream,
    StreamContext,
    StreamReducer,
    TimeoutPolicy,
    Workflow,
)

__version__ = "0.1.0"

__all__ = [
    "Aggregation",
    "AggregationContext",
    "AutoAgentError",
    "Condition",
    "ConditionContext",
    "ContractError",
    "Edge",
    "ErrorInfo",
    "FailurePolicy",
    "InputMapping",
    "InputMappingContext",
    "InvocationContext",
    "InvocationResult",
    "JsonValue",
    "LoopControlError",
    "Map",
    "Node",
    "Operator",
    "OperatorContract",
    "OutputBinding",
    "OutputBindingContext",
    "RetryPolicy",
    "Runtime",
    "Stream",
    "StreamContext",
    "StreamReducer",
    "TimeoutPolicy",
    "UnitTimeoutError",
    "ValueContract",
    "Workflow",
    "WorkflowCompileError",
    "WorkflowCompiler",
    "WorkflowIR",
    "WorkflowNoOutput",
    "WorkflowStalled",
    "__version__",
    "deserialize_value",
    "serialize_value",
]
