"""Keep a Terminal-managed CLI and its MCP processes alive only while the owning pipe is open."""
import asyncio
from contextlib import closing, suppress
import fcntl
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time

from asterion_lab.ledger import ResearchLedger


def finish(root, topic, name, reason, stopped, finished_ms):
    # Lab may already have shut down when the desktop is killed.
    if (root / "lab/endpoint.json").is_file():
        from asterion.lab_pb2 import Request
        from asterion_lab.client import live_endpoint, send_unix
        if endpoint := live_endpoint(root):
            request = Request()
            request.reset_research_seats.session_id = topic
            request.reset_research_seats.seat = name
            request.reset_research_seats.reason = reason
            request.reset_research_seats.before_ms = finished_ms
            request.reset_research_seats.cancel_trials = stopped
            try:
                reply = asyncio.run(send_unix(endpoint, request))
            except (ConnectionError, FileNotFoundError, asyncio.IncompleteReadError):
                pass
            else:
                if reply.HasField("error"):
                    raise RuntimeError(reply.error.message)
                return
    with closing(ResearchLedger(root / "lab/data")) as ledger:
        ledger.interrupt_seats(topic, seat=name, reason=reason, before_ms=finished_ms)


def stop_group(child):
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        child.poll()
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()


def main():
    job = json.loads(sys.stdin.buffer.readline())
    root = Path(job["root"])
    name, topic = job["name"], job["topic"]
    # A replacement desktop can open before the previous runner has finished closing its topic.
    locks = root / "lab" / "runner-locks"
    locks.mkdir(parents=True, exist_ok=True)
    with (locks / topic).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run(job, root, topic, name)


def run(job, root, topic, name):
    stopped = False
    code = 1
    try:
        with tempfile.TemporaryFile() as prompt:
            prompt.write(job["input"].encode())
            prompt.seek(0)
            child = subprocess.Popen(job["args"], start_new_session=True, stdin=prompt)
        try:
            with suppress(BrokenPipeError):
                os.write(3, f"{child.pid}\n".encode())
            while child.poll() is None:
                if select.select([sys.stdin.buffer], [], [], 0.2)[0]:
                    stopped = True
                    break
        finally:
            stop_group(child)
        code = 0 if stopped else child.returncode
    finally:
        if stopped:
            reason = f"{name} stopped"
        elif code == 0:
            reason = f"{name} finished"
        else:
            reason = f"{name} exited with code {code}"
        finish(root, topic, name, reason, stopped or code != 0, time.time_ns() // 1_000_000)
    if stopped:
        with suppress(BrokenPipeError):
            os.write(3, b"stopped\n")
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
