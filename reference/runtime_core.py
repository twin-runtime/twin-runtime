"""Minimal, durable Twin Runtime Core reference for a simulated integration.

NOT production security: this module has NO authenticated transport, KYC, legal
consent verification, trusted external policy engine, cryptographic audit, live
human-presence proof, or hardware safety. Provisioning and controller identities
MUST be supplied by a trusted host. SQLite is a single-host reference store.

Core validates technical Grant/Policy/Session scopes, acquires physical-device
slots, issues one Control Lease per Session/Domain, advances durable generations,
enqueues Edge authority updates, and emits audit events in the same transaction.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from typing import Callable, Iterator
from uuid import uuid4

from jsonschema import Draft202012Validator

from .schema_validation import required_format_checker
from .core_ownership import CoreOwnership, OwnershipError, canonical_database

_SCHEMA_DIR = Path(__file__).resolve().parents[1] / "spec" / "v0.1"
# Conservative reference policy, not normative clock synchronization or an SLA.
_MAX_CLOCK_SKEW_SECONDS = 1.0
_MAX_CLOCK_DRIFT_RATE = 0.0005  # 500 ppm of elapsed monotonic time
_MAX_UNVERIFIED_STARTUP_GAP_SECONDS = 24 * 60 * 60
_MAX_GENERATION = 2**53 - 1
_VALIDATORS = {
    kind: Draft202012Validator(json.loads((_SCHEMA_DIR / f"{kind}.schema.json").read_text()),
                                 format_checker=required_format_checker())
    for kind in ("session", "representation-grant", "session-policy",
                 "compliance-policy", "control-lease", "runtime-event", "device-event")
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("Naive timestamp not permitted")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))



def _valid_audit_identifier(value: object) -> bool:
    # Trusted host supplies a stable, non-secret identifier, never a credential.
    return (isinstance(value, str) and 1 <= len(value) <= 128 and value.isascii()
            and all(ch.isalnum() or ch in "-_.:@/" for ch in value))


class CoreDenied(ValueError):
    """Stable machine-readable denial reason (not a production HTTP API)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _validate(kind: str, value: dict) -> None:
    if not isinstance(value, dict) or not _VALIDATORS[kind].is_valid(value):
        raise CoreDenied("malformed_" + kind.replace("-", "_"))


class RuntimeCore:
    """Single-node SQLite reference Core with transactional fencing and audit.

    `db_path` MUST point to a persistent file. No `:memory:` database because
    a reboot must never reset authority generation. Both Core clocks are trusted
    test/host inputs; Edge separately checks its installed authority using a
    monotonic clock. Device acquisition is a reference acquire-only subset;
    terminal Session end records a durable transfer intent without confirming
    physical release. Restart conservatively quarantines retained physical
    authority; authenticated reconciliation remains deferred.
    """

    def __init__(self, db_path: str | Path, *, trusted_clock: Callable[[], datetime] = _utc_now,
                 transfer_timeout_seconds: int = 30, slot_hold_timeout_seconds: int = 60,
                 trusted_monotonic_clock: Callable[[], float] = time.monotonic,
                 trusted_startup_clock: Callable[[], datetime] | None = None):
        if type(transfer_timeout_seconds) is not int or not 1 <= transfer_timeout_seconds <= 3600:
            raise CoreDenied("invalid_transfer_timeout")
        if type(slot_hold_timeout_seconds) is not int or not 1 <= slot_hold_timeout_seconds <= 3600:
            raise CoreDenied("invalid_slot_hold_timeout")
        self._slot_hold_timeout_seconds = slot_hold_timeout_seconds
        self._operation_now: datetime | None = None
        self._transfer_timeout_seconds = transfer_timeout_seconds
        self._operation_lock = threading.RLock()
        # Trusted host must explicitly enroll each simulated physical boot.
        # Enrollment is local to this Core instance and is never persisted.
        self._simulated_physical_boots: dict[str, str] = {}
        self._clock = trusted_clock
        self._monotonic_clock = trusted_monotonic_clock
        # Optional independently verified UTC source from the trusted local
        # host, used only for a large gap since the persisted watermark.
        self._startup_clock = trusted_startup_clock
        self._last_clock_sample: tuple[datetime, float, float] | None = None
        self._operation_clock_sample: tuple[datetime, float, float] | None = None
        try:
            database = canonical_database(db_path)
            self.db_path = str(database)
            self._ownership = CoreOwnership(database)
        except OwnershipError as error:
            raise CoreDenied(error.reason) from error
        try:
            self._initialize_store()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> RuntimeCore:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        """Release ownership only after the current transaction has stopped."""
        with self._operation_lock:
            try:
                self._ownership.close()
            except OwnershipError as error:
                raise CoreDenied(error.reason) from error

    def _initialize_store(self) -> None:
        with self._transaction(check_clock=False) as db:
            # Check before any DDL: old or incomplete stores must not silently
            # gain empty device state while retaining previously issued Leases.
            existing_tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            migrate_slots = False
            if existing_tables:
                required_device_schema = {
                    "edges": {"execution_class", "acquire_principal_id"},
                    "device_slots": {"edge_id", "state", "session_id", "device_epoch", "reason", "updated_at"},
                    "device_events": {"edge_id", "device_sequence", "record"},
                }
                for table, columns in required_device_schema.items():
                    actual = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                    if not columns.issubset(actual):
                        raise CoreDenied("database_upgrade_required")
                slot_columns = {row[1] for row in db.execute("PRAGMA table_info(device_slots)")}
                lifecycle_columns = {"transfer_deadline", "fence_boot_id", "fence_correlation_id"}
                old_columns = required_device_schema["device_slots"]
                if "device_slots_pre_lifecycle" in existing_tables:
                    raise CoreDenied("database_upgrade_required")
                if slot_columns == old_columns:
                    # Preserve every old slot/epoch in the same transaction; no reset.
                    db.execute("ALTER TABLE device_slots RENAME TO device_slots_pre_lifecycle")
                    migrate_slots = True
                elif not lifecycle_columns.issubset(slot_columns):
                    raise CoreDenied("database_upgrade_required")
            schema_sql = """
                CREATE TABLE IF NOT EXISTS edges (
                    edge_id TEXT PRIMARY KEY, boot_id TEXT NOT NULL, domains TEXT NOT NULL,
                    execution_class TEXT NOT NULL DEFAULT 'physical',
                    acquire_principal_id TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS edge_boot_history (
                    edge_id TEXT NOT NULL, boot_id TEXT NOT NULL,
                    PRIMARY KEY(edge_id,boot_id)
                );
                CREATE TABLE IF NOT EXISTS grants (
                    grant_id TEXT PRIMARY KEY, record TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    representation_subject_id TEXT NOT NULL, edge_id TEXT NOT NULL,
                    grant_ids TEXT NOT NULL, status TEXT NOT NULL,
                    presence_mode TEXT, operational_state TEXT NOT NULL,
                    policy_id TEXT, policy_version TEXT, compliance_id TEXT,
                    compliance_version TEXT, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_end_principals (
                    session_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL CHECK(length(principal_id)>0)
                );
                CREATE TABLE IF NOT EXISTS device_operation_principals (
                    edge_id TEXT NOT NULL,
                    operation TEXT NOT NULL CHECK(operation IN ('release','admin_revoke')),
                    principal_id TEXT NOT NULL CHECK(length(principal_id) BETWEEN 1 AND 128),
                    PRIMARY KEY(edge_id,operation)
                );
                CREATE TABLE IF NOT EXISTS device_hold_deadlines (
                    edge_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    device_epoch INTEGER NOT NULL, deadline TEXT NOT NULL,
                    correlation_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runtime_clock (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    last_seen TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS policies (
                    kind TEXT NOT NULL, policy_id TEXT NOT NULL, version TEXT NOT NULL,
                    record TEXT NOT NULL, PRIMARY KEY(kind, policy_id, version)
                );
                CREATE TABLE IF NOT EXISTS lease_generations (
                    session_id TEXT NOT NULL, control_domain TEXT NOT NULL,
                    current_generation INTEGER NOT NULL,
                    PRIMARY KEY(session_id,control_domain)
                );
                CREATE TABLE IF NOT EXISTS leases (
                    lease_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    control_domain TEXT NOT NULL, record TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS leases_scope ON leases(session_id,control_domain);
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    session_sequence INTEGER NOT NULL, record TEXT NOT NULL,
                    UNIQUE(session_id,session_sequence)
                );
                CREATE TABLE IF NOT EXISTS edge_outbox (
                    update_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    edge_id TEXT NOT NULL, payload TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS device_slots (
                    edge_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL CHECK(state IN ('free','held','transferring','quarantined')),
                    session_id TEXT,
                    device_epoch INTEGER NOT NULL CHECK(device_epoch>=0),
                    reason TEXT, updated_at TEXT NOT NULL,
                    transfer_deadline TEXT, fence_boot_id TEXT, fence_correlation_id TEXT,
                    CHECK(state!='transferring' OR (
                        session_id IS NOT NULL AND transfer_deadline IS NOT NULL
                        AND fence_boot_id IS NOT NULL AND fence_correlation_id IS NOT NULL
                    ))
                );
                CREATE TABLE IF NOT EXISTS device_events (
                    edge_id TEXT NOT NULL, device_sequence INTEGER NOT NULL,
                    record TEXT NOT NULL, PRIMARY KEY(edge_id,device_sequence)
                );
            """
            # executescript commits an existing transaction before executing;
            # individual statements retain the initialization lock throughout.
            for statement in schema_sql.split(";"):
                if statement.strip():
                    db.execute(statement)
            if migrate_slots:
                db.execute("""INSERT INTO device_slots(edge_id,state,session_id,device_epoch,reason,updated_at)
                              SELECT edge_id,state,session_id,device_epoch,reason,updated_at
                              FROM device_slots_pre_lifecycle""")
                db.execute("DROP TABLE device_slots_pre_lifecycle")
            # A column-only migration can leave the old state CHECK in place.
            # Compare with the exact reference definition before issuing authority.
            expected_slot_sql = next(
                statement.strip().replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE", 1)
                for statement in schema_sql.split(";")
                if statement.strip().startswith("CREATE TABLE IF NOT EXISTS device_slots (")
            )
            actual_slot_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='device_slots'"
            ).fetchone()
            if actual_slot_sql is None or " ".join(actual_slot_sql[0].split()) != " ".join(expected_slot_sql.split()):
                raise CoreDenied("database_upgrade_required")
            db.execute("""CREATE TRIGGER IF NOT EXISTS session_ended_terminal
                BEFORE UPDATE ON sessions
                WHEN OLD.status='ended' AND (NEW.status IS NOT 'ended' OR NEW.presence_mode IS NOT NULL)
                BEGIN SELECT RAISE(ABORT, 'session_ended'); END""")
            # The first observation upgrades a legacy store. All retained
            # non-free slots are still quarantined before accepting new work.
            self._observe_clock(db)
            self._validate_startup_authority(db)
            self._retire_restarted_renewals(db)
            self._quarantine_retained_authority(db)
            db.execute("DELETE FROM device_hold_deadlines")

    @staticmethod
    def _opt_in_record(lease: dict) -> bool:
        """Classify both persisted markers together; never reinterpret corruption as legacy."""
        has_window = "renewal_window_ms" in lease
        has_time = "last_authorized_at" in lease
        if has_window != has_time:
            raise CoreDenied("lease_record_invalid")
        if not has_window:
            return False
        if not _VALIDATORS["control-lease"].is_valid(lease):
            raise CoreDenied("lease_record_invalid")
        window, sequence, generation, ttl = (
            lease["renewal_window_ms"], lease["installation_sequence"],
            lease["generation"], lease["max_local_ttl_ms"])
        if (any(type(x) is not int for x in (window, sequence, generation, ttl))
                or not 1 <= window <= min(ttl, 60000)
                or not 1 <= sequence <= _MAX_GENERATION
                or not 1 <= generation <= _MAX_GENERATION
                or ("device_epoch" in lease and
                    (type(lease["device_epoch"]) is not int
                     or not 1 <= lease["device_epoch"] <= _MAX_GENERATION))):
            raise CoreDenied("lease_record_invalid")
        try:
            issued, authorized, until = (_dt(lease[key]) for key in
                                          ("issued_at", "last_authorized_at", "valid_until"))
            if not (issued <= authorized < until <= authorized + timedelta(milliseconds=window)):
                raise ValueError("invalid renewal window")
            if sequence == 1 and issued != authorized:
                raise ValueError("invalid initial authorization")
        except (ValueError, TypeError, OverflowError, KeyError) as error:
            raise CoreDenied("lease_record_invalid") from error
        return True

    def _validate_startup_authority(self, db: sqlite3.Connection) -> None:
        active = {}
        for row in db.execute("SELECT * FROM leases").fetchall():
            try:
                lease = json.loads(row["record"])
                if not isinstance(lease, dict):
                    raise ValueError("invalid record")
                opted = self._opt_in_record(lease)
                if opted and (lease["session_id"] != row["session_id"]
                              or lease["control_domain"] != row["control_domain"]
                              or lease["lease_id"] != row["lease_id"]):
                    raise CoreDenied("lease_record_invalid")
                if lease["status"] == "active":
                    key = (row["session_id"], row["control_domain"])
                    if key in active:
                        raise CoreDenied("lease_record_invalid")
                    active[key] = lease
            except (ValueError, TypeError, KeyError) as error:
                raise CoreDenied("lease_record_invalid") from error
        for key, lease in active.items():
            counter = db.execute("SELECT current_generation FROM lease_generations "
                                 "WHERE session_id=? AND control_domain=?", key).fetchone()
            generation = lease.get("generation")
            if (counter is None or type(counter[0]) is not int
                    or type(generation) is not int
                    or not 1 <= generation <= _MAX_GENERATION
                    or counter[0] != generation):
                raise CoreDenied("lease_record_invalid")
            if counter[0] >= _MAX_GENERATION:
                raise CoreDenied("generation_exhausted")
        for row in db.execute("SELECT * FROM lease_generations").fetchall():
            if type(row["current_generation"]) is not int or not 1 <= row["current_generation"] <= _MAX_GENERATION:
                raise CoreDenied("lease_record_invalid")

    def _retire_restarted_renewals(self, db: sqlite3.Connection) -> None:
        for row in db.execute("SELECT record FROM leases").fetchall():
            lease = json.loads(row["record"])
            if lease["status"] != "active" or not self._opt_in_record(lease):
                continue
            edge = self._need(db.execute("SELECT * FROM edges WHERE edge_id=?",
                                         (lease["edge_id"],)).fetchone(), "edge")
            slot = self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?",
                                         (lease["edge_id"],)).fetchone(), "device_slot")
            session = self._session(db, lease["session_id"])
            if (session["edge_id"] != lease["edge_id"] or edge["boot_id"] != lease["edge_boot_id"]
                    or not self._renewal_slot_matches(edge, slot, lease["session_id"],
                                                      lease.get("device_epoch"))):
                raise CoreDenied("lease_record_invalid")
            self._revoke_lease(db, lease, "core_restarted", "operation_" + uuid4().hex)

    def _quarantine_retained_authority(self, db: sqlite3.Connection) -> None:
        # No persisted physical holder is verified merely by opening its database.
        # Do not deliver retained authority installations after restart.
        slots = db.execute("SELECT * FROM device_slots WHERE state!='free'").fetchall()
        for slot in slots:
            edge_id = slot["edge_id"]
            corr = "operation_" + uuid4().hex
            self._need(db.execute("SELECT * FROM edges WHERE edge_id=?", (edge_id,)).fetchone(), "edge")
            for row in db.execute("SELECT update_id,payload FROM edge_outbox WHERE edge_id=? AND acknowledged=0",
                                  (edge_id,)).fetchall():
                if json.loads(row["payload"])["kind"] == "edge.authority_install":
                    db.execute("UPDATE edge_outbox SET acknowledged=1 WHERE update_id=?", (row["update_id"],))
            if slot["state"] != "quarantined":
                db.execute("UPDATE device_slots SET state='quarantined',reason=?,updated_at=? WHERE edge_id=?",
                           ("core_restarted", _stamp(self._now()), edge_id))
                self._device_audit(db, edge_id, "quarantined", "core_restarted", corr,
                                   session_id=slot["session_id"])
            for session in db.execute("SELECT * FROM sessions WHERE edge_id=?", (edge_id,)).fetchall():
                self._suspend(db, session, "core_restarted", corr)

    @contextmanager
    def _transaction(self, *, check_clock: bool = True, maintain_held: bool = False,
                     allow_clock_fault: bool = False) -> Iterator[sqlite3.Connection]:
        with self._operation_lock:
            try:
                self._ownership.require()
            except OwnershipError as error:
                raise CoreDenied(error.reason) from error
            db = sqlite3.connect(self.db_path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                db.execute("BEGIN IMMEDIATE")
                if check_clock:
                    clock_ok = self._observe_clock(db)
                    if clock_ok and maintain_held:
                        self._maintain_held_slots(db)
                    # Persist safety maintenance before the requested operation.
                    # Both ownership and operation locks span this commit boundary;
                    # a multi-writer design must not reuse it without serialization.
                    self._commit_clock_sample(db)
                    if not clock_ok and not allow_clock_fault:
                        raise CoreDenied("clock_untrusted")
                    db.execute("BEGIN IMMEDIATE")
                yield db
                self._commit_clock_sample(db)
            except BaseException:
                db.rollback()
                raise
            finally:
                self._operation_now = None
                self._operation_clock_sample = None
                db.close()

    def _commit_clock_sample(self, db: sqlite3.Connection) -> None:
        db.commit()
        sample = self._operation_clock_sample
        if sample is not None:
            self._last_clock_sample = sample
            self._operation_clock_sample = None

    def _observe_clock(self, db: sqlite3.Connection) -> bool:
        """Pin one UTC observation; reject regression or excessive in-process skew."""
        row = db.execute("SELECT last_seen FROM runtime_clock WHERE singleton=1").fetchone()
        previous = _dt(row["last_seen"]) if row is not None else None
        try:
            mono = self._monotonic_clock()
            if type(mono) not in (int, float) or not math.isfinite(mono):
                raise ValueError("untrusted monotonic clock")
            value = self._clock()
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError("untrusted clock")
            observed = value.astimezone(timezone.utc)
            # Reject values that cannot represent a finite configured deadline.
            observed + timedelta(seconds=3600)
            debt = 0.0
            if self._last_clock_sample is not None:
                last_wall, last_mono, last_debt = self._last_clock_sample
                elapsed = mono - last_mono
                if not math.isfinite(elapsed) or elapsed < 0:
                    raise ValueError("regressed or invalid monotonic clock")
                skew = (observed - last_wall).total_seconds() - elapsed
                allowance = elapsed * _MAX_CLOCK_DRIFT_RATE
                # Bound both an individual jump and accumulated signed skew.
                # Time permits bounded clock drift, not unlimited per-call jitter.
                # Opposite-sign drift may cancel; unused allowance is not banked.
                if not math.isfinite(skew) or abs(skew) > _MAX_CLOCK_SKEW_SECONDS + allowance:
                    raise ValueError("clock divergence")
                balance = last_debt + skew
                debt = math.copysign(max(0.0, abs(balance) - allowance), balance)
                if abs(debt) > _MAX_CLOCK_SKEW_SECONDS:
                    raise ValueError("accumulated clock divergence")
            elif previous is not None and (
                    (observed - previous).total_seconds() > _MAX_UNVERIFIED_STARTUP_GAP_SECONDS):
                # Elapsed monotonic time across boots is not known. Refuse a
                # large startup gap unless an independently verified trusted
                # host UTC source corroborates this sample. A large legitimate
                # downtime and a bad clock cannot otherwise be distinguished.
                verified = self._startup_clock() if self._startup_clock is not None else None
                if not isinstance(verified, datetime) or verified.utcoffset() is None:
                    raise ValueError("startup clock unverified")
                if abs((observed - verified.astimezone(timezone.utc)).total_seconds()) > _MAX_CLOCK_SKEW_SECONDS:
                    raise ValueError("startup clock divergence")
        except Exception:
            observed = None
        if observed is None or (previous is not None and observed < previous):
            if previous is None:
                # No trusted timestamp exists for a safe, attributable transition.
                raise CoreDenied("clock_untrusted")
            self._operation_now = previous
            self._quarantine_clock_fault(db)
            return False
        self._operation_now = observed
        self._operation_clock_sample = (observed, mono, debt)
        db.execute("INSERT INTO runtime_clock(singleton,last_seen) VALUES(1,?) "
                   "ON CONFLICT(singleton) DO UPDATE SET last_seen=excluded.last_seen", (_stamp(observed),))
        return True

    def _quarantine_clock_fault(self, db: sqlite3.Connection) -> None:
        # Event times use the last trusted observation, not the rejected clock.
        reason = "clock_untrusted"
        corr = "operation_" + uuid4().hex
        for slot in db.execute("SELECT * FROM device_slots WHERE state IN ('held','transferring') ORDER BY edge_id").fetchall():
            db.execute("UPDATE device_slots SET state='quarantined',reason=?,updated_at=? WHERE edge_id=?",
                       (reason, _stamp(self._now()), slot["edge_id"]))
            self._device_audit(db, slot["edge_id"], "quarantined", reason, corr,
                               session_id=slot["session_id"], prior_session_id=slot["session_id"],
                               actor_class="core_clock", operation="clock_fault")
            if slot["session_id"] is not None:
                self._audit(db, slot["session_id"], "device.clock_quarantined", corr,
                            data={"reason": reason, "timestamp_source": "last_trusted_watermark"})
        db.execute("DELETE FROM device_hold_deadlines")
        for session in db.execute("SELECT * FROM sessions").fetchall():
            self._suspend(db, session, reason, corr)
            self._discard_session_installs(db, session)
        # Also retire orphaned queued installs; no new authority on a clock fault.
        for row in db.execute("SELECT update_id,payload FROM edge_outbox WHERE acknowledged=0").fetchall():
            if json.loads(row["payload"])["kind"] == "edge.authority_install":
                db.execute("UPDATE edge_outbox SET acknowledged=1 WHERE update_id=?", (row["update_id"],))

    def _now(self) -> datetime:
        if self._operation_now is None:
            raise CoreDenied("clock_untrusted")
        return self._operation_now

    @staticmethod
    def _need(row: sqlite3.Row | None, kind: str) -> sqlite3.Row:
        if row is None:
            raise CoreDenied("unknown_" + kind)
        return row

    @staticmethod
    def _session(db: sqlite3.Connection, sid: str) -> sqlite3.Row:
        return RuntimeCore._need(db.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone(), "session")

    @staticmethod
    def _policy(db: sqlite3.Connection, kind: str, pid: str | None, version: str | None) -> dict:
        if not pid or not version:
            raise CoreDenied("missing_" + kind)
        row = db.execute("SELECT record FROM policies WHERE kind=? AND policy_id=? AND version=?",
                         (kind, pid, version)).fetchone()
        if not row:
            raise CoreDenied("missing_" + kind)
        record = json.loads(row["record"])
        if record["status"] != "active":
            raise CoreDenied("inactive_" + kind)
        return record

    def _audit(self, db: sqlite3.Connection, sid: str, kind: str, correlation_id: str, *,
               data: dict | None = None, **refs: str) -> None:
        seq = db.execute("SELECT COALESCE(MAX(session_sequence),0)+1 AS next_seq FROM events WHERE session_id=?",
                         (sid,)).fetchone()["next_seq"]
        event = {
            "event_id": "event_" + uuid4().hex,
            "event_type": kind,
            "occurred_at": _stamp(self._now()),
            "session_id": sid,
            "session_sequence": seq,
            "correlation_id": correlation_id,
            "data": data or {},
            **refs,
        }
        _validate("runtime-event", event)
        db.execute("INSERT INTO events(event_id,session_id,session_sequence,record) VALUES(?,?,?,?)",
                   (event["event_id"], sid, seq, _json(event)))

    def _device_audit(self, db: sqlite3.Connection, edge_id: str, status: str,
                      reason: str, correlation_id: str, *, session_id: str | None = None,
                      prior_session_id: str | None = None,
                      actor_class: str | None = None, actor_id: str | None = None,
                      operation: str | None = None) -> None:
        slot=self._need(db.execute('SELECT * FROM device_slots WHERE edge_id=?', (edge_id,)).fetchone(), 'device_slot')
        edge=self._need(db.execute('SELECT * FROM edges WHERE edge_id=?', (edge_id,)).fetchone(), 'edge')
        seq=db.execute('SELECT COALESCE(MAX(device_sequence),0)+1 FROM device_events WHERE edge_id=?',
                       (edge_id,)).fetchone()[0]
        event={'edge_id':edge_id, 'edge_boot_id':edge['boot_id'],
               'device_epoch':slot['device_epoch'],'device_sequence':seq,
               'status':status,'reason':reason,'correlation_id':correlation_id,
               'occurred_at':_stamp(self._now())}
        if session_id is not None:
            event['session_id']=session_id
        if prior_session_id is not None:
            event['prior_session_id']=prior_session_id
        if actor_class is not None:
            event['actor_class'] = actor_class
        if actor_id is not None:
            event['actor_id'] = actor_id
        if operation is not None:
            event['operation'] = operation
        _validate('device-event', event)
        db.execute('INSERT INTO device_events(edge_id,device_sequence,record) VALUES(?,?,?)',
                   (edge_id,seq,_json(event)))

    @staticmethod
    def _device_guard(db: sqlite3.Connection, edge_id: str, session_id: str | None = None) -> sqlite3.Row:
        slot=RuntimeCore._need(db.execute('SELECT * FROM device_slots WHERE edge_id=?',
                                           (edge_id,)).fetchone(),'device_slot')
        if slot['state'] == 'transferring':
            raise CoreDenied('device_transfer_pending')
        if slot['state'] not in ('free', 'held'):
            raise CoreDenied('device_state_unverified')
        if session_id is not None and (slot['state']!='held' or slot['session_id']!=session_id):
            raise CoreDenied('device_busy' if slot['state']=='held' else 'device_not_acquired')
        return slot

    @staticmethod
    def _renewal_slot_matches(edge: sqlite3.Row, slot: sqlite3.Row, session_id: str,
                              epoch: int | None) -> bool:
        if edge["execution_class"] == "digital":
            return epoch is None and slot["state"] == "free" and slot["device_epoch"] == 0
        return (edge["execution_class"] == "physical"
                and type(epoch) is int and 1 <= epoch <= _MAX_GENERATION
                and slot["state"] == "held" and slot["session_id"] == session_id
                and slot["device_epoch"] == epoch)

    def _renewal_allowed(self, db: sqlite3.Connection, edge: sqlite3.Row, slot: sqlite3.Row,
                         session_id: str, epoch: int | None) -> bool:
        if not self._renewal_slot_matches(edge, slot, session_id, epoch):
            return False
        if edge["execution_class"] == "digital":
            return True
        # An active physical holder cannot have an unresolved suspension hold.
        return (self._simulated_physical_boots.get(edge["edge_id"]) == edge["boot_id"]
                and db.execute("SELECT 1 FROM device_hold_deadlines WHERE edge_id=?",
                               (edge["edge_id"],)).fetchone() is None)

    def device_slot(self, edge_id: str) -> dict:
        """Reference slot snapshot, not confirmed physical control."""
        with self._transaction(allow_clock_fault=True) as db:
            slot=self._need(db.execute('SELECT * FROM device_slots WHERE edge_id=?',(edge_id,)).fetchone(),'device_slot')
            return dict(slot)

    def device_events(self, edge_id: str) -> list[dict]:
        with self._transaction(allow_clock_fault=True) as db:
            rows=db.execute('SELECT record FROM device_events WHERE edge_id=? ORDER BY device_sequence',
                            (edge_id,)).fetchall()
            return [json.loads(row['record']) for row in rows]

    def acquire_device(self, session_id: str, authenticated_principal_id: str) -> dict:
        """Trusted-host-only reference acquire; NOT a production authenticated API.

        The caller must match the device's separately provisioned
        acquire_principal_id. Session Policy controller rights do not grant
        device-acquire rights. The trusted host MUST establish caller identity;
        a caller-supplied string is not proof of authentication.
        """
        if not isinstance(authenticated_principal_id,str) or not authenticated_principal_id:
            # Preserve pre-auth denial precedence. Known devices can still
            # receive a durable denial event; an unknown Session cannot.
            with self._transaction() as db:
                known = db.execute(
                    "SELECT edge_id FROM sessions WHERE session_id=?",
                    (session_id,)
                ).fetchone() if isinstance(session_id,str) else None
                if known is not None:
                    edge_id = known['edge_id']
                    slot = db.execute(
                        "SELECT session_id FROM device_slots WHERE edge_id=?", (edge_id,)
                    ).fetchone()
                    edge = db.execute(
                        "SELECT 1 FROM edges WHERE edge_id=?", (edge_id,)
                    ).fetchone()
                    if slot is not None and edge is not None:
                        self._device_audit(
                            db, edge_id, 'denied', 'principal_not_authenticated',
                            'operation_'+uuid4().hex, session_id=session_id,
                            prior_session_id=slot['session_id']
                        )
            raise CoreDenied('principal_not_authenticated')
        denial=None
        result=None
        with self._transaction(maintain_held=True) as db:
            session=self._session(db,session_id)
            edge=self._need(db.execute('SELECT * FROM edges WHERE edge_id=?',
                                       (session['edge_id'],)).fetchone(),'edge')
            slot=self._need(db.execute('SELECT * FROM device_slots WHERE edge_id=?',
                                       (session['edge_id'],)).fetchone(),'device_slot')
            # Retain denials on the known device, even when Policy checks fail.
            if session['status'] == 'ended':
                denial = 'session_ended'
            else:
                try:
                    policy=self._policy(db,'session_policy',session['policy_id'],session['policy_version'])
                    compliance=self._policy(db,'compliance_policy',session['compliance_id'],session['compliance_version'])
                except CoreDenied as error:
                    denial=error.reason
            # A class change cannot turn a quarantined physical slot into an
            # unrestricted digital endpoint.
            if denial is not None:
                pass  # A Policy denial already takes precedence.
            elif slot['state'] == 'transferring':
                denial='device_transfer_pending'
            elif slot['state'] not in ('free', 'held'):
                denial='device_state_unverified'
            elif edge['execution_class']=='digital':
                denial='device_slot_not_required'
            elif not edge['acquire_principal_id'] or edge['acquire_principal_id']!=authenticated_principal_id:
                denial='device_acquire_not_authorized'
            elif session['status'] not in ('ready','active'):
                denial='invalid_session_state'
            elif slot['state']=='held' and slot['session_id']!=session_id:
                denial='device_busy'
            elif slot['state']=='free' and not any(
                mode in compliance['allowed_presence_modes'] and
                any(mode in auth['allowed_presence_modes']
                    for auth in policy['controller_authorizations']) and
                self._grant_works(db,session,gid,mode)
                for mode in ('autonomous','bridge','totalmersion')
                for gid in json.loads(session['grant_ids'])
            ):
                # A once-prepared Session may have since lost every valid Grant.
                # Held-slot lifecycle checks have already run before this request.
                denial='no_valid_representation_authority'
            elif slot['state']=='free':
                if slot['device_epoch']>=2**53-1:
                    raise CoreDenied('device_epoch_exhausted')
                db.execute("UPDATE device_slots SET state='held',session_id=?,device_epoch=?,reason=NULL,updated_at=? WHERE edge_id=?",
                           (session_id,slot['device_epoch']+1,_stamp(self._now()),session['edge_id']))
                db.execute("DELETE FROM device_hold_deadlines WHERE edge_id=?", (session['edge_id'],))
                self._device_audit(db,session['edge_id'],'acquired','authorized_acquire',
                                   'operation_'+uuid4().hex,session_id=session_id)
                result={'edge_id':session['edge_id'],'session_id':session_id,
                        'device_epoch':slot['device_epoch']+1,'state':'held'}
            else:
                result={'edge_id':session['edge_id'],'session_id':session_id,
                        'device_epoch':slot['device_epoch'],'state':'held'}
            if denial:
                self._device_audit(db,session['edge_id'],'denied',denial,
                                   'operation_'+uuid4().hex,session_id=session_id,
                                   prior_session_id=slot['session_id'])
        if denial:
            raise CoreDenied(denial)
        return result

    @staticmethod
    def _enqueue(db: sqlite3.Connection, edge_id: str, payload: dict) -> None:
        db.execute("INSERT INTO edge_outbox(edge_id,payload) VALUES(?,?)", (edge_id, _json(payload)))

    @staticmethod
    def _next_generation(db: sqlite3.Connection, sid: str, domain: str, *, issuing: bool = False) -> int:
        row = db.execute("SELECT current_generation FROM lease_generations WHERE session_id=? AND control_domain=?",
                         (sid, domain)).fetchone()
        previous = row["current_generation"] if row else 0
        if type(previous) is not int or previous < 0 or previous >= (_MAX_GENERATION - 1 if issuing else _MAX_GENERATION):
            raise CoreDenied("generation_exhausted")
        value = previous + 1
        db.execute("""INSERT INTO lease_generations(session_id,control_domain,current_generation)
                      VALUES(?,?,?) ON CONFLICT(session_id,control_domain) DO UPDATE
                      SET current_generation=excluded.current_generation""", (sid, domain, value))
        return value

    @staticmethod
    def _lease_records(db: sqlite3.Connection, sid: str, *, domain: str | None = None) -> list[dict]:
        if domain is None:
            rows = db.execute("SELECT record FROM leases WHERE session_id=?", (sid,)).fetchall()
        else:
            rows = db.execute("SELECT record FROM leases WHERE session_id=? AND control_domain=?", (sid,domain)).fetchall()
        return [json.loads(row["record"]) for row in rows]

    def _revoke_lease(self, db: sqlite3.Connection, lease: dict, reason: str, corr: str) -> None:
        if lease["status"] != "active":
            return
        opted = self._opt_in_record(lease)
        counter = db.execute("SELECT current_generation FROM lease_generations "
                             "WHERE session_id=? AND control_domain=?",
                             (lease["session_id"], lease["control_domain"])).fetchone()
        if counter is None or counter[0] != lease["generation"]:
            raise CoreDenied("lease_record_invalid")
        gen = self._next_generation(db, lease["session_id"], lease["control_domain"])
        lease["status"] = "revoked"
        db.execute("UPDATE leases SET record=? WHERE lease_id=?", (_json(lease),lease["lease_id"]))
        if opted:
            # Retire only pending installs for the revoked authority, never a
            # different scope or the higher-generation revoke that follows.
            for row in db.execute("SELECT update_id,payload FROM edge_outbox WHERE edge_id=? AND acknowledged=0",
                                  (lease["edge_id"],)).fetchall():
                payload = json.loads(row["payload"])
                if (payload.get("kind") == "edge.authority_install"
                        and all(payload.get(key) == lease[key] for key in
                                ("lease_id", "session_id", "control_domain", "generation", "edge_id", "edge_boot_id"))):
                    db.execute("UPDATE edge_outbox SET acknowledged=1 WHERE update_id=?", (row["update_id"],))
        edge = self._need(db.execute("SELECT * FROM edges WHERE edge_id=?",(lease["edge_id"],)).fetchone(), "edge")
        self._enqueue(db, lease["edge_id"],{
            "kind":"edge.authority_revoke","edge_id":lease["edge_id"],
            **({'device_epoch':lease['device_epoch']} if 'device_epoch' in lease else {}),
            "edge_boot_id":edge["boot_id"],"session_id":lease["session_id"],
            "control_domain":lease["control_domain"],"generation":gen,
            "installation_sequence":1,"reason":reason,
        })
        self._audit(db,lease["session_id"],"lease.revoked",corr,
                    data={"reason":reason,"revoke_generation":gen},
                    lease_id=lease["lease_id"],controller_id=lease["controller_id"],
                    grant_id=lease["representation_grant_id"],control_domain=lease["control_domain"])

    def _revoke_session(self, db: sqlite3.Connection, sid: str, reason: str, corr: str) -> None:
        for lease in self._lease_records(db,sid):
            self._revoke_lease(db,lease,reason,corr)

    @staticmethod
    def _discard_session_installs(db: sqlite3.Connection, session: sqlite3.Row) -> None:
        """Retire queued installs only; this is not proof of Edge receipt or safe stop."""
        for row in db.execute("SELECT update_id,payload FROM edge_outbox WHERE edge_id=? AND acknowledged=0",
                              (session["edge_id"],)).fetchall():
            payload = json.loads(row["payload"])
            if payload["kind"] == "edge.authority_install" and payload["session_id"] == session["session_id"]:
                db.execute("UPDATE edge_outbox SET acknowledged=1 WHERE update_id=?", (row["update_id"],))

    def _request_device_fence(self, db: sqlite3.Connection, session: sqlite3.Row,
                              slot: sqlite3.Row, reason: str, corr: str,
                              actor_class: str, actor_id: str | None, *, operation: str = "end_session") -> None:
        """Persist a device-wide fence intent, never an Edge/OEM acknowledgement.

        The existing per-domain revoke messages use their original Lease epoch.
        The durable new-epoch intent is NOT an edge.authority_revoke wire message.
        It is retained for the future authenticated device-wide fence protocol.
        """
        sid, edge_id = session["session_id"], session["edge_id"]
        if slot["state"] != "held" or slot["session_id"] != sid:
            raise CoreDenied("device_not_acquired")
        edge = self._need(db.execute("SELECT * FROM edges WHERE edge_id=?", (edge_id,)).fetchone(), "edge")
        db.execute("DELETE FROM device_hold_deadlines WHERE edge_id=?", (edge_id,))
        now = self._now()
        refs = dict(session_id=sid, prior_session_id=sid, actor_class=actor_class, actor_id=actor_id, operation=operation)
        if slot["device_epoch"] >= 2**53-1:
            # No representable next epoch: retain a non-free device indefinitely.
            db.execute("UPDATE device_slots SET state='quarantined',reason=?,updated_at=? WHERE edge_id=?",
                       ("device_epoch_exhausted", _stamp(now), edge_id))
            self._device_audit(db, edge_id, "release_requested", reason, corr, **refs)
            self._device_audit(db, edge_id, "quarantined", "device_epoch_exhausted", corr, **refs)
            return
        db.execute("""UPDATE device_slots SET state='transferring',device_epoch=?,reason=?,updated_at=?,
                      transfer_deadline=?,fence_boot_id=?,fence_correlation_id=? WHERE edge_id=?""",
                   (slot["device_epoch"] + 1, reason, _stamp(now),
                    _stamp(now + timedelta(seconds=self._transfer_timeout_seconds)), edge["boot_id"], corr, edge_id))
        self._device_audit(db, edge_id, "release_requested", reason, corr, **refs)
        self._device_audit(db, edge_id, "fence_requested", reason, corr, **refs)

    def provision_session_end(self, session_id: str, principal_id: str) -> None:
        """Trusted local host provisioning; never a client self-assignment.

        Explicitly bind one end-only principal to a Session. Existing Sessions
        are unconfigured until provisioned. No acquire or Controller authority
        is inferred, and this reference has no binding rotation API.
        """
        if not _valid_audit_identifier(principal_id):
            raise CoreDenied("invalid_session_end_principal")
        with self._transaction() as db:
            session = self._session(db, session_id)
            if session["status"] == "ended":
                raise CoreDenied("session_ended")
            existing = db.execute("SELECT principal_id FROM session_end_principals WHERE session_id=?",
                                  (session_id,)).fetchone()
            if existing is not None:
                if existing["principal_id"] != principal_id:
                    raise CoreDenied("session_end_principal_immutable")
                return
            db.execute("INSERT INTO session_end_principals(session_id,principal_id) VALUES(?,?)",
                       (session_id, principal_id))

    def end_session(self, session_id: str, authenticated_actor_id: str) -> None:
        """Terminal Core-side Session end; authenticated identity comes from the trusted host.

        Revoke all Session-domain Leases, retire undelivered installs, and
        retain a held physical device in a non-free state. Repeated authorized
        requests are idempotent. Neither Session end nor a per-domain ACK
        establishes physical release.
        """
        authenticated = _valid_audit_identifier(authenticated_actor_id)
        denial = None
        with self._transaction() as db:
            session = db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone() if isinstance(session_id, str) else None
            if session is None:
                raise CoreDenied("unknown_session" if authenticated else "principal_not_authenticated")
            principal = db.execute("SELECT principal_id FROM session_end_principals WHERE session_id=?",
                                   (session_id,)).fetchone()
            if not authenticated:
                denial = "principal_not_authenticated"
            elif principal is None or principal["principal_id"] != authenticated_actor_id:
                denial = "session_end_not_authorized"
            if denial is not None:
                corr = "operation_" + uuid4().hex
                actor_class = "authenticated_principal" if authenticated else "unauthenticated"
                actor = {"actor_id": authenticated_actor_id} if authenticated else {}
                self._audit(db, session_id, "session.end_denied", corr,
                            data={"reason": denial, "actor_class": actor_class, **actor})
                edge = self._need(db.execute("SELECT * FROM edges WHERE edge_id=?",
                                             (session["edge_id"],)).fetchone(), "edge")
                slot = self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?",
                                             (session["edge_id"],)).fetchone(), "device_slot")
                if edge["execution_class"] != "digital" or slot["state"] != "free":
                    self._device_audit(db, session["edge_id"], "denied", denial, corr,
                                       session_id=session_id, prior_session_id=slot["session_id"],
                                       actor_class=actor_class, **actor)
            elif session["status"] != "ended":
                slot = self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?",
                                             (session["edge_id"],)).fetchone(), "device_slot")
                corr = "operation_" + uuid4().hex
                self._revoke_session(db, session_id, "session_ended", corr)
                self._discard_session_installs(db, session)
                if slot["state"] == "held" and slot["session_id"] == session_id:
                    self._request_device_fence(db, session, slot, "session_ended", corr,
                                               "session_end_principal", authenticated_actor_id)
                db.execute("UPDATE sessions SET status='ended',presence_mode=NULL,operational_state='standby' WHERE session_id=?",
                           (session_id,))
                if session["presence_mode"] is not None:
                    self._audit(db, session_id, "presence_mode.changed", corr,
                                data={"from_mode": session["presence_mode"], "to_mode": None, "reason": "session_ended"})
                self._audit(db, session_id, "session.ended", corr,
                            data={"actor_class": "session_end_principal", "actor_id": authenticated_actor_id})
        if denial is not None:
            raise CoreDenied(denial)

    def provision_device_operation(self, edge_id: str, operation: str, principal_id: str) -> None:
        """Trusted local provisioning of independent, immutable per-Edge roles.

        Authentication is external. Release and admin revoke never inherit
        permissions from acquire, Session policy or a Representation Grant.
        """
        if operation not in ("release", "admin_revoke") or not _valid_audit_identifier(principal_id):
            raise CoreDenied("invalid_device_operation_principal")
        with self._transaction() as db:
            edge = self._need(db.execute("SELECT * FROM edges WHERE edge_id=?", (edge_id,)).fetchone(), "edge")
            if edge["execution_class"] == "digital":
                raise CoreDenied("device_slot_not_required")
            existing = db.execute("SELECT principal_id FROM device_operation_principals WHERE edge_id=? AND operation=?",
                                  (edge_id, operation)).fetchone()
            if existing is not None:
                if existing["principal_id"] != principal_id:
                    raise CoreDenied("device_operation_principal_immutable")
                return
            db.execute("INSERT INTO device_operation_principals(edge_id,operation,principal_id) VALUES(?,?,?)",
                       (edge_id, operation, principal_id))

    def release_device(self, session_id: str, authenticated_device_principal: str, *,
                       expected_device_epoch: int) -> dict:
        """Request release of this Session's held physical slot, not safe completion."""
        return self._request_slot_release("release", session_id, authenticated_device_principal,
                                          expected_device_epoch, "holder_release")

    def admin_revoke(self, edge_id: str, authenticated_admin_principal: str, reason: str, *,
                     expected_device_epoch: int) -> dict:
        """Request fencing of the current holder under a separately provisioned admin role.

        Reason is a bounded, non-secret identifier supplied by the trusted host.
        The expected epoch identifies the intended holder; a delayed request
        must not revoke a different ownership episode.
        """
        return self._request_slot_release("admin_revoke", edge_id, authenticated_admin_principal,
                                          expected_device_epoch, reason)

    @staticmethod
    def _same_pending_request(db: sqlite3.Connection, slot: sqlite3.Row, actor_id: str,
                              actor_class: str, reason: str, expected_epoch: int) -> bool:
        if expected_epoch != slot["device_epoch"] - 1 or reason != slot["reason"]:
            return False
        # Match the original durable request, not simply any pending slot.
        for row in db.execute("SELECT record FROM device_events WHERE edge_id=? ORDER BY device_sequence DESC",
                              (slot["edge_id"],)):
            event = json.loads(row["record"])
            if (event["status"] == "fence_requested" and
                    event["correlation_id"] == slot["fence_correlation_id"]):
                return (event["device_epoch"] == slot["device_epoch"] and
                        event.get("session_id") == slot["session_id"] and
                        event.get("actor_id") == actor_id and
                        event.get("actor_class") == actor_class and event["reason"] == reason)
        return False

    def _request_slot_release(self, operation: str, target_id: str, actor_id: str,
                              expected_epoch: int, reason: str) -> dict:
        authenticated = _valid_audit_identifier(actor_id)
        denial = None
        result = None
        with self._transaction() as db:
            session = None
            if operation == "release":
                session = db.execute("SELECT * FROM sessions WHERE session_id=?", (target_id,)).fetchone() if isinstance(target_id, str) else None
                if session is None:
                    raise CoreDenied("unknown_session" if authenticated else "principal_not_authenticated")
                edge_id = session["edge_id"]
            else:
                edge_id = target_id
            edge = db.execute("SELECT * FROM edges WHERE edge_id=?", (edge_id,)).fetchone() if isinstance(edge_id, str) else None
            if edge is None:
                raise CoreDenied("unknown_edge" if authenticated else "principal_not_authenticated")
            slot = self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?", (edge_id,)).fetchone(), "device_slot")
            principal = db.execute("SELECT principal_id FROM device_operation_principals WHERE edge_id=? AND operation=?",
                                   (edge_id, operation)).fetchone()
            if operation == "admin_revoke" and slot["session_id"] is not None:
                session = self._session(db, slot["session_id"])
            sid = session["session_id"] if session is not None else None
            actor_class = "release_principal" if operation == "release" else "admin_revoke_principal"
            # Do not serialize invalid actor identifiers or admin reason input.
            if not authenticated:
                denial = "principal_not_authenticated"
            elif principal is None or principal["principal_id"] != actor_id:
                denial = "device_" + operation + "_not_authorized"
            elif type(expected_epoch) is not int or not 1 <= expected_epoch <= 2**53-1:
                denial = "invalid_expected_device_epoch"
            elif not _valid_audit_identifier(reason):
                denial = "invalid_device_operation_reason"
            elif slot["state"] == "quarantined":
                denial = "device_state_unverified"
            elif edge["execution_class"] == "digital":
                denial = "device_slot_not_required"
            elif slot["state"] == "free":
                denial = "device_not_acquired"
            elif sid != slot["session_id"]:
                denial = "device_busy" if slot["state"] == "held" else "device_transfer_pending"
            else:
                fence_reason = reason if operation == "release" else "admin_revoke:" + reason
                if slot["state"] == "transferring":
                    if self._now() >= _dt(slot["transfer_deadline"]):
                        denial = "device_state_unverified"
                    elif self._same_pending_request(db, slot, actor_id, actor_class, fence_reason, expected_epoch):
                        result = dict(slot)
                    else:
                        denial = "device_transfer_pending"
                elif slot["state"] != "held":
                    denial = "device_state_unverified"
                elif expected_epoch != slot["device_epoch"]:
                    denial = "device_epoch_stale" if expected_epoch < slot["device_epoch"] else "device_epoch_conflict"
                elif session["status"] == "ended":
                    denial = "session_ended"
                else:
                    corr = "operation_" + uuid4().hex
                    self._suspend(db, session, fence_reason, corr, arm_hold=False)
                    self._discard_session_installs(db, session)
                    self._request_device_fence(db, session, slot, fence_reason, corr, actor_class, actor_id,
                                               operation=operation)
                    result = dict(self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?", (edge_id,)).fetchone(), "device_slot"))
                    self._audit(db, sid, "device." + operation + "_requested", corr,
                                data={"reason": fence_reason, "actor_class": actor_class, "actor_id": actor_id,
                                      "device_epoch": result["device_epoch"], "state": result["state"]})
            if denial is not None:
                corr = "operation_" + uuid4().hex
                denied_class = "authenticated_principal" if authenticated else "unauthenticated"
                actor = {"actor_id": actor_id} if authenticated else {}
                self._device_audit(db, edge_id, "denied", denial, corr,
                                   session_id=sid, prior_session_id=slot["session_id"], actor_class=denied_class,
                                   operation=operation, **actor)
                if sid is not None:
                    self._audit(db, sid, "device.operation_denied", corr,
                                data={"operation": operation, "reason": denial, "actor_class": denied_class, **actor})
        if denial is not None:
            raise CoreDenied(denial)
        return result

    def _has_supporting_grant(self, db: sqlite3.Connection, session: sqlite3.Row) -> bool:
        # Scope is the Session identity, not just its current Presence Mode.
        # Policy or mode changes alone do not constitute loss of every Grant.
        return any(self._grant_works(db, session, gid, mode)
                   for gid in json.loads(session["grant_ids"])
                   for mode in ("autonomous", "bridge", "totalmersion"))

    def _fence_for_lifecycle(self, db: sqlite3.Connection, session: sqlite3.Row,
                             slot: sqlite3.Row, reason: str, corr: str, operation: str) -> None:
        self._suspend(db, session, reason, corr, arm_hold=False)
        self._discard_session_installs(db, session)
        self._request_device_fence(db, session, slot, reason, corr, "core_lifecycle", None,
                                   operation=operation)
        after = self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?",
                                      (slot["edge_id"],)).fetchone(), "device_slot")
        self._audit(db, session["session_id"], "device.lifecycle_fence_requested", corr,
                    data={"reason": reason, "operation": operation, "device_epoch": after["device_epoch"],
                          "state": after["state"]})

    def _maintain_held_slots(self, db: sqlite3.Connection) -> int:
        count = 0
        now = self._now()
        for slot in db.execute("SELECT * FROM device_slots WHERE state='held' ORDER BY edge_id").fetchall():
            session = self._session(db, slot["session_id"])
            if not self._has_supporting_grant(db, session):
                self._fence_for_lifecycle(db, session, slot, "all_supporting_grants_lost",
                                          "operation_" + uuid4().hex, "grant_loss")
                count += 1
            elif session["status"] == "suspended":
                hold = db.execute("SELECT * FROM device_hold_deadlines WHERE edge_id=?", (slot["edge_id"],)).fetchone()
                valid = (hold is not None and hold["session_id"] == slot["session_id"]
                         and hold["device_epoch"] == slot["device_epoch"])
                if valid:
                    try:
                        expired = now >= _dt(hold["deadline"])
                    except (ValueError, TypeError, OverflowError):
                        valid = False
                if not valid or expired:
                    reason = "slot_hold_timeout" if valid else "hold_deadline_unverified"
                    corr = hold["correlation_id"] if valid else "operation_" + uuid4().hex
                    self._fence_for_lifecycle(db, session, slot, reason, corr, "hold_timeout")
                    count += 1
        return count

    def _process_transfer_deadlines(self, db: sqlite3.Connection) -> int:
        count = 0
        now = self._now()
        for slot in db.execute("SELECT * FROM device_slots WHERE state='transferring' ORDER BY edge_id").fetchall():
            if now < _dt(slot["transfer_deadline"]):
                continue
            reason = "transfer_deadline_elapsed"
            corr = slot["fence_correlation_id"]
            db.execute("UPDATE device_slots SET state='quarantined',reason=?,updated_at=? WHERE edge_id=?",
                       (reason, _stamp(now), slot["edge_id"]))
            self._device_audit(db, slot["edge_id"], "quarantined", reason, corr,
                               session_id=slot["session_id"], prior_session_id=slot["session_id"],
                               actor_class="core_timeout", operation="transfer_deadline")
            self._audit(db, slot["session_id"], "device.transfer_quarantined", corr,
                        data={"reason": reason, "device_epoch": slot["device_epoch"]})
            count += 1
        return count

    def process_transfer_deadlines(self) -> int:
        """Compatibility tick for pending transfer deadlines only."""
        with self._transaction() as db:
            return self._process_transfer_deadlines(db)

    def process_lifecycle_deadlines(self) -> int:
        """Trusted host must poll during idle periods. Return number of slot transitions.

        Revoke on all-Grant loss, fence expired suspended holds and quarantine
        expired pending transfers. No timeout proves physical release.
        """
        with self._transaction() as db:
            return self._maintain_held_slots(db) + self._process_transfer_deadlines(db)

    def _suspend(self, db: sqlite3.Connection, session: sqlite3.Row, reason: str, corr: str, *, arm_hold: bool = True) -> None:
        sid=session["session_id"]
        self._revoke_session(db,sid,reason,corr)
        if session["status"] in ("active","ready"):
            db.execute("UPDATE sessions SET status='suspended',presence_mode=NULL,operational_state='standby' WHERE session_id=?",(sid,))
            if session["presence_mode"] is not None:
                self._audit(db,sid,"presence_mode.changed",corr,
                            data={"from_mode":session["presence_mode"],"to_mode":None,"reason":reason})
            self._audit(db,sid,"fallback.triggered",corr,data={"reason":reason,"action":"standby"})
            slot = self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?",
                                         (session["edge_id"],)).fetchone(), "device_slot")
            if arm_hold and slot["state"] == "held" and slot["session_id"] == sid:
                deadline = _stamp(self._now() + timedelta(seconds=self._slot_hold_timeout_seconds))
                db.execute("INSERT INTO device_hold_deadlines(edge_id,session_id,device_epoch,deadline,correlation_id) "
                           "VALUES(?,?,?,?,?) ON CONFLICT(edge_id) DO NOTHING",
                           (slot["edge_id"], sid, slot["device_epoch"], deadline, corr))
                hold = self._need(db.execute("SELECT * FROM device_hold_deadlines WHERE edge_id=?",
                                             (slot["edge_id"],)).fetchone(), "device_hold_deadline")
                self._audit(db, sid, "device.hold_started", hold["correlation_id"],
                            data={"deadline": hold["deadline"], "device_epoch": hold["device_epoch"]})

    def register_edge(self, edge_id: str, edge_boot_id: str, supported_control_domains: list[str],
                      execution_class: str | None = None,
                      acquire_principal_id: str | None = None, *,
                      simulated_physical_renewal: bool = False) -> None:
        """Trusted local provisioning, never an untrusted client registration.

        acquire_principal_id grants only device acquisition, independently of
        Session Policy. Relevant provisioning changes revoke and suspend
        Sessions; a held slot enters quarantine on boot, class or acquirer change.
        simulated_physical_renewal is an explicit trusted-host assertion for
        a simulator and this boot only. It is not hardware detection or certification.
        """
        if (not isinstance(edge_id,str) or not edge_id or not isinstance(edge_boot_id,str) or not edge_boot_id
            or not isinstance(supported_control_domains,list) or not supported_control_domains
            or any(not isinstance(x,str) or not x for x in supported_control_domains)
            or len(set(supported_control_domains))!=len(supported_control_domains)):
            raise CoreDenied("invalid_edge_registration")
        if (type(simulated_physical_renewal) is not bool
                or (simulated_physical_renewal and
                    (type(execution_class) is not str or execution_class != "physical"))):
            raise CoreDenied("renewal_mode_unsupported")
        execution_class='digital' if type(execution_class) is str and execution_class=='digital' else 'physical'
        if acquire_principal_id is not None and (not isinstance(acquire_principal_id,str) or not acquire_principal_id):
            raise CoreDenied('device_acquirer_unconfigured')
        if execution_class=='physical' and (not isinstance(acquire_principal_id,str) or not acquire_principal_id):
            raise CoreDenied('device_acquirer_unconfigured')
        # Serialize provisioning and local enrollment through the transaction commit.
        with self._operation_lock:
            with self._transaction() as db:
                previous=db.execute("SELECT boot_id,domains,execution_class,acquire_principal_id FROM edges WHERE edge_id=?",(edge_id,)).fetchone()
                if previous is not None:
                    self._need(db.execute('SELECT edge_id FROM device_slots WHERE edge_id=?',
                                          (edge_id,)).fetchone(),'device_slot')
                elif any(db.execute(f'SELECT 1 FROM {table} WHERE edge_id=? LIMIT 1', (edge_id,)).fetchone()
                         for table in ('device_slots', 'device_events', 'edge_boot_history',
                                       'sessions', 'edge_outbox', 'device_operation_principals')):
                    # Retained authority/history without its Edge identity is not
                    # a new device. Do not assign a new boot to an orphaned slot.
                    raise CoreDenied('device_state_unverified')
                boot_changed=previous is not None and previous["boot_id"]!=edge_boot_id
                capabilities_changed=previous is not None and json.loads(previous["domains"])!=supported_control_domains
                class_changed=previous is not None and previous['execution_class']!=execution_class
                acquirer_changed=previous is not None and previous['acquire_principal_id']!=(acquire_principal_id or '')
                if boot_changed and db.execute("SELECT 1 FROM edge_boot_history WHERE edge_id=? AND boot_id=?",
                                               (edge_id,edge_boot_id)).fetchone():
                    raise CoreDenied("edge_boot_epoch_reused")
                db.execute("INSERT OR IGNORE INTO edge_boot_history(edge_id,boot_id) VALUES(?,?)",(edge_id,edge_boot_id))
                # Earlier installs addressed to an old boot must never be re-delivered.
                if boot_changed:
                    db.execute("UPDATE edge_outbox SET acknowledged=1 WHERE edge_id=?",(edge_id,))
                db.execute("INSERT INTO edges(edge_id,boot_id,domains,execution_class,acquire_principal_id) VALUES(?,?,?,?,?) ON CONFLICT(edge_id) DO UPDATE SET boot_id=excluded.boot_id, domains=excluded.domains,execution_class=excluded.execution_class,acquire_principal_id=excluded.acquire_principal_id",
                           (edge_id,edge_boot_id,_json(supported_control_domains),execution_class,acquire_principal_id or ''))
                db.execute("INSERT OR IGNORE INTO device_slots(edge_id,state,session_id,device_epoch,updated_at) VALUES(?,'free',NULL,0,?)",
                           (edge_id,_stamp(self._now())))
                enrollment_changed = (self._simulated_physical_boots.get(edge_id) == edge_boot_id
                                      and not simulated_physical_renewal)
                if boot_changed or class_changed or capabilities_changed or acquirer_changed or enrollment_changed:
                    corr="operation_"+uuid4().hex
                    slot=db.execute('SELECT * FROM device_slots WHERE edge_id=?',(edge_id,)).fetchone()
                    if slot['state']=='transferring' or (slot['state']=='held' and (boot_changed or class_changed or acquirer_changed)):
                        reason='edge_restarted' if boot_changed else ('edge_reclassified' if class_changed else ('acquirer_changed' if acquirer_changed else 'edge_capabilities_changed'))
                        db.execute("UPDATE device_slots SET state='quarantined',reason=?,updated_at=? WHERE edge_id=?",
                                   (reason,_stamp(self._now()),edge_id))
                        db.execute("DELETE FROM device_hold_deadlines WHERE edge_id=?", (edge_id,))
                        self._device_audit(db,edge_id,'quarantined',reason,corr,
                                           session_id=slot['session_id'])
                    reason="edge_restarted" if boot_changed else ("edge_reclassified" if class_changed else ("acquirer_changed" if acquirer_changed else
                              ("edge_capabilities_changed" if capabilities_changed else "simulation_renewal_disabled")))
                    # Provisioning changes invalidate previously issued scoped authority.
                    sessions=db.execute("SELECT * FROM sessions WHERE edge_id=?",(edge_id,)).fetchall()
                    for session in sessions:
                        self._revoke_session(db,session["session_id"],reason,corr)
                        if session["status"] in ("active","ready"):
                            self._suspend(db,session,reason,corr)
            if simulated_physical_renewal:
                self._simulated_physical_boots[edge_id] = edge_boot_id
            else:
                self._simulated_physical_boots.pop(edge_id, None)

    def provision_grant(self, grant: dict) -> None:
        """Trusted local admin input ONLY; no automatic acceptance of arbitrary client Grants."""
        _validate("representation-grant",grant)
        if _dt(grant["valid_from"]) >= _dt(grant["valid_until"]):
            raise CoreDenied("invalid_grant_window")
        with self._transaction() as db:
            existing=db.execute("SELECT record FROM grants WHERE grant_id=?",(grant["grant_id"],)).fetchone()
            if existing:
                raise CoreDenied("grant_already_exists")
            db.execute("INSERT INTO grants(grant_id,record) VALUES(?,?)",(grant["grant_id"],_json(grant)))

    def create_session(self, session_id: str, owner_id: str, representation_subject_id: str,
                       grant_ids: list[str], edge_id: str) -> None:
        if (not all(isinstance(x,str) and x for x in (session_id,owner_id,representation_subject_id,edge_id))
            or not isinstance(grant_ids,list) or not grant_ids or not all(isinstance(g,str) and g for g in grant_ids)
            or len(set(grant_ids)) != len(grant_ids)):
            raise CoreDenied("invalid_session_input")
        with self._transaction() as db:
            self._need(db.execute("SELECT * FROM edges WHERE edge_id=?",(edge_id,)).fetchone(),"edge")
            for gid in grant_ids:
                self._need(db.execute("SELECT * FROM grants WHERE grant_id=?",(gid,)).fetchone(),"grant")
            session={"session_id":session_id,"owner_id":owner_id,"representation_subject_id":representation_subject_id,
                     "edge_id":edge_id,"representation_grant_ids":grant_ids,"session_status":"created",
                     "presence_mode":None,"operational_state":"standby","created_at":_stamp(self._now())}
            _validate("session",session)
            try:
                db.execute("""INSERT INTO sessions(session_id,owner_id,representation_subject_id,edge_id,grant_ids,status,presence_mode,operational_state,created_at)
                              VALUES(?,?,?,?,?,?,?,?,?)""",
                           (session_id,owner_id,representation_subject_id,edge_id,_json(grant_ids),"created",None,"standby",session["created_at"]))
            except sqlite3.IntegrityError as e:
                raise CoreDenied("session_already_exists") from e
            self._audit(db,session_id,"session.created","operation_"+uuid4().hex)

    def set_policies(self, session_id: str, session_policy: dict, compliance_policy: dict) -> None:
        _validate("session-policy",session_policy)
        _validate("compliance-policy",compliance_policy)
        if session_policy["session_id"]!=session_id or compliance_policy["session_id"]!=session_id:
            raise CoreDenied("wrong_session_policy")
        with self._transaction() as db:
            session=self._session(db,session_id)
            if session["status"]=="ended":
                raise CoreDenied("session_ended")
            for kind,policy in (("session_policy",session_policy),("compliance_policy",compliance_policy)):
                existing=db.execute("SELECT record FROM policies WHERE kind=? AND policy_id=? AND version=?",
                                    (kind,policy["policy_id"],policy["version"])).fetchone()
                if existing and existing["record"]!=_json(policy):
                    raise CoreDenied("policy_version_not_immutable")
                if not existing:
                    db.execute("INSERT INTO policies(kind,policy_id,version,record) VALUES(?,?,?,?)",
                               (kind,policy["policy_id"],policy["version"],_json(policy)))
            changed=(session["policy_id"],session["policy_version"],session["compliance_id"],session["compliance_version"]) != (
                session_policy["policy_id"],session_policy["version"],compliance_policy["policy_id"],compliance_policy["version"])
            if changed:
                corr="operation_"+uuid4().hex
                if session["status"] in ("active","ready"):
                    self._suspend(db,session,"policy_changed",corr)
                db.execute("UPDATE sessions SET policy_id=?,policy_version=?,compliance_id=?,compliance_version=? WHERE session_id=?",
                           (session_policy["policy_id"],session_policy["version"],compliance_policy["policy_id"],compliance_policy["version"],session_id))
                self._audit(db,session_id,"session_policy.changed",corr,data={"policy_id":session_policy["policy_id"],"version":session_policy["version"]})
                self._audit(db,session_id,"compliance_policy.changed",corr,data={"policy_id":compliance_policy["policy_id"],"version":compliance_policy["version"]})

    def _grant_for(self, db: sqlite3.Connection, session: sqlite3.Row, gid: str, mode: str, domain: str | None = None) -> dict:
        if gid not in json.loads(session["grant_ids"]):
            raise CoreDenied("grant_not_in_session")
        row=self._need(db.execute("SELECT record FROM grants WHERE grant_id=?",(gid,)).fetchone(),"grant")
        grant=json.loads(row["record"])
        if grant["status"]!="active" or not (_dt(grant["valid_from"]) <= self._now() < _dt(grant["valid_until"])):
            raise CoreDenied("grant_inactive_or_expired")
        if grant["owner_id"]!=session["owner_id"] or grant["authorized_subject"]!=session["representation_subject_id"]:
            raise CoreDenied("grant_subject_mismatch")
        if mode not in grant["allowed_presence_modes"]:
            raise CoreDenied("grant_mode_denied")
        if domain is not None and domain not in grant["allowed_control_domains"]:
            raise CoreDenied("grant_domain_denied")
        if grant["restrictions"]:
            raise CoreDenied("unknown_grant_restrictions")
        return grant

    def _context(self, db: sqlite3.Connection, session: sqlite3.Row, mode: str) -> tuple[dict,dict]:
        policy=self._policy(db,"session_policy",session["policy_id"],session["policy_version"])
        compliance=self._policy(db,"compliance_policy",session["compliance_id"],session["compliance_version"])
        if mode not in compliance["allowed_presence_modes"]:
            raise CoreDenied("compliance_mode_denied")
        if mode in ("bridge","totalmersion") and not policy.get("human_liveness_timeout_ms"):
            raise CoreDenied("missing_human_liveness_timeout")
        if not any(mode in auth["allowed_presence_modes"] for auth in policy["controller_authorizations"]):
            raise CoreDenied("no_mode_controller")
        return policy, compliance

    def prepare_session(self, session_id: str) -> None:
        with self._transaction() as db:
            session=self._session(db,session_id)
            if session["status"]=="ended":
                raise CoreDenied("session_ended")
            if session["status"]!="created":
                raise CoreDenied("invalid_session_state")
            policy=self._policy(db,"session_policy",session["policy_id"],session["policy_version"])
            compliance=self._policy(db,"compliance_policy",session["compliance_id"],session["compliance_version"])
            if not any((mode in compliance["allowed_presence_modes"] and
                        any(mode in auth["allowed_presence_modes"] for auth in policy["controller_authorizations"]) and
                        self._grant_works(db,session,gid,mode))
                       for mode in ("autonomous","bridge","totalmersion") for gid in json.loads(session["grant_ids"])):
                raise CoreDenied("no_valid_representation_authority")
            db.execute("UPDATE sessions SET status='ready' WHERE session_id=?",(session_id,))
            self._audit(db,session_id,"session.ready","operation_"+uuid4().hex)

    def _grant_works(self,db:sqlite3.Connection,session:sqlite3.Row,gid:str,mode:str) -> bool:
        try:
            self._grant_for(db,session,gid,mode)
            return True
        except CoreDenied:
            return False

    def activate_session(self, session_id: str, presence_mode: str, *, owner_presence_confirmed: bool = False) -> None:
        if presence_mode not in ("autonomous","bridge","totalmersion"):
            raise CoreDenied("unknown_presence_mode")
        with self._transaction(maintain_held=True) as db:
            session=self._session(db,session_id)
            if session["status"]=="ended":
                raise CoreDenied("session_ended")
            if session["status"] not in ("ready","suspended"):
                raise CoreDenied("invalid_session_state")
            self._device_guard(db,session['edge_id'])
            self._context(db,session,presence_mode)
            if not any(self._grant_works(db,session,gid,presence_mode) for gid in json.loads(session["grant_ids"])):
                raise CoreDenied("no_valid_representation_authority")
            if presence_mode in ("bridge","totalmersion") and owner_presence_confirmed is not True:
                raise CoreDenied("owner_presence_not_confirmed")
            db.execute("UPDATE sessions SET status='active',presence_mode=?,operational_state='active' WHERE session_id=?",
                       (presence_mode,session_id))
            db.execute("DELETE FROM device_hold_deadlines WHERE edge_id=? AND session_id=?",
                       (session["edge_id"], session_id))
            corr="operation_"+uuid4().hex
            self._audit(db,session_id,"session.started",corr,data={"mode":presence_mode})
            self._audit(db,session_id,"presence_mode.changed",corr,data={"from_mode":None,"to_mode":presence_mode})

    def change_mode(self, session_id: str, presence_mode: str, *, owner_presence_confirmed: bool = False) -> None:
        if presence_mode not in ("autonomous","bridge","totalmersion"):
            raise CoreDenied("unknown_presence_mode")
        with self._transaction(maintain_held=True) as db:
            session=self._session(db,session_id)
            if session["status"]=="ended":
                raise CoreDenied("session_ended")
            self._device_guard(db,session['edge_id'])
            if session["status"]!="active":
                raise CoreDenied("session_not_active")
            old=session["presence_mode"]
            if presence_mode==old:
                return
            self._context(db,session,presence_mode)
            if not any(self._grant_works(db,session,gid,presence_mode) for gid in json.loads(session["grant_ids"])):
                raise CoreDenied("no_valid_representation_authority")
            if presence_mode in ("bridge","totalmersion") and owner_presence_confirmed is not True:
                raise CoreDenied("owner_presence_not_confirmed")
            corr="operation_"+uuid4().hex
            self._revoke_session(db,session_id,"presence_mode_changed",corr)
            db.execute("UPDATE sessions SET presence_mode=? WHERE session_id=?",(presence_mode,session_id))
            self._audit(db,session_id,"presence_mode.changed",corr,
                        data={"from_mode":old,"to_mode":presence_mode})
            if old in ('bridge','totalmersion') and presence_mode=='autonomous':
                slot=self._device_guard(db,session['edge_id'])
                edge=self._need(db.execute('SELECT execution_class FROM edges WHERE edge_id=?',
                                           (session['edge_id'],)).fetchone(),'edge')
                if edge['execution_class']=='physical' and slot['state']=='held' and slot['session_id']==session_id:
                    self._device_audit(db,session['edge_id'],'fallback',
                                       'intra_session_mode_change',corr,
                                       session_id=session_id)

    def issue_lease(self, session_id: str, controller_id: str, authenticated_controller_id: str,
                    control_domain: str, representation_grant_id: str, *,
                    requested_seconds: int = 30, max_local_ttl_ms: int = 1500,
                    renewable: bool = False) -> dict:
        """Trusted host MUST authenticate controller_id. Returns leased authority for audit/debug."""
        if not controller_id or authenticated_controller_id!=controller_id:
            raise CoreDenied("controller_mismatch")
        if (type(requested_seconds) is not int or not 1<=requested_seconds<=3600 or
            type(max_local_ttl_ms) is not int or not 1<=max_local_ttl_ms<=60000):
            raise CoreDenied("invalid_lease_timeout")
        if type(renewable) is not bool:
            raise CoreDenied("invalid_renewable")
        with self._transaction(maintain_held=True) as db:
            session=self._session(db,session_id)
            if session["status"]=="ended":
                raise CoreDenied("session_ended")
            self._device_guard(db,session['edge_id'])
            if session["status"]!="active" or not session["presence_mode"]:
                raise CoreDenied("session_not_active")
            mode=session["presence_mode"]
            policy,compliance=self._context(db,session,mode)
            grant=self._grant_for(db,session,representation_grant_id,mode,control_domain)
            if control_domain not in compliance["allowed_control_domains"]:
                raise CoreDenied("compliance_domain_denied")
            if not any(auth["controller_id"]==controller_id and mode in auth["allowed_presence_modes"]
                       and control_domain in auth["allowed_control_domains"]
                       for auth in policy["controller_authorizations"]):
                raise CoreDenied("controller_not_authorized")
            edge=self._need(db.execute("SELECT * FROM edges WHERE edge_id=?",(session["edge_id"],)).fetchone(),"edge")
            slot=self._device_guard(db,session['edge_id'],
                                    session_id if edge['execution_class']=='physical' else None)
            epoch = slot["device_epoch"] if edge["execution_class"] == "physical" else None
            if renewable and (mode != "autonomous"
                              or not self._renewal_allowed(db, edge, slot, session_id, epoch)):
                raise CoreDenied("renewal_mode_unsupported")
            if control_domain not in json.loads(edge["domains"]):
                raise CoreDenied("domain_unsupported")
            now=self._now()
            window = min(requested_seconds * 1000, max_local_ttl_ms) if renewable else None
            until=min(now+timedelta(milliseconds=window) if renewable else now+timedelta(seconds=requested_seconds),
                      _dt(grant["valid_until"]))
            if until<=now:
                raise CoreDenied("grant_expired")
            corr="operation_"+uuid4().hex
            previous=[x for x in self._lease_records(db,session_id,domain=control_domain) if x["status"]=="active"]
            if len(previous)>1:
                raise CoreDenied("multiple_active_leases_detected")
            counter = db.execute("SELECT current_generation FROM lease_generations WHERE session_id=? AND control_domain=?",
                                 (session_id, control_domain)).fetchone()
            current = counter[0] if counter else 0
            if previous and (type(previous[0].get("generation")) is not int
                             or previous[0]["generation"] != current):
                raise CoreDenied("lease_record_invalid")
            if type(current) is not int or current < 0 or current > _MAX_GENERATION:
                raise CoreDenied("lease_record_invalid")
            if ((previous and current > _MAX_GENERATION - 3)
                    or (not previous and current > _MAX_GENERATION - 2)):
                raise CoreDenied("generation_exhausted")
            for lease in previous:
                self._revoke_lease(db,lease,"replaced",corr)
            generation=self._next_generation(db,session_id,control_domain,issuing=True)
            lease={"lease_id":"lease_"+uuid4().hex,"session_id":session_id,
                   "representation_grant_id":representation_grant_id,"controller_id":controller_id,
                   "control_domain":control_domain,"issued_at":_stamp(now),"valid_until":_stamp(until),
                   "status":"active","generation":generation,"installation_sequence":1,
                   "edge_id":edge["edge_id"],"edge_boot_id":edge["boot_id"],
                   "max_local_ttl_ms":max_local_ttl_ms,
                   **({"renewal_window_ms":window,"last_authorized_at":_stamp(now)} if renewable else {}),
                   **({'device_epoch':slot['device_epoch']} if edge['execution_class']=='physical' else {})}
            _validate("control-lease",lease)
            if renewable:
                self._opt_in_record(lease)
            db.execute("INSERT INTO leases(lease_id,session_id,control_domain,record) VALUES(?,?,?,?)",
                       (lease["lease_id"],session_id,control_domain,_json(lease)))
            self._enqueue(db,edge["edge_id"],{
                "kind":"edge.authority_install","edge_id":edge["edge_id"],"edge_boot_id":edge["boot_id"],
                "session_id":session_id,"control_domain":control_domain,
                "generation":generation,"installation_sequence":1,"lease_id":lease["lease_id"],
                "controller_id":controller_id,"lease_valid_until":lease["valid_until"],
                "max_local_ttl_ms":max_local_ttl_ms,
                **({'device_epoch':slot['device_epoch']} if edge['execution_class']=='physical' else {})})
            self._audit(db,session_id,"lease.issued",corr,
                        data={"generation":generation},lease_id=lease["lease_id"],
                        controller_id=controller_id,grant_id=representation_grant_id,control_domain=control_domain)
            if previous:
                self._audit(db,session_id,"control.handover",corr,
                            data={"previous_controller_id":previous[0]["controller_id"],"new_controller_id":controller_id},
                            lease_id=lease["lease_id"],control_domain=control_domain)
            return lease

    def renew_lease(self, lease_id: str, authenticated_controller_id: str, *,
                    expected_installation_sequence: int) -> dict:
        """Authorize one opt-in reference renewal; Edge delivery remains separate."""
        if not isinstance(lease_id, str) or not lease_id:
            raise CoreDenied("unknown_lease")
        if not isinstance(authenticated_controller_id, str) or not authenticated_controller_id:
            raise CoreDenied("controller_mismatch")
        if type(expected_installation_sequence) is not int or not 1 <= expected_installation_sequence <= _MAX_GENERATION:
            raise CoreDenied("lease_sequence_mismatch")
        with self._transaction(maintain_held=True) as db:
            # Maintenance from the first observation has committed. Observe
            # again under the same lock, commit new safety transitions, then
            # start the short authorization mutation transaction.
            clock_ok = self._observe_clock(db)
            if clock_ok:
                self._maintain_held_slots(db)
            self._commit_clock_sample(db)
            if not clock_ok:
                raise CoreDenied("clock_untrusted")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
            if row is None:
                raise CoreDenied("unknown_lease")
            try:
                lease = json.loads(row["record"])
            except (ValueError, TypeError) as error:
                raise CoreDenied("controller_mismatch") from error
            if not isinstance(lease, dict) or lease.get("controller_id") != authenticated_controller_id:
                raise CoreDenied("controller_mismatch")
            if not self._opt_in_record(lease):
                raise CoreDenied("lease_not_renewable")
            if (lease["lease_id"] != row["lease_id"] or lease["session_id"] != row["session_id"]
                    or lease["control_domain"] != row["control_domain"]):
                raise CoreDenied("lease_record_invalid")
            if lease["installation_sequence"] != expected_installation_sequence:
                raise CoreDenied("lease_sequence_mismatch")
            if lease["status"] != "active":
                raise CoreDenied("lease_not_active")
            if lease["installation_sequence"] >= _MAX_GENERATION:
                raise CoreDenied("installation_sequence_exhausted")
            now = self._now()
            if now >= _dt(lease["valid_until"]):
                raise CoreDenied("lease_expired")
            session = self._session(db, lease["session_id"])
            if session["status"] != "active" or session["presence_mode"] != "autonomous":
                raise CoreDenied("renewal_mode_unsupported")
            if session["edge_id"] != lease["edge_id"]:
                raise CoreDenied("lease_record_invalid")
            policy, compliance = self._context(db, session, "autonomous")
            grant = self._grant_for(db, session, lease["representation_grant_id"],
                                    "autonomous", lease["control_domain"])
            if lease["control_domain"] not in compliance["allowed_control_domains"]:
                raise CoreDenied("compliance_domain_denied")
            if not any(auth["controller_id"] == authenticated_controller_id
                       and "autonomous" in auth["allowed_presence_modes"]
                       and lease["control_domain"] in auth["allowed_control_domains"]
                       for auth in policy["controller_authorizations"]):
                raise CoreDenied("controller_not_authorized")
            edge = self._need(db.execute("SELECT * FROM edges WHERE edge_id=?",
                                         (lease["edge_id"],)).fetchone(), "edge")
            slot = self._device_guard(db, lease["edge_id"])
            if (edge["boot_id"] != lease["edge_boot_id"]
                    or not self._renewal_allowed(db, edge, slot, lease["session_id"], lease.get("device_epoch"))
                    or lease["control_domain"] not in json.loads(edge["domains"])):
                raise CoreDenied("renewal_mode_unsupported")
            scope = self._lease_records(db, lease["session_id"], domain=lease["control_domain"])
            if len([item for item in scope if item["status"] == "active"]) != 1:
                raise CoreDenied("lease_record_invalid")
            counter = db.execute("SELECT current_generation FROM lease_generations "
                                 "WHERE session_id=? AND control_domain=?",
                                 (lease["session_id"], lease["control_domain"])).fetchone()
            if (counter is None or counter[0] != lease["generation"]
                    or lease["generation"] > _MAX_GENERATION - 1):
                raise CoreDenied("lease_record_invalid")
            old_until = _dt(lease["valid_until"])
            until = min(now + timedelta(milliseconds=lease["renewal_window_ms"]),
                        _dt(grant["valid_until"]))
            if until <= old_until:
                raise CoreDenied("lease_not_extendable")
            updated = dict(lease, valid_until=_stamp(until), last_authorized_at=_stamp(now),
                           installation_sequence=expected_installation_sequence + 1)
            self._opt_in_record(updated)
            db.execute("UPDATE leases SET record=? WHERE lease_id=?", (_json(updated), lease_id))
            self._enqueue(db, edge["edge_id"], {
                "kind": "edge.authority_install", "edge_id": edge["edge_id"],
                "edge_boot_id": edge["boot_id"], "session_id": lease["session_id"],
                "control_domain": lease["control_domain"], "generation": lease["generation"],
                "installation_sequence": updated["installation_sequence"], "lease_id": lease_id,
                "controller_id": authenticated_controller_id, "lease_valid_until": updated["valid_until"],
                "max_local_ttl_ms": lease["max_local_ttl_ms"],
                **({"device_epoch": lease["device_epoch"]} if "device_epoch" in lease else {}),
            })
            self._audit(db, lease["session_id"], "lease.renewed", "operation_" + uuid4().hex,
                        lease_id=lease_id, controller_id=authenticated_controller_id,
                        grant_id=lease["representation_grant_id"], control_domain=lease["control_domain"],
                        data={"prior_sequence": expected_installation_sequence,
                              "new_sequence": updated["installation_sequence"],
                              "prior_valid_until": lease["valid_until"],
                              "valid_until": updated["valid_until"], "generation": lease["generation"],
                              "renewal_window_ms": lease["renewal_window_ms"],
                              "max_local_ttl_ms": lease["max_local_ttl_ms"],
                              "last_authorized_at": updated["last_authorized_at"],
                              "edge_id": edge["edge_id"], "edge_boot_id": edge["boot_id"],
                              "session_policy_id": policy["policy_id"],
                              "session_policy_version": policy["version"],
                              "compliance_policy_id": compliance["policy_id"],
                              "compliance_policy_version": compliance["version"],
                              "outcome": "core_authorized",
                              **({"device_epoch": lease["device_epoch"]} if "device_epoch" in lease else {})})
            return updated

    def revoke_grant(self, grant_id: str) -> None:
        """Revoke local authority and queue Edge updates for the trusted integration."""
        with self._transaction() as db:
            row=self._need(db.execute("SELECT record FROM grants WHERE grant_id=?",(grant_id,)).fetchone(),"grant")
            grant=json.loads(row["record"])
            if grant["status"]=="revoked":
                return
            grant["status"]="revoked"
            db.execute("UPDATE grants SET record=? WHERE grant_id=?",(_json(grant),grant_id))
            corr="operation_"+uuid4().hex
            sessions=db.execute("SELECT * FROM sessions").fetchall()
            for session in sessions:
                if grant_id not in json.loads(session["grant_ids"]):
                    continue
                self._audit(db,session["session_id"],"representation_grant.revoked",corr,grant_id=grant_id)
                for lease in self._lease_records(db,session["session_id"]):
                    if lease["status"]=="active" and lease["representation_grant_id"]==grant_id:
                        self._revoke_lease(db,lease,"grant_revoked",corr)
                slot = self._need(db.execute("SELECT * FROM device_slots WHERE edge_id=?",
                                             (session["edge_id"],)).fetchone(), "device_slot")
                if (slot["state"] == "held" and slot["session_id"] == session["session_id"]
                        and not self._has_supporting_grant(db, session)):
                    self._fence_for_lifecycle(db, session, slot, "all_supporting_grants_lost", corr, "grant_loss")
                elif session["status"]=="active" and not any(
                    self._grant_works(db,session,gid,session["presence_mode"]) for gid in json.loads(session["grant_ids"])):
                    self._suspend(db,session,"grant_revoked",corr)

    def owner_disconnected(self, session_id: str) -> None:
        """Trusted simulator's explicit human-loss signal; not a heartbeat detector."""
        with self._transaction() as db:
            session=self._session(db,session_id)
            if session["status"]!="active" or session["presence_mode"] not in ("bridge","totalmersion"):
                raise CoreDenied("no_live_owner_mode")
            self._suspend(db,session,"owner_disconnected", "operation_"+uuid4().hex)

    def revoke_session_control(self, session_id: str, reason: str = "runtime_control_revoked") -> None:
        with self._transaction() as db:
            session=self._session(db,session_id)
            if session["status"]=="ended":
                raise CoreDenied("session_ended")
            corr="operation_"+uuid4().hex
            self._suspend(db,session,reason,corr)
            self._audit(db,session_id,"runtime_control.revoked",corr,data={"reason":reason})

    def session_snapshot(self, session_id: str) -> dict:
        with self._transaction(allow_clock_fault=True) as db:
            row=self._session(db,session_id)
            obj={"session_id":row["session_id"],"owner_id":row["owner_id"],
                 "representation_subject_id":row["representation_subject_id"],"edge_id":row["edge_id"],
                 "session_status":row["status"],"presence_mode":row["presence_mode"],
                 "operational_state":row["operational_state"],"representation_grant_ids":json.loads(row["grant_ids"]),
                 "created_at":row["created_at"]}
            if row["policy_id"]:
                obj.update(session_policy_id=row["policy_id"],session_policy_version=row["policy_version"],
                           compliance_policy_id=row["compliance_id"],compliance_policy_version=row["compliance_version"])
            _validate("session",obj)
            return obj

    def active_leases(self, session_id: str) -> list[dict]:
        with self._transaction(allow_clock_fault=True) as db:
            self._session(db,session_id)
            return [r for r in self._lease_records(db,session_id) if r["status"]=="active"]

    def events(self, session_id: str) -> list[dict]:
        with self._transaction(allow_clock_fault=True) as db:
            self._session(db,session_id)
            rows=db.execute("SELECT record FROM events WHERE session_id=? ORDER BY session_sequence",(session_id,)).fetchall()
            return [json.loads(r["record"]) for r in rows]

    def pending_edge_updates(self, edge_id: str) -> list[tuple[int,dict]]:
        with self._transaction(maintain_held=True, allow_clock_fault=True) as db:
            rows=db.execute("SELECT update_id,payload FROM edge_outbox WHERE edge_id=? AND acknowledged=0 ORDER BY update_id",(edge_id,)).fetchall()
            return [(r["update_id"],json.loads(r["payload"])) for r in rows]

    def acknowledge_edge_update(self, update_id: int, edge_id: str) -> None:
        """Trusted simulator only; a real transport must authenticate an Edge ACK."""
        with self._transaction(allow_clock_fault=True) as db:
            db.execute("UPDATE edge_outbox SET acknowledged=1 WHERE update_id=? AND edge_id=?",(update_id,edge_id))
