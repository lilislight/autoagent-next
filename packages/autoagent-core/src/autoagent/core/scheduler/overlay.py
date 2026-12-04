"""Transient planning map: share the base and store only local edits."""

from collections.abc import Iterator, Mapping, MutableMapping


class PlanningOverlay[K, V](MutableMapping[K, V]):
    """Never publish this mutable workspace as committed Runtime State."""

    def __init__(self, base: Mapping[K, V]) -> None:
        self.base = base
        self.edits: dict[K, V] = {}
        self.removed: set[K] = set()

    def __getitem__(self, key: K) -> V:
        if key in self.removed:
            raise KeyError(key)
        if key in self.edits:
            return self.edits[key]
        return self.base[key]

    def __setitem__(self, key: K, value: V) -> None:
        self.removed.discard(key)
        self.edits[key] = value

    def __delitem__(self, key: K) -> None:
        self[key]
        self.edits.pop(key, None)
        self.removed.add(key)

    def __iter__(self) -> Iterator[K]:
        yield from (key for key in self.base if key not in self.removed)
        yield from (key for key in self.edits if key not in self.base)

    def __len__(self) -> int:
        return sum(1 for _ in self)
