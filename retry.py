"""Run safe, bounded OCI retries; host-capacity failures wait for a later schedule."""

import os
from pathlib import Path
import subprocess
import time

THROTTLE_BASE_SECONDS = 30
THROTTLE_MAX_SECONDS = 5 * 60
MAX_ATTEMPTS = 60
MAX_TOTAL_ATTEMPTS = 1000
SCRIPT = Path(__file__).with_name("provision.sh")


def workflow_active():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return True
    workflow_file = os.environ.get("OCI_WORKFLOW_FILE", "provision-budget.yml")
    result = subprocess.run(
        ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/{workflow_file}",
         "--jq", ".state"], capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        raise RuntimeError("Cannot verify workflow state; no new launch will be attempted.")
    return result.stdout.strip() == "active"


def append_output(output, **values):
    with output.open("a", encoding="utf-8") as stream:
        for key, value in values.items():
            stream.write(f"{key}={value}\n")


def run():
    mode = os.environ.get("PROVISION_MODE", "preflight")
    if mode != "launch":
        return subprocess.run(["bash", str(SCRIPT)]).returncode

    output_name = os.environ.get("GITHUB_OUTPUT")
    if not output_name:
        raise RuntimeError("Launch retries require GITHUB_OUTPUT to track safe retry decisions.")
    output = Path(output_name)
    remaining_text = os.environ.get("REMAINING_ATTEMPTS", str(MAX_TOTAL_ATTEMPTS))
    window_text = os.environ.get("RETRY_WINDOW_ATTEMPTS", str(MAX_ATTEMPTS))
    if (not remaining_text.isascii() or not remaining_text.isdecimal()
            or not 1 <= int(remaining_text) <= MAX_TOTAL_ATTEMPTS):
        raise RuntimeError("Remaining attempts must be an integer between 1 and 1000.")
    if (not window_text.isascii() or not window_text.isdecimal()
            or not 1 <= int(window_text) <= MAX_ATTEMPTS):
        raise RuntimeError(f"Attempts per run must be an integer between 1 and {MAX_ATTEMPTS}.")

    remaining = int(remaining_text)
    window = min(int(window_text), remaining)
    throttle_count = 0

    for attempt in range(1, window + 1):
        if not workflow_active():
            print("Workflow is disabled. No further launch will be attempted.", flush=True)
            return 0

        started = time.monotonic()
        offset = output.stat().st_size if output.exists() else 0
        print(f"Provisioning attempt {attempt}/{window}; {remaining} attempts remain.", flush=True)
        result = subprocess.run(["bash", str(SCRIPT)])
        if result.returncode:
            return result.returncode

        decisions = output.read_bytes()[offset:].decode("utf-8").splitlines() if output.exists() else []
        decisions = [line for line in decisions if line.startswith(("pause=", "retry_class="))]

        # OutOfHostCapacity is a regional supply problem, not a transient
        # request throttle. End this runner; the six-hour schedule can retry.
        if "retry_class=capacity" in decisions:
            print("OutOfHostCapacity: stopping this run; next scheduled check may retry.", flush=True)
            return 0

        if "retry_class=throttle" in decisions:
            remaining -= 1
            throttle_count += 1
            if remaining == 0:
                append_output(output, pause="true")
                print("Attempt budget exhausted after rate limiting.", flush=True)
                return 0

            delay = min(THROTTLE_BASE_SECONDS * (2 ** (throttle_count - 1)), THROTTLE_MAX_SECONDS)
            delay = max(0, delay - (time.monotonic() - started))
            print(f"OCI throttled the request. Bounded retry in {delay:.0f} seconds.", flush=True)
            time.sleep(delay)
            if attempt == window:
                append_output(output, attempts_remaining=remaining, **{"continue": "true"})
                return 0
            continue

        # Success, existing VM, uncertain error, or missing classification:
        # never retry. provision.sh owns the pause decision for these cases.
        return 0

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        print("Retry runner stopped because a required check could not be completed.", flush=True)
        raise SystemExit(1)
