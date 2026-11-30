"""Client for calling the local Lab service over its Unix socket or in-process.

When Terminal is running, Lab publishes its private Unix socket path in
`<root>/lab/endpoint.json` (mode 0600). External research tools connect to that
live process so submitted runs appear in Terminal in real time and share one
worker pool and SQLite owner. When no live Lab answers, the client falls back
to an in-process `Service` on the same `<root>/lab/data` directory.
"""
import asyncio
import json
import os
from pathlib import Path
import struct
import sys

from asterion.common_pb2 import ErrorCode
from asterion.lab_pb2 import Request, Response

from asterion_lab.log import ProcessLog
from asterion_lab.service import Service
from asterion_lab.warehouse_client import Endpoint

MAX_REPLY = 64 * 1024 * 1024


class LabCallError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def default_root() -> Path:
    configured = os.environ.get("ASTERION_ROOT", "").strip()
    if configured:
        return Path(configured)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Asterion"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "asterion"


def live_endpoint(root: Path) -> str | None:
    pointer = root / "lab" / "endpoint.json"
    if not pointer.is_file():
        return None
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
        endpoint = str(data.get("endpoint") or "")
        pid = int(data.get("pid") or 0)
        if not endpoint or pid <= 1 or not Path(endpoint).exists():
            return None
        os.kill(pid, 0)
        return endpoint
    except (OSError, ValueError, TypeError):
        return None


async def send_unix(endpoint: str, request: Request, timeout: float = 65.0) -> Response:
    payload = request.SerializeToString()

    async def exchange() -> Response:
        reader, writer = await asyncio.open_unix_connection(endpoint)
        try:
            writer.write(struct.pack("!I", len(payload)) + payload)
            await writer.drain()
            size, = struct.unpack("!I", await reader.readexactly(4))
            if not 0 < size <= MAX_REPLY:
                raise LabCallError("operation_failed", f"invalid lab reply size: {size}")
            reply = Response()
            reply.ParseFromString(await reader.readexactly(size))
            return reply
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    return await asyncio.wait_for(exchange(), timeout=timeout)


def _error_name(code: int) -> str:
    try:
        name = ErrorCode.Name(code)
    except ValueError:
        return "operation_failed"
    return name.removeprefix("ERROR_CODE_").lower()


class LabClient:
    """Calls Lab over Terminal's live Unix socket when present, else in-process."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        endpoint: str | None = None,
        repository: Path | None = None,
        service: Service | None = None,
    ):
        self.root = (root or default_root()).resolve()
        self.repository = (repository or (self.root / "research")).resolve()
        self.lab_directory = self.root / "lab" / "data"
        self._explicit_endpoint = endpoint
        self._injected_service = service
        self._local_service: Service | None = None
        self._sequence = 0

    def _next_id(self) -> int:
        self._sequence += 1
        return self._sequence

    def _ensure_local_service(self) -> Service:
        if self._local_service is None:
            lab_home = self.root / "lab"
            (lab_home / "logs").mkdir(parents=True, exist_ok=True)
            self.lab_directory.mkdir(parents=True, exist_ok=True)
            log = ProcessLog("asterion_lab_mcp", lab_home)
            self._local_service = Service(
                "lab",
                self.lab_directory,
                log,
                Endpoint(self.root / "terminal" / "data"),
            )
            self._local_service.initialized = True
        return self._local_service

    async def call(self, request: Request, *, timeout: float = 65.0) -> Response:
        if not request.id:
            request.id = self._next_id()
        if self._injected_service is not None:
            reply = await self._injected_service.reply(request)
        elif self._explicit_endpoint is not None:
            reply = await send_unix(self._explicit_endpoint, request, timeout=timeout)
        else:
            endpoint = live_endpoint(self.root)
            if endpoint is not None:
                try:
                    reply = await send_unix(endpoint, request, timeout=timeout)
                except (OSError, asyncio.IncompleteReadError):
                    reply = await self._ensure_local_service().reply(request)
            else:
                reply = await self._ensure_local_service().reply(request)

        if reply.WhichOneof("result") == "error":
            raise LabCallError(_error_name(reply.error.code), reply.error.message)
        return reply

    async def close(self):
        if self._local_service is not None:
            self._local_service.reads.shutdown(wait=False)
            self._local_service = None
