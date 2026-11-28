# Gateway — the Noise tunnel to your VM

After login, evx talks to the personal VM over an encrypted tunnel:
a WebSocket to `wss://hatch.metaaivm.com/v1/noise`, a Noise_XX
handshake with empty payloads, then protobuf envelopes carrying JSON
requests. The full design lives in `docs/GATEWAY-DESIGN.md`; this is
the short version for using it.

## What it does

- `Gateway(session)` — takes a `LoginSession` (vm_id, hatch token),
  opens the WebSocket (`verify=True`, Chrome fingerprint), runs the
  three-message Noise_XX_25519_AESGCM_SHA256 handshake via the
  `noiseprotocol` library, and keeps one logical consumer on the
  socket (concurrent reads corrupt the Noise decrypt state).
- `request` / `request_to` / `call_json` — unary calls over the
  envelopes (402 routes in `routes.json`).
- `subscribe_raw` / `subscribe_json` — ndjson event subscriptions.
- `download_file` — files the agent produced (`sandbox://...`).
- `send_message(text, ...)` — sends via `chat.stream`, then polls
  `chat.history` for the reply. The stream itself carries only the
  send echo; history is the source of truth. A reply is a
  `message.assistant` event newer than the baseline `seq` read before
  sending, with a status, non-empty text, and an empty
  `reply_to_message_id` (events with one are background pushes).
  If the baseline read fails, nothing is sent.

`evx send` is the CLI for it: one connection per command, reply
printed as it arrives, exit 4 when no reply comes within `--wait`.

## Data files (generated, do not hand-edit)

- `src/evx/desc0.bin.b64` — `noise_transport.proto` descriptor (base64;
  the GitHub push path only accepts UTF-8 files, so the binary ships
  as text and the loader decodes it)
- `src/evx/desc1.bin.b64` — `noise_envelope.proto` descriptor (base64)
- `src/evx/routes.json` — 402 gateway methods

Vendored from the reference client
[muse-cli](https://github.com/nikships/muse-cli) (MIT, Nik Ships),
which extracted them from the muse.ai web bundle with its
`scripts/extract_routes.py`. If calls start failing all at once, the
protocol probably drifted: re-derive these files from a fresh web
bundle instead of patching constants. evx still needs its own
re-derivation script (a port of `extract_routes.py`) — follow-up, not
in v0.4.0.

## Dependencies

`noiseprotocol>=0.3,<0.4` (pure Python; the crypto is done by
`cryptography`, installed with it) and `protobuf>=5.0`. Verified
2026-11-27 in a scratch venv: protobuf 7.36.2 (pure-Python wheel)
loads the descriptors with the reference's `descriptor_pool` /
`GetMessageClass` code, and the Noise XX handshake round-trips
between two `noiseprotocol` peers. No compiler needed on WSL Alpine
or Windows.

## Live checklist (J_F's Windows machine only)

The VM's egress blocks muse.ai, so everything in-VM runs against
mocks and a fake server. Still to verify live:

- `evx send` in the main chat; the reply arrives and the baseline
  `seq` logic returns the new reply, not an old one.
- A long reply that forces chunking, and a generated image (separate
  assistant event ~20 s later).
- `evx send --session-id <id>` in a side chat.
- Leaving a gateway connection idle past 15 minutes: does the next
  call still work, or does it need a reconnect with a fresh token?
