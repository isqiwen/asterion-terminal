"""The Python research service. The Terminal starts it as

    python3 -I -B -m asterion_lab --owner-pid <pid> --session <name> --directory <dir>
        --terminal-data <Terminal data directory> --health-endpoint <socket> --endpoint <socket>

and probes the health endpoint. Requests and replies are Protobuf messages
(asterion/lab.proto) framed by a 4-byte big-endian length, as every Asterion
local channel is. The service exits when the Terminal that owns it is gone.
"""
import argparse
import asyncio
import json
import os
import signal
import struct
import sys
from pathlib import Path

from asterion.lab_pb2 import Request

from asterion_lab.log import ProcessLog
from asterion_lab.service import MODULE, Service
from asterion_lab.warehouse import write_durably
from asterion_lab.warehouse_client import Endpoint
from asterion_lab.version import VERSION, COMMIT

MAX_REQUEST = 64 * 1024 * 1024


async def connection(service: Service, reader, writer):
    try:
        while True:
            try:
                size, = struct.unpack("!I", await reader.readexactly(4))
            except asyncio.IncompleteReadError:
                return
            if not 0 < size <= MAX_REQUEST:
                service.log.write("warning", MODULE, "frame.rejected", size=size)
                return
            request = Request()
            request.ParseFromString(await reader.readexactly(size))
            payload = (await service.reply(request)).SerializeToString()
            writer.write(struct.pack("!I", len(payload)) + payload)
            await writer.drain()
    except Exception as error:  # one client's failure never stops the service
        service.log.write("warning", MODULE, "connection.failed", message=str(error))
    finally:
        writer.close()


def _publish_endpoint(pointer: Path, endpoint: str):
    payload = json.dumps({"endpoint": endpoint, "pid": os.getpid()}).encode("utf-8")
    write_durably(pointer, payload)
    os.chmod(pointer, 0o600)


def _clear_endpoint(pointer: Path):
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
        if data.get("pid") == os.getpid():
            pointer.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


async def run(service: Service, owner: int, endpoints):
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stopping.set)
    servers = []
    for endpoint in endpoints:
        Path(endpoint).unlink(missing_ok=True)
        servers.append(await asyncio.start_unix_server(
            lambda reader, writer: connection(service, reader, writer), path=endpoint))
    pointer = service.directory.parent / "endpoint.json"
    if endpoints:
        _publish_endpoint(pointer, str(endpoints[0]))
    service.initialized = True
    service.log.write("info", MODULE, "service.started", version=VERSION, commit=COMMIT)

    async def watch_owner():
        # The Terminal's death ends its services; nothing else would stop this one.
        # The parent changes as soon as it exits, even while nobody has reaped it.
        while os.getppid() == owner:
            await asyncio.sleep(1)
        # Before logging: a removed log directory must not keep this process alive.
        stopping.set()
        service.log.write("warning", MODULE, "owner.lost", owner_pid=owner)

    watcher = asyncio.create_task(watch_owner())
    try:
        await stopping.wait()
    finally:
        watcher.cancel()
        if endpoints:
            _clear_endpoint(pointer)
        for server in servers:
            server.close()
        service.stop_workers()
        service.log.write("info", MODULE, "service.stopped")


def main():
    parser = argparse.ArgumentParser(prog="asterion_lab", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"asterion_lab {VERSION} ({COMMIT})")
    parser.add_argument("--owner-pid", type=int, required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--terminal-data", required=True)
    parser.add_argument("--health-endpoint", required=True)
    parser.add_argument("--endpoint", required=True)
    arguments = parser.parse_args()
    # <root>/lab/data: the lab's installation is <root>/lab.
    log = ProcessLog("asterion_lab", Path(arguments.directory).parent)
    try:
        directory = Path(arguments.directory)
        if arguments.owner_pid <= 1:
            raise ValueError("invalid owner process")
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError(f"service directory is missing: {directory}")
        service = Service(arguments.session, directory, log, Endpoint(Path(arguments.terminal_data)))
        # Not asyncio.run: its teardown waits for worker threads, and a thread
        # blocked on a vendor or a peer would keep this process alive after its
        # owner is gone. Completed cache files and research results stay.
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(run(service, arguments.owner_pid,
                                    [arguments.endpoint, arguments.health_endpoint]))
        os._exit(0)
    except Exception as error:
        log.write("error", MODULE, "service.failed", message=str(error))
        print(f"Lab service failed: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
