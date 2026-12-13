"""`HostHttpRequest`: what a provider asks the Host's HTTPS gateway to send.

Moved from the retired Integration Gateway example's tests (ADR-PLUGIN-001 P4);
the keyed FX provider sends its user's key through these requests.
"""

from __future__ import annotations

import pytest
from candlescope_plugin_sdk.platform_v2 import HostHttpRequest, PlatformContractError


def test_requests_name_provider_keys_without_holding_them() -> None:
    plain = HostHttpRequest("GET", "https://fx.example.com/v1/bars").to_host_params()
    assert "credentials" not in plain
    keyed = HostHttpRequest(
        "GET", "https://fx.example.com/v1/bars", credentials=("apiKey", "token")
    ).to_host_params()
    assert keyed["credentials"] == ["apiKey", "token"]
    for credentials in (("api-key",), ("apiKey", "apiKey"), ("a", "b", "c", "d", "e"), "apiKey"):
        with pytest.raises(PlatformContractError, match="http.credentials"):
            HostHttpRequest("GET", "https://fx.example.com/", credentials=credentials)


def test_a_request_cannot_carry_its_own_authorization_header() -> None:
    # Authority comes from the Host gateway's credential injection, never from a
    # header the plugin wrote.
    with pytest.raises(PlatformContractError):
        HostHttpRequest(
            "GET",
            "https://example.com/",
            {"authorization": "Bearer must-not-cross-the-gateway"},
        )
