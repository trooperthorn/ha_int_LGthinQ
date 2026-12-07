# Decisions

## 2026-12-07, unreachable means LG gave no answer or reported the appliance offline

Core 2026.12 adds `UpdateFailedUnreachable`, a subclass of `UpdateFailed` that the
coordinator logs once at info level instead of error, to raise when the device or service
cannot be reached
(https://contributors.home-assistant.io/blog/2026/11/13/update-failed-unreachable/). The
status coordinator raises it in two cases:

- The LG API gave no answer: an aiohttp connection error (no connection, a refused or
  dropped connection, `ServerDisconnectedError`) or a timeout. Before this change these
  errors left `_async_update_data` unhandled, and core logged them at error level as
  "Error requesting ... data" or "Timeout fetching ... data".
- LG answered `NOT_CONNECTED_DEVICE` (1222): the cloud is up and the appliance is offline.
  The class docstring in core names that case: "a device that was turned off"
  (`homeassistant/helpers/update_coordinator.py`). The MQTT reconnect resync still finds the
  LG code on `__cause__`.

Every other LG error code (rate limit, rejected token, server error, an invalid response
envelope) means LG answered, so it stays `UpdateFailed` at error level.

A TLS failure at the handshake, certificate verification included, also stays
`UpdateFailed`: the host answered and could not be trusted, and that must stay visible at
error level instead of becoming one info line that the default WARNING level hides. aiohttp
3.14.5 raises `ClientSSLError` (`ClientConnectorCertificateError` for a certificate) for it,
and that class derives from `ClientConnectionError`, so the coordinator tests for it before
converting. A TLS error after the handshake arrives as a `ClientOSError` whose cause is the
`ssl.SSLError` (aiohttp `client_proto.py`, `connection_lost`). That is a dropped connection
and converts like any other, so the test looks at the error and its direct cause for
`ClientSSLError` only, not for `ssl.SSLError`.

The new messages name the aiohttp error type only. aiohttp's connection timeout message
contains the request URL, and the URL contains the device ID, which the integration keeps
out of logs elsewhere (`diagnostic_redaction.device_ref`).

Rejected: treating every `ClientError` as unreachable, because a payload or protocol error
can come from an answer; those still reach core unhandled, as before. Rejected: walking the
whole exception chain for an `ssl.SSLError`, which would keep a dropped connection at error
level.
