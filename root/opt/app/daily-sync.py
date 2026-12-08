#!/usr/bin/env python3
import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

from bridge import APP_DIR, MUTATION_LOCK_ENV, BridgeError, lock


def log(message):
    print(f"{datetime.now(timezone.utc).isoformat()} {message}", flush=True)


def run_daily(apply):
    mode = "--apply" if apply else "--preview"
    steps = [
        ("sync-kuma.py", mode, "--summary-only"),
        ("create_status_pages_by_host.py", mode, "--summary-only"),
    ]
    if apply:
        steps.append(("refresh-pages.py",))
    with lock("daily"), lock("mutation") as fd:
        # Keep the same open file description across steps and block standalone writes.
        env = dict(os.environ, **{MUTATION_LOCK_ENV: str(fd)})
        started = time.monotonic()
        for step in steps:
            step_start = time.monotonic()
            log(f"Starting {step[0]}")
            try:
                subprocess.run([sys.executable, *step], cwd=APP_DIR, check=True,
                               timeout=1800, env=env, pass_fds=(fd,))
            except (subprocess.SubprocessError, OSError):
                raise BridgeError(f"Failed {step[0]} after {time.monotonic() - step_start:.1f}s") from None
            log(f"Finished {step[0]} in {time.monotonic() - step_start:.1f}s")
        if not apply:
            log("Preview skipped landing-directory export")
        log(f"Daily workflow complete in {time.monotonic() - started:.1f}s")


def main():
    parser = argparse.ArgumentParser(description="Run the daily bridge reconciliation")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        run_daily(args.apply)
    except (BridgeError, OSError) as error:
        log(f"Daily workflow failed: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
