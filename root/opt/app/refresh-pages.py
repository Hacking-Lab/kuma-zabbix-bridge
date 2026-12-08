#!/usr/bin/env python3
import sys

from bridge import BridgeError, read_config
from landing import refresh


def main():
    try:
        count = refresh(read_config())
        print(f"Exported {count} published status pages")
    except BridgeError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception:
        print("Landing directory refresh failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
