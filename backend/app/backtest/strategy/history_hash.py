"""Incremental canonical hashes for private append-only provider histories."""

import hashlib
from decimal import Decimal, getcontext

from .protocol import canonical_hash


class HistoryHash:
    """Hash exactly the JSON array of integer sequences or decimal strings.

    The snapshot owns the values. Rebuild from them on restore, on a change
    in Decimal exponent spelling, or when copying a provider to a new worker.
    """

    def __init__(self, decimal_strings: bool = False):
        self._decimal_strings = decimal_strings
        self._values = None
        self._count = 0
        self._capitals = None
        self._prefix = None

    def __reduce__(self):
        return type(self), (self._decimal_strings,)

    def digest(self, values: list) -> str:
        capitals = getcontext().capitals if self._decimal_strings else None
        if self._values is not values or self._count > len(values) or capitals != self._capitals:
            self._values = values
            self._capitals = capitals
            self._prefix = hashlib.sha256(b"[")
            self._count = 0
        while self._count < len(values):
            value = values[self._count]
            if self._decimal_strings and type(value) is Decimal:
                # Decimal text is ASCII and contains no JSON escape characters.
                item = b'"' + str(value).encode("ascii") + b'"'
            elif not self._decimal_strings and type(value) is int:
                item = str(value).encode("ascii")
            else:
                # Older snapshots may contain other JSON primitives.
                return canonical_hash([str(v) for v in values] if self._decimal_strings else values)
            if self._count:
                self._prefix.update(b",")
            self._prefix.update(item)
            self._count += 1
        complete = self._prefix.copy()
        complete.update(b"]")
        return "sha256:" + complete.hexdigest()
