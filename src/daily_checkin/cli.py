import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .catalog import builtin_sites
from .config import import_backup
from .locking import BusyError, ProcessLock
from .models import CheckinError
from .runner import MESSAGES, Runner
from .storage import Store, default_data_dir


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description="Local daily check-in; run is read-only unless --execute is set.")
    command.add_argument("--data-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="command", required=True)
    actions.add_parser("init", help="Initialize the 19 built-in sites without credentials")
    importer = actions.add_parser("import-backup", help="Import healthy active site metadata, never tokens")
    importer.add_argument("path", type=Path)
    actions.add_parser("list", help="List configured sites without accessing them")
    remove = actions.add_parser("remove", help="Remove a site and its local receipts (metadata only)")
    remove.add_argument("site")
    run = actions.add_parser("run", help="Read status; --execute explicitly permits check-in")
    run.add_argument("--site", action="append", default=None)
    run.add_argument("--execute", action="store_true")
    login = actions.add_parser("login", help="Open the tool-owned browser for interactive site login")
    login.add_argument("site")
    login.add_argument("--timeout", type=int, default=300)
    renew = actions.add_parser("renew", help="Report Rainyun point renewal; --execute spends points")
    renew.add_argument("--execute", action="store_true")
    renew.add_argument("--product-type", action="append", default=None)
    renew.add_argument("--days", type=int, default=7)
    renew.add_argument("--threshold-days", type=int, default=3)
    renew.add_argument("--min-reserve", type=int, default=5000)
    renew.add_argument("--blacklist", action="append", default=None)
    renew.add_argument("--max-renewals", type=int, default=5)
    serve = actions.add_parser("serve", help="Open a local-only dashboard server (does not start check-in)")
    serve.add_argument("--port", type=int, default=8769)
    return command


def _print(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    # pythonw has no console streams; Uvicorn's formatter still calls isatty().
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    args = parser().parse_args(argv)
    data_dir = args.data_dir or default_data_dir()
    try:
        store = Store(data_dir)
        if args.command == "init":
            store.upsert_sites(builtin_sites())
            _print({"sites": len(store.list_sites()), "message": "Initialized metadata only; no credentials or tasks created."})
            return 0
        if args.command == "import-backup":
            if args.path.stat().st_size > 10 * 1024 * 1024:
                raise ValueError("Backup is too large")
            payload = json.loads(args.path.read_text(encoding="utf-8-sig"))
            report = import_backup(payload)
            store.upsert_sites(builtin_sites())
            store.upsert_sites(report.sites)
            _print({"imported": report.imported, "total_sites": len(store.list_sites()),
                    "skipped_unhealthy": report.skipped_unhealthy, "skipped_disabled": report.skipped_disabled,
                    "duplicates": report.duplicates, "warnings": report.warnings, "credentials_imported": False})
            return 0
        if args.command == "list":
            _print([{"id": site.id, "name": site.name, "origin": site.origin, "enabled": site.enabled,
                     "bound": site.expected_uid is not None} for site in store.list_sites()])
            return 0
        if args.command == "remove":
            # Local metadata only; holds the same process lock as run/login so a
            # removal can never interleave with an in-flight browser operation.
            with ProcessLock(store.data_dir / "execution.lock"):
                store.get_site(args.site)
                store.delete_site(args.site)
            _print({"removed": args.site,
                    "message": "Removed local site metadata and receipts; no website was contacted."})
            return 0
        if args.command == "serve":
            if not 1024 <= args.port <= 65535:
                raise ValueError("Invalid port")
            import uvicorn
            from .web import create_app
            uvicorn.run(create_app(data_dir), host="127.0.0.1", port=args.port, access_log=False)
            return 0
        if args.command == "renew":
            from .rainyun_points import RainyunClient, RainyunError, api_key, plan_renewals

            key = api_key()
            if key is None:
                print("Set DAILY_CHECKIN_RAINYUN_API_KEY to report or renew Rainyun points.", file=sys.stderr)
                return 2
            try:
                report = plan_renewals(RainyunClient(key), product_types=args.product_type or ("rcs",),
                                       days=args.days, threshold_days=args.threshold_days,
                                       min_reserve=args.min_reserve, blacklist=args.blacklist or (),
                                       max_renewals=args.max_renewals, execute=args.execute)
            except RainyunError as error:
                print(str(error), file=sys.stderr)
                return 2
            _print(report)
            return 0 if report["errors"] == 0 else 1
        from .browser import BrowserFactory
        from .solvers import SolverService
        runner = Runner(store, BrowserFactory(data_dir), SolverService(data_dir))
        if args.command == "login":
            if not 10 <= args.timeout <= 900:
                raise ValueError("Invalid interactive login timeout")
            runner.login(args.site, timeout=args.timeout)
            _print({"site_id": args.site, "state": "logged_in", "message": "Site identity verified and bound."})
            return 0
        results = runner.run(args.site, execute=args.execute)
        _print([asdict(result) for result in results])
        return 0 if all(result.state in {"success", "already", "ready", "skipped"} for result in results) else 1
    except BusyError:
        print("Another check-in or login process is running.", file=sys.stderr)
        return 3
    except CheckinError as error:
        print(MESSAGES.get(error.state, "The operation could not be completed."), file=sys.stderr)
        return 1
    except (ValueError, KeyError, OSError, RuntimeError):
        print("Operation failed: check the input, site selection and private data permissions.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
