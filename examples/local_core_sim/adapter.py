"""Bounded in-memory actions. No hardware commands or safe-stop evidence."""
from collections import deque
import json
import time

from reference.edge_fence import _COMMAND_VALIDATOR


class SimulatedAdapter:
    def __init__(self, edge, controller, emit, *, mono=time.monotonic):
        self.edge, self.controller, self.emit, self.mono = edge, controller, emit, mono
        self.queue = deque()
        self.running = {}
        self.state = {}

    @staticmethod
    def scope(env):
        return env["session_id"], env["control_domain"]

    @staticmethod
    def matches(mark, env):
        return (mark is not None and mark.kind == "edge.authority_install"
                and mark.retirement_reason is None and mark.lease_id == env["lease_id"]
                and mark.generation == env["lease_generation"]
                and mark.controller_id == env["controller_id"])

    def submit(self, req, env):
        if not _COMMAND_VALIDATOR.is_valid(env):
            self.emit(req, "denied", "malformed", {})
            return
        if env["controller_id"] != self.controller:
            self.emit(req, "denied", "controller_mismatch", {})
            return
        p = env["payload"]
        domain = env["control_domain"]
        if not ((domain == "conversation" and p == {"say": "hello"})
                or (domain == "gesture" and p == {"gesture": "wave"})):
            self.emit(req, "denied", "unsupported_action", {})
            return
        size = len(json.dumps(env, ensure_ascii=False).encode("utf-8"))
        if len(self.queue) >= 4 or size + sum(item[2] for item in self.queue) > 8192:
            self.emit(req, "denied", "adapter_queue_full", {})
            return
        self.queue.append((req, env, size))
        self.emit(req, "queued", "adapter_queued", {})

    def tick(self):
        marks = self.edge.observe_authorities()
        for key, (req, env, epoch, end) in list(self.running.items()):
            mark = marks.get(key)
            if not self.matches(mark, env) or mark.device_epoch != epoch:
                self.emit(req, "stop_requested", "authority_lost", {})
                self.state.pop(key, None)
                del self.running[key]
                self.emit(req, "interrupted", "simulated_stopped", {})
            elif self.mono() >= end:
                self.state.pop(key, None)
                del self.running[key]
                self.emit(req, "completed", "simulated_completed", {})
        for _ in range(len(self.queue)):
            req, env, size = self.queue.popleft()
            key = self.scope(env)
            if key in self.running and self.matches(marks.get(key), env):
                self.queue.append((req, env, size))
                continue
            ok, reason = self.edge.check_command(env, self.controller)
            if not ok:
                self.emit(req, "denied", reason, {})
                continue
            self.emit(req, "accepted", reason, {})
            mark = self.edge.observe_authorities().get(key)
            if not self.matches(mark, env):
                self.emit(req, "denied", "authority_lost_before_start", {})
                continue
            self.state[key] = env["payload"]
            self.running[key] = (req, env, mark.device_epoch, self.mono() + .080)
            self.emit(req, "started", "simulated_started", {"action": env["payload"]})
