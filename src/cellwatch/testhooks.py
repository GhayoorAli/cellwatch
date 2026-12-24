"""Fault injection for the crash and drop tests. Does nothing unless a CW_TEST_* variable is set.

These hooks exist because the interesting failures sit between two lines of code, for example
after the database commit and before the ACK. They cannot be hit reliably from outside.
"""

import os
import signal
import time
from pathlib import Path


def crash_point(name: str) -> None:
    """Kills this process like ``kill -9`` when CW_TEST_CRASH_AT names this point.

    CW_TEST_CRASH_AFTER skips the first N visits.
    """
    if os.environ.get("CW_TEST_CRASH_AT") != name:
        return
    remaining = int(os.environ.get("CW_TEST_CRASH_AFTER", "0"))
    if remaining > 0:
        os.environ["CW_TEST_CRASH_AFTER"] = str(remaining - 1)
        return
    os.kill(os.getpid(), signal.SIGKILL)


def pause_point(name: str, timeout_s: float = 30.0) -> None:
    """Lets the drop test hold ingest here: ``NAME.arm`` -> ``NAME.reached`` -> ``NAME.release``."""
    directory = os.environ.get("CW_TEST_HOOK_DIR")
    if not directory:
        return
    base = Path(directory)
    armed = base / f"{name}.arm"
    if not armed.exists():
        return
    armed.rename(base / f"{name}.reached")
    release = base / f"{name}.release"
    deadline = time.monotonic() + timeout_s
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    release.unlink(missing_ok=True)
