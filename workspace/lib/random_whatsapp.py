"""Deadline-bound single submission on the existing live socket action worker.

This never enters the gateway's deferred outbound queue. A missing receipt is
uncertain and the durable coordinator will never enqueue that task again.
"""
import json
import os
from pathlib import Path
import time
import uuid


def send(task, target, text, image_path, account, env=None):
    env = os.environ if env is None else env
    root = Path(env.get("OPENCLAW_STATE_DIR") or Path.home() / ".openclaw")
    identifier = str(uuid.uuid5(uuid.NAMESPACE_URL, task["id"]))
    directory = root / "runtime" / "whatsapp-group-actions" / account
    for name in ("requests", "results"):
        (directory / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    result = directory / "results" / (identifier + ".json")
    request = directory / "requests" / (identifier + ".json")
    payload = dict(id=identifier, operation="campaign-ad", jid=target, text=text,
                   image=image_path, expiresAt=task["deadline"] * 1000)
    # Even a stale receipt is evidence; never bypass it to submit another copy.
    if not result.exists() and not request.exists():
        temporary = request.with_suffix("." + uuid.uuid4().hex + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, request)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            answer = json.loads(result.read_text())
            if answer.get("id") == identifier:
                return bool(answer.get("messageId")), json.dumps(answer)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return False, "WhatsApp socket receipt unreadable; outcome uncertain"
        time.sleep(0.2)
    return False, "WhatsApp socket receipt timed out; outcome uncertain"
