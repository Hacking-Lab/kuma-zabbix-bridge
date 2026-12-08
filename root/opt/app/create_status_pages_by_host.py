#!/usr/bin/env python3
import argparse
import json
import sys

from bridge import BridgeError, read_config
from status_pages import reconcile_page


def main():
    parser = argparse.ArgumentParser(description="Reconcile the dedicated Zabbix status page")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()
    try:
        result = reconcile_page(read_config(), args.apply, include_plan=not args.summary_only)
        print(json.dumps(result))
    except BridgeError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception:
        print("Status-page reconciliation failed; inspect configuration and backup permissions", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
