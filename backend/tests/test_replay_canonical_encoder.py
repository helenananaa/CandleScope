"""The accelerated hash encoder must emit the exact frozen JSON byte contract."""
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
import random
from types import MappingProxyType

import pytest

from app.replay import canonical


class Side(str, Enum):
    BUY = "买"


@dataclass
class Value:
    amount: Decimal
    side: Side


@pytest.mark.parametrize("value", [
    None, True, 0, -1, 2**64 - 1, 2**80, -(2**80),
    {"z": "\x00\n\r\t\\\"/", "中": "😀\u2028\u2029", "a": [1, None, False]},
    MappingProxyType({"decimal": Decimal("-0.5000"), "tuple": (Side.BUY, 1)}),
    Value(Decimal("12.3400"), Side.BUY),
])
def test_fast_bytes_match_reference_and_optional_fallback(value, monkeypatch):
    reference = canonical.canonical_json(value).encode("utf-8")
    assert canonical.canonical_json_bytes(value) == reference
    monkeypatch.setattr(canonical, "orjson", None)
    assert canonical.canonical_json_bytes(value) == reference


def test_random_native_state_trees_are_byte_identical():
    randomizer = random.Random(1729)
    def tree(depth):
        if depth == 0:
            return randomizer.choice([None, False, True, randomizer.randrange(-10**20, 10**20), "汉字 😀 \n\"", ""])
        if randomizer.randrange(2):
            return [tree(depth - 1) for _ in range(randomizer.randrange(5))]
        return {str(key): tree(depth - 1) for key in randomizer.sample(range(20), randomizer.randrange(6))}
    for _ in range(200):
        value = tree(4)
        assert canonical.canonical_json_bytes(value) == canonical.canonical_json(value).encode("utf-8")


@pytest.mark.parametrize("value", [1.25, float("nan"), float("inf"), {1: "bad key"}, object()])
def test_fast_path_does_not_weaken_canonical_validation(value):
    with pytest.raises((TypeError, ValueError)):
        canonical.canonical_json_bytes({"nested": [value]})


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("keys", [(), ("id",), ("z",), ("bars", "status", "中")])
def test_snapshot_inserts_digest_at_canonical_position(native, keys, monkeypatch):
    if not native:
        monkeypatch.setattr(canonical, "orjson", None)
    payload = {key: [True, 2**70, {"price": "3.10", "label": 'a"中'}] for key in keys}
    expected = canonical.canonical_sha256({"schema_version": "v1", "state": payload})
    parts = {key: canonical.canonical_json_bytes(payload[key]) for key in keys[:1]}
    encoded = canonical._encode_snapshot(payload, "v1", encoded_fields=parts)
    assert payload["state_hash"] == expected
    assert encoded == canonical.canonical_json(payload).encode("utf-8")


def test_native_qualification_exact_primitives_and_frozen_containers(monkeypatch):
    from app.replay.immutable_json import freeze

    native = canonical._native_tree
    if native is None:
        pytest.skip("optional native tree qualification not built")
    values = [None, True, 1, 2**100, [1, 2, False], (1, {"a": "中"}), {"plain": 3},
              freeze({"outer": [None, {"abc": 1}]}), Side.BUY, {1: "bad"}, 1.0,
              Decimal("0.001"), {Side.BUY: 2}, Value(Decimal("1.23"), Side.BUY)]
    for i, value in enumerate(values):
        tree = {"node": [value], "siblings": (i, False, 4**40)}
        monkeypatch.setattr(canonical, "_native_tree", None)
        reference = canonical._is_native_canonical_json(tree)
        monkeypatch.setattr(canonical, "_native_tree", native)
        assert canonical._is_native_canonical_json(tree) is reference
    deep = [1]
    for _ in range(80):
        deep = [deep]
    assert canonical.canonical_json_bytes(deep) == canonical.canonical_json(deep).encode()


def test_delta_prefix_does_not_merge_booleans_with_integer_values(monkeypatch):
    from app.replay.immutable_json import freeze
    from app.replay.storage import checkpoint_delta as delta

    start = freeze([{"row": i, "fields": [1, 2]} for i in range(70)])
    a = start.with_appended(True).with_appended("after")
    b = start.with_appended(1).with_appended("after").with_appended("extra")
    if delta._shared_list_prefix is not None:
        assert delta._shared_list_prefix(a, b) == len(start)
        assert delta._shared_list_prefix(a, start) == len(start)
        assert delta._shared_list_prefix([], []) == 0
    patch = delta.difference(a, b)
    monkeypatch.setattr(delta, "_shared_list_prefix", None)
    assert patch == delta.difference(a, b)
    restored = delta.apply(a, patch)
    assert canonical.canonical_json_bytes(restored) == canonical.canonical_json_bytes(b)
    assert type(restored[len(start)]) is int
