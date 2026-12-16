"""Host-owned connections to external decision providers.

Providers supply decisions; market data, matching, accounts and audit remain
owned by the existing backtest service.
"""

# Identity strings live here, apart from the pydantic manifest contract, so
# the service and the run workers can name them without importing pydantic.
CONNECTION_PROTOCOL = "candlescope.external-provider-connection/1"
EXTERNAL_REVISION = "external-decision-provider-v1"
