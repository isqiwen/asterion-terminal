"""An offline CLI uses the real MCP server from a child that ignores termination."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

root = Path(os.environ["ASTERION_ROOT"])
topic = os.environ["ASTERION_RESEARCH_SESSION"]
if sys.argv[1:] == ["--child"]:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with subprocess.Popen([sys.executable, "-I", "-B", "-m", "asterion_lab.mcp", "--root", str(root)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as mcp:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "ledger_update_seat",
            "arguments": {"session_id": topic, "seat": "builder", "role": "builder", "state": "working"},
        }}
        try:
            mcp.stdin.write(json.dumps(request) + "\n")
            mcp.stdin.flush()
            reply = json.loads(mcp.stdout.readline())
            assert not reply["result"]["isError"], reply
            target = root / f"{topic}.json"
            tmp = root / f".{topic}.{os.getpid()}.tmp"
            tmp.write_text(json.dumps([os.getppid(), os.getpid(), mcp.pid]))
            os.replace(tmp, target)
            time.sleep(60)
        finally:
            mcp.stdin.close()
else:
    subprocess.run([sys.executable, __file__, "--child"], check=True)
