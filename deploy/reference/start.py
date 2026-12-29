"""Startup entry point for the reference Compose application."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys

from hecate.ops.backup.reference import reference_lock, verify_dispatch_start
from hecate.ops.backup.reference_db import ReferenceBackupError


def _run(phase: str) -> int:
    with reference_lock(exclusive=phase == "migrate", inherit=phase in {"preflight", "dispatch"}):
        asyncio.run(verify_dispatch_start())
        if phase == "preflight":
            os.execv(sys.executable, [sys.executable, "-m", "hecate.ops.preflight", "--reference"])  # noqa: S606
        if phase == "migrate":
            if os.environ.get("HECATE_REFERENCE_MODE") == "recovery":
                return 0
            command = [sys.executable, "-m", "alembic", "upgrade", "head"]
            result = subprocess.run(command, capture_output=True, check=False)  # noqa: S603
            if result.returncode:
                print("Database migration failed.", file=sys.stderr)
            return result.returncode
        os.execv(  # noqa: S606
            sys.executable,
            [sys.executable, "-m", "uvicorn", "hecate.main:app", "--host", "0.0.0.0", "--port", "8000"],  # noqa: S104
        )


def main() -> int:
    """Start the requested phase once its deployment guard permits it."""
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("migrate", "preflight", "dispatch"))
    phase = parser.parse_args().phase
    logging.disable(logging.CRITICAL)
    try:
        return _run(phase)
    except ReferenceBackupError as error:
        print(f"Reference deployment guard: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("Reference deployment guard refused startup.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
