# Experimental local IPC probe

This is the transport-only slice of the first end-to-end simulator proposed in
[RFC-0007](../../rfcs/RFC-0007-local-core-offline-operation.md). It exercises
Python's standard-library socketpair and spawn mechanisms. It does not instantiate
Runtime Core or EdgeFenceState, issue Control Leases, run an adapter, or demonstrate
offline operation. Probe replies are transport fixture results, not authority or
physical execution outcomes.

From the repository root:

```sh
python -m examples.local_core_sim.launcher
python -m unittest discover -s tests -p test_local_ipc.py -v
```

The launcher creates three isolated socket pairs, passes only the assigned
endpoints to two separately spawned workers, and closes its unused copies.
The authority link checks the configured channel and Edge boot and exchanges
heartbeats. Launcher control endpoints permit different directions and frame
types. The probe reports separate worker PIDs, completed heartbeats, and an
explicit command refusal. It uses no listening service or network credentials.
The transport probe is included in the test suite for Windows and Linux.
The Local Core integration below has been verified on Linux; its Windows
execution remains to be verified.

## Boundary and limits

The transport assumes a trusted launcher, trusted workers, and OS protection of
the assigned handles. A receiver must first obtain its endpoint through this
assignment; a channel ID alone does not establish trust. The endpoint closes
on mismatch, including an unexpected channel ID. The private JSON wrapper is
local to the example, not a normative wire schema. Runtime payload validation
and authorization, durable outbox acknowledgement, time trust and execution
belong to later integration. In particular a transport receipt cannot prove a
device is stopped or free.

Frames use a four-byte network-order length, maximum 16 KiB UTF-8 JSON, explicit
direction checking, and bounded nonblocking reads and writes. The normal
outgoing quota is 12 frames/48 KiB, total 16 frames/64 KiB, with remaining
capacity available to small priority frames. The receiver holds at most one
incomplete frame. Partial or queued writes time out at 200 ms, incomplete reads
at 200 ms, hello at 2 s, and authority results at 300 ms. The queue deadline
starts on enqueue, conservatively including time spent waiting to write.
Heartbeats run every 100 ms with a 500 ms response deadline. These are
experimental values, not real-time guarantees.

A closed channel is terminal. A separate assigned connection is needed for
any later communication; this slice implements neither live reconnect nor
authority replay. Application frames decoded during a pump that ends in a
terminal fault are withheld. Authority updates allow one outstanding message;
a receipt must match the request and outbox identifier and cannot precede
transmission. A rejection terminates the channel and preserves its diagnostic
result separately. The Core integration below must validate current authority,
apply durable acknowledgement only to the appropriate positive result, and
handle pending revocations and unresolved outcomes. Transport code alone
does not satisfy those Runtime requirements.

No dependency on MuJoCo, ROS, a Marketplace service or real hardware is
introduced. This example does not establish production transport security,
hardware timing, verified fencing, transfer or safe-state behavior.

## Local Core and simulated actions

After installing the reference requirements, run:

```sh
python -m examples.local_core_sim.simulator
python -m unittest discover -s tests -p test_local_core_sim.py -v
```

The integration uses a temporary SQLite Core and an actual EdgeFenceState in
separate spawned processes. A fixed local controller acquires two renewable
Autonomous control domains for a simulated physical Edge. The launcher requests
three renewals per domain; the same Lease, generation and device epoch remain,
while installation sequence increases. Every issuance/renewal has a distinct
Core decision and a correlated positive Edge delivery result before the next
controller request. The simulated adapter reports queue, acceptance, start and
completion separately; it supports only a greeting and a symbolic gesture.
At the end, Core revokes control and a subsequent command is denied.

The host clock guard samples UTC against monotonic time and shares a sticky
fault flag. Edge independently observes installed authorities while idle. The
adapter does not execute physical actions, and a delivery acknowledgement is
not proof of physical stop, drain, fence or release. No network service,
external client authentication, WAN simulation, reconnection, real clock
assurance or OEM integration is included. The temporary experiment does not
test restart/recovery or all offline fault cases.
