"""Private 7.1a reference regression cases E01-E09, no hardware or transport."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import threading
import unittest

from reference.edge_fence import EdgeFenceState


BASE = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
CLASSES = ("physical", "digital")
DOMAINS = ("conversation", "gesture", "navigation", "posture")


class Clock:
    def __init__(self):
        self.wall = BASE
        self.mono = 100.0
        self.wall_error = None
        self.mono_error = None
        self.monotonic_samples = []
        self.calls = 0

    def utc(self):
        self.calls += 1
        if self.wall_error is not None:
            raise self.wall_error
        return self.wall

    def monotonic(self):
        self.calls += 1
        if self.mono_error is not None:
            raise self.mono_error
        if self.monotonic_samples:
            return self.monotonic_samples.pop(0)
        return self.mono


def make_edge(execution_class, clock, boot="boot-1"):
    return EdgeFenceState(
        "edge-1", boot, execution_class=execution_class,
        supported_control_domains=DOMAINS,
        monotonic_clock=clock.monotonic, trusted_wall_clock=clock.utc,
    )


def install(execution_class, *, generation=1, seq=1, lease=None,
            ttl=1500, expiry=30, session="s1", domain="conversation",
            controller="ai-1", boot="boot-1"):
    message = {
        "kind": "edge.authority_install", "edge_id": "edge-1",
        "edge_boot_id": boot, "session_id": session, "control_domain": domain,
        "generation": generation, "installation_sequence": seq,
        "lease_id": lease if lease is not None else f"lease-{session}-{domain}-{generation}",
        "controller_id": controller,
        "lease_valid_until": (BASE + timedelta(seconds=expiry)).isoformat(),
        "max_local_ttl_ms": ttl,
    }
    if execution_class == "physical":
        message["device_epoch"] = 7
    return message


def revoke(execution_class, *, generation=2, session="s1", domain="conversation"):
    message = {
        "kind": "edge.authority_revoke", "edge_id": "edge-1", "edge_boot_id": "boot-1",
        "session_id": session, "control_domain": domain,
        "generation": generation, "installation_sequence": 1, "reason": "policy_changed",
    }
    if execution_class == "physical":
        message["device_epoch"] = 7
    return message


def command(*, generation=1, session="s1", domain="conversation",
            controller="ai-1", command_id="cmd-1"):
    return {
        "command_id": command_id, "session_id": session, "control_domain": domain,
        "controller_id": controller, "lease_generation": generation,
        "lease_id": f"lease-{session}-{domain}-{generation}",
        "issued_at": BASE.isoformat(), "payload": {"action": "simulated"},
    }


class TestEdgeAuthorityRetirement(unittest.TestCase):
    def assertCommand(self, edge, expected, **kwargs):
        self.assertEqual(edge.check_command(command(**kwargs), "ai-1"), expected)

    def accepted_install(self, edge, execution_class, **kwargs):
        self.assertEqual(edge.install_authority(install(execution_class, **kwargs)),
                         (True, "accepted"))

    def assertRetired(self, edge, before, reason, session="s1", domain="conversation"):
        self.assertEqual(edge.snapshot(session, domain),
                         replace(before, retirement_reason=reason))

    def test_E01_command_observes_clock_loss_recovery_does_not_restore_generation(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls)
                self.assertCommand(edge, (True, "accepted"))
                before = edge.snapshot("s1", "conversation")
                device = edge.device_snapshot()
                clk.wall = None
                self.assertCommand(edge, (False, "clock_untrusted"), command_id="cmd-2")
                self.assertRetired(edge, before, "clock_untrusted")
                clk.wall = BASE
                self.assertCommand(edge, (False, "clock_untrusted"), command_id="cmd-3")
                self.assertEqual(edge.install_authority(install(cls, seq=2, expiry=31)),
                                 (False, "clock_untrusted"))
                self.assertRetired(edge, before, "clock_untrusted")
                self.assertEqual(edge.device_snapshot(), device)
                # Retiring a mark must preserve its replay history and identity.
                self.assertEqual(edge._seen_commands[("s1", "conversation")], {"cmd-1"})

    def test_E02_matching_update_observes_fault_higher_generation_recovers(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls)
                before = edge.snapshot("s1", "conversation")
                clk.wall_error = RuntimeError("local clock provider error")
                self.assertEqual(edge.install_authority(install(cls, seq=2, expiry=31)),
                                 (False, "clock_untrusted"))
                self.assertRetired(edge, before, "clock_untrusted")
                clk.wall_error = None
                self.assertEqual(edge.install_authority(install(cls, seq=3, expiry=32)),
                                 (False, "clock_untrusted"))
                self.assertCommand(edge, (False, "clock_untrusted"))
                self.assertEqual(edge.install_authority(install(cls, generation=2, seq=2)),
                                 (False, "stale_installation"))
                self.assertEqual(edge.install_authority(
                    install(cls, generation=2, lease=before.lease_id)), (False, "lease_reused"))
                self.accepted_install(edge, cls, generation=2, ttl=2000)
                recovered = edge.snapshot("s1", "conversation")
                self.assertIsNone(recovered.retirement_reason)
                self.assertEqual(recovered.max_local_ttl_ms, 2000)
                self.assertCommand(edge, (True, "accepted"), generation=2)
                self.assertCommand(edge, (False, "stale_generation"), generation=1)

    def test_E02_first_install_fault_does_not_claim_scope(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                clk.wall = None
                self.assertEqual(edge.install_authority(install(cls)), (False, "clock_untrusted"))
                self.assertIsNone(edge.snapshot("s1", "conversation"))
                self.assertIsNone(edge.device_snapshot())
                clk.wall = BASE
                # A never-installed generation is distinct from a retired one.
                self.accepted_install(edge, cls)

    def test_E03_observed_utc_expiry_and_backward_wall_time_do_not_restore(self):
        for cls in CLASSES:
            for observe in ("command", "renewal"):
                with self.subTest(execution_class=cls, observe=observe):
                    clk = Clock()
                    edge = make_edge(cls, clk)
                    self.accepted_install(edge, cls, ttl=60000, expiry=3)
                    before = edge.snapshot("s1", "conversation")
                    clk.wall = BASE + timedelta(seconds=3)
                    clk.mono = 100.1
                    if observe == "command":
                        self.assertCommand(edge, (False, "expired"))
                    else:
                        self.assertEqual(edge.install_authority(install(
                            cls, seq=2, ttl=60000, expiry=4)), (False, "expired"))
                    self.assertRetired(edge, before, "expired")
                    # Expiry is irreversible even when UTC subsequently appears valid.
                    clk.wall -= timedelta(microseconds=1)
                    self.assertCommand(edge, (False, "expired"))
                    self.assertEqual(edge.install_authority(install(
                        cls, seq=2, ttl=60000, expiry=4)), (False, "expired"))
                    self.assertEqual(edge.install_authority(install(
                        cls, generation=2, expiry=5)), (False, "clock_untrusted"))
                    self.assertRetired(edge, before, "expired")
                    clk.wall = BASE + timedelta(seconds=3)
                    self.accepted_install(edge, cls, generation=2, expiry=5)
                    self.assertCommand(edge, (True, "accepted"), generation=2)

    def test_E04_prior_monotonic_deadline_equality_or_crossing_retires_mark(self):
        for cls in CLASSES:
            for observe in ("command", "renewal"):
                for crossing in (False, True):
                    with self.subTest(execution_class=cls, observe=observe, crossing=crossing):
                        clk = Clock()
                        edge = make_edge(cls, clk)
                        self.accepted_install(edge, cls, ttl=1000)
                        before = edge.snapshot("s1", "conversation")
                        self.assertEqual(before.deadline_mono, 101.0)
                        clk.mono = 101.0
                        if crossing:
                            clk.monotonic_samples = [100.9, 101.0]
                        if observe == "command":
                            self.assertCommand(edge, (False, "expired"))
                        else:
                            # Old-authority expiry has precedence over mismatched TTL.
                            self.assertEqual(edge.install_authority(install(
                                cls, seq=2, ttl=2000, expiry=31)), (False, "expired"))
                        self.assertRetired(edge, before, "expired")
                        self.assertEqual(edge.install_authority(install(
                            cls, seq=3, ttl=1000, expiry=32)), (False, "expired"))
                        self.assertCommand(edge, (False, "expired"))

    def test_E03_forward_utc_jump_correction_requires_trusted_recovery(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls)
                old = edge.snapshot("s1", "conversation")
                clk.wall = BASE + timedelta(days=365)
                self.assertCommand(edge, (False, "expired"))
                self.assertRetired(edge, old, "expired")
                clk.wall = BASE
                self.assertEqual(edge.install_authority(install(cls, generation=2)),
                                 (False, "clock_untrusted"))
                self.assertEqual(edge.install_authority(install(cls, domain="gesture")),
                                 (False, "clock_untrusted"))
                self.assertIsNone(edge.snapshot("s1", "gesture"))
                self.assertRetired(edge, old, "expired")
                # The host must establish a new, registered boot and trusted
                # time before installing freshly authorized authority.
                new_edge = make_edge(cls, clk, boot="boot-2")
                self.assertEqual(new_edge.install_authority(install(cls)),
                                 (False, "wrong_edge_epoch"))
                self.accepted_install(new_edge, cls, boot="boot-2", generation=2)
                self.assertCommand(new_edge, (True, "accepted"), generation=2)
                # Alternatively the existing boot can recover if UTC reaches
                # its last valid high-water observation. The old mark stays retired.
                clk.wall = BASE + timedelta(days=365)
                self.accepted_install(edge, cls, generation=2, expiry=365*86400+30)
                self.assertCommand(edge, (False, "stale_generation"))

    def test_E04_deadline_is_anchored_before_utc_sampling(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                clk.monotonic_samples = [100.0, 100.2]
                clk.mono = 100.2
                self.accepted_install(edge, cls, ttl=1000)
                self.assertEqual(edge.snapshot("s1", "conversation").deadline_mono, 101.0)
                clk.monotonic_samples = [100.5, 100.7]
                clk.mono = 100.7
                self.accepted_install(edge, cls, seq=2, ttl=1000, expiry=31)
                self.assertEqual(edge.snapshot("s1", "conversation").deadline_mono, 101.5)
                clk.mono = 101.5
                self.assertCommand(edge, (False, "expired"))

    def test_E04_candidate_already_expired_during_first_sample_has_no_authority(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                clk.monotonic_samples = [100.0, 100.5]
                clk.mono = 100.5
                self.assertEqual(edge.install_authority(install(cls, ttl=500)),
                                 (False, "expired"))
                self.assertIsNone(edge.snapshot("s1", "conversation"))
                self.assertIsNone(edge.device_snapshot())
                self.assertCommand(edge, (False, "no_authority"))

    def test_E04_failed_higher_generation_keeps_observed_old_expiry(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls, ttl=500)
                before = edge.snapshot("s1", "conversation")
                clk.mono = 100.5
                self.assertEqual(edge.install_authority(install(
                    cls, generation=2, expiry=0)), (False, "expired"))
                self.assertRetired(edge, before, "expired")
                self.assertCommand(edge, (False, "expired"))
                self.accepted_install(edge, cls, generation=2, expiry=31)
                self.assertCommand(edge, (True, "accepted"), generation=2)

    def test_E04_insufficient_clock_precision_cannot_extend_deadline(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                clk.mono = 2**53 + 1
                self.assertEqual(edge.install_authority(install(cls)),
                                 (False, "clock_untrusted"))
                # This value is representable, but rounding up a 1.5 s TTL
                # would grant 2 s. The conservative deadline is already reached.
                clk.mono = float(2**53)
                self.assertEqual(edge.install_authority(install(cls)), (False, "expired"))
                self.assertIsNone(edge.snapshot("s1", "conversation"))
                self.assertIsNone(edge.device_snapshot())

    def test_E04_failed_higher_generation_preserves_live_previous_mark(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls)
                self.assertCommand(edge, (True, "accepted"))
                before = edge.snapshot("s1", "conversation")
                device = edge.device_snapshot()
                self.assertEqual(edge.install_authority(install(
                    cls, generation=2, expiry=0)), (False, "expired"))
                self.assertEqual(edge.snapshot("s1", "conversation"), before)
                self.assertEqual(edge.device_snapshot(), device)
                self.assertCommand(edge, (False, "duplicate_command"))
                self.assertCommand(edge, (True, "accepted"), command_id="cmd-2")

    def test_E05_invalid_or_regressing_clock_retires_all_live_scopes(self):
        faults = {
            "utc_none": lambda c: setattr(c, "wall", None),
            "utc_naive": lambda c: setattr(c, "wall", BASE.replace(tzinfo=None)),
            "utc_wrong_type": lambda c: setattr(c, "wall", "not a clock"),
            "utc_error": lambda c: setattr(c, "wall_error", RuntimeError("clock failed")),
            "utc_regression": lambda c: setattr(c, "wall", BASE - timedelta(microseconds=1)),
            "mono_nan": lambda c: setattr(c, "mono", float("nan")),
            "mono_infinity": lambda c: setattr(c, "mono", float("inf")),
            "mono_wrong_type": lambda c: setattr(c, "mono", "100"),
            "mono_bool": lambda c: setattr(c, "mono", True),
            "mono_error": lambda c: setattr(c, "mono_error", RuntimeError("clock failed")),
            "mono_regression": lambda c: setattr(c, "mono", 99.999),
            "mono_regresses_during_sample": lambda c: setattr(c, "monotonic_samples", [100.1, 100.0]),
            "mono_after_nan": lambda c: setattr(c, "monotonic_samples", [100.0, float("nan")]),
        }
        for cls in CLASSES:
            for fault, inject in faults.items():
                with self.subTest(execution_class=cls, fault=fault):
                    clk = Clock()
                    edge = make_edge(cls, clk)
                    other_session = "s2" if cls == "digital" else "s1"
                    self.accepted_install(edge, cls)
                    self.accepted_install(edge, cls, session=other_session, domain="gesture")
                    before = edge.snapshot("s1", "conversation")
                    other = edge.snapshot(other_session, "gesture")
                    device = edge.device_snapshot()
                    inject(clk)
                    self.assertCommand(edge, (False, "clock_untrusted"))
                    self.assertRetired(edge, before, "clock_untrusted")
                    self.assertRetired(edge, other, "clock_untrusted", session=other_session,
                                       domain="gesture")
                    clk.wall, clk.mono = BASE, 100.2
                    clk.wall_error = clk.mono_error = None
                    clk.monotonic_samples.clear()
                    self.assertCommand(edge, (False, "clock_untrusted"))
                    self.assertCommand(edge, (False, "clock_untrusted"),
                                       session=other_session, domain="gesture")
                    self.accepted_install(edge, cls, generation=2)
                    self.assertCommand(edge, (True, "accepted"), generation=2)
                    self.assertCommand(edge, (False, "clock_untrusted"),
                                       session=other_session, domain="gesture")
                    self.assertEqual(edge.device_snapshot(), device)

    def test_E05_recovery_requires_last_good_monotonic_and_utc_high_water(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                clk.mono = 101.0
                clk.wall = BASE + timedelta(seconds=1)
                self.accepted_install(edge, cls)
                clk.wall = None
                self.assertCommand(edge, (False, "clock_untrusted"))
                clk.wall = BASE
                self.assertEqual(edge.install_authority(install(cls, generation=2)),
                                 (False, "clock_untrusted"))
                clk.wall = BASE + timedelta(seconds=1)
                clk.mono = 100.99
                self.assertEqual(edge.install_authority(install(cls, generation=2)),
                                 (False, "clock_untrusted"))
                clk.mono = 101.0
                self.accepted_install(edge, cls, generation=2)

    def test_E06_immutable_ttl_strict_expiry_and_replay_preserved(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls)
                self.assertCommand(edge, (True, "accepted"))
                before = edge.snapshot("s1", "conversation")
                device = edge.device_snapshot()
                self.assertEqual(before.max_local_ttl_ms, 1500)
                clk.mono = 100.25
                for kwargs, reason in (
                    ({"ttl": 2000, "expiry": 31}, "ttl_mismatch"),
                    ({"ttl": 500, "expiry": 31}, "ttl_mismatch"),
                    ({"expiry": 30}, "expiry_not_extended"),
                    ({"expiry": 29}, "expiry_not_extended"),
                ):
                    self.assertEqual(edge.install_authority(install(cls, seq=2, **kwargs)),
                                     (False, reason))
                    self.assertEqual(edge.snapshot("s1", "conversation"), before)
                    self.assertEqual(edge.device_snapshot(), device)
                    self.assertCommand(edge, (False, "duplicate_command"))

                self.accepted_install(edge, cls, seq=4, expiry=31)
                renewed = edge.snapshot("s1", "conversation")
                self.assertEqual(renewed, replace(before, installation_sequence=4,
                                                 lease_valid_until=BASE + timedelta(seconds=31),
                                                 deadline_mono=101.75))
                self.assertEqual(edge.install_authority(install(cls, seq=4, expiry=31)),
                                 (False, "stale_installation"))
                self.assertEqual(edge.install_authority(install(cls, seq=3, expiry=32)),
                                 (False, "stale_installation"))
                self.assertEqual(edge.snapshot("s1", "conversation"), renewed)
                self.assertCommand(edge, (False, "duplicate_command"))
                self.assertCommand(edge, (True, "accepted"), command_id="cmd-2")
                self.accepted_install(edge, cls, generation=2, ttl=2000, expiry=32)
                self.assertEqual(edge.snapshot("s1", "conversation").max_local_ttl_ms, 2000)
                self.assertCommand(edge, (True, "accepted"), generation=2)

    def test_E06_numeric_integral_ttl_wire_shape_and_large_integer_bounded(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                # Existing JSON Schema integer semantics admit integral numbers.
                self.accepted_install(edge, cls, ttl=1500.0)
                self.assertIs(type(edge.snapshot("s1", "conversation").max_local_ttl_ms), int)
                clk.mono = 100.25
                self.accepted_install(edge, cls, seq=2, ttl=1500, expiry=31)
                self.accepted_install(edge, cls, generation=2, ttl=10**400, expiry=3)
                self.assertEqual(edge.snapshot("s1", "conversation").deadline_mono, 103.25)

    def test_E07_ineligible_messages_do_not_sample_or_mutate_live_mark(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls, generation=2)
                before = edge.snapshot("s1", "conversation")
                device = edge.device_snapshot()
                clk.wall = None
                valid = install(cls, generation=2, seq=2, expiry=31)
                attempts = [
                    ({**valid, "extra": True}, "malformed"),
                    ({**valid, "lease_valid_until": "not a timestamp"}, "malformed"),
                    ({**valid, "edge_id": "other"}, "wrong_edge_epoch"),
                    ({**valid, "edge_boot_id": "old-boot"}, "wrong_edge_epoch"),
                    ({**valid, "control_domain": "unknown"}, "domain_unsupported"),
                    ({**valid, "controller_id": "other"}, "lease_mismatch"),
                    ({**valid, "lease_id": "other"}, "lease_mismatch"),
                    ({**valid, "generation": 1}, "stale_generation"),
                    ({**valid, "installation_sequence": 1}, "stale_installation"),
                ]
                if cls == "physical":
                    attempts.extend([
                        ({**valid, "session_id": "s2"}, "device_epoch_conflict"),
                        ({**valid, "device_epoch": 6}, "device_epoch_stale"),
                        ({**valid, "device_epoch": 8}, "device_transfer_pending"),
                    ])
                calls = clk.calls
                for payload, reason in attempts:
                    self.assertEqual(edge.install_authority(payload), (False, reason))
                    self.assertEqual(edge.snapshot("s1", "conversation"), before)
                self.assertEqual(edge.check_command(command(generation=2), "other"),
                                 (False, "controller_mismatch"))
                self.assertCommand(edge, (False, "stale_generation"))
                self.assertEqual(clk.calls, calls)
                self.assertEqual(edge.device_snapshot(), device)
                clk.wall = BASE
                self.assertCommand(edge, (True, "accepted"), generation=2)

    def test_E07_duplicate_command_observes_real_clock_fault_globally(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls)
                self.accepted_install(edge, cls, domain="gesture")
                self.assertCommand(edge, (True, "accepted"))
                self.assertCommand(edge, (False, "duplicate_command"))
                before = edge.snapshot("s1", "conversation")
                other = edge.snapshot("s1", "gesture")
                device = edge.device_snapshot()
                calls = clk.calls
                clk.wall = None
                # Identity-matching duplicates still check local authority.
                self.assertCommand(edge, (False, "clock_untrusted"))
                self.assertGreater(clk.calls, calls)
                self.assertRetired(edge, before, "clock_untrusted")
                self.assertRetired(edge, other, "clock_untrusted", domain="gesture")
                self.assertEqual(edge._seen_commands[("s1", "conversation")], {"cmd-1"})
                self.assertEqual(edge.device_snapshot(), device)
                clk.wall = BASE
                self.assertCommand(edge, (False, "clock_untrusted"), domain="gesture")

    def test_E08_higher_revoke_works_with_fault_and_delayed_renewal_is_stale(self):
        for cls in CLASSES:
            for observed in (False, True):
                with self.subTest(execution_class=cls, observed=observed):
                    clk = Clock()
                    edge = make_edge(cls, clk)
                    self.accepted_install(edge, cls)
                    device = edge.device_snapshot()
                    clk.wall_error = RuntimeError("clock failed")
                    if observed:
                        self.assertCommand(edge, (False, "clock_untrusted"))
                    calls = clk.calls
                    self.assertEqual(edge.install_authority(revoke(cls)), (True, "accepted"))
                    self.assertEqual(clk.calls, calls)
                    tombstone = edge.snapshot("s1", "conversation")
                    self.assertEqual(tombstone.kind, "edge.authority_revoke")
                    self.assertEqual(tombstone.generation, 2)
                    self.assertIsNone(tombstone.retirement_reason)
                    self.assertEqual(edge.install_authority(install(cls, seq=2, expiry=31)),
                                     (False, "stale_generation"))
                    self.assertEqual(edge.install_authority(install(cls, generation=2)),
                                     (False, "revoked"))
                    self.assertEqual(edge.install_authority(install(cls, generation=3)),
                                     (False, "clock_untrusted"))
                    self.assertEqual(edge.snapshot("s1", "conversation"), tombstone)
                    clk.wall_error = None
                    if cls == "physical":
                        self.assertEqual(edge.install_authority(
                            {**install(cls, generation=3), "device_epoch": 8}),
                            (False, "device_transfer_pending"))
                    self.accepted_install(edge, cls, generation=3)
                    self.assertCommand(edge, (True, "accepted"), generation=3)
                    self.assertEqual(edge.device_snapshot(), device)

    def test_E08_concurrent_ordered_revoke_cannot_lose_to_same_generation_update(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                self.accepted_install(edge, cls)
                barrier = threading.Barrier(3)

                def submit(message):
                    barrier.wait(timeout=5)
                    return edge.install_authority(message)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    update = pool.submit(submit, install(cls, seq=2, expiry=31))
                    revocation = pool.submit(submit, revoke(cls))
                    barrier.wait(timeout=5)
                    self.assertEqual(revocation.result(timeout=5), (True, "accepted"))
                    self.assertIn(update.result(timeout=5), ((True, "accepted"),
                                                            (False, "stale_generation")))
                self.assertEqual(edge.snapshot("s1", "conversation").kind, "edge.authority_revoke")
                self.assertCommand(edge, (False, "revoked"))

    def test_E09_scope_expiry_and_global_fault_preserve_earlier_reasons(self):
        for cls in CLASSES:
            with self.subTest(execution_class=cls):
                clk = Clock()
                edge = make_edge(cls, clk)
                other_session = "s2" if cls == "digital" else "s1"
                self.accepted_install(edge, cls, ttl=500)
                self.accepted_install(edge, cls, domain="gesture")
                self.accepted_install(edge, cls, domain="navigation")
                self.accepted_install(edge, cls, session=other_session, domain="posture")
                device = edge.device_snapshot()
                expired = edge.snapshot("s1", "conversation")
                gesture = edge.snapshot("s1", "gesture")
                other = edge.snapshot(other_session, "posture")
                clk.mono = 100.5
                self.assertCommand(edge, (False, "expired"))
                self.assertCommand(edge, (True, "accepted"), domain="gesture")
                self.assertCommand(edge, (True, "accepted"),
                                   session=other_session, domain="posture")
                self.assertEqual(edge.snapshot("s1", "gesture"), gesture)
                self.assertEqual(edge.snapshot(other_session, "posture"), other)
                self.assertEqual(edge.install_authority(revoke(cls, domain="navigation")),
                                 (True, "accepted"))
                tombstone = edge.snapshot("s1", "navigation")
                clk.wall = None
                self.assertCommand(edge, (False, "clock_untrusted"), domain="gesture",
                                   command_id="cmd-2")
                self.assertRetired(edge, expired, "expired")
                self.assertRetired(edge, gesture, "clock_untrusted", domain="gesture")
                self.assertRetired(edge, other, "clock_untrusted", session=other_session,
                                   domain="posture")
                self.assertEqual(edge.snapshot("s1", "navigation"), tombstone)
                self.assertEqual(edge.device_snapshot(), device)


if __name__ == "__main__":
    unittest.main()
