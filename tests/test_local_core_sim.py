import threading
import unittest
from datetime import timedelta

from examples.local_core_sim.adapter import SimulatedAdapter
from examples.local_core_sim.clock_guard import HostClockGuard
from examples.local_core_sim.simulator import run_demo, LocalSimulation
from test_edge_authority_retirement import Clock, make_edge, install, revoke, command


class TestClockGuard(unittest.TestCase):
    def test_step_is_sticky(self):
        for delta in (-.001, .5):
            with self.subTest(delta=delta):
                clk, fault = Clock(), threading.Event()
                guard = HostClockGuard(fault, clk.utc, clk.monotonic)
                guard.observe()
                clk.mono += .05
                clk.wall += timedelta(seconds=delta)
                with self.assertRaisesRegex(ValueError, "^clock_untrusted$"):
                    guard.observe()
                self.assertTrue(fault.is_set())
                clk.wall += timedelta(seconds=1)
                with self.assertRaisesRegex(ValueError, "^clock_untrusted$"):
                    guard.observe()
                self.assertTrue(fault.is_set())

    def test_normal_progress_and_external_fault(self):
        clk, fault = Clock(), threading.Event()
        guard = HostClockGuard(fault, clk.utc, clk.monotonic)
        self.assertEqual(guard.observe(), clk.wall)
        clk.mono += .05
        clk.wall += timedelta(seconds=.05)
        self.assertEqual(guard.observe(), clk.wall)
        fault.set()
        with self.assertRaises(ValueError):
            guard.observe()

    def test_uncertain_sample(self):
        clk, fault = Clock(), threading.Event()
        clk.monotonic_samples = [100, 100.021]
        with self.assertRaises(ValueError):
            HostClockGuard(fault, clk.utc, clk.monotonic).observe()
        self.assertTrue(fault.is_set())


class TestObservationAndAdapter(unittest.TestCase):
    def setUp(self):
        self.clk = Clock()
        self.edge = make_edge("physical", self.clk)
        self.assertEqual(self.edge.install_authority(install("physical")), (True, "accepted"))
        self.events = []
        self.adapter = SimulatedAdapter(self.edge, "ai-1",
            lambda req, outcome, reason, data: self.events.append((req, outcome, reason)), mono=self.clk.monotonic)

    def envelope(self, cmd="cmd-1"):
        return {**command(command_id=cmd), "payload": {"say": "hello"}}

    def test_observe_retirement_no_command_consumption(self):
        device = self.edge.device_snapshot()
        self.assertIsNone(self.edge.observe_authorities()[("s1", "conversation")].retirement_reason)
        self.assertEqual(self.edge.check_command(self.envelope(), "ai-1"), (True, "accepted"))
        self.clk.mono += 2
        self.assertEqual(self.edge.observe_authorities()[("s1", "conversation")].retirement_reason, "expired")
        self.assertEqual(self.edge.device_snapshot(), device)
        self.assertEqual(self.edge.install_authority(install("physical", seq=2, expiry=31)), (False, "expired"))

    def test_observe_global_clock_fault(self):
        self.assertEqual(self.edge.install_authority(install("physical", domain="gesture")), (True, "accepted"))
        previous_wall = self.clk.wall
        self.clk.wall = None
        self.assertEqual({m.retirement_reason for m in self.edge.observe_authorities().values()}, {"clock_untrusted"})
        self.clk.wall = previous_wall
        self.assertEqual({m.retirement_reason for m in self.edge.observe_authorities().values()}, {"clock_untrusted"})

    def test_revocation_interrupts_running_and_denies_queued(self):
        self.adapter.submit(1, self.envelope())
        self.adapter.submit(2, self.envelope("cmd-2"))
        self.adapter.tick()
        self.assertIn((1, "started", "simulated_started"), self.events)
        self.assertEqual(self.edge.install_authority(revoke("physical")), (True, "accepted"))
        self.adapter.tick()
        self.assertIn((1, "stop_requested", "authority_lost"), self.events)
        self.assertIn((1, "interrupted", "simulated_stopped"), self.events)
        self.assertIn((2, "denied", "revoked"), self.events)
        self.assertFalse(self.adapter.running)
        self.assertFalse(self.adapter.queue)
        self.assertFalse(self.adapter.state)

    def test_renewal_preserves_running_and_deduplication(self):
        self.adapter.submit(1, self.envelope())
        self.adapter.tick()
        self.assertEqual(self.edge.install_authority(install("physical", seq=2, expiry=31)), (True, "accepted"))
        self.adapter.submit(2, self.envelope())
        self.clk.mono += .1
        self.adapter.tick()
        self.assertIn((1, "completed", "simulated_completed"), self.events)
        self.assertIn((2, "denied", "duplicate_command"), self.events)

    def test_queue_bound_and_principal(self):
        for n in range(5):
            self.adapter.submit(n, self.envelope(str(n)))
        self.assertEqual(len(self.adapter.queue), 4)
        self.assertIn((4, "denied", "adapter_queue_full"), self.events)
        self.adapter.submit(5, {**self.envelope(), "controller_id": "wrong"})
        self.assertIn((5, "denied", "controller_mismatch"), self.events)

    def test_expiry_without_command_interrupts(self):
        self.adapter.submit(1, self.envelope())
        self.adapter.tick()
        self.clk.mono += 2
        self.adapter.tick()
        self.assertIn((1, "interrupted", "simulated_stopped"), self.events)


class TestLocalSimulation(unittest.TestCase):
    def test_happy_path(self):
        result = run_demo()
        self.assertEqual(len(set(result["worker_pids"])), 2)
        for domain in ("conversation", "gesture"):
            leases = [s[domain] for s in result["history"]]
            self.assertEqual([l["installation_sequence"] for l in leases], [1, 2, 3, 4])
            for key in ("lease_id", "generation", "device_epoch", "edge_boot_id"):
                self.assertEqual(len({l[key] for l in leases}), 1)
        self.assertEqual(len(result["actions"]), 6)
        for action in result["actions"]:
            self.assertEqual([p["outcome"] for p in action], ["queued", "accepted", "started", "completed"])
        self.assertEqual(result["revocation"]["reason"], "core_revoked_edge_updates_confirmed")
        self.assertEqual(result["after_revoke"][-1]["reason"], "revoked")

    def test_renew_before_install_is_denied(self):
        with LocalSimulation() as sim:
            result = sim.request("renew", {"domain": "conversation", "expected_sequence": 1})
            self.assertFalse(result["accepted"])
            self.assertEqual(result["reason"], "unconfirmed_installation")

    def test_clock_fault_in_running_simulation(self):
        with LocalSimulation() as sim:
            lease = sim.request("issue", {"domain": "conversation"})["data"]
            sim.fault.set()
            result = sim.request("renew", {"domain": "conversation", "expected_sequence": 1})
            self.assertFalse(result["accepted"])
            # Maintenance may already have closed the authority channel.
            self.assertIn(result["reason"], ("clock_untrusted", "authority_unavailable"))
            for _ in range(2):
                response = sim.command(lease)[-1]
                self.assertEqual(response["outcome"], "denied")
                # A Core clock-fault revocation can arrive before the check.
                self.assertIn(response["reason"], ("clock_untrusted", "revoked"))
                self.assertTrue(sim.fault.is_set())
            retry = sim.request("renew", {"domain": "conversation", "expected_sequence": 1})
            self.assertFalse(retry["accepted"])
            self.assertIn(retry["reason"], ("clock_untrusted", "authority_unavailable"))


class TestOutboxOrdering(unittest.TestCase):
    def test_pending_revoke_is_selected_before_install(self):
        # The transport permits only one in-flight update. Priority therefore
        # applies at the Core outbox selection boundary, not by preemption.
        from unittest.mock import Mock
        from examples.local_core_sim.workers import CoreLoop
        core, authority, control, guard = (Mock() for _ in range(4))
        authority.online, authority.closed, control.closed = True, False, False
        authority.pump.return_value = []
        control.pump.return_value = []
        install_message = {"kind": "edge.authority_install"}
        revoke_message = {"kind": "edge.authority_revoke"}
        core.pending_edge_updates.return_value = [(1, install_message), (2, revoke_message)]
        loop = CoreLoop(core, authority, control, guard)
        loop.tick()
        authority.send.assert_called_once_with("authority_update", {"update_id": 2, "message": revoke_message})
        core.acknowledge_edge_update.assert_not_called()

    def test_obsolete_positive_result_is_not_acknowledged(self):
        from unittest.mock import Mock
        from examples.local_core_sim.workers import CoreLoop
        core, authority, control, guard = (Mock() for _ in range(4))
        authority.online, authority.closed, control.closed = True, False, False
        control.pump.return_value = []
        # The outbox entry disappears after the initial pending read.
        message = {"kind": "edge.authority_revoke"}
        core.pending_edge_updates.side_effect = [[(1, message)], [], []]
        authority.pump.return_value = [{"payload": {"update_id": 1, "accepted": True}}]
        authority.close.side_effect = lambda _: setattr(authority, "closed", True)
        loop = CoreLoop(core, authority, control, guard)
        loop.inflight = (1, message)
        loop.tick()
        authority.close.assert_called_once_with("obsolete_ack")
        core.acknowledge_edge_update.assert_not_called()

    def test_local_revoke_can_supersede_pending_issuance(self):
        from unittest.mock import Mock
        from examples.local_core_sim.workers import CoreLoop, SESSION
        core, authority, control, guard = (Mock() for _ in range(4))
        loop = CoreLoop(core, authority, control, guard)
        loop.waiting = (1, {"lease_id": "pending"})
        loop.request({"request_id": 2, "payload": {"op": "revoke", "args": {}}})
        core.revoke_session_control.assert_called_once_with(SESSION)
        control.send.assert_called_once_with("scenario_result", {
            "accepted": False, "reason": "superseded_by_revoke", "data": {}}, response_to=1)
        self.assertEqual(loop.waiting, (2, None))
