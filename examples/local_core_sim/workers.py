"""Local simulator workers. Launcher-assigned handles are the trust boundary."""
import os
import time
from datetime import timedelta, datetime

from reference.runtime_core import RuntimeCore, CoreDenied
from reference.edge_fence import EdgeFenceState

from .adapter import SimulatedAdapter
from .clock_guard import HostClockGuard
from .transport import Channel, ChannelError

EDGE, SESSION, CONTROLLER = "sim-edge", "sim-session", "sim-controller"
GRANT, ADMIN = "sim-grant", "sim-admin"
DOMAINS = ["conversation", "gesture"]


def provision(core, boot, now):
    core.register_edge(EDGE, boot, DOMAINS, execution_class="physical",
                       acquire_principal_id=ADMIN, simulated_physical_renewal=True)
    core.provision_grant({
        "grant_id": GRANT, "provider_id": ADMIN, "owner_id": "sim-owner",
        "authorized_subject": "sim-twin", "valid_from": (now-timedelta(seconds=1)).isoformat(),
        "valid_until": (now+timedelta(seconds=30)).isoformat(),
        "allowed_presence_modes": ["autonomous"], "allowed_control_domains": DOMAINS,
        "status": "active", "restrictions": {},
    })
    core.create_session(SESSION, "sim-owner", "sim-twin", [GRANT], EDGE)
    core.set_policies(SESSION, {
        "policy_id": "sim-policy", "session_id": SESSION, "version": "1", "status": "active",
        "controller_authorizations": [{"controller_id": CONTROLLER,
            "allowed_presence_modes": ["autonomous"], "allowed_control_domains": DOMAINS}],
        "fallback_autonomous_allowed": False, "human_liveness_timeout_ms": 2000,
    }, {"policy_id": "sim-compliance", "session_id": SESSION, "version": "1",
        "status": "active", "allowed_presence_modes": ["autonomous"],
        "allowed_control_domains": DOMAINS})
    core.prepare_session(SESSION)
    core.activate_session(SESSION, "autonomous")
    core.acquire_device(SESSION, ADMIN)


class CoreLoop:
    def __init__(self, core, authority, control, guard):
        self.core, self.authority, self.control, self.guard = core, authority, control, guard
        self.confirmed = {}
        self.inflight = None
        self.waiting = None
        self.next_maintenance = 0

    def result(self, req, accepted, reason, data=None):
        self.control.send("scenario_result", {"accepted": accepted, "reason": reason,
                                               "data": data or {}}, response_to=req)

    def request(self, frame):
        req = frame["request_id"]
        op, args = frame["payload"]["op"], frame["payload"]["args"]
        if op == "revoke" and args == {}:
            self.core.revoke_session_control(SESSION)
            self.confirmed.clear()
            if self.waiting is not None:
                old_req, old_lease = self.waiting
                self.result(old_req, old_lease is None,
                            "core_revoked_delivery_unconfirmed" if old_lease is None else "superseded_by_revoke")
            self.waiting = (req, None)
            return
        if self.waiting is not None:
            self.result(req, False, "request_in_flight")
            return
        if op == "probe" and args == {}:
            self.result(req, True, "core_ready", {"pid": os.getpid(), "online": self.authority.online})
            return
        if op not in ("issue", "renew") or set(args) != ({"domain"} if op == "issue" else {"domain", "expected_sequence"}):
            self.result(req, False, "invalid_request")
            return
        domain = args["domain"]
        if domain not in DOMAINS or not self.authority.online or self.authority.closed:
            self.result(req, False, "authority_unavailable")
            return
        try:
            if op == "issue":
                if domain in self.confirmed:
                    raise CoreDenied("already_issued")
                lease = self.core.issue_lease(SESSION, CONTROLLER, CONTROLLER, domain, GRANT,
                                             requested_seconds=2, max_local_ttl_ms=1500, renewable=True)
            else:
                prior = self.confirmed.get(domain)
                if prior is None or type(args["expected_sequence"]) is not int or args["expected_sequence"] != prior["installation_sequence"]:
                    raise CoreDenied("unconfirmed_installation")
                lease = self.core.renew_lease(prior["lease_id"], CONTROLLER,
                                             expected_installation_sequence=args["expected_sequence"])
            self.waiting = (req, lease)
        except CoreDenied as exc:
            self.result(req, False, exc.reason)

    def current_install(self, message):
        try:
            slot = self.core.device_slot(EDGE)
            return (slot["state"] == "held" and slot["session_id"] == SESSION
                    and slot["device_epoch"] == message["device_epoch"]
                    and any(all(l[k] == message[k] for k in ("lease_id", "generation",
                        "installation_sequence", "controller_id", "session_id", "control_domain",
                        "edge_boot_id", "device_epoch")) and l["valid_until"] == message["lease_valid_until"]
                        and self.guard.observe() < datetime.fromisoformat(l["valid_until"])
                        for l in self.core.active_leases(SESSION)))
        except (CoreDenied, ValueError):
            return False

    def tick(self):
        now = time.monotonic()
        if now >= self.next_maintenance:
            self.next_maintenance = now + .05
            try:
                self.core.process_lifecycle_deadlines()
            except CoreDenied as exc:
                if exc.reason != "clock_untrusted":
                    raise
                self.authority.close("clock_untrusted")
        # Process local decisions before acknowledging anything from the wire.
        for frame in self.control.pump():
            try:
                self.request(frame)
            except CoreDenied as exc:
                self.result(frame["request_id"], False, exc.reason)
        if self.control.closed:
            return
        pending = dict(self.core.pending_edge_updates(EDGE))
        if self.inflight is not None:
            uid, message = self.inflight
            if pending.get(uid) != message or (message["kind"] == "edge.authority_install"
                                              and not self.current_install(message)):
                self.authority.close("superseded_in_flight")
        for frame in self.authority.pump():
            uid = frame["payload"]["update_id"]
            # Channel validates correlation; recheck current durable outbox and authority.
            current = dict(self.core.pending_edge_updates(EDGE))
            if (self.inflight is None or uid != self.inflight[0]
                    or current.get(uid) != self.inflight[1]
                    or (current[uid]["kind"] == "edge.authority_install" and not self.current_install(current[uid]))):
                self.authority.close("obsolete_ack")
                break
            self.core.acknowledge_edge_update(uid, EDGE)
            message = self.inflight[1]
            self.inflight = None
            if self.waiting and self.waiting[1] is not None:
                req, lease = self.waiting
                if message.get("lease_id") == lease["lease_id"] and message["installation_sequence"] == lease["installation_sequence"]:
                    self.confirmed[lease["control_domain"]] = lease
                    self.result(req, True, "edge_install_confirmed", lease)
                    self.waiting = None
        if self.authority.closed:
            self.confirmed.clear()
            if self.waiting:
                req, lease = self.waiting
                self.result(req, lease is None, "core_revoked_delivery_unconfirmed" if lease is None else "delivery_unconfirmed")
                self.waiting = None
            return
        if self.authority.online and self.inflight is None:
            updates = self.core.pending_edge_updates(EDGE)
            if updates:
                uid, message = min(updates, key=lambda x: (x[1]["kind"] != "edge.authority_revoke", x[0]))
                if message["kind"] == "edge.authority_install" and not self.current_install(message):
                    self.authority.close("obsolete_install")
                    return
                self.authority.send("authority_update", {"update_id": uid, "message": message})
                self.inflight = (uid, message)
            elif self.waiting and self.waiting[1] is None:
                self.result(self.waiting[0], True, "core_revoked_edge_updates_confirmed")
                self.waiting = None


def core_worker(sock, ctl, channel_id, control_id, boot, db, fault, ready):
    guard = HostClockGuard(fault)
    try:
        with RuntimeCore(db, trusted_clock=guard.observe) as core:
            provision(core, boot, guard.observe())
            authority = Channel(sock, channel_id, "core-authority", edge_id=EDGE, edge_boot_id=boot)
            control = Channel(ctl, control_id, "core-control")
            ready.set()
            loop = CoreLoop(core, authority, control, guard)
            while not control.closed:
                try:
                    loop.tick()
                except ChannelError:
                    if control.closed:
                        break
                    if not authority.closed:
                        raise
                time.sleep(.005)
    finally:
        sock.close()
        ctl.close()


def edge_worker(sock, ctl, channel_id, control_id, boot, fault):
    guard = HostClockGuard(fault)
    edge = EdgeFenceState(EDGE, boot, supported_control_domains=DOMAINS,
                         execution_class="physical", trusted_wall_clock=guard.observe)
    authority = Channel(sock, channel_id, "edge-authority", edge_id=EDGE, edge_boot_id=boot)
    control = Channel(ctl, control_id, "edge-control")

    def emit(req, outcome, reason, data):
        if not control.closed:
            control.send("command_result", {"outcome": outcome, "reason": reason, "data": data}, response_to=req)

    adapter = SimulatedAdapter(edge, CONTROLLER, emit)
    try:
        while not control.closed:
            for frame in authority.pump():
                p = frame["payload"]
                ok, reason = edge.install_authority(p["message"])
                authority.send("authority_result", {"update_id": p["update_id"], "accepted": ok,
                                                     "reason": reason}, response_to=frame["request_id"])
            for frame in control.pump():
                adapter.submit(frame["request_id"], frame["payload"]["envelope"])
            if control.closed:
                break
            adapter.tick()
            time.sleep(.005)
    except ChannelError:
        if not (authority.closed or control.closed):
            raise
    finally:
        authority.close()
        control.close()
