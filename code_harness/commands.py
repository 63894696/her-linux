from __future__ import annotations

import os
import shutil
import subprocess
import time


def find_git_bash() -> str:
    candidates = [
        os.environ.get("CODE_HARNESS_BASH", ""),
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    found = shutil.which("bash") or shutil.which("bash.exe") or ""
    if found and "system32" not in found.lower() and "windowsapps" not in found.lower():
        return found
    return ""


def bash_path(path: str) -> str:
    """Convert a Windows executable path for Git Bash; leave POSIX paths unchanged."""
    if os.name != "nt" or not (len(path) >= 3 and path[1] == ":"):
        return path.replace("\\", "/")
    drive = path[0].lower()
    rest = path[2:].replace("\\", "/").lstrip("/")
    return f"/{drive}/{rest}"


class CommandRunner:
    def __init__(self, cwd: str, timeout_s: float = 180.0):
        self.cwd = cwd
        self.timeout_s = timeout_s
        self.bash = find_git_bash()

    def run(self, command: str, timeout_s: float | None = None) -> dict:
        if not command or not command.strip():
            return {"ok": False, "rc": None, "output": "command must not be empty",
                    "timed_out": False}
        timeout = max(1.0, min(float(timeout_s or self.timeout_s), self.timeout_s))
        env = dict(os.environ)
        env.update({
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        })
        started = time.time()
        try:
            if self.bash:
                argv = [self.bash, "-c", command]
            else:
                # Keep direct test commands usable on machines without Git Bash.
                # This is not a cmd.exe fallback: executable + arguments are parsed
                # by subprocess without a shell.
                import shlex
                argv = shlex.split(command, posix=False)
            proc = subprocess.run(argv, cwd=self.cwd, env=env, capture_output=True,
                                 text=True, encoding="utf-8", errors="replace",
                                 timeout=timeout)
            output = (proc.stdout or "") + (proc.stderr or "")
            rc = proc.returncode
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", "replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            output = stdout + stderr
            rc = None
            timed_out = True
        except FileNotFoundError as exc:
            output = f"[environment error] executable not found: {exc}"
            rc = 127
            timed_out = False
        except Exception as exc:  # noqa: BLE001 - returned to model as tool evidence
            output = f"[command error] {type(exc).__name__}: {exc}"
            rc = None
            timed_out = False
        output = output[-16_000:]
        if timed_out:
            output += f"\n[command timed out after {timeout:.0f}s]"
        elif rc is not None:
            output += f"\n[rc={rc}; wall={time.time() - started:.1f}s]"
        return {"ok": rc == 0 and not timed_out, "rc": rc, "output": output,
                "timed_out": timed_out, "wall_s": round(time.time() - started, 1)}
