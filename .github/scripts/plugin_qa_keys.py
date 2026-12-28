"""Public build input and throwaway signing keys for isolated installed-app QA."""

import argparse
import json
from pathlib import Path

from app.plugins.signatures import ALGORITHM
from app.plugins.trust import HOST_POLICY, OFFICIAL_PUBLISHER, PluginTrust
from scripts.plugin_signing import SigningKey, _write_new


def main(folder):
    policy = json.loads(HOST_POLICY.read_text(encoding="utf-8"))
    # The workflow copies only this public document to its disposable checkout.
    # It never receives any repository signing secrets.
    for role in ("publisher", "market"):
        key = SigningKey.generate()
        ed, ml = key.private_parts()
        _write_new(
            folder / f"qa-{role}.key",
            {"algorithm": ALGORITHM, "ed25519": ed, "mlDsa65": ml},
        )
        if role == "market":
            policy["marketKeys"].append(key.pin())
        else:
            policy["publishers"].append(
                {
                    **key.pin(),
                    "publisherId": OFFICIAL_PUBLISHER,
                    "fullTrust": True,
                    "pluginIds": [
                        "candlescope.aho-corasick",
                        "candlescope.hello-command",
                        "example.startup-takeover",
                        "candlescope.pine-compat",
                    ],
                }
            )
    PluginTrust(policy)
    _write_new(folder / "qa-policy.json", policy)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    main(parser.parse_args().folder)
