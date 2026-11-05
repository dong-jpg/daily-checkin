"""Explicit local entrypoints; importing the CLI never launches a browser."""

import argparse
import json
import socket
import sys
from pathlib import Path

from .config import default_data_dir
from .models import ReaderError
from .storage import Store


def _parser():
    parser = argparse.ArgumentParser(description="Local LinuxDo reading diagnostics")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Serve the local dashboard without launching a browser")
    serve.add_argument("--port", type=int, default=8771)
    serve.add_argument("--browser", choices=("msedge", "chrome"), default="msedge")
    sub.add_parser("status", help="Read saved local status only")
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
            browser = BrowserDriver(args.data_dir / "browser-profile", channel=args.browser)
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
    print(json.dumps(data, ensure_ascii=True))
    return 0
