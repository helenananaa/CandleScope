"""Read-only internal JSON trees for sharing unchanged snapshot components.

Public broker snapshots are decoded into ordinary, detached containers. Internal
actor/storage projections may share these values; wire JSON is unchanged.
"""

from types import MappingProxyType

from app.core.gc_policy import untrack_sealed_json_storage


def _readonly(*args, **kwargs):
    raise TypeError("replay snapshot component is read-only")


class FrozenDict(dict):
    __slots__ = ("_sealed", "_event_view")
    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = __ior__ = _readonly

    __setattr__ = __delattr__ = _readonly

    def __init__(self, value):
        if getattr(self, "_sealed", False):
            _readonly()
        prepared = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError("snapshot JSON keys must be strings")
            prepared[key] = item if type(item) in _FROZEN_TYPES else freeze(item)
        dict.__init__(self, prepared)
        object.__setattr__(self, "_sealed", True)

    def __deepcopy__(self, memo):
        return self

    def event_view(self):
        """The proxy owns a separate dict so it cannot retain its source."""
        if not hasattr(self, "_event_view"):
            # All children have already been frozen. Only the proxy escapes,
            # so this backing table can never acquire a reference to its owner.
            data = {key: _event_value(value) for key, value in self.items()}
            untrack_sealed_json_storage(data)
            object.__setattr__(self, "_event_view", MappingProxyType(data))
        return self._event_view


class FrozenList(list):
    __slots__ = ("_sealed", "_event_view")
    __setitem__ = __delitem__ = append = clear = extend = insert = pop = remove = reverse = sort = __iadd__ = __imul__ = _readonly

    __setattr__ = __delattr__ = _readonly

    def __init__(self, value):
        if getattr(self, "_sealed", False):
            _readonly()
        list.__init__(self, (freeze(item) for item in value))
        object.__setattr__(self, "_sealed", True)

    def __deepcopy__(self, memo):
        return self

    def with_appended(self, item):
        """Copy an already frozen prefix in C and freeze only the new item."""
        result = list.__new__(FrozenList)
        list.__init__(result, self)
        tail = freeze(item)
        list.append(result, tail)
        if hasattr(self, "_event_view"):
            view = self._event_view + (_event_value(tail),)
            untrack_sealed_json_storage(view)
            object.__setattr__(result, "_event_view", view)
        object.__setattr__(result, "_sealed", True)
        return result

    def event_view(self):
        if not hasattr(self, "_event_view"):
            view = tuple(map(_event_value, self))
            untrack_sealed_json_storage(view)
            object.__setattr__(self, "_event_view", view)
        return self._event_view


_FROZEN_TYPES = frozenset((str, int, bool, type(None), FrozenDict, FrozenList))


def _event_value(value):
    # freeze() already accepted only immutable JSON primitives and these
    # two containers. Other public event inputs still use full validation.
    return value.event_view() if type(value) in (FrozenDict, FrozenList) else value


def freeze(value):
    if type(value) in (FrozenDict, FrozenList):
        return value
    if type(value) is dict:
        return FrozenDict(value)
    if type(value) in (list, tuple):
        return FrozenList(value)
    if value is None or type(value) in (str, int, bool):
        return value
    raise TypeError("internal snapshot contains a non-JSON primitive")
