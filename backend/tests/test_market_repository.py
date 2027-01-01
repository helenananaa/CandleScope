"""Signed online continuity and immutable local site assembly, no public traffic."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.plugins.center.center import PluginCenter
from app.plugins.marketplace.errors import MarketplaceError
from app.plugins.marketplace.history import filename
from scripts.plugin_market_site import assemble
from tests.plugin_marketplace_testkit import (
    INDEX_URL, MARKETPLACE_ID as MARKET, MARKETPLACE_TEST_NOW as NOW, SOURCE_ORIGIN, SignedMarketplaceBuilder,
)
from tests.test_unified_marketplace import signed_package, sha


class Static:
    def __init__(self):
        self.files = {}
        self.requests = []

    def get(self, url, *, maximum):
        self.requests.append(url)
        data = self.files[url]
        assert len(data) <= maximum
        return data

    def append(self, builder, **settings):
        previous = self.files.get(INDEX_URL)
        raw = builder.index_bytes(
            sequence=json.loads(previous)["marketplace"]["sequence"] + 1 if previous else 1,
            previous_index_sha256=sha(previous) if previous else None, **settings)
        self.files[INDEX_URL] = self.files[SOURCE_ORIGIN + "/" + filename(sha(raw))] = raw
        return raw


def repo(tmp_path):
    builder = SignedMarketplaceBuilder.create()
    static = Static()
    market = PluginCenter(
        root=tmp_path / "platform", host_version="1.2.0", marketplace_enabled=True,
        marketplace_roots=(builder.root,), marketplace_now_provider=lambda: NOW, marketplace_fetcher=static,
    ).marketplace
    artifact, raw = signed_package(tmp_path, builder, "1.0.0")
    static.files[builder.releases[0]["artifact"]["url"]] = raw
    return builder, market, static


def test_backfill_works_with_expired_intermediate_but_not_expired_head(tmp_path):
    builder, market, static = repo(tmp_path)
    first = static.append(builder, expires_at=NOW - timedelta(minutes=2))
    second = static.append(builder, expires_at=NOW - timedelta(minutes=1))
    head = static.append(builder)
    with pytest.raises(MarketplaceError):
        market.import_index(head, marketplace_id=MARKET)
    assert market.refresh(MARKET)["sequence"] == 3
    assert static.requests == [INDEX_URL, SOURCE_ORIGIN + "/" + filename(sha(second)), SOURCE_ORIGIN + "/" + filename(sha(first))]
    assert market.refresh(MARKET)["changed"] is False and len(static.requests) == 4
    state = market.state_path.read_bytes()
    static.files[INDEX_URL] = second
    with pytest.raises(MarketplaceError) as exc:
        market.refresh(MARKET)
    assert exc.value.code == "PLUGIN_MARKETPLACE_INDEX_EXPIRED"
    assert market.state_path.read_bytes() == state


def test_history_is_atomic_on_missing_wrong_or_interrupted_download(tmp_path, monkeypatch):
    builder, market, static = repo(tmp_path)
    first = static.append(builder)
    market.refresh(MARKET)
    before = market.state_path.read_bytes()
    second = static.append(builder)
    third = static.append(builder)
    url = SOURCE_ORIGIN + "/" + filename(sha(second))
    del static.files[url]
    with pytest.raises(KeyError):
        market.refresh(MARKET)
    static.files[url] = first
    with pytest.raises(MarketplaceError) as error:
        market.refresh(MARKET)
    assert error.value.code == "PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID"
    assert market.state_path.read_bytes() == before and market._known_indexes[MARKET].sequence == 1
    static.files[url] = second
    original = static.get

    def pause(url, *, maximum):
        if url != INDEX_URL:
            market.set_session_access(False, market.status()["accessId"])
        return original(url, maximum=maximum)

    monkeypatch.setattr(static, "get", pause)
    with pytest.raises(MarketplaceError):
        market.refresh(MARKET)
    assert market.state_path.read_bytes() == before
    market.set_session_access(True, market.status()["accessId"])
    monkeypatch.setattr(static, "get", original)
    assert market.refresh(MARKET)["indexSha256"] == sha(third)
    static.files[INDEX_URL] = first
    with pytest.raises(MarketplaceError):
        market.refresh(MARKET)
    assert market._known_indexes[MARKET].sequence == 3


def test_site_emits_only_verified_public_files_and_is_reusable_as_a_cold_source(tmp_path):
    builder, market, static = repo(tmp_path)
    raw = static.append(builder)
    extra = static.append(builder)
    indexes = [tmp_path / "one.json", tmp_path / "two.json"]
    for path, value in zip(indexes, [raw, extra]):
        path.write_bytes(value)
    target = tmp_path / "public"
    args = SimpleNamespace(index=indexes, output=target, artifacts=tmp_path)
    (tmp_path / "not-published.key").write_text("private")
    result = assemble(args, builder.root, NOW)
    assert result["artifacts"] == 1 and not result["published"]
    assert not (target / "not-published.key").exists()
    static.files = {SOURCE_ORIGIN + "/" + path.relative_to(target).as_posix(): path.read_bytes()
                    for path in target.rglob("*") if path.is_file()}
    assert len(static.files) == 4 and static.files[INDEX_URL] == extra
    assert market.refresh(MARKET)["sequence"] == 2
    with pytest.raises(ValueError):
        assemble(args, builder.root, NOW)
    args.output = tmp_path / "refused"
    package = tmp_path / builder.releases[0]["artifact"]["fileName"]
    package.write_bytes(package.read_bytes() + b"x")
    with pytest.raises(ValueError):
        assemble(args, builder.root, NOW)
    assert not args.output.exists()

def test_signed_static_site_through_real_https_client_with_pinned_hostname(tmp_path, monkeypatch):
    import socket
    import ssl
    import threading
    from datetime import datetime, timezone
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from app.plugins.marketplace.service import PinnedMarketplaceFetcher

    builder, market, static = repo(tmp_path)
    static.append(builder)
    static.append(builder)
    address = urlsplit(INDEX_URL)
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, address.hostname)])
    timestamp = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(timestamp - timedelta(minutes=2))
            .not_valid_after(timestamp + timedelta(minutes=5)).add_extension(
                x509.SubjectAlternativeName([x509.DNSName(address.hostname)]), critical=False).sign(key, hashes.SHA256()))
    crt, pem = tmp_path / "market.crt", tmp_path / "market.pem"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    seen = []

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers["Host"], self.headers.get("Authorization")))
            data = static.files.get(SOURCE_ORIGIN + self.path)
            if data is None:
                self.send_response(302)
                self.send_header("Location", INDEX_URL)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(crt, pem)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    client = ssl.create_default_context(cafile=str(crt))
    address_connect = socket.create_connection

    def dial(target, timeout):
        assert target == ("93.184.216.34", 443)
        return address_connect(server.server_address, timeout)

    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        # Fixture wire and test CA only. The production hostname verifier,
        # signed history, HTTP client, status and byte budgets are unchanged.
        monkeypatch.setattr(ssl, "create_default_context", lambda: client)
        monkeypatch.setattr(socket, "create_connection", dial)
        market.fetcher = PinnedMarketplaceFetcher(resolver=lambda *_: ("93.184.216.34",))
        assert market.refresh(MARKET)["sequence"] == 2
        with pytest.raises(MarketplaceError):
            market.fetcher.get(SOURCE_ORIGIN + "/redirect", maximum=8000)
        assert len(seen) == 3 and seen[1][0].startswith("/history/") and seen[-1][0] == "/redirect"
        assert all(host == address.hostname and auth is None for _, host, auth in seen)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_site_and_cold_client_resume_after_128_verified_predecessors(tmp_path):
    builder, market, static = repo(tmp_path)
    directory = tmp_path / "indexes"
    directory.mkdir()
    for seq in range(1, 131):
        (directory / f"{seq}.json").write_bytes(static.append(builder))
    target = tmp_path / "public"
    args = SimpleNamespace(index=None, index_directory=directory, output=target, artifacts=tmp_path)
    assert assemble(args, builder.root, NOW)["sequence"] == 130
    static.files = {SOURCE_ORIGIN + "/" + path.relative_to(target).as_posix(): path.read_bytes()
                    for path in target.rglob("*") if path.is_file()}
    assert market.refresh(MARKET) == {"marketplaceId": MARKET, "changed": False, "historyRemaining": 1}
    assert not market._known_indexes and not market.state_path.exists()
    assert len(static.requests) == 129
    assert market.public_catalog()["marketplaces"][0]["historyRemaining"] == 1
    assert market.refresh(MARKET)["sequence"] == 130
    assert len(static.requests) == 131 and not market._history_progress
    assert "historyRemaining" not in market.public_catalog()["marketplaces"][0]
    (directory / "125.json").unlink()
    args.output = tmp_path / "incomplete"
    with pytest.raises(ValueError):
        assemble(args, builder.root, NOW)
    assert not args.output.exists()


def test_progress_requires_verified_boundary_and_new_tip_continuity(tmp_path, monkeypatch):
    from app.plugins.marketplace import history

    builder, market, static = repo(tmp_path)
    first = static.append(builder)
    market.refresh(MARKET)
    original = market.state_path.read_bytes()
    second = static.append(builder)
    for _ in range(4):
        static.append(builder)
    monkeypatch.setattr(history, "MAX_HISTORY_FILES", 2)
    assert market.refresh(MARKET)["historyRemaining"] == 2
    # A new publication extends the previous tip. Verify that edge, then
    # resume at the authenticated lower boundary and stay within this batch.
    static.append(builder)
    count = len(static.requests)
    assert market.refresh(MARKET)["historyRemaining"] == 1
    assert len(static.requests) - count == 3
    url = SOURCE_ORIGIN + "/" + filename(sha(second))
    static.files[url] = first
    with pytest.raises(MarketplaceError, match="digest mismatch"):
        market.refresh(MARKET)
    assert market.state_path.read_bytes() == original
    static.files[url] = second
    assert market.refresh(MARKET)["sequence"] == 7
    assert not market._history_progress


def test_byte_budget_and_pausing_forget_uncommitted_history(tmp_path, monkeypatch):
    from app.plugins.marketplace import history

    builder, market, static = repo(tmp_path)
    for _ in range(4):
        static.append(builder)
    monkeypatch.setattr(history, "MAX_HISTORY_BYTES", history.MAX_INDEX_BYTES)
    assert market.refresh(MARKET)["historyRemaining"] == 2
    market.set_session_access(False, market.status()["accessId"])
    assert not market._history_progress
    market.set_session_access(True, market.status()["accessId"])
    assert market.refresh(MARKET)["historyRemaining"] == 2
    assert market.refresh(MARKET)["historyRemaining"] == 1
    assert market.refresh(MARKET)["sequence"] == 4
    assert not market._history_progress


def test_long_offline_refresh_preserves_revocations_across_unmodified_batch_limits(tmp_path):
    builder, market, static = repo(tmp_path)
    static.append(builder)
    assert market.refresh(MARKET)["sequence"] == 1
    before = market.state_path.read_bytes()
    revoked = [{
        "scope": "release", "subject": builder.releases[0]["artifact"]["sha256"],
        "effectiveAt": "2026-07-22T01:30:00Z", "reasonCode": "MALICIOUS_RELEASE",
    }]
    for _ in range(259):
        static.append(builder, revocations=revoked)
    for remaining in (130, 2):
        count = len(static.requests)
        assert market.refresh(MARKET)["historyRemaining"] == remaining
        assert len(static.requests) - count == 129  # tip plus 128 predecessors
        assert market.state_path.read_bytes() == before
    assert market.refresh(MARKET)["sequence"] == 260
    original = market.state_path.read_bytes()
    assert len(market._known_indexes[MARKET].revocations) == 1

    # A later signed suffix cannot erase the last accepted withdrawal. The bad
    # edge is only visible when the second batch reaches our trusted anchor.
    for _ in range(130):
        static.append(builder)
    assert market.refresh(MARKET)["historyRemaining"] == 1
    with pytest.raises(MarketplaceError) as error:
        market.refresh(MARKET)
    assert error.value.code == "PLUGIN_MARKETPLACE_REVOCATION_ROLLBACK"
    assert market.state_path.read_bytes() == original
    assert market._known_indexes[MARKET].sequence == 260
