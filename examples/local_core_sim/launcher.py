"""One-host spawn/IPC smoke probe. No Core, Lease, or simulated action here."""

import multiprocessing as mp
import os
import socket
import time
from uuid import uuid4

from .transport import Channel, ChannelError


def _worker(authority_sock, control_sock, channel_id, control_id, role, boot_id):
    authority = control = None
    try:
        authority = Channel(authority_sock, channel_id, role + "-authority",
                            edge_id="probe-edge", edge_boot_id=boot_id)
        control = Channel(control_sock, control_id, role + "-control")
        deadline = time.monotonic() + 8
        pending = []
        while time.monotonic() < deadline and not (authority.closed or control.closed):
            # No authority or command processing in this transport-only slice.
            if authority.pump():
                authority.close("unexpected_probe_authority")
                break
            for frame in control.pump():
                if pending:
                    control.close("unexpected_probe_request")
                    break
                pending.append(frame)
            if pending and authority.online and authority.pong_count and not control.closed:
                req = pending.pop()
                data = {"pid": os.getpid(), "online": True,
                        "heartbeat_roundtrips": authority.pong_count}
                if role == "core" and req["payload"] == {"op": "probe", "args": {}}:
                    control.send("scenario_result", {"accepted": True, "reason": "ipc_probe",
                                                     "data": data}, response_to=req["request_id"])
                elif role == "edge" and req["payload"] == {"envelope": {"probe": True}}:
                    control.send("command_result", {"outcome": "denied",
                                                    "reason": "probe_no_authority",
                                                    "data": data}, response_to=req["request_id"])
                else:
                    control.close("unexpected_probe_request")
            time.sleep(0.005)
    finally:
        if authority is not None:
            authority.close()
        if control is not None:
            control.close()
        authority_sock.close()
        control_sock.close()


def spawn_ipc_probe():
    """Run a bounded probe including socket transfer, handshake, and heartbeat."""
    ctx = mp.get_context("spawn")
    sockets = []
    processes = []
    controls = []
    successful = False

    def pair():
        a, b = socket.socketpair()
        sockets.extend((a, b))
        return a, b

    try:
        core_authority, edge_authority = pair()
        launcher_core, core_control = pair()
        launcher_edge, edge_control = pair()
        channel_id, core_id, edge_id, boot_id = (uuid4().hex for _ in range(4))
        for role, authority, control, control_id in (
            ("core", core_authority, core_control, core_id),
            ("edge", edge_authority, edge_control, edge_id),
        ):
            child = ctx.Process(target=_worker, args=(authority, control, channel_id,
                                                       control_id, role, boot_id))
            child.start()
            processes.append(child)
            # Close launcher copies only after start has transferred them.
            authority.close()
            control.close()
        core = Channel(launcher_core, core_id, "launcher-core")
        controls.append(core)
        edge = Channel(launcher_edge, edge_id, "launcher-edge")
        controls.append(edge)
        requests = {
            "core": core.send("scenario_request", {"op": "probe", "args": {}}),
            "edge": edge.send("command", {"envelope": {"probe": True}}),
        }
        results = {}
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            for role, channel in (("core", core), ("edge", edge)):
                if role in results:
                    continue
                for response in channel.pump():
                    if response["request_id"] != requests[role] or role in results:
                        raise ChannelError("probe_result_mismatch")
                    results[role] = response["payload"]
                if channel.closed and role not in results:
                    raise ChannelError(channel.reason)
            if len(results) == 2:
                pids = {r["data"]["pid"] for r in results.values()}
                if (len(pids) != 2 or os.getpid() in pids
                        or not results["core"]["accepted"]
                        or results["edge"]["outcome"] != "denied"
                        or results["edge"]["reason"] != "probe_no_authority"
                        or not all(r["data"]["online"] and r["data"]["heartbeat_roundtrips"] > 0
                                   for r in results.values())):
                    raise ChannelError("probe_incomplete")
                successful = True
                return results
            time.sleep(0.005)
        raise ChannelError("probe_timeout")
    finally:
        for control in controls:
            control.close()
        for sock in sockets:
            sock.close()
        clean_shutdown = True
        for child in processes:
            child.join(2)
            if child.is_alive():
                clean_shutdown = False
                child.terminate()
                child.join(2)
                if child.is_alive():
                    child.kill()
                    child.join(2)
            if not child.is_alive():
                clean_shutdown = clean_shutdown and child.exitcode == 0
                child.close()
            else:
                clean_shutdown = False
        if successful and not clean_shutdown:
            raise ChannelError("probe_shutdown_failed")


if __name__ == "__main__":
    print(spawn_ipc_probe())
