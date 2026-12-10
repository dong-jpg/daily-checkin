#!/usr/bin/env python3
"""Start or stop one Rainyun instance from a VPS, using only the public API.

The VPS cannot read the cloud PC's dashboard, so the schedule is a fixed window:
power the instance on, let its own timer run the check-in a few minutes after
boot, and power it off at the end of the window. Only a boot that this script
performed is undone, which keeps a machine you started by hand running.
"""

import argparse
import json
import os
import sys
import time
from datetime import date
from pathlib import Path

import httpx

BASE_URL = "https://api.v2.rainyun.com"
KEY_ENV = "DAILY_CHECKIN_RAINYUN_API_KEY"
STATE_ENV = "DAILY_CHECKIN_POWER_STATE"
DEFAULT_ENV_FILE = "~/.config/daily-checkin/rainyun.env"
DEFAULT_STATE = "~/.local/state/daily-checkin/power.json"
_STATUS_FIELDS = ("Status", "status", "State", "state")
_RUNNING = {"running", "on", "started", "powered_on", "1"}
_STOPPED = {"stopped", "off", "shutdown", "powered_off", "0", "suspended"}


class PowerError(Exception):
    """A recoverable failure; the message never carries the API key."""


def load_env(path: Path) -> None:
    """Read KEY=VALUE lines so a cron entry never has to carry the key."""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        os.environ.setdefault(name.strip(), value.strip().strip("'").strip('"'))


def state_path() -> Path:
    return Path(os.environ.get(STATE_ENV, DEFAULT_STATE)).expanduser()


def _request(method: str, path: str, *, key: str, payload: dict | None = None) -> object:
    headers = {"x-api-key": key, "Accept": "application/json"}
    try:
        with httpx.Client(timeout=20.0) as client:
            response = client.request(method, BASE_URL + path, json=payload, headers=headers)
    except httpx.HTTPError as error:
        raise PowerError("The Rainyun API is unreachable (" + error.__class__.__name__ + ")") from None
    try:
        body = response.json()
    except ValueError:
        raise PowerError("The Rainyun API did not return JSON") from None
    if not isinstance(body, dict) or body.get("code") != 200:
        message = body.get("message") if isinstance(body, dict) else None
        detail = message.strip()[:200] if isinstance(message, str) else "no message"
        raise PowerError("The Rainyun API rejected the request: " + detail)
    return body.get("data")


def instance_state(instance_id: int, key: str) -> str:
    data = _request("GET", "/product/rcs/" + str(instance_id) + "/", key=key)
    block = data.get("Data") if isinstance(data, dict) and isinstance(data.get("Data"), dict) else data
    if not isinstance(block, dict):
        raise PowerError("The instance status was not recognized")
    for field in _STATUS_FIELDS:
        value = block.get(field)
        if isinstance(value, bool):
            return "running" if value else "stopped"
        if isinstance(value, str) and value.strip():
            text = value.strip().lower()
            if text in _RUNNING:
                return "running"
            if text in _STOPPED:
                return "stopped"
            return text
        if isinstance(value, int):
            return "running" if value == 1 else "stopped"
    raise PowerError("The instance status field was not recognized; confirm it once by hand")


def power(action: str, instance_id: int, key: str) -> None:
    _request("POST", "/product/rcs/" + str(instance_id) + "/" + action, key=key)


def wait_for(instance_id: int, key: str, wanted: str, timeout: int) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if instance_state(instance_id, key) == wanted:
                return True
        except PowerError:
            pass
        time.sleep(5)
    return False


def record_start(instance_id: int) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"instance": instance_id, "day": date.today().isoformat()}), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def clear_record() -> None:
    try:
        state_path().unlink()
    except OSError:
        pass


def started_by_us(instance_id: int) -> bool:
    try:
        record = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(record, dict) and record.get("instance") == instance_id
            and record.get("day") == date.today().isoformat())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Power one Rainyun instance through its public API.")
    parser.add_argument("action", choices=("start", "stop", "status"))
    parser.add_argument("--instance", type=int, required=True)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--if-we-started-it", dest="if_we_started_it", action="store_true")
    args = parser.parse_args(argv)
    try:
        env_file = args.env_file or Path(DEFAULT_ENV_FILE).expanduser()
        if env_file.is_file():
            load_env(env_file)
        key = os.environ.get(KEY_ENV, "").strip()
        if not key:
            raise PowerError("Set " + KEY_ENV + " or point --env-file at it")
        if args.instance <= 0:
            raise PowerError("Invalid instance id")
        if not 1 <= args.timeout <= 3600:
            raise PowerError("Invalid timeout")
        if args.action == "status":
            print(json.dumps({"instance": args.instance, "state": instance_state(args.instance, key)}))
            return 0
        if args.action == "stop" and args.if_we_started_it and not started_by_us(args.instance):
            print(json.dumps({"instance": args.instance, "state": "left-running",
                              "reason": "this script did not start it today"}))
            return 0
        power(args.action, args.instance, key)
        wanted = "running" if args.action == "start" else "stopped"
        reached = wait_for(args.instance, key, wanted, args.timeout) if args.wait else None
        if args.action == "start":
            record_start(args.instance)
        else:
            clear_record()
        print(json.dumps({"instance": args.instance, "action": args.action,
                          "reached": reached, "wanted": wanted}))
        if args.wait and not reached:
            print("The instance did not reach " + wanted + " in time.", file=sys.stderr)
            return 3
        return 0
    except PowerError as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
