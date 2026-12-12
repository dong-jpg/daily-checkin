"""Explicit local entrypoints; importing the CLI never launches a browser."""

import argparse
import asyncio
import json
import signal
import socket
import sys
from pathlib import Path

from .config import default_browser_channel, default_data_dir
from .models import ReaderError, RunOptions
from .storage import Store


def _browser_arguments(parser):
    parser.add_argument("--browser", choices=("msedge", "chrome", "chromium"),
                        default=default_browser_channel())
    parser.add_argument("--executable-path", type=Path,
                        help="Absolute path to an installed browser executable")
    parser.add_argument("--headless", action="store_true", help="Run without a browser window")


def _reading_arguments(parser):
    defaults = RunOptions()
    parser.add_argument("--enabled", action="store_true",
                        help="Explicitly enable reading; otherwise skip without opening a browser")
    for name in ("max_run_seconds", "rest_after_seconds", "rest_seconds", "daily_budget_seconds"):
        parser.add_argument("--" + name.replace("_", "-"), type=int,
                            default=getattr(defaults, name))
    parser.add_argument("--max-posts", type=int)
    parser.add_argument("--source", choices=("latest", "unread"), default=defaults.source)
    parser.add_argument("--category-id", type=int, action="append", default=[],
                        help="Limit to this category ID; repeat for multiple categories")
    parser.add_argument("--dwell-seconds", type=float, default=defaults.dwell_seconds)
    _browser_arguments(parser)


def _parser():
    parser = argparse.ArgumentParser(description="Local LinuxDo reading diagnostics")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Serve the local dashboard without launching a browser")
    serve.add_argument("--port", type=int, default=8771)
    _browser_arguments(serve)
    sub.add_parser("status", help="Read saved local status only")
    once = sub.add_parser("run-once", help="Attempt one bounded run for a unique activation")
    once.add_argument("--trigger-id", required=True,
                      help="Stable ID for this activation; repeated IDs are skipped")
    _reading_arguments(once)
    wake = sub.add_parser("watch-wake", help="Observe Linux boot/resume gaps without waking the VM")
    wake.add_argument("--poll-interval", type=float, default=30.0, metavar="SECONDS")
    wake.add_argument("--resume-gap", type=float, default=120.0, metavar="SECONDS")
    _reading_arguments(wake)
    return parser


def _serve(args):
    import uvicorn

    from .browser import BrowserDriver
    from .coordinator import Coordinator
    from .locking import ProfileLock
    from .web import create_app

    if not 1 <= args.port <= 65535:
        print("Invalid port: choose 1 through 65535", file=sys.stderr)
        return 2
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with ProfileLock(args.data_dir / "profile.lock"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        store = None
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind(("127.0.0.1", args.port))
            except OSError:
                print("Local port is unavailable; choose another --port.", file=sys.stderr)
                return 2
            store = Store(args.data_dir / "reader.sqlite3")
            browser = BrowserDriver(
                args.data_dir / "browser-profile", channel=args.browser,
                executable_path=args.executable_path, headless=args.headless,
            )
            coordinator = Coordinator(store, browser)
            config = uvicorn.Config(
                create_app(coordinator, port=args.port),
                host="127.0.0.1",
                port=args.port,
                access_log=False,
                log_level="warning",
                timeout_graceful_shutdown=5,
            )
            print(f"Local dashboard: http://127.0.0.1:{args.port}", flush=True)
            print("Browser remains closed until an explicit login/reading action.", flush=True)
            uvicorn.Server(config).run(sockets=[sock])
            return 0
        finally:
            sock.close()
            if store is not None:
                store.close()


def _print_result(result):
    print(json.dumps(result, ensure_ascii=True), flush=True)


def _failed(reason):
    return {"status": "failed", "reason": reason, "run_id": None}


def _run_interruptible(work):
    """Cancel on SIGINT/SIGTERM, then let the worker finish its bounded cleanup."""
    received = None
    task = None
    previous = {}
    with asyncio.Runner() as runner:
        loop = runner.get_loop()

        def interrupt(signum, _frame):
            nonlocal received
            if received is None:
                received = signum
                if task is not None:
                    loop.call_soon_threadsafe(task.cancel)

        async def invoke():
            nonlocal task
            task = asyncio.current_task()
            if received is not None:
                raise asyncio.CancelledError
            return await work()

        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                try:
                    previous[signum] = signal.signal(signum, interrupt)
                except (ValueError, OSError):
                    # Library callers may run main() outside the main thread.
                    continue
            try:
                result = runner.run(invoke())
            except asyncio.CancelledError:
                return _failed("interrupted"), 128 + (received or signal.SIGINT)
            if received is not None:
                return _failed("interrupted"), 128 + received
            return result, 2 if result["status"] == "failed" else 0
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)


def _automated(args):
    options = RunOptions(
        max_run_seconds=args.max_run_seconds,
        rest_after_seconds=args.rest_after_seconds,
        rest_seconds=args.rest_seconds,
        daily_budget_seconds=args.daily_budget_seconds,
        max_posts=args.max_posts,
        source=args.source,
        category_ids=tuple(args.category_id),
        dwell_seconds=args.dwell_seconds,
    )
    options.validate()
    common = {
        "enabled": args.enabled, "options": options, "channel": args.browser,
        "executable_path": args.executable_path, "headless": args.headless,
    }

    async def work():
        if args.command == "run-once":
            from .runner import run_once

            return await run_once(args.data_dir, trigger_id=args.trigger_id, **common)
        from .wake import watch_wakes

        return await watch_wakes(
            args.data_dir, poll_interval=args.poll_interval, resume_gap=args.resume_gap,
            on_result=_print_result, **common,
        )

    result, code = _run_interruptible(work)
    if args.command == "run-once" or code >= 128:
        _print_result(result)
    return code


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exit_result:
        return int(exit_result.code)
    if args.command == "serve":
        if not 1 <= args.port <= 65535:
            print("Invalid port: choose 1 through 65535", file=sys.stderr)
            return 2
        try:
            return _serve(args)
        except ReaderError as error:
            print(error.code, file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 0
    if args.command in {"run-once", "watch-wake"}:
        try:
            return _automated(args)
        except ReaderError as error:
            _print_result(_failed(error.code))
        except (TypeError, ValueError):
            _print_result(_failed("invalid_options"))
        except Exception:
            _print_result(_failed("internal_error"))
        return 2
    database = args.data_dir / "reader.sqlite3"
    if not database.exists():
        data = {"browser_open": False, "run": None, "identity": None}
    else:
        store = Store(database)
        try:
            from dataclasses import asdict

            identity = store.identity()
            data = {
                "browser_open": False,
                "run": store.latest_run(),
                "identity": asdict(identity) if identity else None,
            }
        finally:
            store.close()
    _print_result(data)
    return 0
