"""Tests for evx.gateway: framing, handshake, send/history flow.

No test here touches muse.ai: the gateway is driven by mock sockets,
a real Noise responder over an in-memory transport, and a minimal
WebSocket server on 127.0.0.1 that speaks the gateway protocol.
Mirrors the reference's test_gateway.py where it fits.
"""
import base64
import hashlib
import io
import json
import os
import socket
import struct
import tempfile
import threading
import unittest
import urllib.parse
from unittest.mock import MagicMock, patch

from curl_cffi.requests.websockets import WebSocketTimeout
from noise.connection import NoiseConnection, Keypair

from evx import gateway
from evx.gateway import (ROUTES, SERVICE_IDS, Gateway, GatewayError,
                         NoiseTransportFrame, ServiceFrame, ServiceResponse)
from evx.login import LoginSession


def make_gateway(frames):
    """A Gateway whose socket yields `frames` (already-serialized transport frames)."""
    gw = Gateway.__new__(Gateway)
    gw._recv_lock = threading.Lock()
    gw._chunks = {}
    gw.ws = MagicMock()
    gw.ws.recv.side_effect = [(f, 0) for f in frames]
    gw.noise = MagicMock()
    gw.noise.decrypt.side_effect = lambda data: data
    return gw


def response_payload(body, stream_id=7):
    sf = ServiceFrame(stream_id=stream_id)
    sf.response.status = 200
    sf.response.body = body
    sf.response.end_body = True
    return ServiceResponse(payload=sf.SerializeToString()).SerializeToString()


def transport(payload, chunk_id=1, index=0, total=1):
    return NoiseTransportFrame(chunk_id=chunk_id, chunk_index=index, total_chunks=total,
                               payload=payload).SerializeToString()


class ReadFrameTest(unittest.TestCase):
    def test_single_frame(self):
        gw = make_gateway([transport(response_payload(b"hi"))])
        sf = gw._read_frame()
        self.assertEqual(sf.stream_id, 7)
        self.assertEqual(sf.response.body, b"hi")

    def test_frame_without_total_chunks_counts_as_one(self):
        raw = NoiseTransportFrame(chunk_id=1, payload=response_payload(b"hi")).SerializeToString()
        self.assertEqual(make_gateway([raw])._read_frame().response.body, b"hi")

    def test_reassembles_chunks(self):
        payload = response_payload(b"x" * 5000)
        third = len(payload) // 3
        parts = [payload[:third], payload[third:2 * third], payload[2 * third:]]
        gw = make_gateway([transport(p, chunk_id=-5, index=i, total=3) for i, p in enumerate(parts)])
        sf = gw._read_frame()
        self.assertEqual(sf.response.body, b"x" * 5000)
        self.assertEqual(gw.ws.recv.call_count, 3)
        self.assertEqual(gw._chunks, {})

    def test_reassembles_out_of_order_and_interleaved(self):
        a, b = response_payload(b"a" * 100, 1), response_payload(b"b" * 100, 2)
        frames = [
            transport(a[:40], chunk_id=10, index=0, total=2),
            transport(b[40:], chunk_id=11, index=1, total=2),
            transport(b[:40], chunk_id=11, index=0, total=2),
            transport(a[40:], chunk_id=10, index=1, total=2),
        ]
        gw = make_gateway(frames)
        first, second = gw._read_frame(), gw._read_frame()
        self.assertEqual((first.stream_id, first.response.body), (2, b"b" * 100))
        self.assertEqual((second.stream_id, second.response.body), (1, b"a" * 100))
        self.assertEqual(gw._chunks, {})

    def test_single_frames_between_chunks_are_not_swallowed(self):
        payload = response_payload(b"y" * 200, 1)
        frames = [
            transport(payload[:50], chunk_id=3, index=0, total=2),
            transport(response_payload(b"small", 2), chunk_id=4),
            transport(payload[50:], chunk_id=3, index=1, total=2),
        ]
        gw = make_gateway(frames)
        self.assertEqual(gw._read_frame().response.body, b"small")
        self.assertEqual(gw._read_frame().response.body, b"y" * 200)


def frame_payload(stream_id, kind, body=b"", end=False, status=200, headers=()):
    sf = ServiceFrame(stream_id=stream_id)
    if kind == "response":
        sf.response.status = status
        sf.response.body = body
        sf.response.end_body = end
        for k, v in headers:
            h = sf.response.headers.add()
            h.key, h.value = k, v
    elif kind == "body_chunk":
        sf.body_chunk.data = body
        sf.body_chunk.end_body = end
    elif kind == "reset":
        sf.reset.code = 0
        sf.reset.reason = "boom"
    return transport(ServiceResponse(payload=sf.SerializeToString()).SerializeToString())


def sending_gateway(frames=()):
    gw = make_gateway(list(frames))
    gw.stream = 7
    gw.sent = []
    gw._send_envelope = lambda service, data: gw.sent.append((service, ServiceFrame.FromString(data)))
    return gw


class OpenRequestTest(unittest.TestCase):
    def test_list_query_values_become_repeated_keys(self):
        gw = sending_gateway()
        gw._open("voice.catalog", query={"source": "library", "gender": ["F", "M"], "query": None})
        self.assertEqual(gw.sent[0][1].request.path,
                         "/api/voice/catalog?source=library&gender=F&gender=M")

    def test_empty_body_routes_drop_the_body(self):
        gw = sending_gateway()
        gw._open("dyi.export", body={"x": 1})
        req = gw.sent[0][1].request
        self.assertEqual(req.body, b"")
        self.assertNotIn("content-type", [h.key for h in req.headers])

    def test_new_services_use_their_ids(self):
        gw = sending_gateway()
        gw._open("rv_migration.enable_export")
        gw._open("ssh.operator.enable")
        self.assertEqual([s for s, _ in gw.sent], [5, 4])

    def test_request_has_x_request_id_and_content_type(self):
        gw = sending_gateway()
        gw._open("tasks.list", body={"a": 1})
        req = gw.sent[0][1].request
        keys = [h.key for h in req.headers]
        self.assertIn("x-request-id", keys)
        self.assertIn("content-type", keys)
        self.assertEqual(req.verb, "GET")
        self.assertTrue(req.end_body)


class StreamingRequestTest(unittest.TestCase):
    def test_request_to_streams_chunks_and_returns_headers(self):
        gw = sending_gateway([
            frame_payload(3, "body_chunk", b"other stream", end=True),
            frame_payload(7, "response", b"PK", headers=[("Content-Type", "application/zip")]),
            frame_payload(7, "body_chunk", b"ab"),
            frame_payload(7, "body_chunk", b"cd", end=True),
        ])
        fh, seen = io.BytesIO(), []
        headers = gw.request_to(fh, "dyi.export", on_progress=seen.append)
        self.assertEqual(fh.getvalue(), b"PKabcd")
        self.assertEqual(headers["content-type"], "application/zip")
        self.assertEqual(seen, [2, 4, 6])

    def test_error_status_raises_without_writing(self):
        gw = sending_gateway([
            frame_payload(7, "response", b'{"error":"nope"}', end=True, status=403)])
        fh = io.BytesIO()
        with self.assertRaises(GatewayError) as ctx:
            gw.request_to(fh, "dyi.export")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("nope", str(ctx.exception))
        self.assertEqual(fh.getvalue(), b"")

    def test_request_joins_body_chunks(self):
        gw = sending_gateway([frame_payload(7, "response", b'{"a":'),
                              frame_payload(7, "body_chunk", b"1}", end=True)])
        self.assertEqual(gw.call_json("tasks.list"), {"a": 1})

    def test_reset_frame_raises(self):
        gw = sending_gateway([frame_payload(7, "reset")])
        with self.assertRaises(GatewayError) as ctx:
            gw.request("tasks.list")
        self.assertEqual(ctx.exception.status, -1)
        self.assertIn("stream reset", str(ctx.exception))

    def test_subscribe_raw_joins_ndjson_records(self):
        gw = sending_gateway([
            frame_payload(7, "response", b'{"a":1}\n{"b":2}\n'),
            frame_payload(7, "body_chunk", b'{"c":3}\n', end=True),
        ])
        seen = []
        records = gw.subscribe_raw("chat.subscribe", on_record=seen.append)
        # The last record is the leftover buffer after end_body, appended
        # raw (trailing newline included) — the reference behaves the same;
        # subscribe_json parses it fine (json.loads tolerates whitespace).
        self.assertEqual(records, [b'{"a":1}', b'{"b":2}', b'{"c":3}\n'])
        self.assertEqual(seen, records)


class ResponseDeadlineTest(unittest.TestCase):
    def stalling_gateway(self, frames, arrival=4):
        gw = sending_gateway()
        clock = [0]
        pending = list(frames)

        def recv(timeout=None):
            if pending:
                clock[0] += arrival
                return pending.pop(0), 0
            if timeout is None:
                raise AssertionError("socket wait has no time limit")
            clock[0] += timeout
            raise WebSocketTimeout("no data")
        gw.ws.recv.side_effect = recv
        return gw, clock

    def test_silent_socket_times_out_within_the_request_timeout(self):
        gw, clock = self.stalling_gateway([])
        with patch.object(gateway.time, "monotonic", lambda: clock[0]), \
                self.assertRaises(TimeoutError):
            gw.request("tasks.list", timeout=5)
        self.assertLessEqual(clock[0], 5)

    def test_reply_that_stalls_between_chunks_times_out_within_the_request_timeout(self):
        payload = response_payload(b"x" * 5000)
        gw, clock = self.stalling_gateway(
            [transport(payload[:2500], chunk_id=-5, index=0, total=2)])
        with patch.object(gateway.time, "monotonic", lambda: clock[0]), \
                self.assertRaises(TimeoutError):
            gw.request("tasks.list", timeout=5)
        self.assertLessEqual(clock[0], 5)

    def test_stalled_handshake_closes_socket_and_times_out(self):
        ws = MagicMock()
        ws.recv.side_effect = WebSocketTimeout("no handshake reply")
        with patch.object(gateway, "WebSocket", return_value=ws), \
                self.assertRaises(TimeoutError):
            Gateway(LoginSession("vm1", "at", "ht"))
        ws.recv.assert_called_once_with(timeout=20)
        ws.close.assert_called_once()


class RouteTableTest(unittest.TestCase):
    def test_routes_are_unique_and_use_known_services(self):
        with open(os.path.join(os.path.dirname(gateway.__file__), "routes.json")) as fh:
            routes = json.load(fh)
        names = [r["method"] for r in routes]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(routes), len(ROUTES))
        for r in routes:
            self.assertIn(r.get("service", "daemon"), SERVICE_IDS, r["method"])
            self.assertIn(r["http"], ("GET", "POST", "PUT", "PATCH", "DELETE"), r["method"])
        for name in ("chat.history", "chat.stream", "chat.subscribe",
                     "tasks.list", "dyi.export", "sessions.list"):
            self.assertIn(name, ROUTES)

    def test_service_enum_matches_service_ids(self):
        enum = gateway._pool.FindEnumTypeByName("hatch.noise.ServiceType")
        self.assertEqual({v.name: v.number for v in enum.values},
                         {f"SERVICE_{k.upper()}": v for k, v in SERVICE_IDS.items()})


class FakeNoisePeer:
    """A ws-like object backed by a real Noise responder (in-memory)."""

    def __init__(self, on_message=None):
        self.resp = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
        self.resp.set_as_responder()
        self.resp.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
        self.resp.start_handshake()
        self._queue = []
        self.on_message = on_message
        self.sent_plaintext = []
        self.closed = False

    def send_bytes(self, data, timeout=None):
        if not self.resp.handshake_finished:
            self.resp.read_message(bytes(data))
            if not self.resp.handshake_finished:
                self._queue.append(bytes(self.resp.write_message(b"")))
        else:
            pt = bytes(self.resp.decrypt(bytes(data)))
            self.sent_plaintext.append(pt)
            if self.on_message is not None:
                reply = self.on_message(pt)
                if reply is not None:
                    self._queue.append(bytes(self.resp.encrypt(reply)))

    def recv(self, timeout=None):
        if not self._queue:
            raise WebSocketTimeout("no data")
        return self._queue.pop(0), 0

    def close(self):
        self.closed = True


class HandshakeTest(unittest.TestCase):
    def test_real_noise_handshake_against_fake_peer(self):
        peer = FakeNoisePeer()
        gw = Gateway(LoginSession("vm1", "at", "ht"), websocket=peer)
        self.assertTrue(gw.noise.handshake_finished)
        self.assertTrue(peer.resp.handshake_finished)
        # Both sides derived the same transport keys.
        self.assertEqual(bytes(peer.resp.decrypt(bytes(gw.noise.encrypt(b"hello")))), b"hello")
        self.assertEqual(bytes(gw.noise.decrypt(bytes(peer.resp.encrypt(b"world")))), b"world")
        gw.close()
        self.assertTrue(peer.closed)

    def test_garbage_handshake_reply_closes_socket(self):
        peer = FakeNoisePeer()
        orig = peer.resp.read_message

        def bad_read(data):
            raise ValueError("garbage")
        peer.resp.read_message = bad_read
        with self.assertRaises(ValueError):
            Gateway(LoginSession("vm1", "at", "ht"), websocket=peer)
        self.assertTrue(peer.closed)


class SendPollTest(unittest.TestCase):
    def _chat_gateway(self, history_events):
        gw = Gateway.__new__(Gateway)
        gw.stream = 1
        gw.opened = []
        gw._open = lambda method, body=None, **kw: gw.opened.append((method, body)) or 1
        gw._history = list(history_events)
        gw.chat_history = lambda limit=15, session_id=None: list(gw._history)
        return gw

    def test_new_replies_keeps_only_genuine_replies(self):
        events = [
            {"seq": 9, "event_name": "message.assistant",
             "payload": {"status": "done", "display_text": "old"}},
            {"seq": 11, "event_name": "message.assistant",
             "reply_to_message_id": "m1",
             "payload": {"status": "done", "display_text": "background push"}},
            {"seq": 12, "event_name": "message.assistant",
             "payload": {"display_text": "no status yet"}},
            {"seq": 13, "event_name": "message.assistant",
             "payload": {"status": "done", "display_text": ""}},
            {"seq": 14, "event_name": "message.user",
             "payload": {"status": "done", "display_text": "not the assistant"}},
            {"seq": 15, "event_name": "message.assistant",
             "payload": {"status": "done", "display_text": "the real reply"}},
        ]
        gw = self._chat_gateway(events)
        found = gw.new_replies(10)
        self.assertEqual([e["seq"] for e in found], [15])

    def test_send_does_nothing_when_the_baseline_read_fails(self):
        gw = Gateway.__new__(Gateway)
        gw.stream = 1
        opened = []
        gw._open = lambda *a, **kw: opened.append(a)
        gw.last_seq = MagicMock(side_effect=GatewayError(-1, "history down"))
        with self.assertRaises(GatewayError):
            gw.send_message("hi", wait=1, poll=0.05, quiet=0.1)
        self.assertEqual(opened, [])

    def test_send_returns_replies_in_arrival_order(self):
        genuine = {"seq": 11, "event_name": "message.assistant",
                   "payload": {"status": "done", "display_text": "hola"}}
        gw = self._chat_gateway([])
        gw.last_seq = lambda session_id=None: 10
        calls = {"n": 0}

        def new_replies(after, session_id=None):
            calls["n"] += 1
            return [genuine] if calls["n"] == 1 else []
        gw.new_replies = new_replies
        seen = []
        replies = gw.send_message("hola", wait=5, poll=0.05, quiet=0.2,
                                  on_reply=seen.append)
        self.assertEqual(replies, [{"seq": 11, "text": "hola"}])
        self.assertEqual(seen, replies)
        method, body = gw.opened[0]
        self.assertEqual(method, "chat.stream")
        self.assertEqual(body["items"], [{"type": "text", "text": "hola"}])
        self.assertIn("node_id", body)

    def test_send_only_opens_stream_without_waiting(self):
        gw = Gateway.__new__(Gateway)
        gw.stream = 1
        opened = []
        gw._open = lambda method, **kw: opened.append((method, kw.get("body")))
        gw.last_seq = MagicMock(
            side_effect=AssertionError("send_only takes no baseline"))
        gw.send_only("hola", node_id="n1")
        self.assertEqual(len(opened), 1)
        method, body = opened[0]
        self.assertEqual(method, "chat.stream")
        self.assertEqual(body["items"], [{"type": "text", "text": "hola"}])
        self.assertEqual(body["node_id"], "n1")

    def test_node_id_is_stable_and_saved_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = gateway.load_node_id(tmp)
            second = gateway.load_node_id(tmp)
            self.assertEqual(first, second)
            with open(os.path.join(tmp, "config.json")) as fh:
                self.assertEqual(json.load(fh)["node_id"], first)
        with patch.dict(os.environ, {"EVX_NODE_ID": "env-id"}):
            self.assertEqual(gateway.load_node_id(tmp), "env-id")


# -- fake WebSocket gateway server -------------------------------------------
#
# A minimal server on 127.0.0.1: HTTP upgrade, WS frames, Noise responder,
# then scripted answers per method. Lets the real Gateway (real curl_cffi
# WebSocket, real Noise) run send/history end to end without muse.ai.

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _read_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def _read_ws_frame(conn):
    b1, b2 = _read_exact(conn, 2)
    opcode = b1 & 0x0F
    masked = b2 & 0x80
    ln = b2 & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", _read_exact(conn, 2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _read_exact(conn, 8))[0]
    mask = _read_exact(conn, 4) if masked else None
    payload = _read_exact(conn, ln) if ln else b""
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _send_ws_frame(conn, opcode, payload):
    header = bytes([0x80 | opcode])
    ln = len(payload)
    if ln < 126:
        header += bytes([ln])
    elif ln < 65536:
        header += bytes([126]) + struct.pack(">H", ln)
    else:
        header += bytes([127]) + struct.pack(">Q", ln)
    conn.sendall(header + payload)


def _resp_spec(status=200, body=b"", end=True, headers=()):
    return {"kind": "response", "status": status, "body": body,
            "end": end, "headers": headers}


class FakeGatewayServer(threading.Thread):
    """One-connection fake gateway. `behavior(method, path, body, n)` returns
    a list of response specs (see _resp_spec) or [] to stay silent."""

    def __init__(self, behavior):
        super().__init__(daemon=True)
        self.behavior = behavior
        self.calls = []
        self.counts = {}
        self.error = None
        self.ready = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]

    def run(self):
        try:
            self.ready.set()
            conn, _ = self.sock.accept()
            try:
                self._serve(conn)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 - surfaced to the test
            self.error = e
        finally:
            self.sock.close()

    def _serve(self, conn):
        conn.settimeout(10)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
        key = None
        for line in buf.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        conn.sendall(
            ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
             "Connection: Upgrade\r\n"
             f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
        noise.set_as_responder()
        noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
        noise.start_handshake()
        opcode, m1 = _read_ws_frame(conn)
        noise.read_message(bytes(m1))
        _send_ws_frame(conn, 2, bytes(noise.write_message(b"")))
        opcode, m3 = _read_ws_frame(conn)
        noise.read_message(bytes(m3))
        assert noise.handshake_finished
        while True:
            try:
                opcode, payload = _read_ws_frame(conn)
            except (ConnectionError, socket.timeout):
                return
            if opcode == 8:
                return
            if opcode == 9:
                _send_ws_frame(conn, 10, payload)
                continue
            if opcode != 2:
                continue
            pt = bytes(noise.decrypt(payload))
            ntf = NoiseTransportFrame()
            ntf.ParseFromString(pt)
            sr = gateway.ServiceRequest()
            sr.ParseFromString(ntf.payload)
            sf = ServiceFrame()
            sf.ParseFromString(sr.payload)
            req = sf.request
            path = urllib.parse.urlsplit(req.path).path
            method = next((name for name, r in ROUTES.items()
                           if r["path"] == path), path)
            n = self.counts.get(method, 0)
            self.counts[method] = n + 1
            self.calls.append((method, req.path, bytes(req.body)))
            for spec in self.behavior(method, req.path, bytes(req.body), n):
                self._send_spec(conn, noise, sf.stream_id, spec)

    def _send_spec(self, conn, noise, stream_id, spec):
        sf = ServiceFrame(stream_id=stream_id)
        if spec["kind"] == "response":
            sf.response.status = spec["status"]
            sf.response.body = spec.get("body", b"")
            sf.response.end_body = spec.get("end", True)
            for k, v in spec.get("headers", ()):
                h = sf.response.headers.add()
                h.key, h.value = k, v
        elif spec["kind"] == "body_chunk":
            sf.body_chunk.data = spec["data"]
            sf.body_chunk.end_body = spec.get("end", False)
        elif spec["kind"] == "reset":
            sf.reset.code = spec.get("code", 0)
            sf.reset.reason = spec.get("reason", "")
        payload = ServiceResponse(payload=sf.SerializeToString()).SerializeToString()
        self._send_payload(conn, noise, payload, spec.get("split", 1),
                           spec.get("order"))

    def _send_payload(self, conn, noise, payload, split, order):
        if split == 1:
            parts = [payload]
        else:
            step = len(payload) // split
            parts = [payload[i * step:(i + 1) * step] for i in range(split - 1)]
            parts.append(payload[(split - 1) * step:])
        chunk_id = struct.unpack("<q", os.urandom(8))[0]
        for i in (order if order is not None else range(len(parts))):
            fr = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=i,
                                     total_chunks=len(parts), payload=parts[i])
            _send_ws_frame(conn, 2, bytes(noise.encrypt(fr.SerializeToString())))


def _history_event(seq, text):
    return {"seq": seq, "event_name": "message.assistant",
            "payload": {"status": "done", "display_text": text}}


class FakeServerTest(unittest.TestCase):
    def _connect(self, server):
        server.start()
        self.assertTrue(server.ready.wait(5))
        gw = Gateway(LoginSession("vm1", "at", "ht"),
                     ws_url=f"ws://127.0.0.1:{server.port}/v1/noise?vm_id=vm1&auth_token=ht")
        self.addCleanup(gw.close)
        return gw

    def test_send_message_end_to_end(self):
        def behavior(method, path, body, n):
            if method == "chat.history":
                events = [_history_event(10, "old reply")]
                if n >= 1:
                    events.append(_history_event(11, "hola desde el server"))
                return [_resp_spec(200, json.dumps({"chat_events": events}).encode())]
            if method == "chat.stream":
                return [_resp_spec(200, b"{}")]
            return [_resp_spec(404, b"nope")]
        server = FakeGatewayServer(behavior)
        gw = self._connect(server)
        replies = gw.send_message("hola", wait=10, poll=0.2, quiet=1)
        self.assertEqual(replies, [{"seq": 11, "text": "hola desde el server"}])
        self.assertEqual([c[0] for c in server.calls[:2]],
                         ["chat.history", "chat.stream"])
        stream_body = json.loads(server.calls[1][2])
        self.assertEqual(stream_body["items"], [{"type": "text", "text": "hola"}])
        self.assertIn("node_id", stream_body)
        self.assertIsNone(server.error)

    def test_chunked_reply_reassembles_over_the_socket(self):
        big = json.dumps({"chat_events": [_history_event(1, "x" * 5000)]}).encode()
        self.assertGreater(len(big), 3000)

        def behavior(method, path, body, n):
            spec = _resp_spec(200, big)
            spec["split"] = 3
            spec["order"] = [2, 0, 1]
            return [spec]
        server = FakeGatewayServer(behavior)
        gw = self._connect(server)
        d = gw.call_json("chat.history", body={"limit": 1})
        self.assertEqual(d["chat_events"][0]["payload"]["display_text"], "x" * 5000)
        self.assertIsNone(server.error)

    def test_error_status_raises_gateway_error(self):
        def behavior(method, path, body, n):
            return [_resp_spec(403, b'{"error":"nope"}')]
        server = FakeGatewayServer(behavior)
        gw = self._connect(server)
        with self.assertRaises(GatewayError) as ctx:
            gw.call_json("tasks.list")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIsNone(server.error)

    def test_silent_server_times_out(self):
        server = FakeGatewayServer(lambda *a: [])
        gw = self._connect(server)
        with self.assertRaises(TimeoutError):
            gw.request("tasks.list", timeout=2)
        self.assertIsNone(server.error)


if __name__ == "__main__":
    unittest.main()
