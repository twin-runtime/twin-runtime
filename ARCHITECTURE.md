# Twin Runtime Architecture

**Status:** Architecture Baseline v0.1  
**Project:** Twin Runtime  
**License:** Apache-2.0

---

<a name="c-1-implementation-status-acquire-only"></a>

## C-1 implementation status: acquire and terminal Session end

[RFC-0004](rfcs/RFC-0004-physical-device-session-exclusivity.md) is Accepted. Its complete lifecycle remains the target; this reference implements explicit acquisition, corresponding Core/Edge enforcement, terminal Session end, separately authorized holder release and admin revocation intents, finite suspended hold and transfer deadlines, and fencing on loss of all supporting Grants.

| Boundary | Implemented in this slice | Still deferred |
| --- | --- | --- |
| Trusted provisioning | One `edge_id` per simulated device; default `physical`; exact `digital` opt-in; separate acquire/release/admin roles | Hardware identity proof, remote authentication and OEM integration |
| Core allocation | Durable `free / held / transferring / quarantined` slot, `device_epoch`, serialized acquire, holder-only physical Lease issuance, terminal `end_session`, release/admin intent, hold/transfer deadlines, all-Grant-loss fencing, durable clock watermark | Verified completion and recovery |
| Edge allocation | One boot-scoped `(device_epoch, session_id)` watermark shared by all domains; Lease-based command binding | Device-wide transfer protocol and authenticated completion ACK |
| Restart | Single local Core owner; startup quarantines non-free slots; Edge reboot invalidates old authority and quarantines held/transferring slots | Full Core restart reconciliation under RFC-0004 Section 6.6 and quarantine recovery |
| Audit | Device-ordered acquisition, denial, fallback, quarantine and correlated release/fence request records | Physical `effective` event, complete lifecycle/actor audit contract |
| Identity and observation | Existing Session Policy and per-domain Controller checks | Authenticated Owner-only TotalMersion and read-only observer subscriptions |

### Local acquisition contract

`register_edge(edge_id, edge_boot_id, supported_control_domains, execution_class=None, acquire_principal_id=None)` is a **trusted local provisioning call**. Physical registration requires an explicit, nonempty `acquire_principal_id`. It grants device acquisition only; it does not grant Controller scopes, preemption, release or administrator revocation. Core and Edge execution classes must be configured consistently by the trusted host. A caller's remote `edge.register` declaration is not trusted provisioning, and the optional schema field alone cannot establish that trust.

`acquire_device(session_id, authenticated_principal_id)` requires a ready or active Session, active Session/Compliance policies, a currently valid Representation Grant for at least one allowed Presence Mode, and a principal matching that device's provisioned acquirer. The host must authenticate that principal before the call. Grants and policies remain independently checked for every Lease. Acquisition atomically changes `free` to `held` and increments the durable device epoch; repeating it for the holding Session is idempotent only while the holder has not entered fencing; it issues no new authority. It never preempts another Session.

Core includes `device_epoch` in physical Control Leases and authority install/revoke messages. Edge stores it in the installed Lease watermark, so the existing `command-envelope` needs no new field: the checked Lease ID, generation, Controller, Session and local boot state bind the command to the device epoch. Invalid installations do not reserve the device. A valid revocation retains the device watermark and cannot free it.

| Condition | Reference denial |
| --- | --- |
| Physical registration lacks a configured acquirer | `device_acquirer_unconfigured` |
| Caller does not match the configured acquirer | `device_acquire_not_authorized` |
| New acquisition without a currently valid Representation Grant | `no_valid_representation_authority` |
| Physical Lease requested before acquire | `device_not_acquired` |
| Another Session holds the physical slot | `device_busy` |
| Quarantined Core slot or physical Edge authority without an epoch | `device_state_unverified` |
| Edge authority uses a lower device epoch | `device_epoch_stale` |
| Same Edge epoch, different Session | `device_epoch_conflict` |
| Higher Edge epoch without an implemented transfer protocol | `device_transfer_pending` |
| Explicit acquire requested on a digital Edge | `device_slot_not_required` |

An authorized intra-Session fallback to Autonomous keeps the slot and epoch and is correlated with the Session's mode-change event. Session/Domain Lease generations still advance. Owner disconnect suspends the Session under existing behavior; it does not implement an automatic Autonomous fallback or free the device. A held slot remains quarantined even if its Edge is reclassified as digital.

### Local terminal Session end

The trusted host explicitly binds an end-only principal with `provision_session_end(session_id, principal_id)`. This immutable reference binding does not derive from Controller, Grant, acquisition or Marketplace rights. The host must authenticate the actor before invoking `end_session(session_id, authenticated_actor_id)`. Unconfigured Sessions deny end requests. Attributable denials record a Session event and, for physical or retained non-free slots, a correlated device denial before returning the error. An authorized end is terminal and idempotent, revokes all Session-domain Leases, retires undelivered installs, and emits one `session.ended` event. It does not change a different Session's slot or create a physical slot on a digital Edge.

A holding physical Session's end atomically records a new device epoch, the former holder, expected Edge boot, correlation and configured transfer deadline (reference default 30 seconds), plus correlated `release_requested` and `fence_requested` audit events. The slot stays `transferring`; no successor can acquire. At epoch exhaustion it stays quarantined. The existing per-domain revokes retain their original Lease epochs. The new device-wide intent is stored in the slot, not sent as a simulated safe-state ACK. The authenticated device-wide fencing protocol and verified recovery are deferred. The ordinary outbox ACK cannot release the device.

### Local holder release, administrative revocation and transfer deadline

The trusted host provisions immutable per-device operation bindings with `provision_device_operation(edge_id, operation, principal_id)`, using `release` or `admin_revoke`. These roles are independent of each other and of acquire, Session end, Controller and Grant authority. Existing databases gain the empty operation-binding table without losing their slots. Only explicit trusted provisioning grants these permissions. No rotation API is provided in this slice. A first binding added while a slot is held becomes usable immediately; it does not itself alter the slot.

`release_device(session_id, authenticated_device_principal, expected_device_epoch=...)` requires the named Session to hold the device and the caller to match its separately provisioned release role. `admin_revoke(edge_id, authenticated_admin_principal, reason, expected_device_epoch=...)` targets the current physical holder with a separately provisioned administrative role. Both require the exact current held epoch and a trusted identity. The epoch parameter prevents a delayed request from revoking a subsequent ownership episode. Both suspend rather than end the Session, revoke all of its domain Leases, retire queued installs, and record the same non-free fencing intent as terminal end. An authorized repeat is idempotent only while its original pending intent is still current, for the same former epoch, actor, operation and reason. A matching retry may return the same pending intent after the former Session ends; this never reopens the Session or restores authority. Denials on a known device are committed to ordered audit; where a Session is known, its denial event uses the same correlation. An ordinary acquire or outbox ACK cannot complete the release.

The host must call `process_lifecycle_deadlines()` periodically, including idle periods. A suspended holder gets a durable deadline bound to its Session and current epoch (reference default `slot_hold_timeout_seconds=60`, configurable 1-3600 seconds). Repeated suspension does not extend it; authorized activation before expiry cancels it. At expiry the Core revokes and retires all holder authority, records a new fence intent and retains a non-free slot. Loss of all supporting Grants also starts fencing, immediately on explicit revocation or during a lifecycle check for expiration. A supporting Grant is currently valid for the Session identity and at least one Presence Mode; loss of one Grant or a mode-specific authorization does not by itself mean loss of all Grants. Acquisition, activation, mode change, Lease issuance and outbox delivery check held-slot lifecycle before proceeding. Safety transitions are committed before a subsequent operation can fail.

At or after the transfer deadline, the lifecycle tick changes a pending slot to `quarantined` and preserves the fence metadata and epoch. `process_transfer_deadlines()` remains a transfer-only compatibility tick. Until polling, an expired pending slot denies all new physical authority and matching retries. The Core does not create a scheduler; the local web demo calls the lifecycle tick during its server loop and user interactions. The command-line demonstration is a bounded synchronous simulation, not a long-running host.

The Core pins one UTC clock observation per operation and stores a nondecreasing watermark. A backward, missing, invalid or overflowing clock sample quarantines retained held/transferring slots, revokes Core authority, retires queued installs and refuses new operations; audit uses the last trusted observation and identifies clock-fault quarantine. Inspection and delivery of revocations remain available. If no prior trusted timestamp exists, initialization fails rather than inventing a timestamp. Restored clock trust does not release quarantine. The first upgrade from a database without a watermark cannot reconstruct historical clock trust; startup still quarantines retained non-free slots. The store and clocks are trusted local inputs, not tamper-resistant or authenticated hardware time.

Within one Core process, the last committed UTC/monotonic pair anchors the next observation. The reference allows one second of instantaneous and accumulated divergence plus bounded drift of 500 ppm (0.05% of elapsed monotonic time). Signed accumulated divergence is reduced by the elapsed drift allowance, without banking unused allowance; repeated small jumps cannot obtain a fresh one-second budget on each call. Every UTC regression remains fail-closed. A rejected or rolled-back sample never advances the durable watermark or the committed in-memory sample. Excessive forward jumps, stalled wall clocks and invalid/regressed monotonic samples trigger clock-fault quarantine. The clock guard cannot distinguish all bounded drift from clock manipulation, and cannot detect two clocks that stall or drift together.

Across restart, there is no portable trusted elapsed-time reference. With an existing watermark, a first sample more than 24 hours ahead is rejected unless the trusted host supplies an independent, verified UTC source through the local constructor's optional `trusted_startup_clock` callback, agreeing with the observed UTC within one second. A rejected startup gap remains subject to this check until the first accepted sample; the Core must not silently reanchor on the next call. The callback is a trusted host input, not a proof of physical safety, an authentication API, or a mechanism to decrease the watermark. For a legitimate longer downtime, the host must verify UTC independently and restart with this callback; never reset the database or substitute an unverified clock. A smaller startup gap or a first-time database still relies on the host's clock trust. `time.monotonic()` suspend accounting varies by platform; suspend, scheduling delays between samples, and excessive drift can trigger fail-closed quarantine. Recovery of a clock or restart does not recover physical authority. These constants are reference policies, not production clock synchronization requirements.

The trusted host must supply stable non-secret actor identifiers and administrative reason codes: 1-128 ASCII letters, digits or `-_.:@/`. Invalid identifiers are not logged. Rate limiting and ingress abuse control belong to the trusted host; this local reference retains attributable denials. The terminal-state trigger protects status and presence mode on UPDATE, not arbitrary writes or deletion by an external database administrator.

**Operational limitation:** no release intent, deadline, or Session end can make a physical slot free. Core startup quarantines retained non-free slots; the local OS ownership lock assumes a trusted local filesystem. Core restart does not verify Edge or OEM state. A transactional migration preserves existing acquire-only slot rows and epochs; older/incomplete or inconsistent device schemas are rejected with `database_upgrade_required`. A database trigger also prevents reversal of the terminal Session state. A change to Edge boot, class, acquirer or capabilities quarantines a pending fence. Database reset is not a recovery procedure.

Digital MultiPresence and independent physical Edges remain separate. The previous test allowing two controlling Sessions on one unclassified Edge now explicitly uses `digital`; physical conflict tests cover the changed behavior. The demos explicitly acquire a simulated physical Edge using `demo-device-admin`, outside their Controller policies. Their temporary-database reset is only a fresh simulation.

No transport, OEM completion, disconnected autonomy, C-2 human concurrency or physical `effective` control is introduced here. The remaining architecture below describes the broader design, not completed implementation guarantees.

---

## 1. Purpose

Twin Runtime is an open-source runtime for managing human presence across AI systems, digital representations and physical robots.

Its purpose is to provide a common layer for:

- representation of a specific person or organization,
- presence modes,
- temporary and scoped control authority,
- control handover,
- runtime enforcement,
- fallback behaviour,
- audit and events,
- integration with external AI, transport and robotics systems.

Twin Runtime is not a replacement for existing robotics, AI or realtime communication technologies.

It is an interoperability and presence layer above them.

---

## 2. Core Architectural Principle

Twin Runtime integrates existing technologies rather than rebuilding them.

Twin Runtime does not replace:

- ROS 2,
- LeRobot,
- OEM robot SDKs,
- WebRTC or other realtime transports,
- SLAM and navigation systems,
- motion controllers,
- stabilization and balance controllers,
- collision avoidance,
- emergency stop systems,
- AI models,
- personality engines,
- skill or policy frameworks,
- sensor-specific data pipelines.

These systems remain responsible for their own domains.

---

## 3. High-Level Architecture

```text
                 Identity Owner
                       │
                       ▼
            Representation Provider
       Twin.rent Marketplace / other issuer
                       │
                       ▼
              Representation Grant
                       │
                       ▼
              ┌──────────────────────┐
Compliance →  │     TWIN RUNTIME     │
Provider      │                      │
              │ Deployment Context   │
              │ Session              │
              │ Session Policy       │
              │ Presence Mode        │
              │ Control Leases       │
              │ Fallback Policies    │
              │ Readiness            │
              │ Audit & Events       │
              └──────────────────────┘
                    │          ▲
           control  │          │ observations
                    ▼          │
             Transport Layer
           LiveKit / other
                    │
                    ▼
          Edge Enforcement Agent
                    │
                    ▼
        Robot Integration Layer
       LeRobot / ROS 2 / OEM SDK
                    │
                    ▼
         Humanoid / Digital Twin
                    │
                    └── sensors / telemetry
```

No specific transport, robotics framework, AI provider or marketplace is a mandatory dependency of Twin Runtime Core.

---

## 4. Identity Owner

The Identity Owner is the human or organization whose identity or presence is represented by a Twin. This is not necessarily the legal rights holder, licensor, signatory or commercial customer. A company holding rights to portray a person is not automatically the Identity Owner of that person's representation.

The Identity Owner is separate from:

- the current operator,
- an AI agent,
- the humanoid,
- the control device,
- the Representation Provider,
- the customer booking the Twin.

This distinction is fundamental to Twin Runtime.

---

## 5. Representation Provider

A Representation Provider supplies technical authorization for a specified representation subject to represent an Identity Owner under defined conditions. The subject is identified by `RepresentationGrant.authorized_subject`; this field is not the Controller identity or authorization to control.

Twin.rent Marketplace may act as a Representation Provider.

Other providers must also be possible.

Twin Runtime must therefore be usable without a Twin.rent account or proprietary Twin.rent service.

---

## 6. Representation Grant

A Representation Grant describes technical authorization to represent an Identity Owner.

It can express:

- who is represented,
- which logical representation subject is authorized (`authorized_subject`, matching the Session's `representation_subject_id`),
- permitted context,
- permitted Presence Modes,
- validity period,
- restrictions,
- revocation status.

A Representation Grant does not automatically grant control of a robot. Individual Controllers are authorized through the Session Policy and receive separate scoped Control Leases. The current Grant schema does not constrain Controller identity or class.

For the v0.1 field mapping, namespace guidance and implemented trust limitations, see [Identity and Grant Contract](docs/IDENTITY_GRANT_CONTRACT.md).

A valid Control Lease must be issued separately.

A Representation Grant is a technical authorization artifact and is not, by itself, a replacement for the underlying legal agreement, consent or commercial license.

### 6.1 Session Policy

A Session Policy defines Runtime-level permissions and restrictions for a specific Session.

It is separate from:

- the Representation Grant, which defines representation authority,
- the Compliance Policy, which expresses externally supplied regulatory constraints,
- the Control Lease, which grants temporary control authority.

A Session Policy may define:

- prohibited actions,
- autonomy limits,
- required Identity Owner approval for selected actions,
- permitted fallback behaviour,
- Control Domain restrictions,
- observation or recording permissions,
- other Session-specific operating constraints.

Session Policy is a technical Runtime policy. It does not replace legal agreements, Marketplace policy or applicable law.

---

## 7. Deployment and Session

Twin Runtime distinguishes between a **Deployment** and a **Session**.

### Deployment

A Deployment represents the broader physical or digital availability of a Twin in a place and time.

Example:

```text
18:00 arrival
18:10 readiness check
18:15 active
19:20 charging
19:50 active
21:00 deployment ends
```

A humanoid may be:

- transported to a location,
- waiting,
- charging,
- participating in multiple sessions,
- temporarily unavailable,
- transported away.

Transportation, logistics and booking are not Runtime Core responsibilities.

Runtime must, however, allow those states to be represented.

### Session

A Session is an active instance of presence and interaction within a Deployment.

A Deployment may contain multiple Sessions.

---

## 8. Operational State

Operational State is separate from Presence Mode.

Example Operational States include:

- transport,
- standby,
- ready,
- active,
- charging,
- degraded,
- unavailable,
- maintenance.

The final state model will be defined in Runtime Requirements.

---

## 9. Presence Modes

Presence Mode describes how the Identity Owner, AI and other control sources participate in a Session.

Presence Mode is independent of:

- control device,
- transport technology,
- robot manufacturer,
- AI provider,
- robotics framework.

Twin Runtime defines three primary Presence Modes.

### 9.1 Autonomous

AI or another autonomous controller operates the relevant control domains.

If the Twin represents an Identity Owner, autonomous behaviour must remain within the applicable Representation Grant and session policy.

---

### 9.2 Bridge

The Twin may operate autonomously while the Identity Owner can observe and take over selected control domains in real time.

Example:

```text
Before takeover:

conversation → AI
gesture      → AI
mobility     → AI
navigation   → AI

After Owner takeover:

conversation → Identity Owner
gesture      → Identity Owner
gaze         → Identity Owner
mobility     → AI
navigation   → AI
```

Bridge does not require human and AI commands to be mathematically blended inside the same control domain.

An external controller may implement such behaviour, but it is not required by Twin Runtime Core.

---

### 9.3 TotalMersion

**Identity Owner is live for the entire TotalMersion period: real conversation, real presence.**

The Identity Owner holds the relevant high-level Control Leases.

Local safety and assistance systems may still perform:

- balance,
- stabilization,
- collision constraints,
- actuator protection,
- emergency stop,
- other local safety functions.

These functions do not constitute autonomous representation.

### Temporary interruption

TotalMersion does not require the entire Deployment to remain permanently in TotalMersion.

The Session may explicitly transition:

```text
TotalMersion
      ↓
Autonomous
      ↓
TotalMersion
```

or:

```text
TotalMersion
      ↓
Standby
      ↓
TotalMersion
```

If the Owner needs a break, loses connectivity or deliberately delegates control, the Presence Mode must change explicitly.

Twin Runtime must not continue presenting the Session as TotalMersion if the Identity Owner is no longer live.

Autonomous fallback is permitted only when authorized by the Representation Grant and Session policy.

---

## 10. Scoped Control Leases

Twin Runtime uses scoped Control Leases.

A Control Lease grants temporary authority over a specific control domain within a specific Session.

Core rule:

> **One active controller per control domain.**

Non-normative examples of control domains:

- `conversation`
- `voice`
- `gaze`
- `facial_expression`
- `gesture`
- `manipulation`
- `mobility`
- `navigation`

The final taxonomy is defined in Runtime Requirements and must remain extensible.

A Control Lease must conceptually support:

- issue,
- renew,
- revoke,
- expire,
- heartbeat / liveness,
- explicit controller identity,
- Session scope,
- control-domain scope.

An expired or revoked Lease must no longer authorize new commands.

### 10.1 Controller of Record

Twin Runtime must expose the currently authoritative Controller for each active Control Domain.

Example:

```text
conversation → Identity Owner
gesture      → Identity Owner
mobility     → AI
navigation   → AI
```

Controller-of-record information must be derived from current Runtime authority and must not rely only on transport connectivity.

---

## 11. Command Authorization Model

Possession of a Control Lease is necessary but not sufficient to execute an action.

Conceptually, an action can proceed only if:

```text
Capability exists
       AND
Representation Grant permits it
       AND
Session Policy permits it
       AND
Presence Mode permits it
       AND
Compliance Policy permits it
       AND
Control Lease is valid
       AND
Edge Enforcement accepts it
       AND
Local OEM Safety permits execution
```

Local safety always has final authority.

---

## 12. Fallback Policy

Every controllable domain may define behaviour for loss of control, authorization or connectivity.

Examples:

```text
conversation lost → mute / AI takeover / standby
gesture lost      → neutral behaviour
mobility lost     → hold / safe stop
navigation lost   → stop / local navigation fallback
Owner disconnect  → standby / authorized Autonomous fallback
```

Fallback Policy specifies the desired reaction.

The physical implementation of the reaction remains the responsibility of the underlying integration and OEM stack.

A fallback must never silently change the semantic Presence Mode.

If TotalMersion falls back to autonomous representation, the Session must transition to Autonomous.

---

## 13. Edge Enforcement Agent

Twin Runtime includes an Edge Enforcement Agent positioned as close as practical to the controlled system.

Its responsibilities include:

- checking authorization before accepting control actions,
- verifying active Control Leases,
- rejecting unauthorized or stale commands,
- monitoring lease heartbeat,
- triggering configured fallback or safe-stop hooks,
- emitting enforcement and audit events.

The Edge Enforcement Agent does not implement robot motion control or physical safety.

It may request:

```text
safe_stop()
```

but the actual implementation is supplied by the robot integration or OEM stack.

Twin Runtime cannot guarantee enforcement if an integration bypasses the Edge Enforcement Agent or fails to implement required hooks.

### 13.1 Runtime Control Revocation

Twin Runtime must support immediate revocation of Runtime control authority for a Session.

An authorized Session-wide revocation invalidates active Twin Runtime Control Leases for that Session.

Conceptually:

```text
Runtime control revoke
        ↓
active Control Leases invalidated
        ↓
new commands rejected
        ↓
configured fallback evaluated
        ↓
audit event emitted
```

This mechanism is separate from the physical OEM emergency stop.

Revocation or expiration of a Representation Grant must invalidate Runtime authority that depends on that Grant.

An existing Control Lease must not continue authorizing representation after its underlying Representation Grant is no longer valid.

---

## 14. Safety Boundary

Local safety has authority above Twin Runtime.

Conceptually:

```text
OEM Safety / Emergency Stop
            ↑
Local Motion & Stability
            ↑
Edge Enforcement
            ↑
Control Lease
            ↑
Human / AI Controller
```

Twin Runtime must never require bypassing local robot safety mechanisms.

Passing Twin Runtime conformance tests is not physical safety certification.

---

## 15. Observation and Telemetry Plane

Twin Runtime is bidirectional.

A Twin does not only receive commands. It also returns observations, state and sensory information.

Possible modalities include:

- vision,
- audio,
- depth,
- proximity,
- IMU,
- orientation,
- acceleration and g-force,
- temperature,
- thermal sensing,
- tactile sensing,
- pressure,
- force,
- torque,
- finger and hand tactile arrays,
- olfactory sensing,
- battery state,
- charging state,
- power consumption,
- joint and actuator telemetry.

The architecture must remain open to future sensor modalities.

Twin Runtime Core should not become a universal raw-data streaming system.

The architecture therefore distinguishes:

### Data Plane

High-volume realtime data such as:

- video,
- audio,
- depth,
- tactile streams,
- raw telemetry.

This may use LiveKit, ROS 2, OEM transports or other systems.

### Runtime Control and Event Plane

Twin Runtime manages:

- existence and availability of observation sources,
- authorization to access them,
- session association,
- metadata,
- state changes,
- events,
- references to external streams.

---

## 16. Energy and Readiness

Twin Runtime does not implement battery management.

It must, however, be capable of consuming operational information such as:

- battery level,
- charging state,
- estimated remaining runtime,
- thermal state,
- energy warnings,
- component availability.

Runtime may expose an aggregated **Readiness** state.

Example:

```text
Ready for planned deployment: NO
Reason: estimated battery runtime 74 minutes
Required deployment duration: 180 minutes
```

or:

```text
mobility: unavailable
conversation: available
vision: available
```

The underlying information comes from robot and infrastructure integrations.

---

## 17. Local Compliance

Physical and digital Twins may operate under different legal and regulatory requirements depending on jurisdiction, location and context.

Twin Runtime must support external compliance constraints without attempting to become a legal interpretation engine.

A **Compliance Policy Provider** may supply effective technical restrictions for a Deployment or Session.

Examples of policy dimensions include:

- whether recording is permitted,
- whether realtime transmission is permitted,
- whether autonomous operation is permitted,
- required human or AI indicators,
- sensor restrictions,
- geofencing,
- mobility restrictions,
- retention requirements,
- disclosure requirements.

Twin Runtime enforces the supplied technical policy where technically possible.

The Compliance Policy Provider remains responsible for determining the applicable policy.

---

## 18. Presence Disclosure

Runtime must expose the current Presence Mode and relevant control state so an integration can communicate whether a Twin is currently:

- autonomous,
- controlled by the Identity Owner,
- operating in Bridge mode,
- unavailable or in fallback.

The physical or digital method of disclosure is implementation-specific.

Examples may include:

- visual indicators,
- UI status,
- audio disclosure,
- external display,
- machine-readable metadata.

---

## 19. Audit and Events

Twin Runtime provides a common event model for presence, authorization and control decisions.

Examples include:

- Deployment created,
- Session created,
- participant joined,
- Representation Grant accepted,
- Representation Grant revoked,
- Presence Mode changed,
- Control Lease issued,
- Control Lease renewed,
- Control Lease revoked,
- Control Lease expired,
- control domain transferred,
- command accepted,
- command rejected,
- fallback activated,
- safe-stop requested,
- Readiness changed,
- Compliance Policy changed.

Audit must distinguish between:

- command requested,
- command authorized,
- command accepted by an integration,
- execution confirmed by an integration,
- actual physical execution.

Twin Runtime must not claim physical execution unless the underlying integration provides such confirmation.

Tamper-evident audit storage is not required in v0.1 architecture and may be added later.

Runtime audit persistence should be logically append-only: previously recorded Runtime events should not be silently rewritten during normal operation.

---

## 20. MultiPresence

Twin Runtime must allow the data model to support multiple simultaneous Sessions associated with the same Identity Owner.

Example:

```text
Identity Owner
 ├── Tokyo Session
 ├── London Session
 ├── New York Session
 └── Warsaw Session
```

Each Session maintains independent:

- Representation Grants,
- Presence Mode,
- Control Leases,
- participants,
- Operational State,
- audit and events.

v0.1 does not require orchestration of multiple simultaneous Sessions.

The architecture must simply not assume:

```text
one Identity Owner = one Twin = one Session
```

Runtime must allow an Identity Owner or another authorized system to enumerate the active Sessions associated with that Identity Owner.

This does not require global orchestration, shared memory or an Experience Layer.

---

## 21. Personality Provider

Personality is strategically important for representing a specific human.

Twin Runtime must allow an external Personality Provider to supply elements such as:

- communication style,
- behavioural profile,
- approved knowledge,
- memory,
- preferences,
- representation boundaries,
- voice or persona references.

Twin Runtime v0.1 does not define a proprietary personality format or Personality Engine.

---

## 22. Skill and Policy Providers

Skills and autonomous policies may come from external ecosystems.

Examples may include:

- Hugging Face / LeRobot policies,
- OEM capabilities,
- third-party AI systems,
- robotics frameworks,
- future skill repositories.

Twin Runtime does not define a proprietary universal skill format in v0.1.

It should allow future integrations to declare compatibility and required capabilities.

---

## 23. Experience Provider

Future systems may consume events and observations from one or multiple Twin Sessions and create information for the Identity Owner.

Possible outputs include:

- summaries,
- memories,
- commitments,
- opportunities,
- important interactions,
- requests for decisions.

This is the architectural basis for future MultiPresence experience aggregation.

A global Experience or G-Brain system is outside Twin Runtime v0.1.

---

## 24. Integration Independence

Twin Runtime Core must not require:

- Twin.rent Marketplace,
- LiveKit,
- LeRobot,
- ROS 2,
- a specific humanoid manufacturer,
- a specific LLM,
- a specific Personality Provider,
- a specific skill repository.

These technologies may have reference integrations.

They do not define Twin Runtime semantics.

---

## 25. Open Source Boundary

The intended Apache-2.0 scope includes:

- Runtime specification,
- Runtime Core,
- Control Lease model,
- Representation Grant technical model,
- Presence Mode logic,
- Edge Enforcement Agent,
- fallback model,
- audit/event schemas,
- integration interfaces,
- SDK,
- reference integrations,
- adapter templates,
- conformance tests,
- examples.

Twin.rent Marketplace remains a separate proprietary product.

Marketplace responsibilities include:

- commercial Identity Owner verification,
- KYC,
- contracts and commercial licensing,
- listings,
- bookings,
- payments,
- revenue sharing,
- customer data,
- marketplace analytics,
- commercial dispute handling.

---

## 26. Conformance

Twin Runtime compatibility must be testable.

Conformance tests should eventually verify at least:

- unauthorized commands are rejected,
- expired leases cannot continue controlling a domain,
- stale commands from a previous controller are rejected,
- handover correctly changes control authority,
- Presence Mode transitions are explicit,
- TotalMersion cannot silently continue after Owner presence is lost,
- fallback behaviour is declared,
- unsupported functionality is explicitly reported,
- audit events correctly represent Runtime decisions,
- integrations respect declared Compliance Policies,
- transports and robotics stacks can be exchanged without changing Twin Runtime semantics.

Conformance is software interoperability testing.

It is not robot safety certification or regulatory certification.

---

## 27. Non-Goals

Twin Runtime v0.1 does not aim to create:

- a replacement for ROS 2,
- a replacement for LeRobot,
- a new realtime transport,
- a robot motion controller,
- an emergency-stop system,
- a universal humanoid skill format,
- a new AI model format,
- a Personality Engine,
- a Skill Marketplace,
- a Robot Cloud,
- a battery management system,
- a legal compliance engine,
- a global Experience or G-Brain platform.

These systems may integrate with Twin Runtime.

---

## 28. Architectural Direction

Twin Runtime v0.1 follows this architectural direction:

> **Twin Runtime Core + Edge Enforcement Agent + scoped Control Leases + extensible integration interfaces, independent of Twin.rent Marketplace, LiveKit, LeRobot and any specific humanoid platform.**

Twin Runtime focuses on the layer that connects:

**Identity → Representation → Presence → Control → Enforcement → Audit**

while external ecosystems continue to provide:

**AI → Skills → Transport → Robotics → Hardware → Safety.**

The long-term goal is to enable developers, AI systems and robot providers to participate in a common ecosystem for licensed human presence without requiring a single robotics stack or humanoid manufacturer.
