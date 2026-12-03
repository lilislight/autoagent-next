"""Compiler diagnostics for authored contracts and callable shapes."""

from collections.abc import AsyncIterator
from typing import Any

import pytest

from autoagent.core import (
    Node,
    Operator,
    OperatorContract,
    ValueContract,
    Workflow,
    WorkflowCompileError,
    WorkflowCompiler,
)


def single(operator: Operator, **options: Any) -> Workflow:
    return Workflow("single", (Node("work", operator, **options),), ())


def identity(value: int) -> int:
    return value


def test_missing_annotations_require_explicit_contracts() -> None:
    def unspecified(value):
        return value

    def unspecified_return(value: int):
        return value

    compiler = WorkflowCompiler()
    with pytest.raises(WorkflowCompileError, match="input requires"):
        compiler.compile(single(Operator("untyped", unspecified)))
    with pytest.raises(WorkflowCompileError, match="output requires"):
        compiler.compile(single(Operator("untyped", unspecified_return)))
    contract = OperatorContract(ValueContract(int), ValueContract(int))
    compiler.compile(single(Operator("explicit", unspecified, contract)))

    with pytest.raises(WorkflowCompileError, match="disagrees"):
        compiler.compile(
            single(
                Operator(
                    "wrong",
                    identity,
                    OperatorContract(ValueContract(float), ValueContract(int)),
                )
            )
        )


def test_generator_mode_mismatch_fails_before_invocation() -> None:
    def wrong(value: int) -> AsyncIterator[int]:
        yield value

    with pytest.raises(WorkflowCompileError, match="synchronous|sync stream"):
        WorkflowCompiler().compile(single(Operator("wrong", wrong)))
