# RFC-0006: Bounded Core Control Lease Renewal

**Status:** Accepted
**Date:** 2026-12-16
**Target:** v0.1 experimental reference implementation
**Scope Issue:** [Issue #13](https://github.com/twin-runtime/twin-runtime/issues/13) (related physical-device context: [Issue #6](https://github.com/twin-runtime/twin-runtime/issues/6))
**Related:** [RFC-0001](RFC-0001-session-representation-control-lease.md), [RFC-0003](RFC-0003-command-lease-grant-session.md), [RFC-0004](RFC-0004-physical-device-session-exclusivity.md); proposed RFC-0005 remains separate.

## 1. Motivation and scope

A still-authorized Controller needs to extend a short-lived Control Lease without changing its identity or producing a handover on every refresh. Issuance remains the operation for new or changed authority. Renewal is a distinct, bounded authorization decision by Core; it does not prove installation or execution at Edge.

This RFC defines only the renewal-specific subset of RFC-0003. Acceptance does not approve any other part of RFC-0003 or RFC-0005. The accepted physical exclusivity requirements of RFC-0004 remain controlling.

The first implementation (7.3a) is opt-in, Autonomous, explicitly digital, and uses the existing trusted local Python host boundary. A separate 7.3b experiment may enable simulated physical-class Edges under the same contract and existing held-slot prerequisites. Neither slice adds human-control renewal, transport authentication, offline authority, verified physical transfer or recovery, live operator identity, stream leases, OEM integration, Marketplace logic, or a hardware safety claim. Legacy issue and handover remain available; all new issuance follows the generation reservation below.

## 2. Reference API and persistent contract

```python
issue_lease(..., requested_seconds=30, max_local_ttl_ms=1500,
            renewable=False) -> dict
renew_lease(lease_id: str, authenticated_controller_id: str, *,
            expected_installation_sequence: int) -> dict
```

This is a Python reference API, not a network endpoint. A trusted host establishes the principal outside these functions. `renewable` MUST be a strict boolean. False or omitted is non-renewable. Opt-in requires current Autonomous authorization and explicitly enabled Edge class. No automatic renewal loop inside Core.

A successful call returns the committed Lease record. It establishes Core authorization and enqueue only. Renewal accepts no caller-supplied time, expiry, generation, replacement Controller, Grant, device epoch or scope.

| Field | Renewal rule |
| --- | --- |
| Lease, Session, Controller, Representation Grant, Control Domain | Fixed |
| Edge ID, Edge boot, device epoch if applicable | Fixed; current provisioned state must agree |
| Generation | Fixed; must match current durable scope generation |
| Installation sequence | Starts at 1; increments exactly once per committed renewal; strict integer 1..2^53-1 |
| `issued_at` | Original issuance time; unchanged |
| `renewal_window_ms` | Fixed opt-in window `min(requested_seconds * 1000, max_local_ttl_ms)` |
| `last_authorized_at` | Trusted Core issuance/renewal observation; initially equals `issued_at` |
| `max_local_ttl_ms` | Fixed; changes require explicit replacement |
| `valid_until` | Strictly extended, bounded as specified below |
| status | Active and temporally valid; no revival of terminal authority |

Add two optional properties to the persisted Control Lease JSON schema only: `renewal_window_ms` (integer, 1..60000), and `last_authorized_at` (date-time). Both MUST be present or both absent; enforce bidirectional Draft 2020-12 `dependentRequired`. Runtime additionally requires strict Python integer types (reject bool and floats, including `1500.0`), correct date-time parsing, and `window <= max_local_ttl_ms`. Require `issued_at <= last_authorized_at < valid_until <= last_authorized_at + window`, with `issued_at == last_authorized_at` at sequence 1. Scope, immutable values and row consistency are validated in Core, not inferred from schema success.

The existing JSON storage is reused; no new SQL table is required. Records with neither property remain legacy; partial or inconsistent opt-in records MUST fail closed, not be reclassified as legacy. Validate reopening/upgrading existing stores. Older readers with strict schemas may not read opt-in records; downgrade MUST NOT strip markers or reset counters to regain authority.

## 3. Time and renewal bounds

For initial opt-in issuance and every renewal, let `now` be the trusted serialized Core authorization observation and `window` the fixed renewal window. The proposed expiry is `min(now + window, current_grant.valid_until)`. Require positive remaining validity. Renewal additionally requires `now < old_valid_until < proposed_valid_until`; equality or a non-extending Grant cap denies. Do not accumulate windows from old expiry or renew a terminal Lease. Non-opt-in issuance preserves its existing expiry behavior.

Core uses trusted UTC and its existing lifecycle/time watermark; Edge independently enforces trusted absolute expiry and a local monotonic deadline. Delivery may arrive too late. No network clock-synchronization bound, refresh cadence, instantaneous remote revoke, or SLA is established by this RFC. The later simulator must measure timing and reconnect behavior rather than infer guarantees from the default 1500 ms TTL.

## 4. Atomic authorization and invalidation

Renew under the existing exclusive Core database ownership and serialized operation lock. Safety maintenance remains committed even if the request denies. After the ordinary maintenance commit and before the short renewal mutation transaction, take a fresh trusted time/lifecycle observation. Update the operation time and persistent `runtime_clock` watermark with the same rules as ordinary maintenance. Commit discovered time faults, expirations and quarantine before denial. Reload and revalidate state under the same lock. No external I/O inside authorization; this is a Core linearization point, not an Edge transaction.

Within the atomic mutation:

1. Authenticate the Controller, validate the exact Lease, opt-in marker and current sequence (compare-and-set); reject mismatched or invalid records without revealing sensitive metadata to unauthorized principals.
2. Require exactly one active Lease in its Session/domain scope, matching durable generation, active Session, currently Autonomous Presence Mode, and unexpired Lease.
3. Re-resolve the exact original Grant and current active versioned Session and Compliance Policies. Apply the same current authorization checks as issuance, including owner/subject, allowed domains and modes, capability, trusted Grant membership/time and enforceable restrictions. No substitution of Controller or Grant.
4. Re-read Edge identity, boot, class and domain capabilities. In 7.3a only explicitly digital Edges with no physical epoch may issue opt-in or renew. In 7.3b, simulated physical opt-in also requires the same holder Session, matching device epoch, `held` slot and no pending transfer, quarantine or expired hold. Renewal does not acquire or release a slot or change its epoch.
5. Enforce all time, sequence and generation bounds; validate the complete updated record. Atomically update that record, enqueue exactly one `edge.authority_install`, and append exactly one `lease.renewed` event. All three commit or roll back together. No new issuance, revoke or handover event from an ordinary renewal.

Use shared authorization checks or test their equivalence to issuance. Concurrent replacement and renewal serialize at the same Core boundary. If replacement commits first, old-ID renewal denies. If renewal commits first, subsequent replacement revokes the old Lease, retires its undelivered installs and creates new authority at a higher generation. Failed replacement rolls back its own writes, not earlier maintenance or renewal.

**Counter bounds:** Let MAX = 2^53-1. Every newly issued active generation, including ordinary issuance, MUST reserve one increment for revocation (`generation <= MAX-1`). Preflight the complete replacement transaction, including revoke and new issuance increments; never wrap or reset. Sequence exhaustion denies renewal. An active record or authoritative scope counter without revocation capacity MUST fail closed, preserve durable device state and deny new authority/delivery until explicitly reconciled. At startup validate both the active record generation and durable scope counter, including their agreement, before serving traffic. A scope at MAX with no active Lease may reopen but MUST NOT issue further authority. No automatic counter repair, remote safe-state claim, or reuse is allowed.

**Invalidation:** Existing policy, Grant, Presence Mode, boot, capability, release, Session-end, suspension, revocation and clock/lifecycle invalidators retain precedence. Invalidation of an opt-in Lease atomically retires its undelivered pending installs using exact Lease, Session, domain, Edge and generation identity while retaining unrelated scopes and the higher-generation revoke. An already in-flight message cannot be recalled; only its own bounded authorization can apply before Edge sees the tombstone. No instant remote-stop guarantee.

**Restart:** Preserve C-1B physical quarantine on Core restart. Before serving traffic, validate opt-in markers and active scope counter invariants; revoke retained active opt-in digital Leases, advance generation, retire their queued installs and record restart cause. Require fresh authorized issuance. Legacy digital records without opt-in markers retain their existing path subject to the counter reservation. The general legacy digital Lease restart lifecycle is unchanged in 7.3a and is outside this RFC’s restart cleanup scope. Never clear a physical slot by renewal or restart. Rebooted Edge requires its own registered boot identity.

`active_leases()` is a record-status snapshot, not a temporally valid or effective-control query. New operations must check time and authority explicitly. General expiry sweeps, effective state/UI and delivery cause codes remain separate work.

## 5. Concurrency, delivery and reconciliation

The expected installation sequence is a strict integer compare-and-set. Only one caller can commit against a particular sequence. If a response is lost, the trusted host may inspect the original Lease and scope. If it is still active, authorized and valid with exactly expected+1, the committed state may be recognized without attributing it to a particular caller or asserting delivery. If sequence is still expected and authority remains valid, retry only the original expected value. For later sequences, invalidated/missing/superseded records, failed authentication or unknown state, stop and explicitly reconcile. Never blindly retry with an advanced sequence to compensate for a lost response. Network request IDs and authenticated ACK are deferred.

Reuse existing Edge install and command messages; the new persistent fields do not travel over the wire. The initial install MUST be sequence 1; higher sequences may skip intermediate installs only if the matching prior authority remains live. Continue enforcing existing Edge generation, identity, replay, time and immutable TTL checks, as implemented in the reference baseline. A valid renewal preserves command deduplication and Lease identity; valid distinct in-flight commands can still execute under the current authority. No installation sequence on the command wire format. Duplicate installs cannot restart a deadline. An expired/rejected Edge authority cannot be made live by renewal; any replacement must explicitly reauthorize and use a new generation.

The trusted in-process fixture delivers the initial install before later updates, without coalescing it away. Deliberately model delayed, reordered, lost and duplicate messages. A rejection or ambiguous delivery MUST be distinct from Core success and stop the renewal loop. Existing delivery acknowledgement is not proof of installation or effective physical control. External transport, authenticated delivery evidence, independently bounded watchdogs and adapter cancellation/safe behavior need separate design and validation.

## 6. Audit and errors

A committed `lease.renewed` event includes Lease, Session, Controller, Grant, domain and correlation ID, prior/new sequence and expiry, fixed generation/window/TTL, trusted authorization time, Edge/boot, device epoch if applicable, active policy IDs/versions and outcome `core_authorized`. Append atomically with the Lease and outbox record. Denials MUST be machine-readable, with stable reasons where applicable (e.g. `lease_not_renewable`, `lease_expired`, `lease_sequence_mismatch`, `lease_not_extendable`, `installation_sequence_exhausted`, `renewal_mode_unsupported`). For an authenticated and authorized caller, a valid non-renewable record MUST deny with `lease_not_renewable`; a corrupt or internally inconsistent opt-in record MUST deny with `lease_record_invalid`. Unauthorized callers MUST NOT receive record-specific diagnostic information. No successful renewal event or install mutation on denial; independent safety maintenance can commit. General denial audit and delivery/expiry settlement events are separate contracts.

## 7. Acceptance criteria

Use deterministic test clocks, temporary persistent SQLite and real reference Core/Edge. Inspect records, counters, outbox, events, Edge decisions and relevant device slot/epoch. No sleeps as proof of time boundaries. Run common/digital tests plus physical opt-in denial and legacy regressions in 7.3a; rerun the matrix with simulated physical opt-in in 7.3b.

| ID | Required behavior |
| --- | --- |
| R01 | Initial opt-in and 3 timely renewals retain identity/generation/issued_at/window, advance seq 1..4 and emit 3 renewals, no handover. |
| R02 | Valid in-flight distinct command accepted after installed renewal; duplicate denied. |
| R03 | Concurrent CAS duplicates commit at most one update/event/install. |
| R04 | Expiry equality, Grant cap, non-extension, malformed input or exhausted counter denies mutation. |
| R05 | Late delivery at prior Edge deadline or absolute expiry denies; no revival. |
| R06 | Missing first install cannot bootstrap from seq >1; live sequence gaps allowed; duplicate/reordered install cannot extend unauthorized state. |
| R07 | Wrong principal, scope, boot, class, domain, generation, holder or corrupt record denies. |
| R08 | Grant revocation, policy-version or mode change, release, admin revoke, Session end, hold deadline and clock fault: test both serialization orders; prior invalidation denies renewal, later invalidation advances generation and preserves quarantine; delayed delivery after tombstone denies. |
| R09 | Core restart, Edge reboot and invalid reused identity follow restart rules; fresh issue required; physical exclusivity preserved. |
| R10 | Core or Edge clock trust loss/regression and recovery, and a prior deadline passing during install evaluation, fail closed. Lifecycle maintenance commits even on denial; retired Edge authority never revives. |
| R11 | Inject fault between update, outbox and audit; all renewal writes roll back, prior maintenance persists. |
| R12 | Independent digital Sessions/domains and devices stay isolated; contested physical Session denied. |
| R13 | Legacy records, false/omitted opt-in, ordinary handover and demo regressions work; Bridge/TotalMersion opt-in denies. |
| R14 | Delay, loss and disconnection never grant fresh local authority or release a physical slot. |
| R15 | Existing Edge expiry, clock, sequence and replay regressions remain green; observed retirement cannot be reversed within the same generation. |
| R16 | Same-generation TTL changes and non-extending expiry deny without changing the existing live deadline or watermark. |
| R17 | Invalidation retires the exact pending installs; in-flight updates remain time-bounded, then deny after tombstone. |
| R18 | Reserve checked for all issue paths, including replacement and startup; inactive terminal scope can reopen but cannot issue. |
| R19 | Missing either paired field, invalid window or timestamp, strict runtime type violations (including bool and integral floats), and inconsistent records deny; partial markers are never legacy. Valid legacy and complete opt-in records round-trip on upgrade/reopen. |
| R20 | Exercise both issue/renew serialization orders and failed replacement rollback. |
| R21 | Lost response reconciles by original sequence only; no fabricated Edge effectiveness. |
| R22 | Crossing time/lifecycle bound between maintenance and mutation denies safely; fresh observation persists watermark or fault. |

All relevant full-suite and required CI jobs must pass before ordinary implementation merge; report exact head, platform and limitations. Keep compatibility and experimental scope explicit.

## 8. Alternatives, trade-offs and decision sequence

- Reissuing at every refresh is simpler but changes authority identity and interrupts in-flight command continuity; retain it only for actual replacements.
- Unlimited extension or offline extension cannot provide the proposed time-bounded authority contract. Deferred offline architecture needs its own explicit authority decision.
- Narrow independent renewal RFC rather than accepting all of RFC-0003: allows a thin E2E experiment while leaving unverified human liveness, transport and full protocol requirements open.
- Fail-closed handling can reduce availability under clock or delivery faults. Measure actual host and simulator conditions before relaxing rules through a new architecture decision.

After an explicit maintainer decision under the RFC process: 7.3a digital reference renewal, then 7.3b simulated physical renewal. Decide Core topology/offline authority before verified physical transfers; pursue a thin transport/simulator slice with measured timing and reconnect failures. RFC-0005/C-1C remains separate. No claim of implementation, hardware effectiveness, or physical safety certification follows from acceptance of this RFC.
