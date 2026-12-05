#!/usr/bin/env python3
"""Run the CapFriendly updater and email its output through oth_shared."""

from datetime import datetime
from pathlib import Path
import subprocess
import sys

_PROJECT_ROOT = Path(__file__).resolve().parent
_SHARED_PROJECT_ROOT = _PROJECT_ROOT.parent
if str(_SHARED_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_SHARED_PROJECT_ROOT))

from oth_shared.notify_owner import notify_owner_email

def main() -> int:
    command = [sys.executable, str(_PROJECT_ROOT / "CapFriendly" / "main.py")]
    try:
        result = subprocess.run(
            command,
            cwd=_PROJECT_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        output = result.stdout
        return_code = result.returncode
    except OSError as exc:
        output = f"Could not start the CapFriendly updater: {exc}\n"
        return_code = 1

    if output:
        sys.stdout.write(output)
        sys.stdout.flush()

    subject = "MDH CapFriendly Update " + datetime.now().astimezone().strftime(
        "%a %b %d %H:%M:%S %Z %Y"
    )
    body = output or "CapFriendly updater completed without output."
    try:
        notify_owner_email(subject, body)
    except Exception as exc:
        print(f"Could not send CapFriendly update email: {exc}", file=sys.stderr)
        return return_code or 1

    return return_code

if __name__ == "__main__":
    raise SystemExit(main())
