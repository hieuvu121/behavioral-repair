"""Behavioral snapshot interfaces (RQ2). Only a NullSnapshot stub is implemented now.

The four RQ2 situations map onto these interfaces:
- only the library call changes      -> Target(role="api_caller"), compare per-invocation observations
- client method signature changes    -> MethodMapping pairs pre/repaired methods (from javatools facts)
- library objects leak into state    -> Normalizer turns library-typed values into comparable forms
- unrelated methods must not change  -> Target(role="unchanged_control")
"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel


class Target(BaseModel):
    class_name: str
    method_sig: str
    role: Literal["api_caller", "changed", "unchanged_control"]


class ObservedValue(BaseModel):
    type_name: str
    repr: Any  # normalized JSON-able representation


class Observation(BaseModel):
    target: Target
    test_id: str  # which test triggered the invocation
    call_index: int  # order of the invocation within that test
    args: list[ObservedValue] = []
    returned: ObservedValue | None = None
    thrown: str | None = None
    side_effects: list[dict] = []  # field writes, I/O, log events


class Snapshot(BaseModel):
    version: Literal["pre", "repair"]
    records: list[Observation] = []
    meta: dict = {}


class MethodMapping(BaseModel):
    pairs: dict[str, str] = {}  # pre method key -> repaired method key


class SnapshotDiff(BaseModel):
    target: Target
    kind: str  # return_changed | exception_changed | side_effect_lost | ...
    details: dict = {}
    severity: Literal["info", "breaking"] = "breaking"


class TargetSelector(Protocol):
    def select(self, sample: Any, repair_patch: str, java_facts: list[dict]) -> list[Target]: ...


class SnapshotCapturer(Protocol):
    def capture(self, env: Any, container: Any, targets: list[Target], version: str) -> Snapshot: ...


class Normalizer(Protocol):
    def normalize(self, value: ObservedValue) -> ObservedValue: ...


class SnapshotComparator(Protocol):
    def compare(self, pre: Snapshot, rep: Snapshot, mapping: MethodMapping) -> list[SnapshotDiff]: ...


class NullSnapshot:
    """Stub used until RQ2: selects nothing, captures nothing, reports no differences."""

    def select(self, sample, repair_patch, java_facts) -> list[Target]:
        return []

    def capture(self, env, container, targets, version) -> Snapshot:
        return Snapshot(version=version, meta={"stub": True})  # type: ignore[arg-type]

    def compare(self, pre, rep, mapping) -> list[SnapshotDiff]:
        return []


IMPLEMENTATIONS = {"null": NullSnapshot}


def get_snapshot(impl: str) -> NullSnapshot:
    if impl not in IMPLEMENTATIONS:
        raise ValueError(f"snapshot impl {impl!r} not available (implemented: {sorted(IMPLEMENTATIONS)})")
    return IMPLEMENTATIONS[impl]()
