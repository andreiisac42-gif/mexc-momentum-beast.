# Kraken Spot WebSocket v2 public book transport

`KrakenSpotWebSocketRunner` uses the public v2 endpoint
`wss://ws.kraken.com/v2` and subscribes to a bounded batch of Spot symbols
on the `book` channel.

## Protocol and lifecycle

- Sends one subscription request with channel `book`, the requested symbol
  list, configured depth, and `snapshot=true`.
- Kraken sends a separate acknowledgement for each requested symbol. The
  runner validates every acknowledgement and buffers early data until all
  acknowledgements arrive.
- JSON floating-point values are decoded as Decimal before passing messages
  to the CRC32-verifying adapter.
- A book snapshot must precede updates; every snapshot/update checksum is
  verified by the adapter before it is accepted.
- Kraken v2 book messages have no exchange sequence IDs. The adapter uses a
  connection-local synthetic sequence for the shared store only.
- aiohttp WebSocket ping/pong is enabled. Kraken heartbeat channel messages
  refresh local freshness for each subscribed book. A bounded idle watchdog
  forces reconnect if no data/heartbeat arrives.
- Inbound queue and pre-ack buffer are bounded. Queue overflow, subscription
  rejection, checksum failure, malformed data, idle timeout, or socket close
  causes the connection to be invalidated and reconnected with capped
  exponential backoff.
- A reconnect requires new WebSocket snapshots; no REST snapshot is spliced
  into the live stream.

## Scope

Standalone public market-data transport. It is not wired into
`stream_supervisor.py` or `main.py`; live-feed soak testing remains
outstanding. No credentials, private channels, trading endpoints, cancels,
deposits, withdrawals, or transfer APIs are used.
