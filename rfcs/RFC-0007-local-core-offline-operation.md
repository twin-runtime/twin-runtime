# RFC-0007: Local Core Architecture and Bounded Offline Operation

**Status:** Accepted  
**Date:** 2026-12-28  
**Target:** v0.1 experimental reference implementation  
**Scope Issue:** [Issue #17](https://github.com/twin-runtime/twin-runtime/issues/17)  
**Related:** [RFC-0004](RFC-0004-physical-device-session-exclusivity.md), [RFC-0006](RFC-0006-core-lease-renewal.md). RFC-0005 remains a separate draft proposal for verified device fencing and recovery.

## 1. Motivation and scope

A Twin deployed at a venue or other local site should be able to continue an explicitly authorized Autonomous session when internet connectivity is lost, provided that its local authorization and execution components remain available.

This RFC proposes the topology, authorization boundaries and failure behavior for a single Local Core deployment. The initial reference experiment uses one simulated physical-class device. Local execution must preserve the accepted device exclusivity requirements of RFC-0004 and the bounded renewal rules of RFC-0006.

The proposal separates loss of internet connectivity from loss of the Core–Edge channel. Offline operation is a connectivity condition, not an additional Presence Mode.

The terms MUST and MUST NOT describe proposed requirements. Acceptance would establish the contract, not certify its implementation or physical safety.

## 2. Topology and authority

Each physical device MUST have exactly one authoritative Core at a time. Core is the serialized decision point for device occupancy, Sessions, Representation Grants, policies, Control Leases and device epochs.

The first experiment uses a single trusted host with separate Core and Edge processes, a local Autonomous Controller, a durable Core database and a simulated device adapter.

| Component | Responsibility |
|---|---|
| Local administrator / trusted launcher | Configure device-to-Core assignment, local identities, policies, the Grant and the experimental environment. |
| Local Core | Authorize and revoke control, enforce occupancy and maintain persistent state and audit. |
| Autonomous Controller | Select actions within the authorized domains and request permitted renewals. |
| Edge | Enforce installed authority, time limits, boot identity, generation, epoch and command checks. |
| Device adapter | Manage execution, queued actions, interruption and observed execution outcomes. |
| Optional external services | Provide features or observations through separate integrations. They are not required for local authorization in this experiment. |

A local database ownership lock protects the database used by the assigned Core. Independent copies of that database do not provide coordination between Core instances. This RFC does not authorize migration, automatic failover, restoration from a backup as a new authority or concurrent writers.

### 2.1 Trusted-host experimental boundary

Before starting the experiment, the trusted launcher MUST assign Edge to one specific Core instance, its designated database and an exclusive local IPC endpoint.

The host and launcher are trusted. A private point-to-point channel with handles restricted to the assigned processes, or an equivalent OS-enforced isolation mechanism, is required. A shared localhost address or a sender-supplied identifier alone is insufficient to establish this boundary.

Edge MUST accept authority updates only through its assigned channel. A second Core, including a process using a separate copy of the database, MUST NOT be able to install authority through that interface.

The trusted launcher MUST associate each connection with a fresh local connection identity. After detecting a channel failure, Edge MUST reject further messages from the closed channel. After a Core or Edge restart, only the trusted launcher may reconstruct the assignment and create a new channel, subject to the recovery rules in Section 6.

An absent or ambiguous assignment MUST prevent new authority installs. This experimental boundary assumes an uncompromised host and launcher. Cryptographic peer authentication, remote Core deployment, transport security and verified transfer proofs require separate protocol work.

## 3. Bounded authorization during WAN loss

The first experimental profile permits offline continuation only for an already active Autonomous Session with explicit local authorization for that continuation.

The local Grant, Session and policies MUST authorize the same representation, Controller, permitted domains and end time. The device slot MUST remain held by that Session at the applicable epoch under RFC-0004.

Loss of WAN connectivity MUST NOT itself cause:

- creation of a new Session or Grant for offline continuation;
- acquisition of additional devices or domains;
- a change of Controller or Presence Mode;
- an extension of the authorized representation period;
- a transfer or release of physical-device occupancy.

The initial experiment uses a locally configured Grant with a fixed, absolute expiration time and an explicit scenario configuration authorizing the limited offline continuation. This does not introduce a new normative Grant field or an external licensing synchronization protocol.

### 3.1 Lease renewal and execution limits

Eligible renewable Control Leases remain subject to RFC-0006. Core MUST revalidate the Controller, Grant, Session, policies, current time, device assignment, Edge boot and generation at each applicable renewal, together with the physical-class eligibility requirements.

Renewal retains the Lease ID and generation, increments the installation sequence and strictly extends the expiration within the authorized bound. The latest permitted expiration is constrained by the applicable renewal window and the Grant's absolute expiration. The existing per-generation local TTL rules remain unchanged.

Edge MUST enforce the installed authority's UTC and monotonic time limits. It MUST NOT grant itself a renewal or increase the original limits because of connectivity loss, message delay, retransmission, restoration of connectivity or clock recovery.

The local profile MUST prevent bypass of its absolute scenario deadline through a legacy Lease, alternate Grant or new Session.

### 3.2 Revocation and limitations

Local administrative revocation MUST remain available while WAN connectivity is absent. Once revoked, Core MUST deny further authorization and renewal in the affected scope and maintain the corresponding lifecycle state.

The Edge effect depends on delivery of the revocation or expiration of existing installed authority. A successful Core decision is not evidence that Edge received the revocation or that execution has stopped.

A deployment requiring immediate remote revocation MUST NOT rely on disconnected operation. External Grant synchronization, cached external attestations and remote revocation delivery are outside the initial profile. Such features require a separately defined authority and freshness contract.

## 4. Connectivity and Presence Modes

Connectivity to the internet, the assigned Core, the Controller and any services required by an action MUST be considered separately. When failures overlap, all applicable restrictions apply.

| Condition | Required experimental behavior |
|---|---|
| WAN unavailable; Local Core, Edge and local Controller available | Continue only the explicitly authorized Autonomous scope, including bounded eligible renewals. |
| Required Controller or external service unavailable | Suspend the dependent function. Independently authorized local functions may continue within policy. |
| Core–Edge channel lost or install outcome uncertain | Once the loss or uncertainty is detected, suspend further renewal decisions, renewal delivery and new installs for the affected authority. Edge may enforce only the unexpired remainder of authority already installed. No independent renewal or automatic transfer is permitted. |
| Required human presence is lost in Bridge or TotalMersion | Suspend the human-dependent Session when Core observes the loss and withdraw its control. Do not automatically switch to Autonomous. |
| Lease or Grant expires, authorization is revoked or trusted time is lost | Deny further authority or commands as applicable to the affected component and invoke the existing lifecycle rules. |

A channel failure can be detected after the actual interruption. The experiment MUST distinguish failure time, detection time and eventual local expiration. An authorized update received before the failure is detected remains subject to its original bounds. After detection, the closed channel cannot supply further updates.

Bridge and TotalMersion do not become Autonomous because a human or network disconnects. Any future transition requires an explicit authorized mode change and replacement of the prior control authority under the applicable contracts.

The first experiment uses an explicit injected human-disconnection event. It does not implement a production human-liveness detector, verify an operator identity or claim that a person is currently represented live. Actual human-liveness enforcement remains separate work.

## 5. Trusted time

Core and Edge in the initial experiment MUST use consistent trusted UTC and monotonic clocks provided by the same host. Lack of internet access does not exempt either component from clock checks.

The host configuration MUST establish a trustworthy time source before authorization. An operator declaration alone is not a trusted time sample, does not establish a trusted startup clock and cannot override a clock quarantine.

The experiment MUST preserve the existing Core startup and runtime time-validation rules and Edge authority retirement semantics. In particular:

- Planned step corrections of UTC during an active Session are disallowed in the experimental profile.
- If the host detects a step correction, loss of time trust or a clock fault, it MUST prevent further issuance and renewal and close the affected command admission path. Existing clock retirement and quarantine rules remain in force. The experiment must implement and exercise this host behavior.
- UTC rollback or a monotonic-clock rollback at Edge MUST retire authority as required by the existing Edge contract. A forward jump can expire authority; a later adjustment cannot revive a retired generation.
- After an offline restart, the existing startup-clock checks still apply. A startup gap beyond 24 hours without the required trusted startup-clock evidence MUST leave the Core clock quarantined. No operator assertion or mere return of WAN connectivity bypasses this requirement.
- Recovery of trusted time is not sufficient to restore retired authority, resolve an occupied-device quarantine or release a device.

The experiment must document its time-source assumptions. It must exercise deterministic fault injection as well as elapsed real time when measuring transport behavior. No production hardware time-source guarantee is established here.

## 6. Reconnection, restart and delivery

### 6.1 Reconnection

WAN return MUST NOT change the authoritative Core, extend the Grant deadline, replay old action commands or restore revoked authority.

If communication is to resume after interruption of the Core–Edge channel, the trusted launcher MUST establish a fresh assigned connection. Before resuming installation or renewal, the participants must reconcile the applicable Edge identity, boot, Session, epoch, Lease/generation, installation sequence and remaining validity. The experimental transport may continue only if it can establish an unambiguous current state within its trusted-host model.

Pending authority updates MAY be delivered only after this reconciliation and revalidation against current Core state, the assigned Edge, original validity bounds and the applicable sequence rules. Stale, revoked, superseded or ambiguous updates MUST NOT be replayed. Execution commands are not replayed after reconnection.

If reconciliation cannot establish a permissible state, further installs and renewals MUST remain blocked. Where physical-device state is unresolved, use the applicable quarantine or recovery path. Verified transfer and release to a successor remain outside this RFC.

### 6.2 Restart

The trusted launcher MUST preserve the configured Core assignment across restarts without permitting a different authority to self-enroll.

Core restart MUST preserve the existing physical-device lifecycle behavior and retire the applicable persisted renewable authority as required by RFC-0006. Held or transferring physical slots remain subject to the existing restart quarantine rules.

Simulated physical renewal enrollment is experimental and boot-scoped. After Core restart, the trusted host MUST explicitly re-register the current simulated physical Edge before it can qualify for renewable authority again. Re-registration is not recovery of a former Lease or permission to clear device quarantine.

Edge restart begins with a fresh boot identity and no previously installed authority. Messages intended for a prior boot cannot establish authority in the new boot. A retired generation MUST NOT be resurrected by restart or clock recovery.

### 6.3 Bounded transport queues

The experimental transport MUST define finite queue message and byte limits, delivery timeouts and explicit overload behavior before implementation. It MUST NOT report an update as installed merely because it was submitted to a transport queue.

If a queue is full or delivery is uncertain, the transport MUST apply backpressure or reject new work, suspend further installs or renewals as appropriate and retain the durable Core revocation intent. Revocation traffic takes precedence over new install traffic subject to preservation of required causal ordering. Invalidated pending installs must be discarded.

If revocation cannot be delivered, the existing local authority expiration remains the bound at Edge. Queueing, backpressure and retransmission MUST NOT extend that bound.

The initial installation of a generation requires installation sequence 1. If that first installation is lost and the generation was never installed on Edge, later renewal sequences MUST be rejected under RFC-0006. The transport MUST NOT bypass the first-install requirement by renumbering an update or treating a renewal as a first install. Continuing control then requires a new explicitly authorized issuance, where permitted by the current lifecycle and authorization state. Otherwise the system remains blocked.

## 7. Execution and physical-device boundaries

Core authorization, transport delivery, Edge installation, command acceptance and adapter execution are distinct outcomes.

The adapter MUST check applicable authority at the point an action starts, including actions that were queued earlier. When authority ends, the adapter must handle queued and in-progress actions according to its defined simulated execution and interruption contract. The initial experiment MUST include an independent time/queue supervision mechanism, so that expiration can be observed without waiting for another incoming command.

An expiry, disconnect, request to stop, delivery acknowledgement, process restart or transport-level failure MUST NOT by itself establish device state as free. A device remains subject to the occupancy and quarantine rules of RFC-0004. Verified safe transfer to a successor requires the separate fencing and recovery contract.

The simulated adapter owns its execution gate, queue draining, interruption and reported simulated outcomes. Later integration with a physics simulator does not establish that its behavior matches a physical device. A physical implementation requires an OEM-specific adapter and independently validated safety and execution mechanisms.

## 8. First end-to-end experiment

### 8.1 Minimal transport slice

Use one host, separate Core and Edge processes, one simulated physical-class Edge explicitly enrolled under the RFC-0006 experimental profile, one fixed local Grant and one active Autonomous Session.

A local scripted Controller may issue a simple text/conversation action and a gesture-state action within their authorized domains. No external model or Marketplace dependency is needed. A second Session is used to demonstrate occupancy denial. A separately interruptible external connection (for example, an observer connection) distinguishes WAN loss from local IPC loss.

The transport design must select the concrete IPC implementation, queue limits, deadlines, clock-fault detection and reconnect observations before implementation. It must preserve the boundaries defined here.

### 8.2 Acceptance scenarios

| ID | Scenario | Required observable result |
|---|---|---|
| A | WAN lost while the local components remain available | Several valid renewals and subsequent authorized actions, with stable Lease ID, generation and device epoch. Remote observation is identified as unavailable or stale. |
| B | Core–Edge channel interruption | No new install after channel failure is detected. Commands are rejected at the existing local authority deadline. Exercise loss in either direction, delayed updates and uncertain delivery. |
| C | Grant expires during offline continuation | No renewal extends beyond the Grant deadline. At expiration, new commands are rejected. Repeated WAN interruption does not extend the deadline. |
| D | Local revocation and unavailable remote input | Core denies renewed authority on local revocation; Edge receipt, denial and adapter response are observed separately. A remote revocation that cannot reach the experiment must not be reported as delivered. |
| E1 | Foreign Core, second Session and closed channel | An unassigned Core, including one using a database copy, cannot install authority. The old channel cannot deliver updates after closure. The second Session does not acquire the occupied device. |
| E2 | Core and Edge restart | Old authority does not resume. Simulated physical enrollment is explicitly re-established for the current boot as required, without clearing quarantine or granting control by itself. |
| E3 | Offline clock fault and WAN return | Exercise UTC rollback, forward jump followed by correction, monotonic rollback and startup gap beyond 24 hours without trusted startup-clock evidence. No retired authority returns, and no device becomes free as a result. |
| F | Injected human disconnect or unavailable required Controller | No automatic Autonomous takeover, false live-presence claim or continued authorization of the disconnected function. |
| G | Queue overload, first-install loss and inactivity after failure | Finite queue limits apply. Revocation is retained and prioritized; validity is not extended. Lose sequence 1 and verify that later renewal sequences cannot establish the missing generation. No queued action starts after authority ends; observe interruption separately even without new commands. |

As an illustrative timing scenario, configure a Grant to expire at 30 seconds. If the last installed renewal before a failure at 12 seconds expires at 13 seconds, uninterrupted local renewal after WAN loss may permit authorized actions until 30 seconds. Loss of the Core–Edge channel with no further valid installation permits no new actions from 13 seconds onward. These are experiment parameters, not production timing guarantees.

### 8.3 Later physics-simulator integration

After the minimal transport slice is verified, an optional second slice may connect a physics-simulator adapter, for example MuJoCo with a Unitree G1 model. The same authorization and transport boundaries apply.

The simulator is replaceable. This proposal introduces no mandatory simulator, AI provider, OEM or hardware dependency into the Core contract. Simulated gate closure, draining and interruption outcomes do not constitute verified physical-device safe-state evidence.

## 9. Observability

The reference experiment MUST distinguish Core decisions, transport delivery, Edge installation results, command admission and adapter outcomes. Correlate these observations by the applicable identifiers, sequence, generation, epoch, boot and time, without requiring conversation contents in the audit record.

Measure renewal and installation latency, failure detection, revocation delivery and adapter interruption separately. Report trial counts, environment, measured distributions where sample sizes support them, and worst observed cases. Mark unavailable observations as unknown; a remote observer must not claim current state based solely on a stale update.

## 10. Scope boundaries and acceptance

This proposal preserves the existing Presence Modes and the accepted physical exclusivity and bounded renewal contracts. It does not approve the separate draft fencing protocol or change the accepted renewal semantics.

The following remain outside the scope:

- production transport authentication, distributed Core consensus, automatic failover and Core migration;
- external licensing synchronization and Marketplace settlement;
- verified physical-device transfer or recovery to free;
- verified human liveness, operator identity and cross-device person exclusivity;
- general command vocabulary, stream leases, OEM SDK integration and physical safety certification.

Acceptance of this RFC authorizes its proposed architecture as a contract. The implementation and the acceptance scenarios must be reviewed separately. Acceptance does not by itself establish that the experiment, transport or hardware has been validated.
