# Twin Runtime simulated reference flow (Core v0.1, experimental)

From the repository root, after installing `requirements-tests.txt`:

```bash
python -m unittest discover -s tests -p 'test_*.py' -v
python -m examples.demo_simulated_handover
```

The demo runs entirely in one Python process with a temporary SQLite database.
It shows a local trusted-admin Grant and two separate policies, an active
Autonomous Session, an AI Control Lease, a switch to Bridge with a **new** Owner
gesture Lease, then TotalMersion with Owner control of conversation and gesture.
It also demonstrates stale-command rejection, simulated Owner disconnect, a
suspended Session, Edge revocation and ordered audit events. No Twin.rent
Marketplace is needed.

Both demos explicitly acquire their simulated physical Edge before issuing
Leases. A separately provisioned `demo-device-admin` principal performs the
acquire; Controller permissions in Session Policy do not grant this right.
There is no device release or transfer in the acquire-only slice. The browser
Reset action creates a fresh isolated temporary database and boot; it must
not be treated as a way to release or recover a real device.

**Not a production deployment.** Local calls stand in for authenticated Core
and Controller transports. `owner_presence_confirmed=True` and
`owner_disconnected(...)` simulate trusted liveness signals; **no actual heartbeat
or physical presence verification is implemented**. Edge performs no robot
control or local OEM safety. Cross-host messaging, outbox delivery/ACK identity,
cryptographic integrity, policy-provider trust and exact physical fallback
are outside this slice. Remote revocation is not instantaneous if Edge is
unreachable; the local reference also checks Lease expiry.

Schemas in `spec/v0.1/` describe draft v0.1 Core objects, not a published
interoperability certification. `reference/runtime_core.py` persists fencing
counters, Leases and Session audit to SQLite for a single-host demo, not a
multi-node distributed Core. It accepts Grants only through a **trusted local
provisioning call**; untrusted clients must never be allowed to call it directly.

## Local visual demo (Core + Edge, interactive browser)

From repository root, after installing `requirements-reference.txt`:

```bash
python -m examples.demo_web --port 8765
```

Open **http://127.0.0.1:8765** on the same computer. The local web UI calls
real `RuntimeCore` and `EdgeFenceState` Python instances; it is **not** a
static mockup. There is no LLM/API billing or external browser dependency.

**One-click walkthrough:** press **Run Full Scenario** to reset the local
simulation and automatically drive the same HTTP actions used by the manual
buttons: Autonomous → AI wave → Bridge → Owner wave → TotalMersion →
Owner speech (visual only) → stale AI command denied → simulated disconnect →
stale Owner command denied. A step counter shows progress; unexpected Core
or Edge responses stop the walkthrough. While it runs, manual controls are
disabled. At the end the Session is **Suspended** and Edge has **no active
authority**. You can run it again to start a clean scenario. This is browser
orchestration of real local Core/Edge decisions, not a video or external robot
integration. The walkthrough can be interrupted by refreshing the page, and
the current state can then be reset.

**Manual walkthrough:**

1. Click **Start session**. Autonomous gives AI control of conversation and gesture.
2. Try **AI speaks (visual)** and **AI waves**. The Edge validates each command.
3. Click **Join as Identity Owner**. This simulates a trusted presence
   signal. Bridge issues new Leases: AI for conversation, Owner for gesture.
4. Click **Test old AI gesture lease** (denied), then **Owner waves** (accepted).
5. Click **Enter TotalMersion**. New Leases put Owner in charge of both
   conversation and gesture. Try **Owner speaks (visual)** and **Owner waves**.
6. Click **Test old AI conversation lease** to see the previous AI controller
   denied by Edge after the takeover.
7. **Separate safety test:** click **Simulate disconnect** from Bridge or
   TotalMersion. Session becomes Suspended (a status, **not** another Presence
   Mode). Click **Test disconnected owner** to observe rejection and Audit.
8. Click **Reset demonstration** for a new isolated local simulation.

The stylized robot illustration performs a short visual wave or nod only when
an Edge command check is accepted. Scripted speech is visual only, without
sound or a live voice model. It is **not** a robotics physics simulator,
rendering of a real OEM robot, or proof of hardware execution.

**Important limits:** The server deliberately binds only to `127.0.0.1` and
uses a demo-only CSRF token. There is no actual user authentication, identity
verification, robot transport, physical human-presence detection, OEM safety,
or real command execution. The owner join/disconnect and AI responses are
scripted, trusted local test signals. Edge Command Check results are kept in
volatile UI memory, separately from ordered durable Core audit events. The demo
requests a 60 s local TTL; after a demo Lease expires, commands require newly
issued authority. Do not expose this server to the internet.
