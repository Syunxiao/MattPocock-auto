"""OS process birth identities for workflow-owned verification processes.

No PID-only termination: unsupported platforms and unreadable identities fail closed.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys


def identity(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"$p = Get-Process -Id {pid} -ErrorAction Stop; $p.StartTime.ToUniversalTime().Ticks.ToString()"],
                capture_output=True, text=True, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            birth = result.stdout.strip()
            if result.returncode or not birth.isdigit():
                return None
            return {"pid": pid, "birth": birth, "platform": "win32"}
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rfind(")") + 2:].split()
        if fields[0] == "Z":
            return None
        return {"pid": pid, "birth": fields[19], "platform": "procfs", "group": int(fields[2])}
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def exists(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        # kill(pid, 0) on Windows Python is not a safe existence probe.
        try:
            result = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                                    capture_output=True, text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            return f'"{pid}"' in result.stdout if result.returncode == 0 else True
        except (OSError, subprocess.TimeoutExpired):
            return True
    try:
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists():
            text = stat.read_text()
            if text[text.rfind(")") + 2:].split()[0] == "Z":
                return False
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def inspect(record, pid):
    actual = identity(pid)
    if actual is None:
        return "unknown" if exists(pid) else "exited"
    return "owned" if record == actual else "unverified"


def stop(record):
    if not isinstance(record, dict) or identity(record.get("pid")) != record:
        raise ValueError("Process birth identity changed or unavailable; refusing termination.")
    pid = record["pid"]
    if os.name == "nt":
        result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode and exists(pid):
            raise ValueError("Owned process could not be stopped.")
    else:
        # Only the verifier's detached child can own a process group.
        if record.get("group") == pid:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] in {"identity", "exists"}:
        print(json.dumps((identity if sys.argv[1] == "identity" else exists)(int(sys.argv[2]))))
    else:
        raise SystemExit("Only read-only identity/exists PID is exposed as a standalone command.")
