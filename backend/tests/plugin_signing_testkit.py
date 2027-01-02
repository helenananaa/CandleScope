"""Real, process-local test keys. Never trust these outside a test profile."""

import json
from functools import lru_cache

from app.plugins.trust import BUILTINS, OFFICIAL_PUBLISHER, TRUST_SCHEMA, PluginTrust
from scripts.plugin_signing import SigningKey

KEY = SigningKey.generate()
PUBLISHER = OFFICIAL_PUBLISHER
SIGNER = KEY.bundle_signer(PUBLISHER)


@lru_cache(maxsize=128)
def _signed(table: str):
    # Some repair tests recreate the identical archive a second time.
    return SIGNER(json.loads(table))


def sign_fixture(files):
    return _signed(json.dumps(files, sort_keys=True))


def qualified_trust(descriptor):
    """The test harness performs the desktop build step for a preview fixture."""
    doc = policy()
    pin = descriptor.parent / "preview-publisher.json"
    if pin.is_file():
        doc["publishers"].append(
            {
                **json.loads(pin.read_text()),
                "publisherId": PUBLISHER,
                "pluginIds": sorted(BUILTINS),
                "fullTrust": True,
            }
        )
    else:
        from app.plugins.trust import HOST_POLICY

        current = json.loads(HOST_POLICY.read_text())
        if current != doc:
            current["publishers"].extend(doc["publishers"])
        doc = current
    return PluginTrust(doc)


def policy():
    examples = (
        "a aaa appearance b bad bbb both build c ccc child client damaged dep executable "
        "extra first fresh good invalid local market more most multi old older other prov "
        "provider restart running second startup-takeover theme workbench x zz zzz"
    ).split()
    ids = (
        sorted(BUILTINS)
        + [f"example.{name}" for name in examples]
        + [
            "example.layered-releases",
            "example.shared-releases",
            "example.release-desk",
            "example.rolling-channel", "example.adaptive-study",
            "candlescope.aho-corasick",
            "candlescope.hello-command",
            "candlescope.keyed-fx-provider",
            "candlescope.mock-fx-provider",
            "candlescope.paper",
            "candlescope.terminal-workbench",
            "example.social-data",
            "example.public-releases",
            "example.economic-calendar",
            "example.market-heatmap",
            "example.funding-rates",
            "example.funding-board",
            "example.close-average",
            "example.range-channel",
            "example.paged-activity",
            "local.completed-adapter",
        ]
    )
    return {
        "schema": TRUST_SCHEMA,
        "revision": 1,
        "marketKeys": [],
        "publishers": [
            {"publisherId": PUBLISHER, "pluginIds": ids, "fullTrust": True, **KEY.pin()}
        ],
        "revokedKeyIds": [],
        "revokedPackages": [],
        "minimumVersions": {},
    }
