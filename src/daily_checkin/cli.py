import argparse
import json
import os
import sys
from contextlib import ExitStack, contextmanager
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
    run.add_argument("--renew", action="store_true",
                     help="Append a Rainyun point-renewal report; --execute also spends points")
    run.add_argument("--renew-product-type", action="append", default=None,
                     help="Limit renewal to these product types; defaults to every known type")
    login = actions.add_parser("login", help="Open the tool-owned browser for interactive site login")
    login.add_argument("site")
    login.add_argument("--timeout", type=int, default=300)
    renew = actions.add_parser("renew", help="Report Rainyun point renewal; --execute spends points")
    renew.add_argument("--execute", action="store_true")
    renew.add_argument("--web", action="store_true",
                       help="Use the signed-in rainyun website session; opens the dedicated browser")
    renew.add_argument("--product-type", action="append", default=None,
                       help="Limit renewal to these product types; defaults to every known type")
    renew.add_argument("--days", type=int, default=7)
    renew.add_argument("--threshold-days", type=int, default=3)
    renew.add_argument("--blacklist", action="append", default=None)
    renew.add_argument("--max-renewals", type=int, default=5)
    serve = actions.add_parser(
        "serve", help="Open one local-only dashboard for check-in and LinuxDo reading")
    serve.add_argument("--port", type=int, default=8769)
    serve.add_argument("--reader-data-dir", type=Path, default=None,
                       help="Reader data directory; defaults to <data-dir>/reader")
    serve.add_argument("--no-reader", action="store_true", help="Serve only the check-in workbench")
    serve.add_argument("--browser", choices=("msedge", "chrome", "chromium"), default=None)
    serve.add_argument("--executable-path", type=Path, default=None)
    serve.add_argument("--headless", action="store_true")
    reader = actions.add_parser(
        "reader", help="LinuxDo reading: serve, status, run-once or watch-wake", add_help=False)
    reader.add_argument("reader_args", nargs=argparse.REMAINDER)
    return command


def _print(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _reader_command_index(tokens):
    """Return the index of a leading "reader" command, or None.

    Only the global --data-dir may appear before it; delegating before argparse
    keeps the reader's own options (including --data-dir) intact.
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in ("-h", "--help"):
            return None
        if token == "--data-dir":
            index += 2
            continue
        if token.startswith("--data-dir="):
            index += 1
            continue
        return index if token == "reader" else None
    return None


def _delegate_reader(tokens, index: int) -> int:
    from .reader.cli import main as reader_main

    explicit = None
    cursor = 0
    while cursor < index:
        token = tokens[cursor]
        if token == "--data-dir":
            explicit = Path(tokens[cursor + 1])
            cursor += 2
        elif token.startswith("--data-dir="):
            explicit = Path(token.split("=", 1)[1])
            cursor += 1
        else:
            cursor += 1
    root = explicit or default_data_dir()
    reader_dir = _reader_data_dir(root, None, allow_legacy=explicit is None)
    return reader_main(["--data-dir", str(reader_dir), *tokens[index + 1:]])


def _reader_data_dir(root: Path, explicit: Path | None, *, allow_legacy: bool) -> Path:
    if explicit is not None:
        return explicit
    candidate = root / "reader"
    if allow_legacy and not candidate.exists():
        from .reader.config import default_data_dir as legacy_reader_dir

        legacy = legacy_reader_dir()
        if legacy.exists():
            return legacy
    return candidate


@contextmanager
def _reader_bundle(reader_dir: Path, port: int, args):
    from .reader.browser import BrowserDriver
    from .reader.config import default_browser_channel
    from .reader.coordinator import Coordinator
    from .reader.locking import ProfileLock
    from .reader.storage import Store as ReaderStore
    from .reader.web import create_app as create_reader_app

    reader_dir.mkdir(parents=True, exist_ok=True)
    with ProfileLock(reader_dir / "profile.lock"):
        store = ReaderStore(reader_dir / "reader.sqlite3")
        try:
            browser = BrowserDriver(
                reader_dir / "browser-profile",
                channel=args.browser or default_browser_channel(),
                executable_path=args.executable_path,
                headless=args.headless,
            )
            coordinator = Coordinator(store, browser)
            yield create_reader_app(coordinator, port=port), coordinator.shutdown
        finally:
            store.close()


def _serve(data_dir: Path, args) -> int:
    import uvicorn

    from .reader.models import ReaderError
    from .web import create_app

    reader_app = None
    reader_shutdown = None
    stack = ExitStack()
    if not args.no_reader:
        reader_dir = _reader_data_dir(
            data_dir, args.reader_data_dir, allow_legacy=args.data_dir is None)
        try:
            reader_app, reader_shutdown = stack.enter_context(
                _reader_bundle(reader_dir, args.port, args))
        except ReaderError as error:
            print(f"Reader workbench disabled: {error.code}.", file=sys.stderr)
        except OSError:
            print("Reader workbench disabled: its data directory is unavailable.", file=sys.stderr)
    try:
        uvicorn.run(
            create_app(data_dir, reader_app=reader_app, reader_shutdown=reader_shutdown),
            host="127.0.0.1",
            port=args.port,
            access_log=False,
        )
    finally:
        stack.close()
    return 0


def _renewal_report(args, *, execute: bool, store, data_dir) -> dict:
    """The daily run's renewal section; API problems become a report, not a crash.

    Renewal prefers the signed-in website session -- the service refuses point
    spending for API keys -- and falls back to the API key channel when no
    live session exists.
    """
    from .rainyun_points import RainyunClient, RainyunError, api_key, plan_renewals

    def report(client, channel):
        try:
            value = plan_renewals(client, product_types=args.renew_product_type, execute=execute)
        except RainyunError as error:
            return {"error": str(error), "channel": channel}
        value["channel"] = channel
        return value

    web = _web_renewal(store, data_dir, product_types=args.renew_product_type, execute=execute)
    if web is not None:
        return web
    key = api_key()
    if key is None:
        return {"error": "Set DAILY_CHECKIN_RAINYUN_API_KEY to report Rainyun renewals."}
    return report(RainyunClient(key), "api")


def _web_renewal(store, data_dir, *, product_types, execute: bool, plan_options=None):
    """Renewal through the signed-in rainyun website session, or None.

    The browser opens only when the rainyun site exists and is enabled; any
    failure -- dead session, busy profile, unreachable page -- means the
    caller falls back to the API channel instead of failing the run.
    """
    from .rainyun_points import RainyunError, plan_renewals
    from .rainyun_web import RainyunWebClient

    try:
        site = store.get_site("rainyun")
    except KeyError:
        return None
    if not site.enabled:
        return None
    from .browser import BrowserFactory

    try:
        with ProcessLock(Path(store.data_dir) / "execution.lock"):
            # The Playwright session carries the page-context API channel even
            # when the site's check-in itself runs on the ChromeDriver channel.
            with BrowserFactory(data_dir).api_session(site) as transport:
                if not hasattr(transport, "rainyun_api"):
                    return None
                client = RainyunWebClient(transport)
                # A dead session must not look like an empty renewal report.
                client.points()
                value = plan_renewals(client, product_types=product_types, execute=execute,
                                      **(plan_options or {}))
    except (BusyError, CheckinError, RainyunError, OSError):
        return None
    value["channel"] = "web"
    return value


def _notify(payload, renewal=None) -> None:
    """Send the run digest when a webhook is configured; never fail the run."""
    from .notify import configured_webhook, digest, send

    url = configured_webhook()
    if url is None:
        return
    title, body = digest(payload, renewal)
    if not send(url, title, body):
        print("The notification webhook did not accept the digest.", file=sys.stderr)


def main(argv=None) -> int:
    # pythonw has no console streams; Uvicorn's formatter still calls isatty().
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    tokens = list(sys.argv[1:] if argv is None else argv)
    reader_index = _reader_command_index(tokens)
    if reader_index is not None:
        return _delegate_reader(tokens, reader_index)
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
            return _serve(data_dir, args)
        if args.command == "renew":
            if args.web:
                report = _web_renewal(store, data_dir, product_types=args.product_type,
                                      execute=args.execute,
                                      plan_options={"days": args.days,
                                                    "threshold_days": args.threshold_days,
                                                    "blacklist": args.blacklist or (),
                                                    "max_renewals": args.max_renewals})
                if report is None:
                    print("The rainyun website session is not available; sign in once with: login rainyun",
                          file=sys.stderr)
                    return 2
                _print(report)
                return 0 if report.get("errors") == 0 and not report.get("error") else 1
            from .rainyun_points import RainyunClient, RainyunError, api_key, plan_renewals

            key = api_key()
            if key is None:
                print("Set DAILY_CHECKIN_RAINYUN_API_KEY to report or renew Rainyun points.", file=sys.stderr)
                return 2
            try:
                report = plan_renewals(RainyunClient(key), product_types=args.product_type,
                                       days=args.days, threshold_days=args.threshold_days,
                                       blacklist=args.blacklist or (),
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
        payload = [asdict(result) for result in results]
        ok = all(result.state in {"success", "already", "ready", "skipped"} for result in results)
        renewal = None
        if args.renew:
            renewal = _renewal_report(args, execute=args.execute, store=store, data_dir=data_dir)
            ok = ok and not renewal.get("error") and not renewal.get("errors")
            _print({"results": payload, "renewal": renewal})
        else:
            _print(payload)
        _notify(payload, renewal)
        return 0 if ok else 1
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
