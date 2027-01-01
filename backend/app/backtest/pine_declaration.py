"""Inspect Pine declarations for display and diagnostics only. The plugin decides compatibility."""
import re

# Skip quoted titles, comments and nested arguments. Never evaluate user code.
_TOKEN = re.compile(r"""//[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[A-Za-z_]\w*|\S""")
PINE_NUMBER = re.compile(r"\+?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d{1,3})?")


def strategy_declaration(source: str) -> dict[str, str] | None:
    """Read named arguments and the relevant positional slots in Pine runtime 0.4."""
    tokens = (m[0] for m in _TOKEN.finditer(source) if not m[0].startswith("//"))
    for token in tokens:
        if token == "strategy" and next(tokens, None) == "(":
            break
    else:
        return None
    fields, arg, depth, index = {}, [], 0, 0
    slots = {4: "initial_capital", 7: "commission_type", 8: "commission_value", 9: "slippage",
             19: "currency", 20: "process_orders_on_close", 21: "calc_on_order_fills",
             22: "calc_on_every_tick", 23: "use_bar_magnifier"}
    for token in tokens:
        if not depth and token in (",", ")"):
            named = len(arg) >= 3 and arg[1] == "="
            name = arg[0] if named else slots.get(index)
            if name:
                if name in fields:
                    return None
                fields[name] = "".join(arg[2:] if named else arg)
            index += 1
            arg = []
            if token == ")":
                return fields
            continue
        if token in ("(", "["):
            depth += 1
        elif token in (")", "]"):
            depth -= 1
        arg.append(token)
    return None
