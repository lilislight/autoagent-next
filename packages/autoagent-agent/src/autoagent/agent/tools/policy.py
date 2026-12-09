"""Declarative permission policies, conditions, operations, and decisions."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Annotated, Any, Literal

import regex
from pydantic import (
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from autoagent.agent.models._base import Model
from autoagent.agent.tools._json import check_finite_json, unique_json_object

type NonEmptyStr = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]
type ToolDecisionAction = Literal["allow", "ask", "deny"]

_MISSING = object()
_PATTERN_TIMEOUT_SECONDS = 0.025


def _path_tokens(path: str) -> tuple[str | int, ...]:
    """Parse dotted names, nonnegative array indexes, and JSON-quoted keys."""
    if path == "$":
        return ()
    tokens: list[str | int] = []
    position = 0
    decoder = json.JSONDecoder()
    while position < len(path):
        if path[position] == "[":
            start = position + 1
            if start < len(path) and path[start] == '"':
                try:
                    token, end = decoder.raw_decode(path, start)
                except ValueError:
                    raise ValueError("Invalid quoted field key.") from None
                if not isinstance(token, str) or end >= len(path) or path[end] != "]":
                    raise ValueError("Quoted field keys must end with ].")
                position = end + 1
            else:
                match = re.match(r"\[(0|[1-9][0-9]*)\]", path[position:])
                if match is None:
                    raise ValueError("Field indexes must be nonnegative integers.")
                token = int(match[1])
                position += match.end()
            tokens.append(token)
        else:
            match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", path[position:])
            if match is None:
                raise ValueError("Use dotted names or brackets with JSON-quoted keys.")
            tokens.append(match[0])
            position += match.end()
        if position < len(path):
            if path[position] == ".":
                position += 1
                if position == len(path) or path[position] == "[":
                    raise ValueError("A dot must be followed by a field name.")
            elif path[position] != "[":
                raise ValueError("Invalid field path separator.")
    if not tokens:
        raise ValueError("A field path cannot be empty.")
    return tuple(tokens)


def _read_path(root: Any, tokens: tuple[str | int, ...]) -> Any:
    current = root
    for token in tokens:
        if isinstance(token, str) and isinstance(current, Mapping):
            current = current.get(token, _MISSING)
        elif (
            isinstance(token, int)
            and isinstance(current, (tuple, list))
            and token < len(current)
        ):
            current = current[token]
        else:
            return _MISSING
    return current


def _to_plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(item) for item in value]
    return value


def _same_json(left: Any, right: Any) -> bool:
    try:
        return json.dumps(
            _to_plain(left), sort_keys=True, allow_nan=False
        ) == json.dumps(_to_plain(right), sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return False


def _compile_glob(pattern: str) -> str:
    """Whole-path glob: * and ? exclude /; ** crosses it; **/ may be empty."""
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        else:
            char = pattern[index]
            if char == "*":
                parts.append("[^/]*")
            elif char == "?":
                parts.append("[^/]")
            else:
                parts.append(re.escape(char))
            index += 1
    return "\\A" + "".join(parts) + "\\Z"


class ToolDecision(Model):
    """Portable permission decision without approval workflow state."""

    action: ToolDecisionAction
    reason: str | None = None


class ToolOperation(Model):
    """Tool-declared semantic action and target for permission evaluation."""

    action: NonEmptyStr
    resource: NonEmptyStr | None = None
    attributes: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_finite(self) -> ToolOperation:
        check_finite_json(self.attributes)
        return self


def combine_decisions(decisions: Iterable[ToolDecision]) -> ToolDecision:
    """Combine decisions with strict precedence: deny > ask > allow."""
    items = tuple(ToolDecision.model_validate(value) for value in decisions)
    for action in ("deny", "ask", "allow"):
        matches = [item for item in items if item.action == action]
        if matches:
            reason = (
                "; ".join(dict.fromkeys(item.reason for item in matches if item.reason))
                or None
            )
            return ToolDecision(action=action, reason=reason)
    return ToolDecision(action="allow")


class FieldCondition(Model):
    """Compare a fact field; regex searches while glob matches the whole string."""

    field: NonEmptyStr
    op: Literal[
        "equals",
        "not_equals",
        "in",
        "not_in",
        "exists",
        "prefix",
        "suffix",
        "contains",
        "glob",
        "regex",
        "lt",
        "lte",
        "gt",
        "gte",
    ]
    value: JsonValue
    flags: str = ""
    _tokens: tuple[str | int, ...] = PrivateAttr(default=())
    _pattern: Any = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _compile(self) -> FieldCondition:
        check_finite_json(self.value)
        self._tokens = _path_tokens(self.field)
        if self.flags and self.op != "regex":
            raise ValueError("flags are only supported for regex conditions.")
        if any(flag not in "ims" for flag in self.flags) or len(set(self.flags)) != len(
            self.flags
        ):
            raise ValueError("Regex flags may contain i, m and s once each.")
        if self.op in {"in", "not_in"} and not isinstance(self.value, list):
            raise ValueError("in and not_in require an array value.")
        if self.op == "exists" and type(self.value) is not bool:
            raise ValueError("exists requires a boolean value.")
        if self.op in {"lt", "lte", "gt", "gte"} and type(self.value) not in (
            int,
            float,
        ):
            raise ValueError("Numeric conditions require a number.")
        if self.op in {"prefix", "suffix"} and not isinstance(self.value, (str, list)):
            raise ValueError("prefix and suffix require a string or array value.")
        if self.op in {"regex", "glob"}:
            if not isinstance(self.value, str):
                raise ValueError("Patterns must be strings.")
            flags = regex.DOTALL if self.op == "glob" else 0
            for flag in self.flags:
                flags |= {
                    "i": regex.IGNORECASE,
                    "m": regex.MULTILINE,
                    "s": regex.DOTALL,
                }[flag]
            try:
                pattern_str = (
                    _compile_glob(self.value) if self.op == "glob" else self.value
                )
                self._pattern = regex.compile(pattern_str, flags)
            except regex.error:
                raise ValueError("Invalid policy pattern.") from None
        return self

    def matches(self, facts: Any) -> bool:
        """Evaluate this condition against a facts object."""
        actual = _read_path(facts, self._tokens)
        expected = self.value
        if self.op == "exists":
            return (actual is not _MISSING) == expected
        if actual is _MISSING:
            return False
        if self.op in {"equals", "not_equals"}:
            same = _same_json(actual, expected)
            return same if self.op == "equals" else not same
        if self.op in {"in", "not_in"}:
            assert isinstance(expected, list)
            found = any(_same_json(actual, item) for item in expected)
            return found if self.op == "in" else not found
        if self.op in {"glob", "regex"}:
            return (
                isinstance(actual, str)
                and self._pattern.search(actual, timeout=_PATTERN_TIMEOUT_SECONDS)
                is not None
            )
        if self.op in {"prefix", "suffix"}:
            if isinstance(actual, str) and isinstance(expected, str):
                return (
                    actual.startswith(expected)
                    if self.op == "prefix"
                    else actual.endswith(expected)
                )
            if isinstance(actual, (tuple, list)) and isinstance(expected, list):
                if len(expected) > len(actual):
                    return False
                part = (
                    actual[: len(expected)]
                    if self.op == "prefix"
                    else actual[len(actual) - len(expected) :]
                )
                return _same_json(part, expected)
            return False
        if self.op == "contains":
            if isinstance(actual, str) and isinstance(expected, str):
                return expected in actual
            return isinstance(actual, (tuple, list)) and any(
                _same_json(item, expected) for item in actual
            )
        if type(actual) not in (int, float):
            return False
        assert type(expected) in (int, float)
        if self.op == "lt":
            return actual < expected
        if self.op == "lte":
            return actual <= expected
        if self.op == "gt":
            return actual > expected
        return actual >= expected


class AllCondition(Model):
    """Logical conjunction over one or more conditions."""

    all: tuple[Condition, ...] = Field(min_length=1)

    @field_validator("all", mode="before")
    @classmethod
    def _coerce_sequence(cls, value: Any) -> Any:
        return tuple(value) if isinstance(value, list) else value

    def matches(self, facts: Any) -> bool:
        """Return True iff every child condition matches."""
        return all(item.matches(facts) for item in self.all)


class AnyCondition(Model):
    """Logical disjunction over one or more conditions."""

    any: tuple[Condition, ...] = Field(min_length=1)

    @field_validator("any", mode="before")
    @classmethod
    def _coerce_sequence(cls, value: Any) -> Any:
        return tuple(value) if isinstance(value, list) else value

    def matches(self, facts: Any) -> bool:
        """Return True iff at least one child condition matches."""
        return any(item.matches(facts) for item in self.any)


class NotCondition(Model):
    """Logical negation of a single condition."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_by_name=True)
    not_: Condition = Field(alias="not")

    def matches(self, facts: Any) -> bool:
        """Return True iff the nested condition does not match."""
        return not self.not_.matches(facts)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        result: dict[str, Any] = handler(self)
        if "not_" in result:
            result["not"] = result.pop("not_")
        return result


class ItemCondition(Model):
    """Array predicate evaluating a nested condition relative to each item."""

    field: NonEmptyStr
    op: Literal["any_item", "all_items"]
    value: Condition
    _tokens: tuple[str | int, ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def _compile(self) -> ItemCondition:
        self._tokens = _path_tokens(self.field)
        return self

    def matches(self, facts: Any) -> bool:
        """Evaluate the nested condition against items of the target array."""
        actual = _read_path(facts, self._tokens)
        if not isinstance(actual, (tuple, list)):
            return False
        values = (self.value.matches(item) for item in actual)
        return any(values) if self.op == "any_item" else all(values)


type Condition = (
    FieldCondition | AllCondition | AnyCondition | NotCondition | ItemCondition
)

for _cond_model in (AllCondition, AnyCondition, NotCondition, ItemCondition):
    _cond_model.model_rebuild()


class ToolPolicyRule(Model):
    """Single declarative permission rule."""

    id: NonEmptyStr | None = None
    when: Condition
    decision: ToolDecisionAction
    reason: str | None = None


class MatchedPolicyRule(Model):
    """Record of one matched rule produced by ToolPolicy.explain()."""

    index: int
    id: str | None = None
    decision: ToolDecisionAction
    reason: str | None = None


class ToolPolicyExplanation(Model):
    """Structured explanation of a declarative ToolPolicy evaluation."""

    decision: ToolDecision
    matched_rules: tuple[MatchedPolicyRule, ...] = ()
    default_used: bool = False


class ToolPolicy(Model):
    """Immutable declarative rule engine operating solely on JSON-compatible facts."""

    default: ToolDecisionAction = "allow"
    rules: tuple[ToolPolicyRule, ...] = ()

    @field_validator("rules", mode="before")
    @classmethod
    def _coerce_rules(cls, value: Any) -> Any:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _validate_unique_rule_ids(self) -> ToolPolicy:
        seen: set[str] = set()
        for rule in self.rules:
            if rule.id is not None:
                if rule.id in seen:
                    raise ValueError(f"Duplicate policy rule id: {rule.id!r}")
                seen.add(rule.id)
        return self

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ToolPolicy:
        """Build a ToolPolicy from a Python mapping."""
        return cls.model_validate(value)

    @classmethod
    def from_json(cls, text: str) -> ToolPolicy:
        """Parse a ToolPolicy from a JSON string, rejecting duplicate keys."""
        decoded = json.loads(text, object_pairs_hook=unique_json_object)
        check_finite_json(decoded)
        return cls.model_validate(decoded)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this policy to a JSON-compatible dictionary."""
        return self.model_dump(mode="json", by_alias=True)

    def to_json(self) -> str:
        """Serialize this policy to a JSON string."""
        return json.dumps(self.to_dict(), ensure_ascii=False, allow_nan=False)

    def _evaluate_with_details(self, facts: Mapping[str, Any]) -> ToolPolicyExplanation:
        if not isinstance(facts, Mapping):
            raise TypeError(
                f"Policy facts must be a mapping, got {type(facts).__name__}."
            )
        matched: list[MatchedPolicyRule] = []
        try:
            for index, rule in enumerate(self.rules):
                if rule.when.matches(facts):
                    matched.append(
                        MatchedPolicyRule(
                            index=index,
                            id=rule.id,
                            decision=rule.decision,
                            reason=rule.reason,
                        )
                    )
        except TimeoutError:
            return ToolPolicyExplanation(
                decision=ToolDecision(
                    action="deny",
                    reason="Policy pattern evaluation timed out.",
                ),
                matched_rules=(),
                default_used=False,
            )
        if not matched:
            return ToolPolicyExplanation(
                decision=ToolDecision(action=self.default),
                matched_rules=(),
                default_used=True,
            )
        decision = combine_decisions(
            ToolDecision(action=item.decision, reason=item.reason) for item in matched
        )
        return ToolPolicyExplanation(
            decision=decision,
            matched_rules=tuple(matched),
            default_used=False,
        )

    def evaluate(self, facts: Mapping[str, Any]) -> ToolDecision:
        """Evaluate all rules against facts and return the combined decision."""
        return self._evaluate_with_details(facts).decision

    def explain(self, facts: Mapping[str, Any]) -> ToolPolicyExplanation:
        """Evaluate facts using the same path and return matched rule details."""
        return self._evaluate_with_details(facts)

    def __call__(self, facts: Mapping[str, Any]) -> ToolDecision:
        return self.evaluate(facts)


type ToolPolicyCallable = Callable[
    [dict[str, Any]], ToolDecision | Awaitable[ToolDecision]
]
type ToolPolicyLike = ToolPolicy | ToolPolicyCallable
