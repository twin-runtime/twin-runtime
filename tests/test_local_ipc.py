"""Experimental IPC tests: no claim about Runtime or physical authority."""
import socket
import select
import time
import struct
import unittest

from examples.local_core_sim.launcher import spawn_ipc_probe
from examples.local_core_sim.transport import (
    Channel, ChannelError, MAX_BODY, NORMAL_FRAMES, MAX_BYTES,
    PING_INTERVAL, PING_TIMEOUT, READ_TIMEOUT, RESULT_TIMEOUT, WRITE_TIMEOUT,
    decode_body, encode_frame,
)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def frame(kind, payload, request_id=1, channel_id="assigned"):
    return {"type": kind, "channel_id": channel_id, "request_id": request_id,
            "payload": payload}


def authority_payload(update_id=1, kind="edge.authority_install"):
    # Deliberately only a transport fixture, not an actual valid authority install.
    return {"update_id": update_id, "message": {"kind": kind}}


def result_payload(update_id=1, accepted=True):
    return {"update_id": update_id, "accepted": accepted,
            "reason": "transport_fixture" if accepted else "no_authority"}


class LimitedSocket:
    """Force partial writes and would-block without relying on host buffer size."""
    def __init__(self, sock):
        self.sock = sock
        self.blocked = False
        self.allow = 3

    def setblocking(self, flag):
        self.sock.setblocking(flag)

    def recv(self, count):
        return self.sock.recv(count)

    def send(self, data):
        if self.blocked:
            raise BlockingIOError
        self.blocked = True
        return self.sock.send(data[:self.allow])

    def close(self):
        self.sock.close()


class LocalIPC(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def pair(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        right.settimeout(1)
        return left, right

    def channel(self, sock, role, **kwargs):
        ch = Channel(sock, "assigned", role, clock=self.clock, **kwargs)
        self.addCleanup(ch.close)
        return ch

    def until(self, condition, *channels):
        deadline = time.monotonic() + 2.0
        observed = []
        while time.monotonic() < deadline:
            for channel in channels:
                observed.extend(channel.pump())
            if condition(observed):
                return observed
            time.sleep(0.001)
        self.fail("IPC condition did not become true")

    def raw_readable(self, channel):
        self.assertTrue(select.select([channel.sock], [], [], 2)[0])

    def authority_pair(self):
        left, right = self.pair()
        identity = {"edge_id": "test-edge", "edge_boot_id": "boot"}
        core = self.channel(left, "core-authority", **identity)
        edge = self.channel(right, "edge-authority", **identity)
        observed = self.until(lambda _: core.online and edge.online, core, edge)
        self.assertEqual(observed, [])
        return core, edge

    def test_strict_envelope_and_nested_json(self):
        good = frame("command", {"envelope": {"nested": ["\u0105", 1, None]}})
        self.assertEqual(decode_body(encode_frame(good)[4:]), good)
        invalid = [
            {**good, "extra": 1},
            {**good, "request_id": True},
            {**good, "request_id": 1.0},
            {**good, "payload": {"envelope": {7: "coercion"}}},
            {**good, "payload": {"envelope": {"x": float("inf")}}},
            {**good, "payload": {"envelope": {"x": "\ud800"}}},
            {**good, "payload": {"envelope": {"x": "a" * MAX_BODY}}},
        ]
        for value in invalid:
            with self.subTest(value=str(value)[:80]):
                with self.assertRaises((ValueError, TypeError)):
                    encode_frame(value)
        for body in [
            b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}',
            b'\xff', b'[]',
        ]:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    decode_body(body)

    def test_fragmented_header_and_body(self):
        left, right = self.pair()
        receiver = self.channel(left, "edge-control")
        expected = frame("command", {"envelope": {"say": "hello"}})
        wire = encode_frame(expected)
        for index in range(len(wire) - 1):
            right.sendall(wire[index:index + 1])
            self.assertEqual(receiver.pump(), [])
        right.sendall(wire[-1:])
        self.assertEqual(self.until(bool, receiver), [expected])
        self.assertFalse(receiver.closed)

    def test_partial_read_absolute_timeout(self):
        left, right = self.pair()
        receiver = self.channel(left, "edge-control")
        right.sendall(b"\0")
        self.raw_readable(receiver)
        receiver.pump()
        self.clock.now = READ_TIMEOUT / 2
        right.sendall(b"\0")
        self.raw_readable(receiver)
        receiver.pump()
        self.clock.now = READ_TIMEOUT
        receiver.pump()
        self.assertTrue(receiver.closed)
        self.assertEqual(receiver.reason, "read_timeout")

    def test_oversize_and_zero_header_fail_without_body(self):
        for size in (0, MAX_BODY + 1, 2**32 - 1):
            with self.subTest(size=size):
                left, right = self.pair()
                receiver = self.channel(left, "edge-control")
                right.sendall(struct.pack("!I", size))
                self.assertEqual(self.until(lambda _: receiver.closed, receiver), [])
                self.assertEqual(receiver.reason, "invalid_length")

    def test_channel_id_and_role_are_enforced(self):
        for packet, reason in [
            (frame("command", {"envelope": {}}, channel_id="foreign"), "channel_mismatch"),
            (frame("authority_update", authority_payload()), "wrong_direction"),
        ]:
            left, right = self.pair()
            receiver = self.channel(left, "edge-control")
            right.sendall(encode_frame(packet))
            self.assertEqual(self.until(lambda _: receiver.closed, receiver), [])
            self.assertEqual(receiver.reason, reason)

    def test_terminal_fault_discards_same_pump_frames(self):
        left, right = self.pair()
        receiver = self.channel(left, "edge-control")
        # Collect both frames on a deterministic in-memory socket facade so
        # the two complete frames are processed during the same pump.
        wire = (encode_frame(frame("command", {"envelope": {}})) +
                encode_frame(frame("command", {"envelope": {}}, 2, "wrong")))
        class BufferedRead:
            def __init__(self):
                self.data = wire
            def recv(self, count):
                if not self.data:
                    raise BlockingIOError
                result, self.data = self.data[:count], self.data[count:]
                return result
            def close(self):
                left.close()
        receiver.sock = BufferedRead()
        self.assertEqual(receiver.pump(), [])
        self.assertEqual(receiver.reason, "channel_mismatch")

    def test_invalid_payload_direction_and_terminal_no_reuse(self):
        left, right = self.pair()
        ch = self.channel(left, "launcher-edge")
        with self.assertRaises(ChannelError):
            ch.send("authority_update", authority_payload())
        self.assertEqual(ch.reason, "wrong_direction")
        with self.assertRaises(ChannelError):
            ch.send("command", {"envelope": {}})
        self.assertEqual(ch.queue_usage, (0, 0))

    def test_bounded_normal_frame_count_and_bytes(self):
        for payload in ({"envelope": {}}, {"envelope": {"x": "a" * 15000}}):
            left, right = self.pair()
            ch = self.channel(left, "launcher-edge")
            queued = 0
            while not ch.closed:
                try:
                    ch.send("command", payload)
                    queued += 1
                    count, size = ch.queue_usage
                    self.assertLessEqual(count, NORMAL_FRAMES)
                    self.assertLessEqual(size, MAX_BYTES)
                except ChannelError:
                    break
            self.assertEqual(ch.reason, "queue_overflow")
            self.assertEqual(queued, NORMAL_FRAMES if not payload["envelope"] else 3)
            self.assertEqual(ch.queue_usage, (0, 0))

    def test_partial_write_conserves_queue_and_deadline(self):
        left, right = self.pair()
        wrapped = LimitedSocket(left)
        ch = self.channel(wrapped, "launcher-edge")
        request_id = ch.send("command", {"envelope": {"say": "hello"}})
        usage = ch.queue_usage
        ch.pump()
        self.assertEqual(ch.queue_usage, usage)
        self.assertEqual(right.recv(3), encode_frame(frame("command",
                         {"envelope": {"say": "hello"}}, request_id))[:3])
        self.clock.now = WRITE_TIMEOUT
        ch.pump()
        self.assertEqual(ch.reason, "write_timeout")

    def test_partial_write_can_finish(self):
        left, right = self.pair()
        wrapped = LimitedSocket(left)
        ch = self.channel(wrapped, "launcher-edge")
        payload = {"envelope": {"say": "hello"}}
        req = ch.send("command", payload)
        expected = encode_frame(frame("command", payload, req))
        for _ in range(len(expected)):
            wrapped.blocked = False
            ch.pump()
            if not ch.queue_usage[0]:
                break
        self.assertEqual(ch.queue_usage, (0, 0))
        received = bytearray()
        while len(received) < len(expected):
            chunk = right.recv(len(expected) - len(received))
            self.assertTrue(chunk)
            received.extend(chunk)
        self.assertEqual(bytes(received), expected)
        self.assertFalse(ch.closed)

    def test_hello_checks_assigned_boot(self):
        left, right = self.pair()
        core = self.channel(left, "core-authority", edge_id="test-edge", edge_boot_id="one")
        edge = self.channel(right, "edge-authority", edge_id="test-edge", edge_boot_id="two")
        core.pump()
        self.until(lambda _: edge.closed, edge)
        self.assertEqual(edge.reason, "hello_mismatch")
        self.assertFalse(edge.online)

    def test_hello_timeout(self):
        left, right = self.pair()
        edge = self.channel(left, "edge-authority", edge_id="test-edge", edge_boot_id="one")
        self.clock.now = 2.0
        edge.pump()
        self.assertEqual(edge.reason, "hello_timeout")

    def test_authority_result_matches_current_request_and_update(self):
        core, edge = self.authority_pair()
        request_id = core.send("authority_update", authority_payload(42))
        self.assertTrue(core.authority_pending)
        core.pump()
        self.assertEqual(self.until(bool, edge), [
            frame("authority_update", authority_payload(42), request_id)])
        edge.send("authority_result", result_payload(42), response_to=request_id)
        edge.pump()
        self.assertEqual(self.until(bool, core), [frame("authority_result", result_payload(42), request_id)])
        self.assertFalse(core.authority_pending)
        self.assertTrue(core.online)

    def test_authority_rejection_is_terminal_and_diagnostic_only(self):
        core, edge = self.authority_pair()
        req = core.send("authority_update", authority_payload())
        core.pump()
        self.until(bool, edge)
        edge.send("authority_result", result_payload(accepted=False), response_to=req)
        edge.pump()
        self.assertEqual(self.until(lambda _: core.closed, core), [])
        self.assertEqual(core.reason, "authority_denied")
        self.assertEqual(core.last_denial["payload"], result_payload(accepted=False))

    def test_forged_early_or_mismatched_authority_result_closes(self):
        for mode in ("early", "wrong_update", "wrong_request", "duplicate"):
            with self.subTest(mode=mode):
                core, edge = self.authority_pair()
                req = core.send("authority_update", authority_payload())
                if mode != "early":
                    core.pump()
                    self.until(bool, edge)
                if mode == "duplicate":
                    edge.send("authority_result", result_payload(), response_to=req)
                    edge.pump()
                    self.assertEqual(len(self.until(bool, core)), 1)
                # Raw test injection at the assigned socket to exercise receiver.
                raw = encode_frame(frame("authority_result",
                                         result_payload(2 if mode == "wrong_update" else 1),
                                         req + 1 if mode == "wrong_request" else req))
                self.assertEqual(edge.sock.send(raw), len(raw))
                self.raw_readable(core)
                self.assertEqual(self.until(lambda _: core.closed, core), [])
                self.assertEqual(core.reason, "authority_result_mismatch")

    def test_partial_early_reply_cannot_become_eligible_after_send(self):
        core, edge = self.authority_pair()
        req = core.send("authority_update", authority_payload())
        raw = encode_frame(frame("authority_result", result_payload(), req))
        self.assertEqual(edge.sock.send(raw[:1]), 1)
        self.raw_readable(core)
        self.assertEqual(core.pump(), [])
        self.assertTrue(core.authority_pending)
        self.assertEqual(edge.sock.send(raw[1:]), len(raw) - 1)
        self.assertEqual(self.until(lambda _: core.closed, core), [])
        self.assertEqual(core.reason, "authority_result_mismatch")

    def test_one_authority_in_flight_and_ack_timeout(self):
        core, edge = self.authority_pair()
        core.send("authority_update", authority_payload())
        with self.assertRaises(ChannelError):
            core.send("authority_update", authority_payload(2))
        self.assertEqual(core.reason, "authority_in_flight")
        core, edge = self.authority_pair()
        core.send("authority_update", authority_payload())
        core.pump()
        self.until(bool, edge)
        self.clock.now = RESULT_TIMEOUT
        core.pump()
        self.assertEqual(core.reason, "authority_result_timeout")

    def test_control_priority_before_unstarted_install(self):
        core, edge = self.authority_pair()
        core.send("authority_update", authority_payload())
        self.clock.now = PING_INTERVAL
        core.pump()  # ping is eligible and prioritized before ordinary install
        # Read the actual byte order, without the receiver consuming heartbeat.
        def recv_exact(size):
            data = bytearray()
            while len(data) < size:
                self.raw_readable(edge)
                chunk = edge.sock.recv(size - len(data))
                self.assertTrue(chunk)
                data.extend(chunk)
            return bytes(data)
        kinds = []
        for _ in range(2):
            size = struct.unpack("!I", recv_exact(4))[0]
            kinds.append(decode_body(recv_exact(size))["type"])
        self.assertEqual(kinds, ["ping", "authority_update"])
        self.assertTrue(core.authority_pending)

    def test_bidirectional_heartbeat_timeout_and_half_close(self):
        for side in ("core", "edge"):
            self.clock.now = 0.0
            core, edge = self.authority_pair()
            actor, other = (core, edge) if side == "core" else (edge, core)
            self.clock.now = PING_INTERVAL
            actor.pump()  # peer does not service its inbound ping
            self.clock.now = PING_INTERVAL + PING_TIMEOUT
            actor.pump()
            self.assertEqual(actor.reason, "heartbeat_timeout")
            self.assertTrue(actor.closed)
            self.until(lambda _: other.closed, other)
            self.assertTrue(other.closed)
        self.clock.now = 0.0
        core, edge = self.authority_pair()
        edge.sock.shutdown(socket.SHUT_WR)
        self.until(lambda _: core.closed, core)
        self.assertEqual(core.reason, "eof")

    def test_transport_monotonic_regression_closes(self):
        left, right = self.pair()
        ch = self.channel(left, "launcher-core")
        self.clock.now = -1
        ch.pump()
        self.assertEqual(ch.reason, "transport_clock")

    def test_private_socketpair_spawn_smoke(self):
        result = spawn_ipc_probe()
        self.assertTrue(result["core"]["accepted"])
        self.assertEqual(result["edge"]["reason"], "probe_no_authority")
        self.assertGreater(result["core"]["data"]["heartbeat_roundtrips"], 0)
        self.assertGreater(result["edge"]["data"]["heartbeat_roundtrips"], 0)


if __name__ == "__main__":
    unittest.main()
