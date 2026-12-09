"""Operation-aware policy example: custom resolver, independent evaluation, and non-operation remote Tool."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from autoagent.agent.models import (
    LLMToolCall,
    LLMToolDefinition,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.tools import (
    AllCondition,
    FieldCondition,
    FunctionTool,
    ToolOperation,
    ToolPolicy,
    ToolPolicyLike,
    ToolPolicyRule,
    evaluate_tool_policy,
    execute_tool_call,
    prepare_tool_call,
)

COPY_OPERATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["doc.read", "doc.write"]},
        "resource": {"type": "string"},
        "attributes": {
            "type": "object",
            "properties": {
                "zone": {"type": "string", "enum": ["public", "restricted"]}
            },
        },
    },
    "required": ["action", "resource"],
}


class MockDocStore:
    """Simulated resource store that resolves operations using its own zone map."""

    def __init__(self, restricted_prefixes: tuple[str, ...]) -> None:
        self._restricted = restricted_prefixes

    def _zone(self, path: str) -> str:
        return "restricted" if path.startswith(self._restricted) else "public"

    def resolve_copy(self, args: dict[str, Any]) -> tuple[ToolOperation, ToolOperation]:
        src = str(args["source"])
        dst = str(args["destination"])
        return (
            ToolOperation(
                action="doc.read",
                resource=src,
                attributes={"zone": self._zone(src)},
            ),
            ToolOperation(
                action="doc.write",
                resource=dst,
                attributes={"zone": self._zone(dst)},
            ),
        )

    def copy_doc(self, source: str, destination: str) -> str:
        """Copy a document from source to destination."""
        return f"copied {source} -> {destination}"


class FakeRemoteSearchTool:
    """Remote-style Tool without operation_resolver; still evaluated via args/context."""

    def __init__(self, policy: ToolPolicyLike | None = None) -> None:
        self.policy = policy
        self._definition = LLMToolDefinition(
            name="remote_search",
            description="Search a remote index.",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        )

    @property
    def definition(self) -> LLMToolDefinition:
        return self._definition.model_copy(deep=True)

    async def ainvoke(self, call: LLMToolCall) -> LLMToolResult:
        args = json.loads(call.arguments)
        return LLMToolResult(
            call_id=call.call_id,
            name="remote_search",
            content=(TextContent(text=f"hits for {args['query']}"),),
            is_error=False,
        )


async def main() -> None:
    store = MockDocStore(restricted_prefixes=("/secrets/",))
    policy = ToolPolicy(
        default="allow",
        rules=(
            ToolPolicyRule(
                id="deny-restricted-write",
                when=AllCondition(
                    all=(
                        FieldCondition(
                            field="operation.action", op="equals", value="doc.write"
                        ),
                        FieldCondition(
                            field="operation.attributes.zone",
                            op="equals",
                            value="restricted",
                        ),
                    )
                ),
                decision="deny",
                reason="Writing into restricted zone is forbidden.",
            ),
            ToolPolicyRule(
                id="ask-restricted-read",
                when=AllCondition(
                    all=(
                        FieldCondition(
                            field="operation.action", op="equals", value="doc.read"
                        ),
                        FieldCondition(
                            field="operation.attributes.zone",
                            op="equals",
                            value="restricted",
                        ),
                    )
                ),
                decision="ask",
                reason="Reading from restricted zone requires confirmation.",
            ),
        ),
    )

    copy_tool = FunctionTool(
        store.copy_doc,
        policy=policy,
        operation_resolver=store.resolve_copy,
        operation_schema=COPY_OPERATION_SCHEMA,
    )

    # Operation schema stays strictly separate from LLM tool parameters schema.
    assert copy_tool.operation_schema == COPY_OPERATION_SCHEMA
    assert "action" not in copy_tool.definition.parameters["properties"]
    assert "operation" not in copy_tool.definition.parameters["properties"]
    print(
        "[schema-separated] llm_params=",
        list(copy_tool.definition.parameters["properties"]),
    )

    # 1. Reading from /secrets/ and writing to /public/ ->
    #    op1 (doc.read + restricted) => ask, op2 (doc.write + public) => allow.
    #    Because operations are evaluated independently, deny-restricted-write MUST NOT fire!
    call_read_secret = LLMToolCall(
        call_id="c1",
        name="copy_doc",
        arguments='{"source": "/secrets/key.txt", "destination": "/public/out.txt"}',
    )
    dec1 = await evaluate_tool_policy(
        copy_tool, prepare_tool_call(copy_tool, call_read_secret)
    )
    assert dec1.action == "ask"
    print("[independent-ops-ask]", dec1.action, "->", dec1.reason)

    # 2. Reading from /public/ and writing to /secrets/ ->
    #    op1 => allow, op2 (doc.write + restricted) => deny. Combined => deny!
    call_write_secret = LLMToolCall(
        call_id="c2",
        name="copy_doc",
        arguments='{"source": "/public/a.txt", "destination": "/secrets/b.txt"}',
    )
    dec2 = await evaluate_tool_policy(
        copy_tool, prepare_tool_call(copy_tool, call_write_secret)
    )
    assert dec2.action == "deny"
    print("[independent-ops-deny]", dec2.action, "->", dec2.reason)

    # 3. Remote-style Tool without operation_resolver:
    #    - Default preparation validates against definition.parameters JSON Schema first.
    #    - Valid arguments then flow through policy and execution via the same public API.
    remote_policy = ToolPolicy(
        default="allow",
        rules=(
            ToolPolicyRule(
                id="deny-secret-query",
                when=FieldCondition(
                    field="args.query", op="regex", value="password|token", flags="i"
                ),
                decision="deny",
                reason="Sensitive query blocked.",
            ),
        ),
    )
    remote_tool = FakeRemoteSearchTool(policy=remote_policy)

    # 3a. Missing required `query` stops in prepare_tool_call before policy/handler.
    prep_invalid = prepare_tool_call(
        remote_tool,
        LLMToolCall(call_id="c3-bad", name="remote_search", arguments="{}"),
    )
    assert not prep_invalid.is_valid and prep_invalid.error is not None
    print("[remote-schema-invalid]", prep_invalid.error.content[0].text)

    # 3b. Sensitive query denied by policy.
    prep_denied = prepare_tool_call(
        remote_tool,
        LLMToolCall(
            call_id="c3-deny",
            name="remote_search",
            arguments='{"query": "API_TOKEN"}',
        ),
    )
    dec_remote = await evaluate_tool_policy(remote_tool, prep_denied)
    assert dec_remote.action == "deny"
    print("[remote-no-operation-deny]", dec_remote.action, "->", dec_remote.reason)

    # 3c. Allowed remote query executes via execute_tool_call.
    prep_ok = prepare_tool_call(
        remote_tool,
        LLMToolCall(
            call_id="c3-ok",
            name="remote_search",
            arguments='{"query": "release notes"}',
        ),
    )
    dec_remote_ok = await evaluate_tool_policy(remote_tool, prep_ok)
    assert dec_remote_ok.action == "allow"
    res_remote = await execute_tool_call(remote_tool, prep_ok)
    assert not res_remote.is_error
    print("[remote-no-operation-allow]", res_remote.content[0].text)


if __name__ == "__main__":
    asyncio.run(main())
