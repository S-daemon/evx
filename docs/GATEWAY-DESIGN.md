# Gateway design: Noise tunnel + protobuf envelopes for evx

Status: implemented in v0.4.0 (`src/evx/gateway.py`, `evx send`).
Design verified against the reference; see "v0.4.0 notes" at the end.
Date: 2026-11-27. Reference: `muse-cli` v0.3.16 (`~/workspace/muse-cli-ref/`,
read-only reference, MIT — do not publish it), specifically
`docs/PROTOCOL.md`, `src/muse_cli/gateway.py`, `tests/test_gateway.py`,
`scripts/extract_routes.py`, and `pyproject.toml`.

Goal: add a `Gateway` to evx that opens the same encrypted tunnel to the
user's personal VM that the muse.ai web app uses, then speaks the same
protobuf envelopes over it — so evx can `send` a chat message from the
terminal. The login half is already done and verified live
(`src/evx/login.py`: cookies → `access_token` → `vm_id` → hatch token,
2026-11-27 on J_F's Windows machine). This document covers only what comes
after login: the WebSocket, the Noise handshake, and the envelopes.

Rules the reference states, and evx must keep:

- Do not guess at crypto or framing. If the protocol drifts, re-derive it
  from a fresh web bundle instead of patching constants by hand.
- Exactly one consumer of the WebSocket at a time. Concurrent reads corrupt
  the stateful Noise decrypt (fatal `BAD_DECRYPT`).
- Never print, log, or commit cookies or tokens.

## 0. Layers

```
evx login (done)           cookies → POST /api/auth/check → access_token
                           GET /api/session → vm_id
                           POST /api/hatch/token → hatch token
  │  wss://hatch.metaaivm.com/v1/noise?vm_id=..&auth_token=..
  │  Noise_XX_25519_AESGCM_SHA256, empty payloads both ways
  ▼
personal VM gateway
  │  protobuf envelopes (descriptors in desc0.bin / desc1.bin)
  │  request/response + newline-JSON event subscriptions
  ▼
chat / feed / goals / ideas / sessions / ...
```

The gateway host is the shared `hatch.metaaivm.com`, not the per-VM
hostname. Plain TLS to the per-VM host is reset at the edge; a Chrome
fingerprint (`curl_cffi` `impersonate="chrome"`) is required for the
WebSocket connect as well as for the HTTPS calls. `curl_cffi`'s
`WebSocket.connect` defaults `verify=None`, which disables TLS certificate
verification entirely — the reference passes `verify=True` explicitly, and
evx must do the same.

## 1. The Noise handshake

### 1.1 What the reference actually does

From `Gateway.__init__` in the reference (`src/muse_cli/gateway.py`):

```python
noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
noise.set_as_initiator()
noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
noise.start_handshake()
self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)   # msg 1
m2, _ = self.ws.recv(timeout=20)
noise.read_message(bytes(m2))                                     # msg 2
self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)   # msg 3
assert noise.handshake_finished
```

That is the whole handshake. There is no other crypto code in the
reference: every byte of key derivation, hashing, DH, and encryption is
delegated to `noiseprotocol`'s `NoiseConnection`. evx must do the same —
do not reimplement Noise.

Timeouts: 20 s for the connect and for each handshake message. A timeout
(or any failure) closes the socket before re-raising. `TimeoutError` for
timeouts, other failures propagate.

### 1.2 Pattern: Noise_XX_25519_AESGCM_SHA256

- `XX`: the interactive handshake pattern (mutual authentication shape,
  no pre-shared keys, no pre-known static keys).
- `25519`: X25519 Diffie-Hellman, 32-byte public keys and shared secrets.
- `AESGCM`: AES-256-GCM AEAD for both handshake payload encryption and
  transport.
- `SHA256`: the hash for the handshake hash and HKDF.

The XX token sequence, per the Noise Protocol Framework specification
(section 7.5), is:

```
-> e
<- e, ee, s, es
-> s, se
```

Mapped onto the three calls above, with **empty payloads both ways**
(the reference calls this "standard mode"):

| Message | Direction | Tokens | Content on the wire |
|---------|-----------|--------|---------------------|
| 1 | initiator → responder | `e` | Initiator ephemeral public key (32 bytes), sent in the clear. Payload is empty (`b""`). |
| 2 | responder → initiator | `e, ee, s, es` | Responder ephemeral public key; DH of the two ephemerals (`ee`); responder static public key, encrypted under the current handshake key (`s`); DH of initiator ephemeral × responder static (`es`). Payload is empty. |
| 3 | initiator → responder | `s, se` | Initiator static public key, encrypted (`s`); DH of initiator static × responder ephemeral (`se`). Payload is empty. |

After message 3, `handshake_finished` is true and the transport keys are
derived. This account negotiates standard mode (empty msg 3). The
reference notes an attested/RV mode with SNP attestation and HMAC proofs
exists in the web client for other configurations — it is **not**
implemented in the reference's `gateway.py`. See section 6.

Two facts worth noticing:

- The initiator's **static** keypair is fresh random bytes per connection
  (`os.urandom(32)` as the static private key). There is no persistent
  client identity key. The server does not authenticate the client by a
  long-term Noise static key; authentication happens before Noise, via the
  hatch token in the WebSocket URL query (section 3), plus TLS.
- The server's static key is likewise not pinned or verified by the
  client. The Noise layer provides confidentiality (and integrity) of the
  tunnel; server authentication rests on TLS to `hatch.metaaivm.com` and
  on the hatch token.

### 1.3 Key derivation and handshake hash (inside noiseprotocol)

`gateway.py` shows none of this. What follows is the standard Noise
mechanics as defined by the Noise Protocol Framework specification and as
implemented by `noiseprotocol` — stated here so evx's author knows what
is being delegated, not so evx reimplements it:

- The handshake hash `h` and chaining key `ck` start from the protocol
  name: `h = ck = "Noise_XX_25519_AESGCM_SHA256"` padded with zero bytes
  to 32 bytes. The (empty) prologue is mixed in first.
- Each token updates the state through `MixHash` (hash the new public
  key or ciphertext into `h`) and `MixKey` (HKDF-SHA256 with salt `ck`
  over the DH output, producing a new `ck` and a temporary encryption
  key). Payloads are encrypted once a handshake key exists — that is why
  the `s` in messages 2 and 3 travels encrypted while the `e` in
  message 1 travels in the clear.
- After message 3, `Split()` runs HKDF-SHA256 with salt `ck` and empty
  input key material, producing 64 bytes that are cut into two 32-byte
  AESGCM keys: one for initiator → responder, one for responder →
  initiator. Both transport nonces start at 0.
- Transport encryption is AES-256-GCM. Nonces are 64-bit counters
  starting at 0, incremented once per message, encoded as 12 bytes (4
  zero bytes followed by the counter little-endian). Each ciphertext
  carries a 16-byte authentication tag. The maximum plaintext of one
  Noise transport message is 65535 bytes — this is why large replies are
  split at the envelope layer (section 2.3). Associated data handling is
  internal to `noiseprotocol`; evx only ever calls `encrypt`/`decrypt`.

### 1.4 Transport phase

After the handshake, every WebSocket binary frame is one Noise transport
ciphertext:

```python
# send
self.ws.send_bytes(bytes(self.noise.encrypt(frame_bytes)))
# receive
data, _flags = self.ws.recv(timeout=remaining)
pt = bytes(self.noise.decrypt(bytes(data)))
```

- `send_bytes` / `recv` are `curl_cffi` WebSocket calls. These are
  **binary** frames. (The CDP lesson about TEXT frames does not apply
  here — Noise messages are binary by design.)
- `recv` returns a `(data, flags)` tuple; the reference ignores flags.
- Decrypt state is stateful (the nonce counter advances on every
  message), which is why concurrent readers corrupt it. The reference
  guards receives with a lock as a backstop, but callers must still keep
  exactly one logical frame consumer at a time.

## 2. The protobuf envelope

### 2.1 Where the message types come from

There are **no `.proto` source files** in the reference repo. The message
types are compiled descriptors, `desc0.bin` (`noise_transport.proto`)
and `desc1.bin` (`noise_envelope.proto`), stored as serialized
`FileDescriptorProto` blobs next to `gateway.py` and loaded at import:

```python
_pool = descriptor_pool.DescriptorPool()
for _i in (0, 1):
    _fd = descriptor_pb2.FileDescriptorProto()
    with open(os.path.join(_HERE, f"desc{_i}.bin"), "rb") as fh:
        _fd.ParseFromString(fh.read())
    _pool.Add(_fd)

def _msg(name):
    return message_factory.GetMessageClass(_pool.FindMessageTypeByName(name))

NoiseTransportFrame = _msg("ingress_rev_proxy.NoiseTransportFrame")
ServiceRequest = _msg("hatch.noise.ServiceRequest")
ServiceResponse = _msg("hatch.noise.ServiceResponse")
ServiceFrame = _msg("hatch.noise.ServiceFrame")
ApplicationRequest = _msg("hatch.noise.ApplicationRequest")
```

(`ApplicationResponse` is not loaded by name; it is reached through the
`ServiceFrame` oneof, see 2.2.)

The descriptors were extracted from the muse.ai web app's own client
bundle by `scripts/extract_routes.py`: it crawls the logged-in app shell,
follows `static/chunks/*.js`, and pulls out base64 `FileDescriptorProto`
blobs whose `fd.name` is one of the two proto names, plus the route table
(`routes.json`, 402 methods). The route table and the descriptors are
**generated data — do not hand-edit**. Re-derive them when the protocol
drifts.

Consequence for evx: evx needs the same two descriptor blobs and the
route table. Options, in order of preference:

1. **Re-derive** them from the live web bundle with evx's own port of
   the extraction script (needs a working login and a crawl of ~1300
   chunks). This keeps evx self-contained and is the same method the
   reference uses.
2. Vendor the reference's `desc0.bin` / `desc1.bin` / `routes.json`.
   They are generated data extracted from Meta's bundle, and the
   reference is MIT-licensed — but copying them into evx's public repo
   without re-deriving freezes whatever version the reference had, and
   evx would still need a re-derivation path for drift. Prefer option 1.

Field numbers and wire details live only in those descriptors. The field
**names and shapes** below are what the reference's code uses; they are
all evx needs to write, because the descriptors carry the numbers.

### 2.2 Message types and fields

**`ingress_rev_proxy.NoiseTransportFrame`** (outer frame, one per
WebSocket binary frame):

| Field | Type | Notes |
|-------|------|-------|
| `chunk_id` | int64 | Random per logical reply (`struct.unpack("<q", os.urandom(8))[0]`). Frames that belong to one split reply share it. |
| `chunk_index` | int | 0-based index within the split reply. |
| `total_chunks` | int | 1 for an unsplit reply; > 1 when split. A missing/zero value counts as 1. |
| `payload` | bytes | One chunk of a serialized `ServiceResponse` (response direction) or a whole serialized `ServiceRequest` (request direction). |

**`hatch.noise.ServiceRequest`**:

| Field | Type | Notes |
|-------|------|-------|
| `service` | enum `ServiceType` | Which gateway service handles the call (see below). |
| `payload` | bytes | A serialized `ServiceFrame`. |

`ServiceType` enum (`hatch.noise.ServiceType`): `daemon` 0, `sentinel` 1,
`vault` 2, `authd` 3, `ssh_access` 4, `yolk` 5. The reference's test
asserts the enum values match the `SERVICE_<NAME>` names exactly.

**`hatch.noise.ServiceFrame`**:

| Field | Type | Notes |
|-------|------|-------|
| `stream_id` | int | Starts at 1, increments once per request (`_open`). Replies are matched to requests by this id. |
| `request` | `ApplicationRequest` | Oneof `kind`: set on outgoing frames. |
| `response` | `ApplicationResponse` | Oneof `kind`: set on the first reply frame. |
| `body_chunk` | message `{data: bytes, end_body: bool}` | Oneof `kind`: follow-up frames carrying the rest of a body. |
| `reset` | message `{code, reason}` | Oneof `kind`: the server aborts the stream. |

**`hatch.noise.ApplicationRequest`**:

| Field | Type | Notes |
|-------|------|-------|
| `verb` | string | HTTP method from the route (`GET`, `POST`, …). |
| `path` | string | Route path with `{params}` substituted (URL-quoted) and the query string appended for GETs. |
| `headers` | repeated `{key, value}` | Always includes `x-request-id` (a fresh `uuid4` per request); `content-type: application/json` only when the body is non-empty. |
| `body` | bytes | JSON-encoded params (non-GET), or empty. |
| `end_body` | bool | Always `True` on requests the reference sends. |

**`hatch.noise.ApplicationResponse`** (reached via the `ServiceFrame`
oneof):

| Field | Type | Notes |
|-------|------|-------|
| `status` | int | HTTP-style status. |
| `headers` | repeated `{key, value}` | Response headers, lower-cased by the client on receipt. |
| `body` | bytes | First body bytes (may be empty; the rest arrives as `body_chunk`s). |
| `end_body` | bool | `True` when the body is complete in this frame. |

**`hatch.noise.ServiceResponse`**: a single field, `payload` (bytes) —
a serialized `ServiceFrame`.

### 2.3 Framing, chunking, and the request/response cycle

Sending one request (`Gateway._open` + `_send_envelope`):

1. Look up the method in the route table (`routes.json`: `{method,
   httpMethod, path, service?, requestBody?, requestTimeoutMs?,
   maxResponseBytes?, ...}`).
2. Build the path: substitute `{path_params}` (URL-quoted), append the
   query string for GETs. List values become repeated keys
   (`voice.catalog?source=library&gender=F&gender=M`) via
   `urlencode(..., doseq=True)`.
3. Body rules: non-GET routes send the whole params object (path params
   included) as the JSON body; routes with `requestBody: "empty"` send no
   body and no content-type header; GET routes send no body — a `body`
   passed to a GET is treated as the query instead.
4. Wrap in `ServiceFrame(stream_id=N)` with the `request` oneof, wrap
   that in `ServiceRequest(service=...)`, wrap that in a
   `NoiseTransportFrame` (`chunk_index=0`, `total_chunks=1`), Noise
   encrypt, one WebSocket binary frame.

Receiving (`Gateway._read_frame`):

1. Read one WebSocket binary frame, Noise decrypt, parse as
   `NoiseTransportFrame`.
2. If `total_chunks == 1`, its payload is one whole `ServiceResponse`.
   If larger, buffer the chunk under its `chunk_id` and keep reading
   until every index `0..total_chunks-1` is present, then join them in
   order. Frames of different `chunk_id`s can interleave, and single
   (unchunked) frames can arrive between chunks of another reply — the
   buffer is keyed per id and a complete single frame is returned
   immediately without disturbing the pending parts. (A reply larger
   than one Noise message — 65535 bytes of plaintext — is split this
   way; the reference hit it on `egress.approvals`, ~123 KB. Parsing a
   single chunk alone fails with `DecodeError: Wire format was corrupt`.)
3. Parse the joined payload as `ServiceResponse`, then its `payload` as
   `ServiceFrame`, and return the frame.

The unary exchange (`Gateway._exchange`):

1. Send as above; the deadline is the route's `requestTimeoutMs` when
   `timeout=None` (30 s when the route has none).
2. Read frames until one with the matching `stream_id` arrives; frames
   for other streams are skipped.
3. A `response` frame sets `status` and `headers`; its `body` goes to
   the sink if the status is 2xx, otherwise it is buffered as the error
   body. `done` is set from `end_body`.
4. `body_chunk` frames feed the sink (or the error buffer) until a chunk
   with `end_body` arrives.
5. A `reset` frame raises `GatewayError(-1, "stream reset <code>:
   <reason>")`.
6. No response within the deadline raises `TimeoutError`. A non-2xx
   status raises `GatewayError(status, first 500 bytes of the error
   body)`. A response that never sets `end_body` in time raises
   `TimeoutError`.

`Gateway.request()` collects the body bytes and returns them;
`request_to(fh, ...)` streams them into a file object (used for large
binary downloads such as the data export); `call_json()` parses the body
as JSON and returns `result` (or the whole object), raising
`GatewayError` when the JSON has `"ok": false`.

### 2.4 How a chat message is framed

A chat call is an ordinary unary request in this envelope: a JSON body
inside `ApplicationRequest`, a `ServiceResponse` back, body chunks until
`end_body`. There is nothing chat-specific in the framing itself. What
is specific is how the reply is collected, and the reference documents
quirks the design must respect:

- **Subscriptions** (`chat.subscribe`, `chat.stream`, …) use the same
  envelope, but the server streams `application/x-ndjson` records in
  body chunks. The reference's `subscribe_raw` runs a reader thread
  feeding a queue, splits the buffered bytes on newlines, and ends on
  `end_body`, an idle timeout, an overall timeout, or a record cap, with
  an `on_record` callback per line as it arrives.
- **Live `chat.subscribe` events use different shapes**
  (`delta.text_append` with `message_seq` + text chunks,
  `delta.message_done` with the full transcript) and only cover
  main-chat traffic: threaded replies never arrive as live events, just
  a `sessions.updated` snippet. The `chat.stream` response stream itself
  carries only the send echo, then ends.
- **Therefore `send` polls `chat.history` instead of watching the
  stream.** The documented pattern: read the newest history `seq`
  before sending, then count only later events as the reply. If that
  baseline read fails, do not send at all — a baseline of 0 would return
  an old reply as the new answer. Genuine assistant replies have an
  **empty `reply_to_message_id`**; proactive pushes (Telegram drafts,
  background task updates) are self-referential there, which is how a
  reply is told apart from background chatter. History events use
  `event_name` (`message.user` / `message.assistant`) and carry the text
  in both top-level and `payload.display_text`; history is the source of
  truth.
- Generated media arrives as a **separate** assistant event after the
  text reply (~20 s later for an image). A `send --download` flow must
  therefore wait until the history `seq` has been quiet for a settle
  interval before collecting files.
- `chat.history` takes GET query params only; `transcript_mode` is
  rejected (omit it); `session_id` scopes to a side chat; `limit` works.

**Confirmed 2026-11-27 (from the reference's `chat.py` + `routes.json`,
after this document was written):** the send route is **`chat.stream`**
— POST `/chat/stream`, `noiseOnly: true`, `streamMode: "subscription"`.
`chat.py:136 send(text)` calls `gw._open("chat.stream", body=...)` with
body `{"items": [{"type": "text", "text": text}], "node_id": <cfg node_id>,
"capabilities": {}, **scope}` where scope is `{"session_id": ...}` in a
side chat, `{}` in the main chat. The stream itself carries only the
send echo, then ends; the reply is collected by polling `chat.history`
(`call_json`, GET `/chat/history`, body `{"limit": N, **scope}`), exactly
as described above. Timing constants from `chat.py`: WAIT = 300 s (first
reply), POLL = 1 s (between history reads), QUIET = 10 s (silence after
a reply before taking the next message). `chat.subscribe` (POST
`/chat/subscribe`, `requestTimeoutMs` 30000) is the live-stream route;
`send` does not use it.

## 3. WebSocket URL and auth

```
wss://hatch.metaaivm.com/v1/noise?vm_id=<vm_id>&auth_token=<hatch_token>
```

- `vm_id`: from `GET /api/session` (evx `fetch_session_info`).
- `auth_token`: the hatch token from `POST /api/hatch/token` with body
  `{"vmAddress": "wss://<vm_id>.metaaivm.com/", "vmName": "<vm_id>"}`,
  URL-quoted (`urllib.parse.quote(token, safe='')`).
- All three HTTPS calls need the browser `Sec-Fetch-*` headers and
  `curl_cffi` `impersonate="chrome"`, or they return 403. evx's
  `login.py` already implements all three and was verified live on
  2026-11-27; its `LoginSession` (`vm_id`, `access_token`,
  `hatch_token`) already exposes the exact URL as the `ws_url` property.
  The gateway module should take a `LoginSession`, not re-fetch tokens.
- The hatch token is used **only** as the `auth_token` query parameter
  at WebSocket connect time. It is not sent inside the Noise handshake
  (the handshake payloads are empty) and not sent in any envelope.
- Token lifetimes (reference `AGENTS.md`, and evx's login module):
  access and hatch tokens are cached for ~15 minutes and refetched when
  refused. The cookies (`hatch_sess`) are the long-lived credential;
  derived tokens are re-fetched on every use. Whether one gateway
  connection survives past a token's 15-minute life is **not** stated in
  the reference — see section 6.

## 4. Dependencies

The reference's `pyproject.toml` (`requires-python = ">=3.10"`):

```toml
dependencies = [
    "curl_cffi>=0.17",
    "noiseprotocol>=0.3",
    "protobuf>=5.0",
]
```

evx already depends on `curl_cffi` (unpinned). It would add
`noiseprotocol` and `protobuf`.

### 4.1 What each library is

- **`noiseprotocol` 0.3.1** (PyPI, MIT, by Piotr Lizonczyk) is the
  pure-Python Noise Protocol implementation the reference uses
  (`from noise.connection import NoiseConnection, Keypair`). The wheel is
  `noiseprotocol-0.3.1-py3-none-any.whl` — pure Python, no compilation on
  any platform. But it is **not** self-contained: its metadata requires
  `cryptography (>=2.8)`. The actual X25519, AESGCM, and HKDF work is
  done by `cryptography`; `noiseprotocol` is the protocol state machine
  (handshake patterns, hash chaining, nonce/cipher-state bookkeeping).
  Latest release is 0.3.1, dated 2020-03-03. Its `requires_python` is
  the stale `~=3.5`, but it installs and runs on 3.10–3.14 (the
  reference supports Python 3.10+). It is effectively unmaintained —
  see section 6.
- **`protobuf`** — the runtime for the descriptors. Latest on PyPI is
  7.36.2 (`requires_python >=3.10`). **Verified 2026-11-27 by a pip
  download probe for the musllinux platform: protobuf 7.36.2 ships as
  `protobuf-7.36.2-py3-none-any.whl` (179 kB, pure Python).** No
  compilation is needed anywhere. Note this is a change from the 5.x/6.x
  era, whose wheels carried a compiled (upb) extension and, per a PyPI
  metadata search, no musllinux wheel at all — pinning `protobuf<7` on
  Alpine would fall back to building the sdist (C++ compiler required).
- **`cryptography`** (transitive, via `noiseprotocol`) — compiled
  Rust/C extension. Verified 2026-11-27 by a pip download probe for the
  musllinux platform: `cryptography-42.0.8-cp39-abi3-musllinux_1_1_x86_64.whl`
  resolves and installs on Alpine with no compiler. (The `abi3` wheel
  covers CPython 3.9+.) Windows `win_amd64` wheels exist as usual.

### 4.2 Install notes

Windows (PowerShell, J_F's machine, Python 3.12 venv):

```powershell
.venv-win\Scripts\pip install noiseprotocol protobuf
```

WSL Alpine (same venv pattern as the existing evx install):

```bash
pip install noiseprotocol protobuf
```

No compiler is needed on either platform with the wheels above
(`curl_cffi` already ships musllinux wheels — established in the evx
login work). Two cautions:

1. **Pin `protobuf` deliberately, after one check.** `protobuf>=5.0`
   resolves today to the pure-Python 7.36.2, which is convenient — but
   the reference was written against protobuf 5/6, and the
   `descriptor_pool` / `message_factory.GetMessageClass` API surface
   must be verified against 7.x in a scratch venv before evx pins it
   (see section 5). If 7.x breaks the descriptor loading, the fallback
   is pinning `protobuf>=5,<7` — and accepting that Alpine then needs a
   C++ toolchain to build the sdist.
2. **Do not vendor `noiseprotocol`'s source.** It is a dependency like
   any other; pin the version (`noiseprotocol>=0.3,<0.4` matches the
   reference) and let pip resolve it.

## 5. Test plan

Constraint: the VM's egress blocks muse.ai and `hatch.metaaivm.com`, so
no test in the VM can touch the real gateway. All of the following runs
offline, with mocks and a fake server. Live verification happens only on
J_F's Windows machine (section 5.4).

### 5.1 Unit tests: framing (mirror the reference's test_gateway.py)

Build the gateway object without a socket, as the reference does:
construct it via `__new__`, inject a mock `ws` whose `recv` yields
pre-serialized transport frames, and a mock `noise` whose `decrypt` is
the identity. Then:

- Single frame: `_read_frame` returns the `ServiceFrame` with the right
  `stream_id` and body.
- A frame without `total_chunks` counts as one chunk.
- Chunk reassembly: a 5000-byte payload split into 3 chunks rejoins;
  the chunk buffer is empty afterwards.
- Out-of-order and interleaved chunks: two replies split and shuffled
  reassemble to the right streams in the right order.
- A complete single frame arriving between chunks of another reply is
  returned first without swallowing the pending chunks.
- `_open` request building: list query values become repeated keys;
  `requestBody: "empty"` routes drop the body and the content-type
  header; a route's `service` maps to the right `ServiceType` id.
- Streaming: `request_to` joins `response` + `body_chunk` frames into a
  file, returns headers, and reports progress; a 403 response raises
  `GatewayError` with the status and writes nothing; `call_json` joins
  split JSON bodies.
- Timeouts with a fake clock: a silent socket times out within the
  request timeout; a reply that stalls between chunks times out within
  the request timeout; a stalled handshake closes the socket and raises
  `TimeoutError`.
- Route table: method names unique, every route uses a known service and
  a known HTTP verb, the `ServiceType` enum matches the id map.

### 5.2 Integration test: the real handshake against a fake Noise peer

This is the test that proves evx's handshake code — not just its framing
— is correct, without the real server. Use `noiseprotocol` itself as the
responder over an in-memory transport (a `socketpair`, or a pair of
byte queues standing in for the WebSocket):

1. Responder: `NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")`,
   `set_as_responder()`, a fresh random static keypair,
   `start_handshake()`.
2. Drive evx's initiator code (the exact `Gateway.__init__` handshake
   block) against it: initiator `write_message(b"")` → responder
   `read_message` → responder `write_message(b"")` → initiator
   `read_message` → initiator `write_message(b"")` → responder
   `read_message`. Assert `handshake_finished` on both sides.
3. Round-trip: responder `encrypt(b"hello")` → initiator `decrypt`
   returns `b"hello"`, and the reverse. This proves both sides derived
   the same transport keys.
4. Negative cases: responder sends garbage instead of message 2 (or
   nothing at all) → initiator raises and closes the socket; responder
   uses a different pattern name → handshake fails; initiator sends a
   second handshake message after finishing → error.

### 5.3 Integration test: fake WebSocket gateway server

evx's `Gateway` must accept an injectable gateway host / WS URL (for
tests only) instead of hardcoding `hatch.metaaivm.com` — the reference
hardcodes it, which is why the reference can only test the handshake
with a mocked socket. With the URL injectable, run a minimal WebSocket
server on `127.0.0.1` in the test process that:

- accepts the connection, then acts as the Noise responder exactly as
  in 5.2, reading and writing binary frames;
- after the handshake, answers one canned unary call (e.g. a small JSON
  body for a `chat.history`-shaped route) and asserts the incoming
  `ServiceFrame` has `stream_id` 1, a `request` oneof, and an
  `x-request-id` header;
- then, scripted per test: a reply larger than 65535 bytes split into
  chunks, delivered out of order and interleaved with a second stream's
  frames; a 403 error reply; a `reset` frame mid-call; a server that
  goes silent (timeout); a subscription that streams three ndjson
  records across body chunks and then `end_body`.

A hand-rolled `asyncio` WebSocket server is enough; do not add a server
dependency to evx for this — keep the fake server inside
`tests/test_gateway.py`.

### 5.4 Live checklist (J_F's Windows machine only)

- `evx send` against the real gateway in the main chat; confirm the
  reply arrives and the history `seq` baseline logic returns the new
  reply, not an old one.
- A long reply that forces chunking, and a generated image (separate
  assistant event ~20 s later) to confirm the settle-then-collect flow.
- `evx` in a side chat (`session_id` scoping) and a `chat.subscribe`
  session, to confirm live events cover only main-chat traffic.
- Token behaviour: leave a gateway connection idle past 15 minutes and
  confirm whether the next call still works or needs a reconnect with a
  fresh hatch token.
- If any call fails with an error the reference never saw, capture the
  status/body and re-derive the route table and descriptors before
  changing code.

## 6. Open questions / risks

1. **Attested/RV mode.** The reference says an attested mode with SNP
   attestation and HMAC proofs exists in the web client for other
   configurations, and that this account negotiates standard mode. It is
   unknown what makes the server demand attested mode, what its
   handshake looks like, or what error the server returns if the client
   offers standard XX when attestation is required. If a live handshake
   ever fails for this reason, evx has no reference implementation to
   copy — the attestation flow would have to be re-derived from the web
   bundle.
2. **The exact send route — CONFIRMED 2026-11-27.** `chat.stream`
   (POST `/chat/stream`, `noiseOnly`, `streamMode: "subscription"`),
   called via `gw._open` with body `{items: [{type: "text", text}],
   node_id, capabilities: {}, **scope}`; replies via `chat.history`
   polling (WAIT 300 s, POLL 1 s, QUIET 10 s). Still needs a live test
   before `send` ships, but the method name is no longer a guess.
3. **Descriptor and route provenance.** The envelope types and the 402
   routes are generated data from an unversioned, reverse-engineered
   API. They can drift without notice; when calls start failing, the
   fix is re-derivation, not a code patch. evx needs its own extraction
   script (a port of `extract_routes.py`) and a way to run it with a
   working login. Field numbers live only in the descriptor blobs.
4. **Unmaintained `noiseprotocol`.** Last release 0.3.1 is from
   2020-03-03; its `requires_python` metadata is stale (`~=3.5`). It
   works on Python 3.10–3.14 today, but there is no upstream to fix a
   future breakage. The alternative is implementing Noise XX directly on
   `cryptography` (X25519 + AESGCM + HKDF-SHA256) — more code, no
   unmaintained dependency, full control of the handshake. Prefer
   `noiseprotocol` for the first version; revisit only if it breaks.
5. **`protobuf` 7.x API compatibility.** The reference was written
   against protobuf 5/6. Version 7 is now a pure-Python wheel, which is
   convenient for Alpine, but `descriptor_pool` /
   `message_factory.GetMessageClass` behaviour on 7.x must be verified in
   a scratch venv before evx pins it (section 4.2).
6. **One consumer, or `BAD_DECRYPT`.** The Noise decrypt state is
   stateful; two threads reading frames concurrently corrupt it. evx
   must serialize receives with a lock *and* keep exactly one logical
   consumer (sequential unary calls for `send`; history polling, not the
   live stream, for replies).
7. **Token lifetime vs. long-lived connections.** It is not documented
   whether a gateway connection outlives the ~15-minute hatch token it
   was opened with. The safe design is: open the gateway per command
   (or per `send`), and reconnect with fresh tokens when a call is
   refused — the same posture as the reference's 15-minute token cache.
8. **No server key pinning.** The client does not verify the server's
   Noise static key; trust rests on TLS to `hatch.metaaivm.com` and on
   the hatch token. If that ever needs to change, it is a design change,
   not a bug fix.
9. **Reply size caps.** Routes can carry `maxResponseBytes` (some as
   large as `0x2400000`, some unlimited). evx must not buffer unbounded
   replies; stream large bodies to disk (`request_to`) like the
   reference does for exports.
10. **The VM cannot verify any of this live.** Its egress blocks
    muse.ai and `hatch.metaaivm.com`. The mock-server suite (section 5)
    is the only in-VM verification; everything real runs on J_F's
    Windows machine.

## Appendix: proposed evx layout

```
src/evx/
  login.py        # already done: LoginSession (vm_id, access_token,
                  #   hatch_token, ws_url)
  gateway.py      # new: Gateway class (Noise handshake, envelopes,
                  #   request/subscribe/download), GatewayError,
                  #   SERVICE_IDS; takes a LoginSession; gateway host
                  #   injectable for tests
  routes.json     # generated: re-derived, not hand-edited
  desc0.bin.b64   # generated: noise_transport.proto descriptor (base64;
                  # the GitHub push path only accepts UTF-8 files)
  desc1.bin.b64   # generated: noise_envelope.proto descriptor (base64)
  __main__.py     # new: `evx send` (later; history polling per 2.4)
tests/
  test_gateway.py # framing, fake Noise peer, fake WS server (section 5)
docs/
  GATEWAY-DESIGN.md  # this file
  LOGIN.md        # add a pointer to this document
```

## v0.4.0 notes (2026-11-27, implemented)

- `src/evx/gateway.py` ports the reference's `Gateway` faithfully
  (handshake block, `_send_envelope`, `_read_frame`, `_open`,
  `_exchange`, `request` / `request_to` / `call_json`, `subscribe_raw`,
  `download_file`), adapted to take a `LoginSession` instead of
  cookies, with `ws_url` and `websocket` injection for tests. The
  token fetchers were not ported — `login.py` already has them.
- `send_message` follows the reference's `chat.py` send exactly:
  baseline `seq` from `chat.history`, `_open("chat.stream", ...)`
  with body `{items, node_id, capabilities, **scope}`, then history
  polling (WAIT 300, POLL 1, QUIET 10). `node_id` is a stable random
  hex saved once in `~/.config/evx/config.json` (or `EVX_NODE_ID`).
- Descriptors + route table are vendored from the reference
  (`desc0.bin.b64`, `desc1.bin.b64`, `routes.json`, decoded bytes
  match the reference exactly). Re-derivation script (a port of
  `extract_routes.py`) is still a follow-up.
- Pins: `noiseprotocol>=0.3,<0.4`, `protobuf>=5.0` — protobuf 7.36.2
  verified in a scratch venv: descriptor loading, envelope
  round-trip, ServiceType enum, and a real Noise XX handshake all
  work with the reference's loading code. No compiler needed on
  WSL Alpine or Windows.
- One divergence found in testing: the reference's `subscribe_raw`
  appends the final leftover buffer raw (trailing newline included)
  when `end_body` breaks the loop before the newline split. evx
  keeps that behavior; `subscribe_json` parses it fine.
- Tests: 96 total (was 59). New: framing, chunk reassembly,
  deadlines with a fake clock, route table, a real Noise handshake
  against an in-memory responder, and a fake WebSocket gateway
  server on 127.0.0.1 running the real `curl_cffi` connect +
  handshake + `send_message` end to end, plus a chunked reply and a
  403. The wheel was built and installed from scratch to prove the
  data files ship (`evx/desc0.bin`, `desc1.bin`, `routes.json`).
- Still unverified live (needs J_F's Windows machine): `evx send`
  against the real gateway, long/chunked replies, generated media,
  side-chat scoping, and token behaviour past 15 idle minutes.

## Sources

- `~/workspace/muse-cli-ref/docs/PROTOCOL.md` — layers, framing,
  chunking, subscriptions, server quirks, re-derivation.
- `~/workspace/muse-cli-ref/src/muse_cli/gateway.py` — `Gateway`,
  handshake block, `_send_envelope`, `_read_frame`, `_open`,
  `_exchange`, `request` / `request_to` / `call_json`,
  `subscribe_raw`, `download_file`, token fetchers.
- `~/workspace/muse-cli-ref/tests/test_gateway.py` — framing, chunk
  reassembly, streaming, deadlines, cookie parsing, route table tests.
- `~/workspace/muse-cli-ref/scripts/extract_routes.py` — how
  `routes.json` and `desc0.bin` / `desc1.bin` are derived from the web
  bundle.
- `~/workspace/muse-cli-ref/pyproject.toml` — `curl_cffi>=0.17`,
  `noiseprotocol>=0.3`, `protobuf>=5.0`, Python `>=3.10`.
- PyPI metadata (checked 2026-11-27): `noiseprotocol` 0.3.1
  (`noiseprotocol-0.3.1-py3-none-any.whl`, requires
  `cryptography>=2.8`); `protobuf` 7.36.2
  (`protobuf-7.36.2-py3-none-any.whl`); `cryptography` musllinux wheel
  verified installable for the musllinux platform
  (`cryptography-42.0.8-cp39-abi3-musllinux_1_1_x86_64.whl`).
- Noise Protocol Framework specification, section 7 (handshake
  patterns) and section 12 (HKDF, Split, transport nonces) — for the
  internals that `gateway.py` delegates to `noiseprotocol`.
