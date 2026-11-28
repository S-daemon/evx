"""Gateway client: WebSocket/Noise-XX transport + protobuf envelopes.

Talks to the user's personal VM gateway the same way the muse.ai web app
does: a WebSocket to wss://hatch.metaaivm.com/v1/noise, a Noise_XX
handshake with empty payloads, then protobuf envelopes carrying JSON
requests. See docs/GATEWAY-DESIGN.md for the full design.

The envelope types come from generated descriptors (desc0.bin,
desc1.bin) and the route table (routes.json), vendored from the
reference client `muse-cli` (MIT, Nik Ships), which extracted them from
the muse.ai web bundle with its scripts/extract_routes.py. They are
generated data: do not hand-edit them. The descriptors ship as base64
text (desc0.bin.b64 / desc1.bin.b64) because the GitHub push path only
accepts UTF-8 files; the loader decodes them back to the same bytes.
If the protocol drifts, re-derive them from a fresh web bundle instead
of patching constants.

Takes a LoginSession from login.py (cookies -> tokens -> VM). Never
prints, logs, or commits cookies or tokens. Exactly one consumer of
the WebSocket at a time: concurrent reads corrupt the stateful Noise
decrypt (BAD_DECRYPT).
"""
import base64
import json
import os
import queue as queue_mod
import struct
import threading
import time
import urllib.parse
import uuid

from curl_cffi import requests as rq
from curl_cffi.requests import WebSocket
from curl_cffi.requests.websockets import WebSocketTimeout
from noise.connection import NoiseConnection, Keypair
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

_HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
GATEWAY_HOST = "hatch.metaaivm.com"

_pool = descriptor_pool.DescriptorPool()
for _i in (0, 1):
    _fd = descriptor_pb2.FileDescriptorProto()
    with open(os.path.join(_HERE, f"desc{_i}.bin.b64")) as fh:
        _fd.ParseFromString(base64.b64decode(fh.read()))
    _pool.Add(_fd)


def _msg(name):
    return message_factory.GetMessageClass(_pool.FindMessageTypeByName(name))


NoiseTransportFrame = _msg("ingress_rev_proxy.NoiseTransportFrame")
ServiceRequest = _msg("hatch.noise.ServiceRequest")
ServiceResponse = _msg("hatch.noise.ServiceResponse")
ServiceFrame = _msg("hatch.noise.ServiceFrame")
ApplicationRequest = _msg("hatch.noise.ApplicationRequest")

with open(os.path.join(_HERE, "routes.json")) as fh:
    ROUTES = {e["method"]: e for e in json.load(fh)}

SERVICE_IDS = {"daemon": 0, "sentinel": 1, "vault": 2, "authd": 3, "ssh_access": 4, "yolk": 5}
DEFAULT_TIMEOUT = 30


class GatewayError(RuntimeError):
    def __init__(self, status, payload):
        super().__init__(f"gateway status={status} payload={payload!r}")
        self.status = status
        self.payload = payload


def media_path(ref):
    """Map a sandbox path / media URL / resource dict to a /media/raw/... path."""
    if isinstance(ref, dict):
        ref = (ref.get("variants") or {}).get("original") or ref.get("path") or ref.get("url")
        if not ref:
            raise ValueError("resource has no path or variants.original")
    ref = str(ref)
    if ref.startswith("sandbox://"):
        rel = ref[len("sandbox://"):]
    elif ref.startswith(("https://", "http://")):
        rel = urllib.parse.urlsplit(ref).path
    else:
        rel = ref
    rel = rel.lstrip("/")
    if rel.startswith("media/raw/"):
        rel = rel[len("media/raw/"):]
    rel = urllib.parse.unquote(rel)
    if not rel or ".." in rel.split("/"):
        raise ValueError(f"bad sandbox path: {ref!r}")
    return "/media/raw/" + urllib.parse.quote(rel, safe="/")


def load_node_id(config_dir=None):
    """Stable device id for this machine (random hex, saved once).

    The server sees it in the chat.stream body. It is not a secret, just
    an identifier so the VM knows which client is talking. EVX_NODE_ID
    overrides it without saving.
    """
    import secrets
    from .cookies import EVX_CONFIG_DIR
    env = os.environ.get("EVX_NODE_ID")
    if env:
        return env
    path = os.path.join(config_dir or EVX_CONFIG_DIR, "config.json")
    cfg = {}
    try:
        with open(path) as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        pass
    nid = cfg.get("node_id")
    if not nid:
        nid = secrets.token_hex(8)
        cfg["node_id"] = nid
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                json.dump(cfg, fh, indent=2)
        except OSError:
            pass  # non-fatal: a fresh id next run
    return nid


def fmt_event(e):
    """(seq, role, message_id, text) from a chat.history event."""
    p = e.get("payload", {}) if isinstance(e.get("payload"), dict) else {}
    role = p.get("role") or e.get("event_name")
    text = p.get("display_text") or p.get("content") or ""
    return {"seq": e.get("seq"), "role": role,
            "message_id": p.get("message_id") or e.get("message_id"),
            "text": text}


class Gateway:
    """One authenticated connection to the personal VM gateway.

    `session` is a LoginSession (vm_id, access_token, hatch_token).
    `ws_url` overrides the tunnel URL (tests: a fake server on
    127.0.0.1). `websocket` injects a pre-connected socket-like object
    (tests: a fake transport driving a real Noise responder).
    """

    def __init__(self, session, ws_url=None, websocket=None):
        self.vm_id = session.vm_id
        url = ws_url or session.ws_url
        if websocket is not None:
            self.ws = websocket
        else:
            self.ws = WebSocket()
            # verify=True is required: curl_cffi's WebSocket.connect
            # defaults to verify=None, which disables TLS certificate
            # verification entirely.
            try:
                self.ws.connect(url, impersonate="chrome", timeout=20, verify=True)
            except rq.exceptions.Timeout:
                self.close()
                raise TimeoutError("gateway connect timed out") from None
        try:
            noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
            noise.set_as_initiator()
            noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
            noise.start_handshake()
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            m2, _ = self.ws.recv(timeout=20)
            noise.read_message(bytes(m2))
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            assert noise.handshake_finished
        except (WebSocketTimeout, rq.exceptions.Timeout):
            self.close()
            raise TimeoutError("gateway handshake timed out") from None
        except BaseException:
            self.close()
            raise
        self.noise = noise
        self.stream = 1
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._chunks = {}   # chunk_id -> {chunk_index: payload}, guarded by _recv_lock

    # -- low-level framing -------------------------------------------------
    def _send_envelope(self, service_id, frame_bytes):
        outer = ServiceRequest(service=service_id, payload=frame_bytes)
        chunk_id = struct.unpack("<q", os.urandom(8))[0]
        fr = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=0, total_chunks=1,
                                 payload=outer.SerializeToString())
        with self._send_lock:
            self.ws.send_bytes(bytes(self.noise.encrypt(fr.SerializeToString())))

    def _read_frame(self, deadline=None):
        # Serialized so two threads can never interleave ws.recv / Noise
        # decrypt (which corrupts the transport state -> BAD_DECRYPT).
        # Callers must still avoid *logical* races: only one thread should
        # be consuming frames at a time, or responses get misrouted.
        with self._recv_lock:
            # A reply bigger than one Noise message (65535 bytes) arrives as
            # several transport frames sharing a chunk_id; only the joined
            # payload is a ServiceResponse. Keep reading until it is whole.
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("gateway response timed out")
                try:
                    data, _flags = self.ws.recv(timeout=remaining)
                except WebSocketTimeout:
                    raise TimeoutError("gateway response timed out") from None
                pt = bytes(self.noise.decrypt(bytes(data)))
                ntf = NoiseTransportFrame()
                ntf.ParseFromString(pt)
                payload = bytes(ntf.payload)
                total = ntf.total_chunks or 1
                if total == 1:
                    break
                parts = self._chunks.setdefault(ntf.chunk_id, {})
                parts[ntf.chunk_index] = payload
                if all(i in parts for i in range(total)):
                    del self._chunks[ntf.chunk_id]
                    payload = b"".join(parts[i] for i in range(total))
                    break
        sr = ServiceResponse()
        sr.ParseFromString(payload)
        sf = ServiceFrame()
        sf.ParseFromString(sr.payload)
        return sf

    def _open(self, method, path_params=None, body=None, query=None, route=None):
        route = route or ROUTES[method]
        path = route["path"]
        for k, v in (path_params or {}).items():
            path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=""))
        if query:
            # Lists become repeated keys (gender=F&gender=M), which is what
            # filter params such as voice.catalog's expect.
            qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, doseq=True)
            if qs:
                path = path + ("&" if "?" in path else "?") + qs
        if route.get("requestBody") == "empty":
            body = None
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = ApplicationRequest(verb=route["http"], path=path, body=raw, end_body=True)
        h = req.headers.add()
        h.key = "x-request-id"
        h.value = str(uuid.uuid4())
        if raw:
            h2 = req.headers.add()
            h2.key = "content-type"
            h2.value = "application/json"
        frame = ServiceFrame(stream_id=self.stream)
        frame.request.CopyFrom(req)
        sid = self.stream
        self.stream += 1
        self._send_envelope(SERVICE_IDS.get(route.get("service", "daemon"), 0),
                            frame.SerializeToString())
        return sid

    # -- unary request/response --------------------------------------------
    def _exchange(self, method, path_params, body, query, timeout, route, sink):
        """Send one request; feed 2xx body bytes to sink(bytes). Returns headers.

        An error status buffers its body instead, so it can be reported.
        timeout=None uses the route's own requestTimeoutMs from the web client.
        """
        route = route or ROUTES[method]
        if timeout is None:
            timeout = route.get("requestTimeoutMs", DEFAULT_TIMEOUT * 1000) / 1000
        if route["http"] == "GET" and body is not None and query is None:
            query, body = body, None
        sid = self._open(method, path_params, body, query, route=route)
        status, headers, err, done = None, {}, [], False
        deadline = time.monotonic() + timeout

        def feed(data):
            if data:
                (sink if 200 <= status < 300 else err.append)(data)

        while time.monotonic() < deadline and not done:
            sf = self._read_frame(deadline=deadline)
            if sf.stream_id != sid:
                continue
            kind = sf.WhichOneof("kind")
            if kind == "response":
                status = sf.response.status
                headers = {h.key.lower(): h.value for h in sf.response.headers}
                feed(bytes(sf.response.body))
                done = sf.response.end_body
            elif kind == "body_chunk" and status is not None:
                feed(bytes(sf.body_chunk.data))
                done = sf.body_chunk.end_body
            elif kind == "reset":
                raise GatewayError(-1, f"stream reset {sf.reset.code}: {sf.reset.reason}")
        if status is None:
            raise TimeoutError(f"no response for {method}")
        if status < 200 or status >= 300:
            raise GatewayError(status, b"".join(err)[:500].decode("utf-8", "replace"))
        if not done:
            raise TimeoutError(f"{method} response did not finish within {timeout:.0f}s")
        return headers

    def request(self, method, path_params=None, body=None, query=None, timeout=DEFAULT_TIMEOUT,
                route=None):
        chunks = []
        self._exchange(method, path_params, body, query, timeout, route, chunks.append)
        return b"".join(chunks)

    def request_to(self, fh, method, path_params=None, body=None, query=None, timeout=None,
                   route=None, on_progress=None):
        """Stream a (binary) response body into file object fh; return its headers."""
        written = [0]

        def sink(data):
            fh.write(data)
            written[0] += len(data)
            if on_progress:
                on_progress(written[0])
        return self._exchange(method, path_params, body, query, timeout, route, sink)

    # -- files the agent produced (sandbox://...) ---------------------------
    def download_file(self, ref, timeout=300):
        """Return the bytes of a file in the agent's sandbox.

        `ref` is a `sandbox://workspace/...` path, a media URL from a
        resource's `variants` (https://<vm>.metaaivm.com/media/raw/...), a
        bare `/media/raw/...` path, or a resource dict with `path`/`variants`.
        """
        path = media_path(ref)
        route = {"method": "media.raw", "http": "GET", "path": path}
        return self.request("media.raw", timeout=timeout, route=route)

    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        raw = self.request(method, path_params, body, query, timeout)
        try:
            d = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise GatewayError(-1, f"non-JSON response: {raw[:200]!r}")
        if isinstance(d, dict) and d.get("ok") is False:
            raise GatewayError(-1, f"api error: {d.get('error')}")
        return d.get("result", d) if isinstance(d, dict) else d

    # -- subscriptions (ndjson event streams) -------------------------------
    def subscribe_raw(self, method, path_params=None, body=None, query=None,
                      max_records=100, idle_timeout=10, overall_timeout=120,
                      on_record=None):
        """Open a subscription; returns list of raw record bytes.

        ``on_record`` is called with each record the moment it arrives, for
        callers that show events live instead of after the stream ends.
        """
        sid = self._open(method, path_params, body, query)
        buf, records = b"", []
        q: queue_mod.Queue = queue_mod.Queue()
        stop = threading.Event()

        def reader():
            try:
                while not stop.is_set():
                    q.put(self._read_frame())
            except Exception as e:  # noqa: BLE001
                q.put(e)

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.time() + overall_timeout
        idle = time.time() + idle_timeout
        try:
            while time.time() < deadline and len(records) < max_records:
                try:
                    sf = q.get(timeout=2)
                except queue_mod.Empty:
                    if time.time() > idle:
                        break
                    continue
                if isinstance(sf, Exception):
                    raise sf
                if sf.stream_id != sid:
                    continue
                idle = time.time() + idle_timeout
                kind = sf.WhichOneof("kind")
                if kind == "response":
                    if sf.response.body:
                        buf += bytes(sf.response.body)
                    if sf.response.end_body and not buf:
                        break
                elif kind == "body_chunk":
                    buf += bytes(sf.body_chunk.data)
                    if sf.body_chunk.end_body:
                        break
                elif kind == "reset":
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        records.append(line)
                        if on_record:
                            on_record(line)
                        if len(records) >= max_records:
                            break
        finally:
            stop.set()
        if buf.strip():
            records.append(buf)
            if on_record:
                on_record(buf)
        return records

    def subscribe_json(self, *a, **kw):
        out = []
        for line in self.subscribe_raw(*a, **kw):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    # -- chat: send + poll history for the reply ----------------------------
    #
    # `send` polls chat.history instead of watching the live stream. This
    # is deliberate: live events use different shapes and only cover
    # main-chat traffic, while history is the source of truth.
    def chat_history(self, limit=15, session_id=None):
        """Newest history events, sorted by seq."""
        body = {"limit": limit}
        if session_id:
            body["session_id"] = session_id
        evs = self.call_json("chat.history", body=body)
        return sorted(evs.get("chat_events", []), key=lambda e: e.get("seq", 0))

    def last_seq(self, session_id=None):
        evs = self.chat_history(1, session_id)
        return evs[-1].get("seq", 0) if evs else 0

    def new_replies(self, after, session_id=None):
        """Genuine assistant replies newer than `after`.

        A reply is a message.assistant event with a status, non-empty
        text, and an empty reply_to_message_id. Events with a
        reply_to_message_id are background pushes, not replies.
        """
        found = []
        for ev in self.chat_history(15, session_id):
            p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            if ev.get("reply_to_message_id") or p.get("reply_to_message_id"):
                continue
            if (ev.get("event_name") == "message.assistant" and ev.get("seq", 0) > after
                    and p.get("status") and fmt_event(ev)["text"]):
                found.append(ev)
        return found

    def send_message(self, text, session_id=None, node_id=None, wait=300, poll=1,
                     quiet=10, on_reply=None):
        """Send one chat message; return the assistant replies.

        Opens chat.stream with the message, then polls chat.history for
        replies newer than the baseline seq read before sending. If the
        baseline read fails, nothing is sent: a baseline of 0 would
        return an old reply as the new answer. Returns a list of
        {"seq", "text"} dicts, in arrival order. `on_reply` is called
        with each reply the moment it arrives.
        """
        seen = self.last_seq(session_id)
        body = {"items": [{"type": "text", "text": text}],
                "node_id": node_id or load_node_id(),
                "capabilities": {}}
        if session_id:
            body["session_id"] = session_id
        self._open("chat.stream", body=body)
        replies = []
        deadline, got_any = time.time() + wait, False
        while time.time() < deadline:
            time.sleep(poll)
            try:
                evs = self.new_replies(seen, session_id)
            except (GatewayError, TimeoutError):
                continue
            for ev in evs:
                reply = {"seq": ev["seq"], "text": fmt_event(ev)["text"]}
                replies.append(reply)
                seen = ev["seq"]
                if on_reply:
                    on_reply(reply)
            if evs:
                got_any = True
                # Keep listening briefly: the agent often sends follow-ups.
                deadline = time.time() + quiet
        return replies

    def send_only(self, text, session_id=None, node_id=None):
        """Open chat.stream with the message and return immediately.

        The reply arrives in chat.history; poll for it with
        :meth:`new_replies` or :meth:`chat_history`. The app uses this
        instead of :meth:`send_message`: that one waits up to ``wait``
        seconds for the reply, which froze the app's input and chat
        switching for the whole wait.
        """
        body = {"items": [{"type": "text", "text": text}],
                "node_id": node_id or load_node_id(),
                "capabilities": {}}
        if session_id:
            body["session_id"] = session_id
        self._open("chat.stream", body=body)

    def close(self):
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass
