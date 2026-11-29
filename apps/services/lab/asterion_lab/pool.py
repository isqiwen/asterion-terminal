"""Persistent Lab child worker pool for sweeps and factor batches."""
import asyncio
from pathlib import Path

from asterion_lab import worker


class PooledWorker:
    """One persistent Lab child process reused across tasks of the same sweep or factor batch."""

    def __init__(self, process):
        self.process = process
        self.tail = bytearray()
        self.drain_task = asyncio.create_task(self._drain_stderr())

    @classmethod
    async def spawn(cls, module: str, directory: Path, cwd: str) -> "PooledWorker":
        process = await asyncio.create_subprocess_exec(
            *worker.command(module),
            "--worker",
            str(directory),
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return cls(process)

    async def _drain_stderr(self):
        while chunk := await self.process.stderr.read(65536):
            self.tail.extend(chunk)
            if len(self.tail) > 65536:
                del self.tail[:-65536]

    def alive(self) -> bool:
        return self.process.returncode is None

    def terminate(self):
        if self.alive():
            self.process.terminate()

    def reset_tail(self):
        self.tail.clear()

    def error_text(self) -> str:
        return self.tail.decode(errors="replace").strip()

    async def close_and_wait(self, *, force: bool = False):
        if force:
            self.terminate()
        if self.process.stdin and not self.process.stdin.is_closing():
            self.process.stdin.close()
        try:
            await self.process.wait()
        finally:
            await self.drain_task

    def close(self):
        asyncio.create_task(self.close_and_wait())

    def kill_and_close(self):
        asyncio.create_task(self.close_and_wait(force=True))


async def acquire_worker(
    pool_map: dict,
    key: str,
    module: str,
    directory: Path,
    cwd: str,
) -> PooledWorker:
    idle = pool_map.get(key)
    while idle:
        pooled = idle.pop()
        if pooled.alive():
            return pooled
        pooled.close()
    return await PooledWorker.spawn(module, directory, cwd)


async def close_idle_workers(pool_map: dict, key: str, *, force: bool = False):
    workers = pool_map.pop(key, ())
    if workers:
        await asyncio.gather(*(pooled.close_and_wait(force=force) for pooled in workers))
