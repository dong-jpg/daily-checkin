import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "vps" / "rcs_power.py"


def load_module():
    spec = importlib.util.spec_from_file_location("rcs_power_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def module(tmp_path, monkeypatch):
    loaded = load_module()
    monkeypatch.setenv(loaded.STATE_ENV, str(tmp_path / "power.json"))
    monkeypatch.delenv(loaded.KEY_ENV, raising=False)
    return loaded


def test_the_script_is_importable(module):
    assert module.BASE_URL.startswith("https://")
    assert module.KEY_ENV == "DAILY_CHECKIN_RAINYUN_API_KEY"


@pytest.mark.parametrize("payload, expected", [
    ({"Data": {"Status": "running"}}, "running"),
    ({"Data": {"Status": "STOPPED"}}, "stopped"),
    ({"Data": {"Status": 1}}, "running"),
    ({"Data": {"Status": 0}}, "stopped"),
    ({"Data": {"Status": True}}, "running"),
    ({"Status": "off"}, "stopped"),
])
def test_instance_state_reads_the_status_field(module, monkeypatch, payload, expected):
    monkeypatch.setattr(module, "_request", lambda *args, **kwargs: payload)
    assert module.instance_state(7, "key") == expected


def test_an_unrecognized_status_fails_closed(module, monkeypatch):
    monkeypatch.setattr(module, "_request", lambda *args, **kwargs: {"Data": {}})
    with pytest.raises(module.PowerError):
        module.instance_state(7, "key")


def test_a_missing_key_is_refused_before_any_request(module, monkeypatch, tmp_path):
    monkeypatch.setattr(module, "_request", lambda *args, **kwargs: pytest.fail("no request expected"))
    monkeypatch.setattr(module, "DEFAULT_ENV_FILE", str(tmp_path / "absent.env"))
    assert module.main(["status", "--instance", "7"]) == 2


def test_the_env_file_supplies_the_key_without_cron_carrying_it(module, monkeypatch, tmp_path):
    env_file = tmp_path / "rainyun.env"
    env_file.write_text("# comment\nDAILY_CHECKIN_RAINYUN_API_KEY=abc123\n", encoding="utf-8")
    monkeypatch.setattr(module, "_request", lambda *args, **kwargs: {"Data": {"Status": "running"}})
    assert module.main(["status", "--instance", "7", "--env-file", str(env_file)]) == 0
    assert module.os.environ["DAILY_CHECKIN_RAINYUN_API_KEY"] == "abc123"


def test_stop_leaves_a_machine_this_script_did_not_start(module, monkeypatch, tmp_path):
    module.os.environ[module.KEY_ENV] = "key"
    monkeypatch.setattr(module, "power", lambda *args, **kwargs: pytest.fail("must not power off"))
    monkeypatch.setattr(module, "DEFAULT_ENV_FILE", str(tmp_path / "absent.env"))
    assert module.main(["stop", "--instance", "7", "--if-we-started-it"]) == 0


def test_a_recorded_start_is_undone_the_same_day(module, monkeypatch, tmp_path):
    module.os.environ[module.KEY_ENV] = "key"
    monkeypatch.setattr(module, "DEFAULT_ENV_FILE", str(tmp_path / "absent.env"))
    called = []
    monkeypatch.setattr(module, "power", lambda action, instance, key: called.append((action, instance)))
    module.record_start(7)
    assert module.started_by_us(7) is True
    assert module.main(["stop", "--instance", "7", "--if-we-started-it"]) == 0
    assert called == [("stop", 7)]
    assert module.started_by_us(7) is False


def test_a_record_from_another_day_does_not_authorize_a_stop(module, monkeypatch, tmp_path):
    module.os.environ[module.KEY_ENV] = "key"
    monkeypatch.setattr(module, "DEFAULT_ENV_FILE", str(tmp_path / "absent.env"))
    path = module.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"instance": 7, "day": "2020-01-01"}), encoding="utf-8")
    monkeypatch.setattr(module, "power", lambda *args, **kwargs: pytest.fail("must not power off"))
    assert module.main(["stop", "--instance", "7", "--if-we-started-it"]) == 0


def test_start_records_the_boot_and_reports_a_timeout(module, monkeypatch, tmp_path):
    module.os.environ[module.KEY_ENV] = "key"
    monkeypatch.setattr(module, "DEFAULT_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setattr(module, "power", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "wait_for", lambda *args, **kwargs: False)
    assert module.main(["start", "--instance", "7", "--wait", "--timeout", "1"]) == 3
    assert module.started_by_us(7) is True
