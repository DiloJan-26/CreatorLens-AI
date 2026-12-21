"""One bounded service-context maintenance pass for a trusted scheduler host."""

import argparse
from dataclasses import asdict
import json
import logging

from app.core.logging import configure_secret_safe_worker_logging
from app.services.maintenance import maintain_shared


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("reconcile", "daily"))
    args = parser.parse_args(argv)
    try:
        configure_secret_safe_worker_logging(logging.getLogger())
        result = maintain_shared(trigger="scheduled_" + args.mode)
        print(json.dumps(asdict(result), sort_keys=True))
        return int(result.failures > 0 or result.status not in {
            "completed", "work_budget_exhausted", "busy", "cooldown",
        })
    except Exception:
        # Credentials, DB URLs and unbounded exception text stay out of CLI output.
        print(json.dumps({"status": "maintenance_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
