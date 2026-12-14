"""Bounded, serialized access to the persistent gateway account-control bridge."""
import json
import os
from pathlib import Path
import select
import subprocess
import threading
import time
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "workspace/lib"))


class AccountControls:
    def __init__(self, bridge=None, response_timeout=55):
        state = os.environ.get("OPENCLAW_STATE_DIR") or "/home/joseph/.openclaw"
        self.bridge = bridge or str(Path(state) / "workspace/lib/console_accounts.mjs")
        sys.path.insert(0, str(Path(self.bridge).parent))
        self.response_timeout = response_timeout
        self.lock = threading.Lock()
        self.process = None
        self.pending_rows = None
        self.pending_at = 0

    def close(self):
        process, self.process = self.process, None
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            process.stdin.close()
            process.stdout.close()

    def run(self, request):
        if not self.lock.acquire(blocking=False):
            return 409, b'{"error":"An account operation is in progress. Refresh status before retrying."}'
        try:
            import line_deletion
            from operator_writer import WriteRefused
            try:
                if request.get("action") == "list" and os.environ.get("GENAIE_LINE_DELETION") == "1":
                    # Connection state stays live. Only read-only deletion
                    # badges are cached; every action still reads its barrier.
                    if self.pending_rows is None or time.monotonic() - self.pending_at >= 60:
                        from console_campaigns import Store
                        with __import__("firestore_usage").scope("accounts"):
                            self.pending_rows = line_deletion.pending_operations(Store(os.environ))
                        self.pending_at = time.monotonic()
                    payload = line_deletion.pending_accounts(self.exchange(request), records=self.pending_rows)
                else:
                    if request.get("action") != "link-status":
                        self.pending_rows = None
                    payload = line_deletion.control(request, self.exchange)
                return 200, json.dumps(payload).encode()
            except WriteRefused as error:
                return error.status, json.dumps({"error": str(error)}).encode()
            except __import__("operator_config").ConfigUnavailable:
                return 503, b'{"error":"Line operation could not be confirmed. Refresh status, then retry Delete line to finish any pending cleanup."}'
        except (OSError, ValueError, KeyError, TimeoutError):
            self.close()
            return 503, b'{"error":"Account controls are unavailable. Check gateway availability and refresh status before retrying."}'
        finally:
            self.lock.release()

    def exchange(self, request):
        if self.process is None or self.process.poll() is not None:
            self.close()
            # argv only; never a shell, and never a credential on the command line.
            self.process = subprocess.Popen(
                ["node", self.bridge], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        self.process.stdin.write(json.dumps(request).encode() + b"\n")
        self.process.stdin.flush()
        deadline = time.monotonic() + self.response_timeout
        line = bytearray()
        while b"\n" not in line:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise TimeoutError()
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk or len(line) + len(chunk) > 1024 * 1024:
                raise ValueError()
            line.extend(chunk)
        if line.count(b"\n") != 1 or not line.endswith(b"\n"):
            raise ValueError()
        result = json.loads(line)
        if not isinstance(result, dict):
            raise ValueError()
        if result.get("ok") is True:
            return result["payload"]
        status = result.get("status", 502)
        if status not in (400, 404, 409, 502, 503, 504):
            status = 502
        from operator_writer import WriteRefused
        raise WriteRefused(result.get("error", "Account operation failed."), status=status)
