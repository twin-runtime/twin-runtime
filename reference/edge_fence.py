"""Reference-only authority fencing and command checks for one Edge boot.

Not production robot safety. The host MUST authenticate Core messages and
controller transports before calling this class. The host MUST establish a
trusted UTC clock, supply a fresh authenticated boot epoch, enforce physical
OEM safety separately, and arrange the Core registration/revocation protocol.
This class does not forward commands to hardware or prove transport identity.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import threading
import time
from typing import Callable, Iterable

from jsonschema import Draft202012Validator

from .schema_validation import required_format_checker


_MAX_SAFE_INTEGER = 2**53 - 1
_SCHEMA_DIR = Path(__file__).resolve().parents[1] / "spec" / "v0.1"
_COMMAND_SCHEMA = json.loads((_SCHEMA_DIR / "command-envelope.schema.json").read_text())
_EDGE_SCHEMA = json.loads((_SCHEMA_DIR / "edge-authority.schema.json").read_text())
_COMMAND_VALIDATOR = Draft202012Validator(_COMMAND_SCHEMA, format_checker=required_format_checker())
_EDGE_VALIDATOR = Draft202012Validator(_EDGE_SCHEMA, format_checker=required_format_checker())


@dataclass(frozen=True)
class Watermark:
    generation: int
    installation_sequence: int
    kind: str
    lease_id: str | None = None
    controller_id: str | None = None
    lease_valid_until: datetime | None = None
    deadline_mono: float | None = None
    device_epoch: int | None = None
    max_local_ttl_ms: int | None = None
    retirement_reason: str | None = None


class EdgeFenceState:
    """In-memory reference fencing state; thread-safe within one process.

    `supported_control_domains` is local trusted configuration, not a claim
    made by an unauthenticated remote party. Empty configuration denies all.

    `execution_class` is trusted provisioning for this boot. Only exact
    "digital" opts out of physical-device fencing. A physical boot accepts
    authority for one device epoch and Session; transfer is not implemented.

    `trusted_wall_clock` MUST return aware UTC datetime when synchronized, or
    None when not trusted. An observed clock failure or regression retires all
    installed generations for this boot; recovery needs fresh authority.
    Any observed backward step is a fault, without tolerance. A corrected
    clock after a forward UTC jump may prevent new installs until it reaches
    the last trusted observation or the host establishes a fresh registered
    boot with trustworthy time. Never reuse a boot to bypass this check.
    The host monotonic clock must report seconds with sufficient precision
    to represent local deadlines; UTC/expiry comparisons use datetime's
    microsecond resolution. Insufficient deadline precision fails closed.
    The existing Edge wire schema has no upper TTL limit. The reference
    deadline is bounded by the trusted absolute expiry as well as local TTL;
    any schema-level TTL maximum is a separate protocol decision.
    Observed expiry retires the affected generation. This is observation-driven
    reference enforcement, not a hardware watchdog or safe-state confirmation.
    No network authentication is performed by this class.
    """

    def __init__(
        self,
        edge_id: str,
        edge_boot_id: str,
        *,
        supported_control_domains: Iterable[str] = (),
        execution_class: str | None = "physical",
        monotonic_clock: Callable[[], float] = time.monotonic,
        trusted_wall_clock: Callable[[], datetime | None] | None = None,
    ):
        if not edge_id or not edge_boot_id:
            raise ValueError("Edge identity and boot epoch required")
        self.edge_id = edge_id
        self.edge_boot_id = edge_boot_id
        self._execution_class = "digital" if type(execution_class) is str and execution_class == "digital" else "physical"
        self.supported_control_domains = frozenset(supported_control_domains)
        if any(not isinstance(d, str) or not d for d in self.supported_control_domains):
            raise ValueError("Every declared control domain must be non-empty")
        self._monotonic_clock = monotonic_clock
        self._trusted_wall_clock = trusted_wall_clock
        self._lock = threading.Lock()
        self._marks: dict[tuple[str, str], Watermark] = {}
        self._seen_commands: dict[tuple[str, str], set[str]] = {}
        self._device_mark: tuple[int, str] | None = None
        self._last_clock_sample: tuple[datetime, float] | None = None

    @property
    def execution_class(self) -> str:
        """Boot-scoped trusted classification; changing it requires a new instance."""
        return self._execution_class

    def _device_denial(self, device_epoch: int | None, session_id: str) -> str | None:
        """Check under _lock without changing the boot's device watermark."""
        if type(device_epoch) is not int or not 1 <= device_epoch <= _MAX_SAFE_INTEGER:
            return "device_state_unverified"
        if self._device_mark is not None:
            previous_epoch, previous_session = self._device_mark
            if device_epoch < previous_epoch:
                return "device_epoch_stale"
            if device_epoch > previous_epoch:
                return "device_transfer_pending"
            if session_id != previous_session:
                return "device_epoch_conflict"
        return None

    def _retire(self, key: tuple[str, str], reason: str) -> None:
        """Under _lock, retain the watermark and first local retirement reason."""
        mark = self._marks[key]
        if mark.kind == "edge.authority_install" and mark.retirement_reason is None:
            self._marks[key] = replace(mark, retirement_reason=reason)

    def _clock_sample(self) -> tuple[float, datetime, float] | None:
        """Under _lock, observe one conservative, nonregressing clock sample."""
        try:
            before = self._monotonic_clock()
            if self._trusted_wall_clock is None:
                raise ValueError("untrusted UTC clock")
            wall = self._trusted_wall_clock()
            if not isinstance(wall, datetime) or wall.utcoffset() is None:
                raise ValueError("untrusted UTC clock")
            wall = wall.astimezone(timezone.utc)
            after = self._monotonic_clock()
            if any(type(value) not in (int, float) or not math.isfinite(value)
                   for value in (before, after)):
                raise ValueError("untrusted monotonic clock")
            if any(float(value) != value for value in (before, after)):
                raise ValueError("monotonic clock cannot be represented safely")
            before, after = float(before), float(after)
            if after < before:
                raise ValueError("monotonic clock regressed during observation")
            if self._last_clock_sample is not None:
                last_wall, last_mono = self._last_clock_sample
                if wall < last_wall or before < last_mono:
                    raise ValueError("clock regressed")
        except Exception:
            # Clock providers are trusted local inputs, shared across every
            # domain. Do not retain only the generation that detected the fault.
            for key in self._marks:
                self._retire(key, "clock_untrusted")
            return None
        self._last_clock_sample = (wall, after)
        return before, wall, after

    def _expiry_denial(self, key: tuple[str, str],
                       wall: datetime, mono: float) -> str | None:
        """Under _lock, retire the matching installed generation if expired."""
        mark = self._marks[key]
        if mark.retirement_reason is not None:
            return mark.retirement_reason
        if (mark.deadline_mono is None or mark.lease_valid_until is None or
                mono >= mark.deadline_mono or wall >= mark.lease_valid_until):
            self._retire(key, "expired")
            return "expired"
        return None

    @staticmethod
    def _parse_utc(timestamp: str) -> datetime | None:
        try:
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if dt.utcoffset() is None:
                return None
            return dt.astimezone(timezone.utc)
        except (ValueError, AttributeError, TypeError, OverflowError):
            return None

    def accept_from_authenticated_core(self, message: dict) -> bool:
        """Legacy bool interface. Caller must authenticate the Core endpoint."""
        ok, _ = self.install_authority(message)
        return ok

    def install_authority(self, message: dict) -> tuple[bool, str]:
        """Install or revoke authority atomically; reject stale messages."""
        if not isinstance(message, dict) or not _EDGE_VALIDATOR.is_valid(message):
            return False, "malformed"
        if message.get("edge_id") != self.edge_id or message.get("edge_boot_id") != self.edge_boot_id:
            return False, "wrong_edge_epoch"
        kind = message.get("kind")
        if kind not in ("edge.authority_install", "edge.authority_revoke"):
            return False, "unsupported_message"
        domain = message["control_domain"]
        if domain not in self.supported_control_domains:
            return False, "domain_unsupported"
        gen = message["generation"]
        seq = message["installation_sequence"]
        key = (message["session_id"], domain)
        with self._lock:
            device_epoch = message.get("device_epoch") if self.execution_class == "physical" else None
            if self.execution_class == "physical":
                denial = self._device_denial(device_epoch, message["session_id"])
                if denial is not None:
                    return False, denial
            previous = self._marks.get(key)
            if previous is None:
                if seq != 1:
                    return False, "stale_installation"
            elif gen < previous.generation:
                return False, "stale_generation"
            elif gen == previous.generation:
                if previous.kind != "edge.authority_install" or kind != "edge.authority_install":
                    return False, "revoked"
                if seq <= previous.installation_sequence:
                    return False, "stale_installation"
                if (message.get("lease_id"), message.get("controller_id")) != (previous.lease_id, previous.controller_id):
                    return False, "lease_mismatch"
                if previous.retirement_reason is not None:
                    return False, previous.retirement_reason
            elif seq != 1:
                return False, "stale_installation"

            if kind == "edge.authority_install":
                # Reject older generation's Lease reuse, including across revocation.
                if previous is not None and gen > previous.generation and message["lease_id"] == previous.lease_id:
                    return False, "lease_reused"
                until = self._parse_utc(message["lease_valid_until"])
                if until is None:
                    return False, "malformed"
                # Schema-valid integral JSON numbers have the same numeric TTL.
                ttl_ms = int(message["max_local_ttl_ms"])
                sample = self._clock_sample()
                if sample is None:
                    return False, "clock_untrusted"
                before, wall_now, after = sample
                # Even an eligible higher-generation proposal can observe the
                # old generation's expiry. Keep that local fact if the proposed
                # install then fails, without blocking a legitimate replacement.
                denial = None
                if previous is not None and previous.kind == "edge.authority_install":
                    denial = self._expiry_denial(key, wall_now, after)
                if previous is not None and gen == previous.generation:
                    # Check the old authorization before the extension fields.
                    # Expiry or a clock fault cannot be undone by this message.
                    if denial is not None:
                        return False, denial
                    if ttl_ms != previous.max_local_ttl_ms:
                        return False, "ttl_mismatch"
                    if until <= previous.lease_valid_until:
                        return False, "expiry_not_extended"
                    ttl_ms = previous.max_local_ttl_ms
                remaining = (until - wall_now).total_seconds()
                if remaining <= 0:
                    return False, "expired"
                # The UTC bound is finite. Cap before division so an unusually
                # large schema-valid integer TTL cannot overflow float conversion.
                duration = remaining if ttl_ms >= remaining * 1000 else ttl_ms / 1000.0
                deadline = before + duration
                # Do not let floating-point rounding extend the authorized
                # interval, including when a clock has insufficient precision.
                if math.isfinite(deadline) and deadline - before > duration:
                    deadline = math.nextafter(deadline, -math.inf)
                if not math.isfinite(deadline) or after >= deadline:
                    return False, "expired"
                mark = Watermark(gen, seq, kind, message["lease_id"], message["controller_id"], until, deadline,
                                 device_epoch=device_epoch, max_local_ttl_ms=ttl_ms)
                if previous is None or gen != previous.generation:
                    self._seen_commands[key] = set()
            else:
                # Tombstone keeps previous Lease ID only to detect immediate reuse.
                retired_lease_id = previous.lease_id if previous is not None else None
                mark = Watermark(gen, seq, kind, retired_lease_id, None, device_epoch=device_epoch)
                self._seen_commands.pop(key, None)
            # Pin only after every domain/Lease check succeeds. A revoke can be
            # the first accepted message, but never installs command authority.
            if self.execution_class == "physical":
                self._device_mark = (device_epoch, message["session_id"])
            self._marks[key] = mark
        return True, "accepted"

    def check_command(self, envelope: dict, authenticated_controller_id: str | None) -> tuple[bool, str]:
        """Validate one command and record its ID after all checks pass.

        Does not execute the action or implement an OEM safety decision.
        """
        if not isinstance(envelope, dict) or not _COMMAND_VALIDATOR.is_valid(envelope):
            return False, "malformed"
        if not isinstance(authenticated_controller_id, str) or authenticated_controller_id != envelope["controller_id"]:
            return False, "controller_mismatch"
        if envelope["control_domain"] not in self.supported_control_domains:
            return False, "domain_unsupported"
        key = (envelope["session_id"], envelope["control_domain"])
        with self._lock:
            mark = self._marks.get(key)
            if mark is None:
                return False, "no_authority"
            if self.execution_class == "physical":
                if self._device_mark is None:
                    return False, "device_state_unverified"
                denial = self._device_denial(mark.device_epoch, envelope["session_id"])
                if denial is not None:
                    return False, denial
            if mark.kind == "edge.authority_revoke":
                return False, "revoked"
            if envelope["lease_generation"] != mark.generation:
                return False, "stale_generation"
            if envelope["lease_id"] != mark.lease_id or authenticated_controller_id != mark.controller_id:
                return False, "lease_mismatch"
            if mark.retirement_reason is not None:
                return False, mark.retirement_reason
            sample = self._clock_sample()
            if sample is None:
                return False, "clock_untrusted"
            _, wall_now, after = sample
            denial = self._expiry_denial(key, wall_now, after)
            if denial is not None:
                return False, denial
            already_seen = self._seen_commands.setdefault(key, set())
            if envelope["command_id"] in already_seen:
                return False, "duplicate_command"
            already_seen.add(envelope["command_id"])
            return True, "accepted"

    def observe_authorities(self) -> dict[tuple[str, str], Watermark]:
        """Observe retirement/expiry without consuming a command or granting authority."""
        with self._lock:
            sample = self._clock_sample()
            if sample is not None:
                _, wall, after = sample
                for key, mark in self._marks.items():
                    if mark.kind == "edge.authority_install":
                        self._expiry_denial(key, wall, after)
            return dict(self._marks)

    def snapshot(self, session_id: str, control_domain: str) -> Watermark | None:
        with self._lock:
            return self._marks.get((session_id, control_domain))

    def device_snapshot(self) -> tuple[int, str] | None:
        """Boot-local fencing watermark, not confirmed physical control."""
        with self._lock:
            return self._device_mark
