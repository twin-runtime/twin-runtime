"""Run a two-process reference simulation with bounded local lease renewal."""
from datetime import datetime, timezone
import multiprocessing as mp
from pathlib import Path
import socket
import tempfile
import time
from uuid import uuid4

from .transport import Channel, ChannelError
from .workers import core_worker, edge_worker, CONTROLLER, SESSION, DOMAINS


class LocalSimulation:
    def __init__(self):
        self.ctx = mp.get_context("spawn")
        self.sockets, self.processes, self.controls = [], [], []
        self.temp = None

    def __enter__(self):
        def pair():
            a, b = socket.socketpair()
            self.sockets.extend((a, b))
            return a, b
        try:
            self.temp = tempfile.TemporaryDirectory(prefix="twin-local-sim-")
            db = str(Path(self.temp.name) / "runtime.sqlite")
            ca, ea = pair()
            lc, cc = pair()
            le, ec = pair()
            channel_id, core_id, edge_id, boot = (uuid4().hex for _ in range(4))
            self.fault = self.ctx.Event()
            ready = self.ctx.Event()
            child = self.ctx.Process(target=core_worker, args=(ca, cc, channel_id, core_id, boot, db, self.fault, ready))
            child.start()
            self.processes.append(child)
            ca.close()
            cc.close()
            if not ready.wait(8):
                raise ChannelError("core_start_timeout")
            child = self.ctx.Process(target=edge_worker, args=(ea, ec, channel_id, edge_id, boot, self.fault))
            child.start()
            self.processes.append(child)
            ea.close()
            ec.close()
            self.core = Channel(lc, core_id, "launcher-core")
            self.controls.append(self.core)
            self.edge = Channel(le, edge_id, "launcher-edge")
            self.controls.append(self.edge)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.request("probe", {})["data"]["online"]:
                    return self
                time.sleep(.025)
            raise ChannelError("authority_start_timeout")
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type, exc, tb):
        for channel in self.controls:
            channel.close()
        for sock in self.sockets:
            sock.close()
        clean = True
        for child in self.processes:
            child.join(2)
            if child.is_alive():
                clean = False
                child.terminate()
                child.join(2)
            if child.is_alive():
                child.kill()
                child.join(2)
            if not child.is_alive():
                clean = clean and child.exitcode == 0
                child.close()
            else:
                clean = False
        if self.temp is not None:
            self.temp.cleanup()
        if not clean and exc_type is None:
            raise ChannelError("worker_shutdown_failed")

    @staticmethod
    def receive(channel, req, terminal):
        results = []
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            for frame in channel.pump():
                if frame["request_id"] != req:
                    raise ChannelError("unexpected_result")
                results.append(frame["payload"])
            if channel.closed:
                raise ChannelError(channel.reason)
            if results and terminal(results[-1]):
                return results
            time.sleep(.005)
        raise ChannelError("scenario_timeout")

    def request(self, op, args):
        req = self.core.send("scenario_request", {"op": op, "args": args})
        return self.receive(self.core, req, lambda _: True)[-1]

    def command(self, lease):
        env = {"command_id": "command_" + uuid4().hex, "session_id": SESSION,
               "control_domain": lease["control_domain"], "controller_id": CONTROLLER,
               "lease_id": lease["lease_id"], "lease_generation": lease["generation"],
               "issued_at": datetime.now(timezone.utc).isoformat(),
               "payload": {"say": "hello"} if lease["control_domain"] == "conversation" else {"gesture": "wave"}}
        req = self.edge.send("command", {"envelope": env})
        return self.receive(self.edge, req, lambda p: p["outcome"] in ("completed", "denied", "interrupted"))


def run_demo():
    with LocalSimulation() as sim:
        leases, history, actions = {}, [], []
        for domain in DOMAINS:
            result = sim.request("issue", {"domain": domain})
            if not result["accepted"]:
                raise ChannelError(result["reason"])
            leases[domain] = result["data"]
        history.append(dict(leases))
        for _ in range(3):
            for domain, lease in leases.items():
                actions.append(sim.command(lease))
                result = sim.request("renew", {"domain": domain, "expected_sequence": lease["installation_sequence"]})
                if not result["accepted"]:
                    raise ChannelError(result["reason"])
                leases[domain] = result["data"]
            history.append(dict(leases))
            time.sleep(.1)
        revoked = sim.request("revoke", {})
        denied = sim.command(leases["conversation"])
        return {"worker_pids": [p.pid for p in sim.processes], "history": history,
                "actions": actions, "revocation": revoked, "after_revoke": denied}


if __name__ == "__main__":
    result = run_demo()
    print("Core / Edge PIDs:", result["worker_pids"])
    for snapshot in result["history"]:
        print({domain: (lease["generation"], lease["installation_sequence"], lease["device_epoch"])
               for domain, lease in snapshot.items()})
    print("Actions:", [[p["outcome"] for p in action] for action in result["actions"]])
    print("Revoke:", result["revocation"], "After revoke:", result["after_revoke"])
