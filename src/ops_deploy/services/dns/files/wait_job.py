"""Wait for a timer's already queued oneshot; never start a second invocation."""

import subprocess
import sys
import time


def wait(unit, timeout=180):
    deadline = time.monotonic() + timeout
    expired = f"timed out waiting for {unit} after {timeout}s"
    unreadable = f"cannot read systemctl status for {unit}"
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            result = subprocess.run(
                ["systemctl", "show", unit, "--all", "-p", "Job", "-p", "ActiveState", "-p", "Result"],
                check=True,
                capture_output=True,
                text=True,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(expired) from None
        except (subprocess.CalledProcessError, OSError, UnicodeError) as error:
            # A slow launch can push even a failed query past the deadline.
            if deadline - time.monotonic() <= 0:
                raise RuntimeError(expired) from None
            raise RuntimeError(unreadable) from error

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if "Job" not in values or not values.get("ActiveState") or not values.get("Result"):
            raise RuntimeError(unreadable)
        job = values["Job"].split(" ")[0]
        if job in ("", "0") and values["ActiveState"] in ("inactive", "failed"):
            if values["ActiveState"] == "failed" or values["Result"] != "success":
                raise RuntimeError(f"{unit} failed (ActiveState={values['ActiveState']}, Result={values['Result']})")
            return
        time.sleep(min(0.2, remaining))
    raise RuntimeError(expired)


if __name__ == "__main__":
    if sys.argv[1:] not in (["ddns-update.service"], ["unbound-blocklist.service"]):
        sys.exit("unexpected DNS periodic unit")
    wait(sys.argv[1])
