"""Run helper processes with a deadline, an output limit and prompt cancellation."""
import os
import selectors
import signal
import subprocess
import time

CANCEL_POLL_S = 0.05
STDERR_KEEP = 4096


class ProcessCancelled(RuntimeError):
    pass


def _kill_group(proc):
    # The process leads its own group, so helpers it spawned go with it.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_bounded(cmd, timeout, max_bytes, cancelled=None):
    """Return the stdout of `cmd`, killing it on deadline, excess output or cancellation.

    `cancelled` is polled while the process runs. The process is always reaped
    before this returns or raises.
    """
    if cancelled is not None and cancelled():
        raise ProcessCancelled(f"{cmd[0]} cancelled")
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    out = bytearray()
    err = bytearray()
    finished = False
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            sel.register(proc.stderr, selectors.EVENT_READ)
            while sel.get_map() or proc.poll() is None:
                if cancelled is not None and cancelled():
                    raise ProcessCancelled(f"{cmd[0]} cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{cmd[0]} did not finish within {timeout:g}s")
                if not sel.get_map():
                    # Output is closed but the process is still exiting.
                    try:
                        proc.wait(timeout=min(CANCEL_POLL_S, remaining))
                    except subprocess.TimeoutExpired:
                        pass
                    continue
                for key, _ in sel.select(timeout=min(CANCEL_POLL_S, remaining)):
                    chunk = os.read(key.fd, 1 << 20)
                    if not chunk:
                        sel.unregister(key.fileobj)
                    elif key.fileobj is proc.stderr:
                        err += chunk[: STDERR_KEEP - len(err)]
                    else:
                        if len(out) + len(chunk) > max_bytes:
                            raise RuntimeError(f"{cmd[0]} produced more than {max_bytes} bytes")
                        out += chunk
        finished = True
    finally:
        if not finished:
            _kill_group(proc)
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()
    if proc.returncode != 0:
        detail = err.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"{cmd[0]} failed with status {proc.returncode}" + (f": {detail}" if detail else ""))
    return out
