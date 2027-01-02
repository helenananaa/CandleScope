"""Pure registry projections. No access to archives, runtimes or user credentials."""


def provisional(state):
    pending = set(state.get("setTrial", {}).get("previous", {}))
    for key in ("marketplaceTrial", "localTrial"):
        if trial := state.get(key):
            pending.add(trial["pluginId"])
    return pending


def suspended(state):
    if trial := state.get("localTrial"):
        yield trial["pluginId"], trial["previous"]
    for pid, record in state.get("setTrial", {}).get("previous", {}).items():
        if record is not None:
            yield pid, record
