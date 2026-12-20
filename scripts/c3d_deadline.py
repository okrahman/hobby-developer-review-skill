"""Validate a C3D deadline before the trusted launcher calls Actions."""

import argparse
import re
import time


MAX_STARTUP_SECONDS = 15 * 60


def parse_deadline(value, now):
    if not re.fullmatch(r"[1-9][0-9]{9}", str(value)):
        raise ValueError("The C3D startup deadline must be Unix seconds (10 digits).")
    deadline = int(value)
    if deadline > now + MAX_STARTUP_SECONDS:
        raise ValueError("The C3D startup deadline must be at most 15 minutes ahead.")
    return deadline


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deadline", help="Startup deadline as Unix seconds")
    args = parser.parse_args()
    try:
        now = time.time()
        deadline = parse_deadline(args.deadline, now)
        if deadline <= now:
            raise ValueError("The C3D startup deadline has already expired.")
    except ValueError as error:
        parser.error(str(error))
    print(deadline)
