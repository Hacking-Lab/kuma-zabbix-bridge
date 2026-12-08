#!/usr/bin/env python3
import argparse
import json
import sys

from reconciliation import reconcile


def main():
    parser = argparse.ArgumentParser(description="Reconcile Zabbix monitors in Uptime Kuma")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--delete-missing", action="store_true")
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()
    result = reconcile(apply=args.apply, delete=args.delete_missing)
    print(json.dumps({k: v for k, v in result.items() if not isinstance(v, list)}
                     if args.summary_only else result))
    if result["failed"]:
        print("Monitor reconciliation failed: " + result["failed"][0]["error"], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
