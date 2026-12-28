"""Experimental, trusted-host IPC. No Runtime or hardware authority is created here."""

from collections import deque
from dataclasses import dataclass
import json
import math
import socket
import struct
import time

MAX_BODY = 16 * 1024
MAX_FRAMES = 16
MAX_BYTES = 64 * 1024
NORMAL_FRAMES = 12
NORMAL_BYTES = 48 * 1024
RESERVED_FRAME = 4 * 1024
MAX_ID = 2 ** 53 - 1
WRITE_TIMEOUT = 0.200
READ_TIMEOUT = 0.200
RESULT_TIMEOUT = 0.300
HELLO_TIMEOUT = 2.0
PING_INTERVAL = 0.100
PING_TIMEOUT = 0.500
READ_BUDGET = 32 * 1024
FRAME_BUDGET = 8

# Endpoints are assigned by the launcher, never by a received message.
ROLES = {
    "core-authority": ({"hello", "authority_update", "ping", "pong"},
                       {"hello_ok", "authority_result", "ping", "pong"}),
    "edge-authority": ({"hello_ok", "authority_result", "ping", "pong"},
                       {"hello", "authority_update", "ping", "pong"}),
    "launcher-core": ({"scenario_request"}, {"scenario_result"}),
    "core-control": ({"scenario_result"}, {"scenario_request"}),
    "launcher-edge": ({"command"}, {"command_result"}),
    "edge-control": ({"command_result"}, {"command"}),
}
REPLIES = {"hello_ok", "authority_result", "pong", "scenario_result", "command_result"}
CONTROL = {"hello", "hello_ok", "ping", "pong", "authority_result"}


class ChannelError(RuntimeError):
    """Terminal local transport error; construct a new assigned channel to restart."""


def _integer(value):
    return type(value) is int and 1 <= value <= MAX_ID


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite float")
    return number


def _bad_constant(value):
    raise ValueError("nonfinite constant")


def _object(value, keys):
    return type(value) is dict and set(value) == set(keys)


def _string(value):
    return type(value) is str and bool(value)


def _payload_valid(kind, p):
    if kind in {"ping", "pong"}:
        return p == {}
    if kind in {"hello", "hello_ok"}:
        return _object(p, ("edge_id", "edge_boot_id")) and all(_string(v) for v in p.values())
    if kind == "authority_update":
        return (_object(p, ("update_id", "message")) and _integer(p["update_id"])
                and type(p["message"]) is dict and p["message"].get("kind") in
                ("edge.authority_install", "edge.authority_revoke"))
    if kind == "authority_result":
        return (_object(p, ("update_id", "accepted", "reason")) and _integer(p["update_id"])
                and type(p["accepted"]) is bool and _string(p["reason"]))
    if kind == "scenario_request":
        return _object(p, ("op", "args")) and _string(p["op"]) and type(p["args"]) is dict
    if kind == "scenario_result":
        return (_object(p, ("accepted", "reason", "data")) and type(p["accepted"]) is bool
                and _string(p["reason"]) and type(p["data"]) is dict)
    if kind == "command":
        return _object(p, ("envelope",)) and type(p["envelope"]) is dict
    if kind == "command_result":
        return (_object(p, ("outcome", "reason", "data"))
                and p["outcome"] in ("queued", "accepted", "denied", "started",
                                     "completed", "stop_requested", "interrupted")
                and _string(p["reason"]) and type(p["data"]) is dict)
    return False


def _json_value(value, depth=0):
    if depth > 32:
        raise ValueError("nesting limit")
    if type(value) is str:
        # Reject unpaired Unicode surrogate code points, even when escaped.
        value.encode("utf-8")
    elif type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("non-string JSON key")
            key.encode("utf-8")
            _json_value(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _json_value(item, depth + 1)
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError("nonfinite float")
    elif value is not None and type(value) not in (int, bool):
        raise ValueError("non-JSON value")


def validate_frame(frame):
    _json_value(frame)
    if not _object(frame, ("type", "channel_id", "request_id", "payload")):
        raise ValueError("invalid envelope")
    kind = frame["type"]
    if (not _string(kind) or not _string(frame["channel_id"])
            or not _integer(frame["request_id"]) or type(frame["payload"]) is not dict
            or not _payload_valid(kind, frame["payload"])):
        raise ValueError("invalid frame")


def decode_body(body):
    if not 0 < len(body) <= MAX_BODY:
        raise ValueError("invalid length")
    frame = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_pairs,
                       parse_float=_finite_float, parse_constant=_bad_constant)
    validate_frame(frame)
    return frame


def encode_frame(frame):
    validate_frame(frame)
    body = json.dumps(frame, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")
    # Validate the actual serialized form too (including duplicate/coerced keys).
    decode_body(body)
    return struct.pack("!I", len(body)) + body


@dataclass
class _Tx:
    wire: bytes
    control: bool
    queued_at: float
    kind: str
    request_id: int
    offset: int = 0


class Channel:
    """One assigned nonblocking stream. The caller pumps it on a serial event loop.

    Transport results are receipts only; they say nothing about physical safe state.
    No reconnect/replay; on any terminal error, queued frames and outstanding IDs die.
    """
    def __init__(self, sock, channel_id, role, *, edge_id=None, edge_boot_id=None,
                 clock=time.monotonic):
        if role not in ROLES or not _string(channel_id):
            raise ValueError("invalid assignment")
        self.authority = role in ("core-authority", "edge-authority")
        if self.authority and not (_string(edge_id) and _string(edge_boot_id)):
            raise ValueError("missing assigned Edge identity")
        self.sock, self.channel_id, self.role = sock, channel_id, role
        self.identity = {"edge_id": edge_id, "edge_boot_id": edge_boot_id}
        self.clock = clock
        self.closed = False
        self.reason = None
        self.last_denial = None
        self.pong_count = 0
        self.online = not self.authority
        self._counter = 0
        self._normal, self._control = deque(), deque()
        self._current = None
        self._rx = bytearray()
        self._length = None
        self._rx_started = None
        self._rx_requests = None
        self._last = None
        self._hello_id = None
        self._hello_sent = False
        self._hello_received = False
        self._ping = None
        self._next_ping = None
        self._authority_pending = None
        self._reply_owed = None
        self.sock.setblocking(False)
        now = self._now()
        self._hello_deadline = now + HELLO_TIMEOUT
        if role == "core-authority":
            self._hello_id = self._queue("hello", self.identity, None, now)

    @property
    def queue_usage(self):
        frames = list(self._normal) + list(self._control)
        if self._current is not None:
            frames.append(self._current)
        return len(frames), sum(len(x.wire) for x in frames)

    @property
    def authority_pending(self):
        return self._authority_pending is not None

    def close(self, reason="closed"):
        if self.closed:
            return
        self.closed, self.online, self.reason = True, False, reason
        self._normal.clear()
        self._control.clear()
        self._current = None
        self._rx.clear()
        self._length = self._rx_started = self._rx_requests = None
        self._ping = self._authority_pending = self._reply_owed = None
        # Do not shutdown here: launcher must close duplicate handles after
        # spawn without shutting down the live endpoint. close owns this copy.
        self.sock.close()

    def _fail(self, reason):
        self.close(reason)
        raise ChannelError(reason)

    def _now(self):
        try:
            now = self.clock()
        except Exception:
            self._fail("transport_clock")
        if (type(now) not in (int, float) or not math.isfinite(now)
                or (self._last is not None and now < self._last)):
            self._fail("transport_clock")
        self._last = now
        return now

    def _deadline(self, now):
        if not self.online and self.authority and now >= self._hello_deadline:
            self._fail("hello_timeout")
        if self._rx_started is not None and now >= self._rx_started + READ_TIMEOUT:
            self._fail("read_timeout")
        if self._ping and now >= self._ping[1]:
            self._fail("heartbeat_timeout")
        if self._authority_pending and now >= self._authority_pending[2]:
            self._fail("authority_result_timeout")
        # Also bound queue residence: partial progress and priority do not
        # restart the clock. This is stricter than a write-start-only deadline.
        queued = list(self._normal) + list(self._control)
        if self._current is not None:
            queued.append(self._current)
        if any(now >= item.queued_at + WRITE_TIMEOUT for item in queued):
            self._fail("write_timeout")

    def _set_online(self, now):
        self.online = True
        self._next_ping = now + PING_INTERVAL

    def _queue(self, kind, payload, response_to, now):
        if self.closed:
            raise ChannelError(self.reason)
        if type(kind) is not str or kind not in ROLES[self.role][0]:
            self._fail("wrong_direction")
        if kind in REPLIES:
            if not _integer(response_to):
                self._fail("missing_response_id")
            req = response_to
        else:
            if response_to is not None or self._counter >= MAX_ID:
                self._fail("request_id_invalid")
            self._counter += 1
            req = self._counter
        frame = {"type": kind, "channel_id": self.channel_id, "request_id": req,
                 "payload": payload}
        try:
            wire = encode_frame(frame)
        except (ValueError, TypeError, RecursionError, OverflowError):
            self._fail("invalid_outbound")
        control = kind in CONTROL or (kind == "authority_update" and
                                       payload["message"]["kind"] == "edge.authority_revoke")
        frames = list(self._normal) + list(self._control)
        if self._current is not None:
            frames.append(self._current)
        n, size = len(frames), sum(len(x.wire) for x in frames)
        ordinary = [x for x in frames if not x.control]
        if (n >= MAX_FRAMES or size + len(wire) > MAX_BYTES
                or (control and len(wire) > RESERVED_FRAME)
                or (not control and (len(ordinary) >= NORMAL_FRAMES or
                    sum(len(x.wire) for x in ordinary) + len(wire) > NORMAL_BYTES))):
            self._fail("queue_overflow")
        (self._control if control else self._normal).append(_Tx(wire, control, now, kind, req))
        return req

    def send(self, kind, payload, *, response_to=None):
        """Enqueue one allowed application frame; never report delivery here."""
        if self.closed:
            raise ChannelError(self.reason)
        now = self._now()
        self._deadline(now)
        if not self.online:
            self._fail("before_hello")
        if kind in ("hello", "hello_ok", "ping", "pong"):
            self._fail("internal_frame")
        if kind == "authority_update" and self._authority_pending is not None:
            self._fail("authority_in_flight")
        if kind == "authority_result":
            if (self._reply_owed is None or response_to != self._reply_owed[0]
                    or type(payload) is not dict or payload.get("update_id") != self._reply_owed[1]):
                self._fail("authority_reply_mismatch")
            if self._reply_owed[2]:
                self._fail("duplicate_authority_reply")
        req = self._queue(kind, payload, response_to, now)
        if kind == "authority_update":
            self._authority_pending = (req, payload["update_id"], now + RESULT_TIMEOUT, False)
        if kind == "authority_result":
            self._reply_owed = (*self._reply_owed[:2], True)
        return req

    def _receive_frame(self, frame, now, received, sent_at_start):
        kind, req, p = frame["type"], frame["request_id"], frame["payload"]
        if frame["channel_id"] != self.channel_id:
            self._fail("channel_mismatch")
        if kind not in ROLES[self.role][1]:
            self._fail("wrong_direction")
        if not self.online:
            if (self.role == "edge-authority" and kind == "hello"
                    and not self._hello_received and p == self.identity):
                self._hello_received = True
                self._queue("hello_ok", p, req, now)
                return
            if (self.role == "core-authority" and kind == "hello_ok"
                    and sent_at_start[0] and self._hello_sent and req == self._hello_id and p == self.identity):
                self._set_online(now)
                return
            self._fail("hello_mismatch")
        if kind in ("hello", "hello_ok"):
            self._fail("duplicate_hello")
        if kind == "ping":
            self._queue("pong", {}, req, now)
            return
        if kind == "pong":
            if (self._ping is None or req != self._ping[0] or not self._ping[2]
                    or sent_at_start[1] != req):
                self._fail("heartbeat_mismatch")
            self._ping = None
            self.pong_count += 1
            return
        if kind == "authority_update":
            if self._reply_owed is not None:
                self._fail("authority_in_flight")
            self._reply_owed = (req, p["update_id"], False)
        if kind == "authority_result":
            if (self._authority_pending is None or (req, p["update_id"]) != self._authority_pending[:2]
                    or not self._authority_pending[3]
                    or sent_at_start[2] != (req, p['update_id'])):
                self._fail("authority_result_mismatch")
            self._authority_pending = None
            if not p["accepted"]:
                self.last_denial = frame
                self.close("authority_denied")
            else:
                received.append(frame)
            return
        received.append(frame)

    def _read(self, received):
        remaining, frames = READ_BUDGET, FRAME_BUDGET
        while remaining and frames and not self.closed:
            self._deadline(self._now())
            target = 4 if self._length is None else self._length
            count = min(remaining, target - len(self._rx))
            try:
                chunk = self.sock.recv(count)
            except (BlockingIOError, InterruptedError):
                return
            if not chunk:
                self._fail("eof")
            now = self._now()
            self._deadline(now)
            if self._rx_started is None:
                self._rx_started = now
                # A partially received reply cannot become eligible merely
                # because its matching request is sent while parsing it.
                self._rx_requests = (
                    self._hello_sent,
                    self._ping[0] if self._ping and self._ping[2] else None,
                    self._authority_pending[:2] if self._authority_pending
                    and self._authority_pending[3] else None,
                )
            self._rx.extend(chunk)
            remaining -= len(chunk)
            if len(self._rx) != target:
                continue
            if self._length is None:
                self._length = struct.unpack("!I", self._rx)[0]
                self._rx.clear()
                if not 0 < self._length <= MAX_BODY:
                    self._fail("invalid_length")
                continue
            try:
                frame = decode_body(bytes(self._rx))
            except (ValueError, TypeError, RecursionError, OverflowError):
                self._fail("invalid_inbound")
            self._rx.clear()
            sent_at_start = self._rx_requests
            self._length = self._rx_started = self._rx_requests = None
            frames -= 1
            now = self._now()
            self._deadline(now)
            self._receive_frame(frame, now, received, sent_at_start)

    def _write(self):
        remaining, frames = READ_BUDGET, FRAME_BUDGET
        while remaining and frames and not self.closed:
            now = self._now()
            self._deadline(now)
            if self._current is None:
                queue = self._control if self._control else self._normal
                if not queue:
                    return
                self._current = queue.popleft()
            tx = self._current
            try:
                count = self.sock.send(tx.wire[tx.offset:tx.offset + remaining])
            except (BlockingIOError, InterruptedError):
                return
            if count <= 0:
                self._fail("send_failed")
            self._deadline(self._now())
            tx.offset += count
            remaining -= count
            if tx.offset != len(tx.wire):
                continue
            self._current = None
            frames -= 1
            if tx.kind == "hello":
                self._hello_sent = True
            if tx.kind == "authority_update":
                self._authority_pending = (*self._authority_pending[:3], True)
            if tx.kind == "ping":
                self._ping = (*self._ping[:2], True)
            if tx.kind == "hello_ok" and self.role == "edge-authority":
                self._set_online(self._now())
            if tx.kind == "authority_result":
                self._reply_owed = None

    def pump(self):
        """Never block waiting for bytes; return validated application frames.

        On error the caller sees closed/reason. No automatic replay/reconnect.
        """
        if self.closed:
            return []
        received = []
        try:
            now = self._now()
            self._deadline(now)
            self._read(received)
            if self.closed:
                return []
            now = self._now()
            if self.authority and self.online and self._ping is None and now >= self._next_ping:
                req = self._queue("ping", {}, None, now)
                self._ping = (req, now + PING_TIMEOUT, False)
                self._next_ping = now + PING_INTERVAL
            self._write()
        except ChannelError:
            pass
        except OSError:
            self.close("socket_error")
        return [] if self.closed else received
