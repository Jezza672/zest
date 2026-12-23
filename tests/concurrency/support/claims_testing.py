"""Helpers for Zestfiles written by the concurrency tests, which the harness puts on PYTHONPATH."""

import os
import time
from pathlib import Path


def wait_for_release(name: str) -> None:
    """Block until the test calls `Project.release(name)`, so that a task holds its claims for as long as the test needs."""
    marker = Path(os.environ["ZEST_TEST_BARRIERS"]) / name / "release"
    while not marker.exists():
        time.sleep(0.02)
