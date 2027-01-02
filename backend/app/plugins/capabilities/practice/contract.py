"""Small wire types. Neither an account field nor a ticket is a callback."""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from decimal import Decimal

from candlescope_plugin_sdk.unified.manifest import ManifestError
from candlescope_plugin_sdk.unified.practice import amount

DAY_MS = 86_400_000
READ_MS = 15 * 60_000
ARM_MS = 5 * 60_000
REVIEW_MS = 60_000
DAILY_CAP = Decimal("5000")
HOST_CAP = Decimal("1000")
MIN_NOTIONAL = Decimal("1")
EXERCISE = "rehearsal"
TARGET = {"pluginId", "id", "instanceId"}
SESSION = TARGET | {"grantId"}
TRADING = SESSION | {"armId"}
REFERENCE = {"reviewId", "digest"}


class Refused(ValueError):
    """Only host-owned codes are returned across the management boundary."""


def require(ok, code="PRACTICE_INVALID"):
    if not ok:
        raise Refused(code)


def shape(body, keys, *, other=()):
    require(isinstance(body, dict) and set(body) == keys | {"action"})
    for k in keys:
        if k not in other:
            require(isinstance(body[k], str) and 0 < len(body[k]) <= 128)


def money(value):
    try:
        return amount(value)
    except ManifestError:
        raise Refused("PRACTICE_AMOUNT") from None


def reference(body):
    shape(body, REFERENCE)
    require(re.fullmatch(r"[0-9a-f]{32}", body["reviewId"])
            and re.fullmatch(r"sha256:[0-9a-f]{64}", body["digest"]))
    return body["reviewId"], body["digest"]


@dataclass(frozen=True)
class Card:
    actor: dict
    title: str
    sections: list[str]
    ticket: dict | None

    @property
    def pid(self):
        return self.actor["pluginId"]

    def validate(self, base, side, quantity, price):
        require(self.ticket is not None, "PRACTICE_READ_ONLY")
        rules = self.ticket["configuration"]
        require(base in [a["base"] for a in rules["assets"]] and side in rules["sides"],
                "PRACTICE_SCOPE")
        gross = quantity * price
        require(MIN_NOTIONAL <= gross <= min(money(rules["maxNotional"]), HOST_CAP),
                "PRACTICE_LIMIT")


@dataclass(frozen=True)
class Lease:
    token: str
    start: int
    end: int
    elapsed_end: float

    @classmethod
    def issue(cls, now, mono, lifetime):
        return cls(secrets.token_hex(16), now, now + lifetime, mono + lifetime / 1000)

    def valid(self, now, mono):
        return self.start <= now < self.end and mono < self.elapsed_end


@dataclass
class Access:
    actor: dict
    account: str
    epoch: str
    sections: list[str]
    read: Lease
    arm: Lease | None = None
    pending: tuple[str, str, float] | None = None

    def disarm(self):
        self.pending = self.arm = None

    def wire(self):
        return {
            "grantId": self.read.token, "readUntilMs": self.read.end,
            "account": self.account, "sections": self.sections,
            "armId": self.arm.token if self.arm else None,
            "armedUntilMs": self.arm.end if self.arm else None,
        }
