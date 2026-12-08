"""
Sandboxed Python code execution for AutoGrader.
Runs student code in a subprocess with timeout and input injection.
Environment variables are stripped to prevent secret leakage.
"""

import os
import re
import shutil
import signal
import subprocess
import tempfile

from config import get_default_inputs, get_timeout_seconds

try:
    import resource
except ImportError:  # Windows has no resource module
    resource = None

# Minimal environment for student code — no secrets, no API keys
_SAFE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp",
    "LANG": "en_US.UTF-8",
    # Keep numpy/pandas from starting a thread per CPU core
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
}

_MAX_MEMORY_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB (pandas/matplotlib need headroom)
_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB per file written


def _limit_resources(cpu_seconds):
    """Runs in the child just before student code starts: cap CPU, memory and file size."""
    if resource is None:
        return
    limits = [
        (resource.RLIMIT_CPU, cpu_seconds),
        (resource.RLIMIT_FSIZE, _MAX_FILE_BYTES),
        (resource.RLIMIT_AS, _MAX_MEMORY_BYTES),
    ]
    for kind, value in limits:
        try:
            resource.setrlimit(kind, (value, value))
        except (ValueError, OSError):
            pass  # macOS doesn't support every limit; Linux (Docker) does


def run_python_code(code, timeout=None):
    """Safely run Python code and capture output"""
    if timeout is None:
        timeout = get_timeout_seconds()

    # Create a temporary file
    with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False) as f:
        f.write(code)
        temp_file = f.name

    work_dir = tempfile.mkdtemp(prefix="student-")
    proc = None
    try:
        # Run with timeout, provide input for input() calls.
        # Clean environment (no secrets), its own empty working folder,
        # resource limits, and its own process group so a timeout kills
        # anything the code started too.
        proc = subprocess.Popen(
            ['python3', temp_file],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_SAFE_ENV,
            cwd=work_dir,
            start_new_session=True,
            preexec_fn=lambda: _limit_resources(int(timeout) + 1),
        )
        output, errors = proc.communicate(input=get_default_inputs(), timeout=timeout)
        result = subprocess.CompletedProcess(proc.args, proc.returncode, output, errors)

        # Clean up ANSI codes if any
        ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
        output = ansi_escape.sub('', output)
        errors = ansi_escape.sub('', errors)

        return {
            "success": result.returncode == 0,
            "output": output[:2000] if output else "(no output)",
            "errors": errors[:1000] if errors else None,
            "returncode": result.returncode
        }
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        return {
            "success": False,
            "output": "",
            "errors": f"Code timed out (took longer than {timeout} seconds)",
            "returncode": -1
        }
    except Exception as e:
        return {
            "success": False,
            "output": "",
            "errors": f"Error running code: {str(e)}",
            "returncode": -1
        }
    finally:
        _kill_group(proc)
        os.unlink(temp_file)
        shutil.rmtree(work_dir, ignore_errors=True)


def _kill_group(proc):
    """Kill the student process and anything it spawned."""
    if proc is None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.communicate(timeout=1)
    except Exception:
        pass
