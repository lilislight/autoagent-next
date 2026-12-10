"""Unit tests for declarative ToolPolicy, Conditions, combine_decisions, and explain."""

from __future__ import annotations

import itertools
import time
from typing import Any

import pytest
from pydantic import ValidationError

from autoagent.agent.tools import (
    AllCondition,
    FieldCondition,
    NotCondition,
    ToolDecision,
    ToolPolicy,
    ToolPolicyRule,
    combine_decisions,
)


def _cond(
    field: str = "args.value",
    op: str = "equals",
    value: Any = True,
    **options: Any,
) -> dict[str, Any]:
    return {"field": field, "op": op, "value": value, **options}


def _rule(
    when: Any = None,
    decision: str = "ask",
    **options: Any,
) -> dict[str, Any]:
    return {"when": when or _cond(), "decision": decision, **options}


def _facts(
    args: dict[str, Any] | None = None,
    *,
    tool: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    operation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "tool": tool or {"name": "test"},
        "args": args or {},
        "context": context or {},
    }
    if operation is not None:
        result["operation"] = operation
    return result


def test_empty_policy_defaults_and_unmatched_behavior() -> None:
    assert ToolPolicy().evaluate(_facts()).action == "allow"
    assert ToolPolicy(default="deny").evaluate(_facts()).action == "deny"
    assert ToolPolicy(default="ask").evaluate(_facts()).action == "ask"
    assert ToolPolicy(rules=[_rule()]).evaluate(_facts()).action == "allow"  # type: ignore[arg-type]
    # Policy is directly callable.
    policy = ToolPolicy(default="deny")
    assert policy(_facts()).action == "deny"


def test_all_matching_rules_combine_without_default_or_order() -> None:
    for default in ("allow", "ask", "deny"):
        p_allow = ToolPolicy.from_dict(
            {"default": default, "rules": [_rule(decision="allow")]}
        )
        assert p_allow.evaluate(_facts({"value": True})).action == "allow"
        for order in itertools.permutations(("allow", "ask", "deny")):
            policy = ToolPolicy.from_dict(
                {
                    "default": default,
                    "rules": [
                        _rule(decision=item, reason=f"r-{item}") for item in order
                    ],
                }
            )
            dec = policy.evaluate(_facts({"value": True}))
            assert dec.action == "deny"
            assert dec.reason == "r-deny"

    p_ask = ToolPolicy.from_dict(
        {"rules": [_rule(decision="allow"), _rule(decision="ask", reason="confirm")]}
    )
    dec = p_ask.evaluate(_facts({"value": True}))
    assert dec == ToolDecision(action="ask", reason="confirm")


def test_combine_decisions_precedence_and_reason_dedup() -> None:
    assert combine_decisions([]) == ToolDecision(action="allow")
    assert combine_decisions(
        [
            ToolDecision(action="allow", reason="ok"),
            ToolDecision(action="ask", reason="check"),
            ToolDecision(action="ask", reason="check"),
            ToolDecision(action="ask", reason="second"),
        ]
    ) == ToolDecision(action="ask", reason="check; second")
    assert combine_decisions(
        [
            ToolDecision(action="ask", reason="check"),
            ToolDecision(action="deny", reason="blocked"),
            ToolDecision(action="deny", reason="blocked"),
        ]
    ) == ToolDecision(action="deny", reason="blocked")


def test_nested_boolean_conditions_and_strict_json_types() -> None:
    policy = ToolPolicy.from_dict(
        {
            "rules": [
                _rule(
                    {
                        "all": [
                            {"any": [_cond(value=True), _cond(value="yes")]},
                            {"not": _cond("args.exempt", value=True)},
                        ]
                    }
                )
            ]
        }
    )
    for value, expected in (
        (True, "ask"),
        ("yes", "ask"),
        (1, "allow"),
        ("true", "allow"),
    ):
        assert policy.evaluate(_facts({"value": value})).action == expected
    assert policy.evaluate(_facts({"value": True, "exempt": True})).action == "allow"

    typed = ToolPolicy(
        rules=(
            ToolPolicyRule(
                when=AllCondition(
                    all=(FieldCondition(field="args.value", op="equals", value=True),)
                ),
                decision="ask",
            ),
        )
    )
    assert typed.evaluate(_facts({"value": True})).action == "ask"


def test_missing_fields_and_explicit_null_are_distinct() -> None:
    for op, value in (
        ("equals", None),
        ("not_equals", "x"),
        ("in", [None]),
        ("not_in", ["x"]),
    ):
        policy = ToolPolicy.from_dict({"rules": [_rule(_cond(op=op, value=value))]})
        assert policy.evaluate(_facts()).action == "allow"

    null_eq = ToolPolicy.from_dict({"rules": [_rule(_cond(value=None))]})
    assert null_eq.evaluate(_facts({"value": None})).action == "ask"

    for exists, args, expected in (
        (False, {}, "ask"),
        (True, {}, "allow"),
        (True, {"value": None}, "ask"),
    ):
        policy = ToolPolicy.from_dict(
            {"rules": [_rule(_cond(op="exists", value=exists))]}
        )
        assert policy.evaluate(_facts(args)).action == expected


def test_field_paths_quoted_keys_indexes_and_flexible_roots() -> None:
    policy = ToolPolicy.from_dict(
        {"rules": [_rule(_cond('args.headers["X.Key"][0]["a\\"b"]', value="found"))]}
    )
    assert (
        policy.evaluate(_facts({"headers": {"X.Key": [{'a"b': "found"}]}})).action
        == "ask"
    )

    # Phase 3 does NOT hardcode V2 root/context whitelists: tool/context/custom roots all work.
    custom_policy = ToolPolicy.from_dict(
        {
            "rules": [
                _rule(
                    {
                        "all": [
                            _cond("tool.name", value="deploy"),
                            _cond("context.role", value="operator"),
                            _cond("custom_root.tier", value=2),
                        ]
                    },
                    decision="deny",
                )
            ]
        }
    )
    assert (
        custom_policy.evaluate(
            {
                "tool": {"name": "deploy"},
                "args": {},
                "context": {"role": "operator"},
                "custom_root": {"tier": 2},
            }
        ).action
        == "deny"
    )

    for bad_path in (
        "args.path.resolve()",
        "args..path",
        "args[-1]",
        "args[01]",
        "args.[0]",
        "args.",
        "",
    ):
        with pytest.raises(ValidationError):
            ToolPolicy.from_dict({"rules": [_rule(_cond(bad_path))]})


@pytest.mark.parametrize(
    ("op", "expected", "actual", "matches"),
    [
        ("prefix", ["status"], ["status", "--short"], True),
        ("prefix", ["status"], '["status"]', False),
        ("prefix", ["a", "b"], ["a"], False),
        ("suffix", ["--short"], ["status", "--short"], True),
        ("suffix", [], ["status"], True),
        ("suffix", ["a", "b"], ["b"], False),
        ("contains", "--force", ["push", "--force"], True),
        ("contains", True, [1], False),
        ("prefix", "src/", "src/a", True),
        ("suffix", ".py", "a.py", True),
        ("contains", "main", "domain", True),
        ("in", ["a", "b"], "b", True),
        ("not_in", ["a"], "b", True),
        ("lt", 3, 2, True),
        ("lte", 2, 2, True),
        ("gt", 1, 2, True),
        ("gte", 2, 2, True),
        ("gt", 0, True, False),
        ("equals", {"a": 1, "b": 2}, {"b": 2, "a": 1}, True),
    ],
)
def test_operators_preserve_json_types(
    op: str, expected: Any, actual: Any, matches: bool
) -> None:
    policy = ToolPolicy.from_dict({"rules": [_rule(_cond(op=op, value=expected))]})
    assert policy.evaluate(_facts({"value": actual})).action == (
        "ask" if matches else "allow"
    )


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("*.py", "a.py", True),
        ("*.py", "src/a.py", False),
        ("**/.env", ".env", True),
        ("**/.env", "a/b/.env", True),
        ("src/**", "src/a/b", True),
        ("src/?.py", "src/a.py", True),
        ("*.py", "x.py\nother", False),
    ],
)
def test_glob_respects_directory_boundaries(
    pattern: str, path: str, expected: bool
) -> None:
    policy = ToolPolicy.from_dict({"rules": [_rule(_cond(op="glob", value=pattern))]})
    assert policy.evaluate(_facts({"value": path})).action == (
        "ask" if expected else "allow"
    )


def test_regex_flags_and_real_timeout_never_allows() -> None:
    policy = ToolPolicy.from_dict(
        {"rules": [_rule(_cond(op="regex", value="secret", flags="i"))]}
    )
    assert policy.evaluate(_facts({"value": "my SECRET value"})).action == "ask"
    assert policy.evaluate(_facts({"value": 123})).action == "allow"

    # Real pathological backtracking pattern must hit regex timeout quickly and fail closed (deny).
    pathological = ToolPolicy.from_dict(
        {"rules": [_rule(_cond(op="regex", value=r"(a|aa)+b"), decision="allow")]}
    )
    start = time.perf_counter()
    dec = pathological.evaluate(_facts({"value": "a" * 40 + "c"}))
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0
    assert dec.action == "deny"
    assert dec.reason is not None and "timed out" in dec.reason

    exp = pathological.explain(_facts({"value": "a" * 40 + "c"}))
    assert exp.decision.action == "deny"
    assert exp.default_used is False


def test_json_number_equality_preserves_v2_semantics() -> None:
    """Document retained V2 _same_json behavior (R2): 1 and 1.0 remain distinct in equals."""
    p_eq = ToolPolicy.from_dict({"rules": [_rule(_cond(op="equals", value=1))]})
    assert p_eq.evaluate(_facts({"value": 1})).action == "ask"
    assert p_eq.evaluate(_facts({"value": 1.0})).action == "allow"


def test_item_conditions_relative_paths_nested_and_empty_arrays() -> None:
    item = {
        "all": [
            _cond("kind", value="file"),
            _cond("tags", "any_item", _cond("$", value="secret")),
        ]
    }
    policy = ToolPolicy.from_dict(
        {"rules": [_rule(_cond("args.items", "any_item", item))]}
    )
    assert (
        policy.evaluate(
            _facts({"items": [{"kind": "file", "tags": ["secret"]}]})
        ).action
        == "ask"
    )
    assert policy.evaluate(_facts({"items": [{"kind": "file"}]})).action == "allow"

    for op, expected in (("any_item", "allow"), ("all_items", "ask")):
        p = ToolPolicy.from_dict(
            {"rules": [_rule(_cond("args.items", op, _cond("$", value=True)))]}
        )
        assert p.evaluate(_facts({"items": []})).action == expected


def test_explain_reports_matched_rules_and_hides_private_facts() -> None:
    policy = ToolPolicy.from_dict(
        {
            "default": "ask",
            "rules": [
                _rule(_cond("args.a", value=1), decision="allow", id="r1", reason="ok"),
                _rule(
                    _cond("args.b", value=2), decision="deny", id="r2", reason="blocked"
                ),
            ],
        }
    )
    secret_facts = _facts({"a": 1, "b": 2, "secret": "TOP_SECRET_CREDENTIAL"})
    exp = policy.explain(secret_facts)
    assert exp.decision == ToolDecision(action="deny", reason="blocked")
    assert exp.default_used is False
    assert [r.id for r in exp.matched_rules] == ["r1", "r2"]
    assert "TOP_SECRET_CREDENTIAL" not in exp.model_dump_json()

    exp_default = policy.explain(_facts({"a": 9, "b": 9}))
    assert exp_default.decision == ToolDecision(action="ask")
    assert exp_default.default_used is True
    assert exp_default.matched_rules == ()


def test_json_dict_python_roundtrip_immutability_and_invalid_configs() -> None:
    config = {
        "rules": [
            _rule(
                {"not": _cond("args.exempt", "exists", True)}, id="one", reason="check"
            )
        ]
    }
    original = ToolPolicy.from_dict(config)
    from_json = ToolPolicy.from_json(original.to_json())
    from_py = ToolPolicy(
        rules=(
            ToolPolicyRule(
                id="one",
                when=NotCondition(
                    not_=FieldCondition(field="args.exempt", op="exists", value=True)
                ),
                decision="ask",
                reason="check",
            ),
        )
    )
    assert from_json == original == from_py
    assert from_json.to_dict() == original.to_dict()
    assert "not" in original.to_dict()["rules"][0]["when"]

    # Mutating original config dict does not mutate compiled policy.
    config["rules"][0]["decision"] = "deny"
    assert original.evaluate(_facts()).action == "ask"

    # Policy model is immutable.
    with pytest.raises(ValidationError):
        original.default = "deny"  # type: ignore[misc]

    invalid_configs = [
        {"default": "maybe"},
        {"rule": []},
        {"rules": [_rule({"all": []})]},
        {"rules": [_rule({"any": []})]},
        {"rules": [_rule(_cond(op="regex", value="["))]},
        {"rules": [_rule(_cond(op="regex", value="x", flags="z"))]},
        {"rules": [_rule(_cond(op="regex", value="x", flags="ii"))]},
        {"rules": [_rule(_cond(op="equals", value="x", flags="i"))]},
        {"rules": [_rule(_cond(op="exists", value="true"))]},
        {"rules": [_rule(_cond(op="in", value="one"))]},
        {"rules": [_rule(_cond(op="gt", value=True))]},
        {"rules": [_rule(_cond(value=float("nan")))]},
        {"rules": [_rule(id="dup"), _rule(id="dup")]},
    ]
    for bad in invalid_configs:
        with pytest.raises((ValidationError, ValueError)):
            ToolPolicy.from_dict(bad)

    with pytest.raises(ValueError, match="Duplicate JSON property"):
        ToolPolicy.from_json('{"default":"allow","default":"deny"}')

    # R14: Overflowed JSON floats like 1e999 / -1e999 must be rejected at parse time.
    for non_finite in ("1e999", "-1e999", "NaN", "Infinity"):
        with pytest.raises(ValueError, match="finite"):
            ToolPolicy.from_json(
                f'{{"rules":[{{"when":{{"field":"args.x","op":"gt","value":{non_finite}}},"decision":"deny"}}]}}'
            )
