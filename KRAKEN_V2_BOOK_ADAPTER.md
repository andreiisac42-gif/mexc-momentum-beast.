# Kraken Spot WebSocket v2 book adapter

The adapter consumes Kraken's public WebSocket v2 `book` channel and translates
snapshots and updates into the shared `OrderBookSync` store.

## Protocol handling

- Kraken v2 supports multi-symbol subscriptions and depths 10, 25, 100, 500,
  and 1,000. The adapter validates these depth values.
- Snapshot and update messages carry a CRC32 checksum over the top 10 asks
  (ascending) followed by the top 10 bids (descending).
- Decimal precision is preserved in the adapter's checksum state. The
  WebSocket runner must decode JSON floating-point tokens as Decimal.
- All level changes in an update are applied before checksum verification.
  A zero quantity removes a price level.
- The local book is truncated to the subscribed depth after each update.
- A checksum mismatch or malformed update invalidates the book and requires
  a new snapshot.
- Kraken v2 book messages do not expose a sequence ID. The adapter uses a
  connection-local synthetic sequence only for the generic sync-store API;
  this is not represented as an exchange sequence. Reconnect resets that
  local epoch and requires a fresh WebSocket snapshot.
- The adapter validates RFC3339 source timestamps and crossed/empty books.

## Scope

This is an adapter only; no WebSocket runner or main.py activation is included
in this change. The adapter does not access private channels, API credentials,
trading endpoints, or transfer APIs. A transport must decode Decimal values,
subscribe to the public v2 book channel, require the initial snapshot, and
call mark_disconnected on socket loss.
