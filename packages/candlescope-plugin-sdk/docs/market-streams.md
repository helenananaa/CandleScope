# Supervised public market feeds

See [the sample](../../../examples/unified-plugins/live-feed/manifest.json) and
[Python client](../src/candlescope_plugin_sdk/unified/wss.py). The unified host
accepts `network.wss/1` only on a restricted package declaring the named
realtime `market-data-provider/2`. This approval is independent of
`network.connect/1`. A provider can still use an approved HTTPS history path.
WSS carries public UTF-8 text. It does not inherit credentials or custom headers.

The required scope names the contribution, 1–16 exact lowercase DNS names,
1–8 TCP ports, and positive integer limits. Host ceilings are 8 connections
per plugin and 32 overall, 16 KiB per message, 64 queued messages,
60 opens and 600 sends per minute per plugin. No IP literals, private targets,
redirects, proxy discovery or disabled TLS validation. DNS is checked before
connecting to one resolved address. TLS and the Host header use the approved
hostname. The broker audits the operation, size and authority. Opening logs
the domain and port without payload, URL parameters or handle.

Use the activation's `network.wss` capability and current request context to
construct `MarketSocket`. Return each request as a `HostCallInvocation`. Continue
with the result in `complete_host_call`. The host binds this opaque connection
to the current entry instance, contribution and actual stream lifetime.

| Host call | When | Input and result |
| --- | --- | --- |
| `network.wss.open` | Once in `stream.open` | `url` → `connection` |
| `network.wss.send` | Opening or polling | `connection`, `message` → `sent` |
| `network.wss.read` | During `stream.poll` | `connection`, `limit` (1–64), `waitMs` (0–5000) → `messages` in order. A timeout returns an empty array |
| `network.wss.close` | Stream teardown | `connection` → `closed`. The host releases the connection even after a failed open or a missing sidecar reply |

A host poll drains the local inbox. It never polls the exchange REST API.
Map messages into the ordinary provider batch and maintain its independent
sequence. A disconnection, malformed frame, gap or overflow invalidates the
stream. The host session owns backoff and opens a new stream with `resync`.
Subscribe afresh in the new open call. Book consumers must begin again
with a snapshot. Never reconnect in parallel inside the plugin.

The signed integration test uses a simulated market and an isolated Python
process. Transport tests separately exercise a TLS peer and redirect rejection.
The example endpoint is reserved for tests. No exchange availability is implied.
