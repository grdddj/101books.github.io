"""Which commit runs, for `/healthz`."""

import subprocess
from pathlib import Path


def git_version() -> str:
    """The commit the app was started from, so a deploy can tell the new code runs."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip()
