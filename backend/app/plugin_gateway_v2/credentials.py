"""Provider keys the Host adds to a plugin's HTTPS requests (ADR-DATA-002 D6b).

A ``market-data-provider/2`` declares each key it needs, where it goes (a
header or a query parameter) and the hosts it may be sent to. The plugin asks
for a key by its ID on one request; the gateway checks that the activation
holds ``secrets.use`` for that key and host, reads the key the user saved in
Settings → Data sources, and adds it. The plugin never receives the value.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.data_sources.registry import DataSource, plugin_sources
from app.plugin_security_v2.capabilities import CapabilityLease
from app.plugin_security_v2.errors import security_error


SECRETS_PERMISSION = "secrets.use"

SiblingLease = Callable[[CapabilityLease, str], "CapabilityLease | None"]
SourceLookup = Callable[[str], Sequence[DataSource]]
SecretLookup = Callable[[str, str], "str | None"]


@dataclass(frozen=True, slots=True)
class CredentialInjection:
    credential_id: str
    header: str | None
    query: str | None
    value: str
    secret: str


def _saved_secret(source_id: str, field_id: str) -> str | None:
    from app.data_sources.credentials import saved_secret

    return saved_secret(source_id, field_id)


class ProviderCredentialInjector:
    def __init__(
        self,
        *,
        sibling_lease: SiblingLease,
        sources: SourceLookup = plugin_sources,
        secret: SecretLookup = _saved_secret,
    ) -> None:
        self._sibling_lease = sibling_lease
        self._sources = sources
        self._secret = secret

    def resolve(
        self, lease: CapabilityLease, credential_ids: Sequence[str], host: str
    ) -> tuple[CredentialInjection, ...]:
        grant = self._sibling_lease(lease, SECRETS_PERMISSION)
        if grant is None:
            raise security_error(
                "PLUGIN_CREDENTIAL_NOT_GRANTED",
                "secrets.use is not granted to this plugin activation",
                plugin_id=lease.plugin_id,
            )
        granted = grant.scope.get("credentials")
        pairs = {
            (item.get("id"), item.get("domain"))
            for item in (granted if isinstance(granted, list) else ())
            if isinstance(item, dict)
        }
        declared = {
            field.id: (source, field)
            for source in self._sources(lease.plugin_id)
            for field in source.fields
        }
        result: list[CredentialInjection] = []
        for credential_id in credential_ids:
            found = declared.get(credential_id)
            if found is None:
                raise security_error(
                    "PLUGIN_CREDENTIAL_UNKNOWN",
                    "the plugin does not declare this provider credential",
                    plugin_id=lease.plugin_id,
                    details={"credential": credential_id},
                )
            source, field = found
            if host not in field.domains:
                raise security_error(
                    "PLUGIN_CREDENTIAL_DOMAIN_DENIED",
                    "this provider credential is not sent to the requested host",
                    plugin_id=lease.plugin_id,
                    details={"credential": credential_id},
                )
            if (credential_id, host) not in pairs:
                raise security_error(
                    "PLUGIN_CREDENTIAL_NOT_GRANTED",
                    "secrets.use does not cover this provider credential on this host",
                    plugin_id=lease.plugin_id,
                    details={"credential": credential_id},
                )
            secret = self._secret(source.id, field.id)
            if not secret:
                raise security_error(
                    "PLUGIN_CREDENTIAL_MISSING",
                    "the user has not saved this provider credential",
                    plugin_id=lease.plugin_id,
                    details={"credential": credential_id},
                )
            if not field.valid(secret):
                # Settings refuses such keys; one edited in the password store
                # is not sent, since the response mask relies on the format.
                raise security_error(
                    "PLUGIN_CREDENTIAL_INVALID",
                    "the saved provider credential is not a valid key; replace it "
                    "in Settings → Data sources",
                    plugin_id=lease.plugin_id,
                    details={"credential": credential_id},
                )
            value = f"{field.scheme} {secret}" if field.scheme else secret
            result.append(
                CredentialInjection(credential_id, field.header, field.query, value, secret)
            )
        return tuple(result)


__all__ = ["CredentialInjection", "ProviderCredentialInjector", "SECRETS_PERMISSION"]
