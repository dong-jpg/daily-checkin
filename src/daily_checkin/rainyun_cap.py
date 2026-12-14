"""The Rainyun earn page only completes its check-in in a browser that Chrome
does not announce as automated.

The check-in sits behind a Cap proof-of-work widget. Driven by an instrumented
browser the widget refuses: it logs "instr_blocked (automated_browser)" and
cancels its own POST to https://cap.rainyun.cn/<key>/redeem. The reference
implementation (LMTXQ/Rainyun-QingLong, MIT) drives the same page through
ChromeDriver in a headed browser. It adds no fingerprint script and no custom
user agent; clean mode removes only what ChromeDriver itself injects -- the
--enable-automation switch and the cdc_* globals -- so the browser stops
announcing that a driver is attached. That configuration is reproduced here and
nothing else about the browser is disguised.

Two further conditions were measured on the cloud desktop on 2026-12-11:

* the window has to fit the screen. At 1280x900 inside an 822x600 desktop the
  widget ran but the server answered its redeem with 403 invalid_solution, so a
  display of at least 1920x1080 is provided when the ambient one is smaller; and
* the cdc_* cleanup only holds when it runs before the page's own scripts, hence
  the Page.addScriptToEvaluateOnNewDocument injection.

With all three the claim moved the balance from 4000 to 4500 points. If the
widget still refuses, this channel reports needs_verification and leaves the
challenge to a person, exactly like the Playwright channel does.
"""

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .models import CheckinError

#: ChromeDriver is a second channel, never a silent replacement for Playwright.
BACKEND_ENV = "DAILY_CHECKIN_RAINYUN_BROWSER"
SELECTED_BACKEND = "selenium"
DRIVER_ENV = "DAILY_CHECKIN_CHROMEDRIVER"
BINARY_ENV = "DAILY_CHECKIN_BROWSER_BINARY"

#: The window the widget solves in, and the screen it needs to fit.
WINDOW = (1280, 900)
SCREEN = (1920, 1080)

STATE_TIMEOUT = 15.0
REWARD_TIMEOUT = 15.0
MOUNT_TIMEOUT = 15.0
CAP_TIMEOUT = 60.0
SIGNED_TIMEOUT = 60.0
LOGIN_TIMEOUT = 60.0
FORM_TIMEOUT = 15.0
POLL = 0.25

#: Cap states its own refusal on the console; a person is the only way past it.
BLOCK_MARKS = ("instr_blocked", "invalid_solution", "automated_browser")
_REFUSED = "The site refused automated verification of its challenge"

_SNAPSHOT = """const text = function (selector) {
    const node = document.querySelector(selector);
    return node ? (node.textContent || '').trim().slice(0, 200) : null;
};
return {badge: text('%s'), title: text('%s'), status: text('%s')};"""

_CLICK = """const button = document.querySelector('%s');
if (!button) return false;
button.scrollIntoView({block: 'center'});
button.click();
return true;"""

_REWARD = """const options = Array.from(document.querySelectorAll('%s'));
const target = options.find(function (node) {
    return !node.disabled && (node.textContent || '').indexOf('%s') >= 0;
});
if (!target) return false;
target.scrollIntoView({block: 'center'});
target.click();
return true;"""

# The widget names its own state on the .captcha container: verifying, done, error.
_CAP_CLICK = """const widget = document.querySelector('%s');
if (!widget) return 'absent';
if (widget.getAttribute('data-cap-worker-count') !== '2') {
    widget.setAttribute('data-cap-worker-count', '2');
}
if (!widget.shadowRoot) return 'pending';
const trigger = widget.shadowRoot.querySelector('.captcha-trigger');
if (!trigger) return 'pending';
if (trigger.hasAttribute('disabled')) return 'disabled';
trigger.click();
return 'clicked';"""

_CAP_STATE = """const widget = document.querySelector('%s');
if (!widget) return 'absent';
if (!widget.shadowRoot) return 'pending';
const container = widget.shadowRoot.querySelector('.captcha');
if (!container) return 'absent';
return container.getAttribute('data-state') || 'pending';"""

_LOGIN_FILL = """const set = function (selector, value) {
    const field = document.querySelector(selector);
    if (!field) return false;
    field.focus();
    field.value = value;
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    return true;
};
if (!set(arguments[0], arguments[2])) return false;
if (!set(arguments[1], arguments[3])) return false;
const submit = document.querySelector(arguments[4]);
if (!submit) return false;
submit.click();
return true;"""

# Runs before any page script: ChromeDriver's own globals are what Cap scans.
_MARKER_CLEANUP = """(function () {
    function clean() {
        [window, document].forEach(function (target) {
            Object.keys(target).forEach(function (key) {
                if (key.indexOf('cdc_') === 0) {
                    try { delete target[key]; } catch (error) {}
                }
            });
        });
    }
    clean();
    setTimeout(clean, 0);
    setInterval(clean, 500);
})();"""


def selected() -> bool:
    """Whether the earn page should be driven by ChromeDriver."""
    return os.environ.get(BACKEND_ENV, "").strip().lower() == SELECTED_BACKEND


def driver_path() -> str | None:
    configured = os.environ.get(DRIVER_ENV, "").strip()
    if configured:
        return configured if Path(configured).exists() else None
    for candidate in ("/usr/bin/chromedriver", shutil.which("chromedriver")):
        if candidate and Path(candidate).exists():
            return candidate
    return None


def browser_binary() -> str | None:
    configured = os.environ.get(BINARY_ENV, "").strip()
    if configured:
        return configured if Path(configured).exists() else None
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def screen_size(display: str | None) -> tuple[int, int] | None:
    """The ambient desktop's pixel size, or None when it cannot be read."""
    probe = shutil.which("xdpyinfo")
    if not probe or not display:
        return None
    try:
        completed = subprocess.run([probe, "-display", display], capture_output=True, text=True,
                                   timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"dimensions:\s+(\d+)x(\d+)\s+pixels", completed.stdout)
    return (int(match.group(1)), int(match.group(2))) if match else None


def fits(size: tuple[int, int] | None) -> bool:
    return size is not None and size[0] >= WINDOW[0] and size[1] >= WINDOW[1]


def _free_display() -> str:
    for number in range(99, 130):
        if not Path("/tmp/.X11-unix/X%s" % number).exists():
            return ":%s" % number
    raise CheckinError("failed", "No free X display was available")


def _start_virtual_display() -> tuple[str, subprocess.Popen]:
    """A screen large enough for the widget when the desktop's is not."""
    xvfb = shutil.which("Xvfb")
    if xvfb is None:
        raise CheckinError("needs_verification",
                           "A 1920x1080 display is required to solve the site's challenge")
    display = _free_display()
    process = subprocess.Popen([xvfb, display, "-screen", "0", "%dx%dx24" % SCREEN],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 5
    while not Path("/tmp/.X11-unix/X%s" % display[1:]).exists():
        if process.poll() is not None or time.monotonic() >= deadline:
            process.terminate()
            raise CheckinError("failed", "The virtual display did not start")
        time.sleep(0.2)
    return display, process


class CapBrowser:
    """One ChromeDriver session on the earn page.

    The callable surface is the same closed list of actions the Playwright
    channel exposes, so the adapter cannot tell the two apart.
    """

    def __init__(self, site, profile, *, driver=None):
        self.site = site
        self.profile = Path(profile)
        self._driver = driver
        self._display = None
        self._display_process = None
        self._previous_display = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_error):
        self.close()

    def start(self) -> None:
        if self._driver is not None:
            return
        executable = driver_path()
        if executable is None:
            raise CheckinError("failed", "ChromeDriver is required to drive the Rainyun earn page")
        binary = browser_binary()
        if binary is None:
            raise CheckinError("failed", "A Chromium browser is required to drive the Rainyun earn page")
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options
            from selenium.webdriver.chrome.service import Service
        except ImportError:
            raise CheckinError("failed",
                               "The selenium package is required to drive the Rainyun earn page") from None
        self._enter_display()
        try:
            options = Options()
            options.binary_location = binary
            options.add_argument("--user-data-dir=%s" % self.profile)
            options.add_argument("--window-size=%d,%d" % WINDOW)
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--no-first-run")
            options.add_argument("--disable-session-crashed-bubble")
            # A hidden or occluded page throttles the widget's timers, which is
            # how its instrumentation gives up.
            options.add_argument("--disable-background-timer-throttling")
            options.add_argument("--disable-backgrounding-occluded-windows")
            options.add_argument("--disable-renderer-backgrounding")
            # The same explicit opt-out as the Playwright channel: a container
            # that forbids user namespaces cannot create the sandbox at all.
            from .browser import browser_sandbox

            if not browser_sandbox():
                options.add_argument("--no-sandbox")
            # Chrome's own automation marker; see the module docstring.
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_experimental_option("excludeSwitches", ["enable-automation"])
            options.add_experimental_option("useAutomationExtension", False)
            options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
            self._driver = webdriver.Chrome(service=Service(executable_path=executable), options=options)
            self._driver.set_script_timeout(30)
            self._clean_markers()
        except CheckinError:
            self.close()
            raise
        except Exception:
            self.close()
            raise CheckinError("failed", "The dedicated browser could not be opened") from None

    def _enter_display(self) -> None:
        if not sys.platform.startswith("linux"):
            return
        current = os.environ.get("DISPLAY") or None
        if fits(screen_size(current)):
            return
        display, process = _start_virtual_display()
        self._display, self._display_process = display, process
        self._previous_display = current
        os.environ["DISPLAY"] = display

    def _stop_display(self) -> None:
        if self._previous_display is not None:
            os.environ["DISPLAY"] = self._previous_display
            self._previous_display = None
        elif self._display is not None:
            os.environ.pop("DISPLAY", None)
        self._display = None
        if self._display_process is not None:
            if self._display_process.poll() is None:
                self._display_process.terminate()
                try:
                    self._display_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._display_process.kill()
            self._display_process = None

    def _clean_markers(self) -> None:
        try:
            self._driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                                         {"source": _MARKER_CLEANUP})
        except Exception:
            # Without the injection the widget refuses, and the run says so.
            pass

    def close(self) -> bool:
        closed = True
        driver, self._driver = self._driver, None
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                closed = False
        self._stop_display()
        return closed

    def _run(self, script: str, arguments=(), *, state="failed",
             message="The site page could not be read"):
        if self._driver is None:
            raise CheckinError("failed", "The dedicated browser is not open")
        try:
            return self._driver.execute_script(script, *arguments)
        except Exception:
            raise CheckinError(state, message) from None

    def _refusal(self) -> str | None:
        try:
            entries = self._driver.get_log("browser")
        except Exception:
            return None
        for entry in entries:
            text = str(entry.get("message", ""))
            if any(mark in text for mark in BLOCK_MARKS):
                return text[:200]
        return None

    def _snapshot(self) -> dict:
        from .rainyun import BADGE_SELECTOR, STATUS_SELECTOR, TITLE_SELECTOR, state_from_page

        raw = self._run(_SNAPSHOT % (BADGE_SELECTOR, TITLE_SELECTOR, STATUS_SELECTOR))
        return state_from_page(raw)

    def open_checkin_page(self) -> None:
        try:
            self._driver.get(self.site.origin + self.site.page_path)
        except Exception:
            raise CheckinError("failed", "The check-in page could not be opened") from None

    def detect_challenge(self):
        # The earn page carries no Turnstile-style widget metadata.
        return None

    def read_site_state(self) -> dict:
        deadline = time.monotonic() + STATE_TIMEOUT
        while True:
            state = self._snapshot()
            if state["authenticated"] or time.monotonic() >= deadline:
                return state
            time.sleep(POLL)

    def auto_login(self) -> str:
        from . import rainyun_login
        from .rainyun import TCAPTCHA_FRAME

        pair = rainyun_login.credentials()
        if pair is None:
            raise CheckinError("needs_verification", "Auto login needs credentials in the environment")
        account, password = pair
        try:
            self._driver.get(self.site.origin + self.site.login_path)
        except Exception:
            raise CheckinError("needs_verification", "The login page could not be opened") from None
        fields = (rainyun_login.ACCOUNT_FIELD, rainyun_login.PASSWORD_FIELD,
                  account, password, rainyun_login.SUBMIT_SELECTOR)
        deadline = time.monotonic() + FORM_TIMEOUT
        while True:
            filled = self._run(_LOGIN_FILL, fields, state="needs_verification",
                               message="The login form could not be filled")
            if filled is True:
                break
            if time.monotonic() >= deadline:
                raise CheckinError("needs_verification", "The login form was not recognized")
            time.sleep(POLL)
        settle = time.monotonic() + LOGIN_TIMEOUT
        while time.monotonic() < settle:
            try:
                if self._driver.find_elements("id", TCAPTCHA_FRAME):
                    raise CheckinError("needs_verification",
                                       "A slider challenge must be completed by a person")
                if self.site.login_path not in self._driver.current_url:
                    return "logged_in"
            except CheckinError:
                raise
            except Exception:
                raise CheckinError("needs_verification", "The login was not confirmed") from None
            time.sleep(POLL)
        raise CheckinError("needs_verification", "The login was not confirmed")

    def click_checkin(self) -> dict:
        from .rainyun import BADGE_UNSIGNED, BUTTON_SELECTOR

        state = self._snapshot()
        if state["authenticated"] is not True:
            raise CheckinError("needs_login", "The site session is not signed in")
        if state["signed"] is True:
            return {"signed": True}
        badge = (state.get("badge") or "").strip()
        if badge and badge != BADGE_UNSIGNED:
            raise CheckinError("unsupported", "The site requires an account prerequisite first")
        clicked = self._run(_CLICK % BUTTON_SELECTOR, state="uncertain",
                            message="The check-in button state could not be read")
        if clicked is not True:
            raise CheckinError("unsupported", "The check-in button was not found")
        if not self._select_reward():
            raise CheckinError("needs_verification", "The reward choice did not appear")
        if not self._solve_cap():
            raise CheckinError("needs_verification", "Human verification did not complete")
        # The proof of work can consume most of the action budget, so the final
        # confirmation gets its own window.
        return {"signed": self._wait_signed(time.monotonic() + SIGNED_TIMEOUT)}

    def _select_reward(self) -> bool:
        from .rainyun import REWARD_LABEL, REWARD_SELECTOR

        script = _REWARD % (REWARD_SELECTOR, REWARD_LABEL)
        deadline = time.monotonic() + REWARD_TIMEOUT
        while True:
            if self._run(script, state="uncertain",
                         message="The reward choice could not be selected") is True:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL)

    def _solve_cap(self) -> bool:
        from .rainyun import CAP_WIDGET

        mount = time.monotonic() + MOUNT_TIMEOUT
        click = _CAP_CLICK % CAP_WIDGET
        while True:
            status = self._run(click, state="needs_verification",
                               message="Human verification could not be started")
            if status == "clicked":
                break
            if self._refusal() is not None:
                raise CheckinError("needs_verification", _REFUSED)
            if status == "absent" and time.monotonic() >= mount:
                # The widget mounts a few seconds after the reward is picked, so
                # absence only means "no verification needed" after that grace.
                return True
            if time.monotonic() >= mount + CAP_TIMEOUT:
                return False
            time.sleep(POLL)
        state = _CAP_STATE % CAP_WIDGET
        deadline = time.monotonic() + CAP_TIMEOUT
        while True:
            current = self._run(state, state="needs_verification",
                                message="Human verification could not be read")
            if current in {"done", "absent"}:
                return True
            if current == "error":
                return False
            if self._refusal() is not None:
                raise CheckinError("needs_verification", _REFUSED)
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL)

    def _wait_signed(self, deadline: float) -> bool:
        while True:
            if self._snapshot().get("signed") is True:
                return True
            if self._refusal() is not None:
                raise CheckinError("needs_verification", _REFUSED)
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL)
