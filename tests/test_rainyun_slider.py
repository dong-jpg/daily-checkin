"""The ported Tencent icon-click solver and its login fail-safe hook."""

import time
from types import SimpleNamespace

import pytest

from daily_checkin import rainyun_slider
from daily_checkin.models import CheckinError, SiteConfig
from daily_checkin.browser import BrowserTransport, _RAINYUN_SLIDER

BOXES = [(10, 10, 30, 30), (50, 10, 70, 30), (90, 10, 110, 30)]


class FakeLibraries:
    """The ddddocr + OpenCV seam: fragments match their boxes at 0.9."""

    def __init__(self, boxes=BOXES, scores=None, classification="ok"):
        self.boxes = boxes
        self.scores = scores or {}
        self.label = classification

    def detection(self, blob):
        return self.boxes

    def classification(self, blob):
        return self.label

    def decode_color(self, blob):
        return SimpleNamespace(shape=(100, 200, 3))

    def decode_gray(self, blob):
        return "background"

    def gray(self, image):
        return ("gray", image)

    def crop(self, image, box):
        return ("crop", box)

    def split_thirds(self, image):
        return ["one", "two", "three"]

    def encode(self, image):
        return b"jpeg"

    def similarity(self, fragment, crop):
        return self.scores.get(fragment[1], {}).get(crop[1], 0.0)


def _scores(**per_fragment):
    boxes = {name: {box: (0.9 if i == index else 0.1)
                    for i, box in enumerate(BOXES)}
             for index, name in enumerate(("one", "two", "three"))}
    boxes.update({name: {box: score for box, score in zip(BOXES, scores)}
                  for name, scores in per_fragment.items()})
    return boxes


def test_the_iframe_selector_stays_in_sync_with_the_browser_module():
    assert _RAINYUN_SLIDER == rainyun_slider.IFRAME_SELECTOR


def test_the_background_url_comes_out_of_the_style_attribute():
    quoted = 'background-image: url("https://cdn.test/bg.png")'
    assert rainyun_slider.url_from_style(quoted) == "https://cdn.test/bg.png"
    assert rainyun_slider.url_from_style("background-image: url(https://cdn.test/bg.png)") \
        == "https://cdn.test/bg.png"
    assert rainyun_slider.url_from_style("display: none") is None
    assert rainyun_slider.url_from_style(None) is None


def test_the_display_size_comes_out_of_the_style_attribute():
    assert rainyun_slider.display_size_from_style("width: 300px; height: 150px;") == (300.0, 150.0)
    assert rainyun_slider.display_size_from_style("height: 150px;") is None
    assert rainyun_slider.display_size_from_style("") is None


def test_a_raw_center_is_scaled_to_the_displayed_background():
    assert rainyun_slider.click_position((100, 50), (200, 100), (300, 150)) == (150, 75)


def test_an_answer_needs_three_strong_and_distinct_matches():
    good = {"positions": [(1, 2), (3, 4), (5, 6)], "similarities": [0.9, 0.5, 0.4]}
    assert rainyun_slider.answer_valid(good) is True
    assert rainyun_slider.answer_valid({"positions": good["positions"],
                                        "similarities": [0.9, 0.39, 0.5]}) is False
    assert rainyun_slider.answer_valid({"positions": [(1, 2), (1, 2), (5, 6)],
                                        "similarities": [0.9, 0.9, 0.9]}) is False


def test_recognize_reports_three_positions_in_background_pixels():
    libraries = FakeLibraries(scores=_scores())
    answer = rainyun_slider.recognize(b"bg", b"strip", libraries)
    assert answer["positions"] == [(20, 20), (60, 20), (100, 20)]
    assert answer["raw_size"] == (200, 100)


@pytest.mark.parametrize("libraries", [
    FakeLibraries(boxes=[]),
    FakeLibraries(classification="0"),
    FakeLibraries(scores=_scores(one=[0.3, 0.2, 0.1], two=[0.9, 0.9, 0.9], three=[0.9, 0.9, 0.9])),
])
def test_an_unusable_captcha_is_never_clicked(libraries):
    assert rainyun_slider.recognize(b"bg", b"strip", libraries) is None


def test_enabled_follows_the_environment_and_the_installed_libraries(monkeypatch):
    monkeypatch.setattr(rainyun_slider, "_load_libraries", lambda: None)
    assert rainyun_slider.enabled() is False
    monkeypatch.setattr(rainyun_slider, "_libraries", object())
    assert rainyun_slider.enabled() is True
    monkeypatch.setenv(rainyun_slider.DISABLE_ENV, "off")
    assert rainyun_slider.enabled() is False


class FakeElement:
    def __init__(self, attributes=None, box=None):
        self.attributes = attributes or {}
        self.box = box
        self.clicks = []

    def get_attribute(self, name):
        return self.attributes.get(name)

    def bounding_box(self):
        return self.box

    def click(self, position=None):
        self.clicks.append(position)


class FakeFrame:
    def __init__(self, elements):
        self.elements = elements

    def wait_for_selector(self, selector, timeout=None):
        return self.query_selector(selector)

    def query_selector(self, selector):
        return self.elements.get(selector)


class SolvePage:
    def __init__(self, frame):
        self.frame = frame

    def query_selector(self, selector):
        if selector == rainyun_slider.IFRAME_SELECTOR:
            return SimpleNamespace(content_frame=lambda: self.frame)
        return None


def captcha_frame():
    background = FakeElement({
        "style": 'background-image: url("https://cdn.test/bg.png"); width: 300px; height: 150px;'})
    sprite = FakeElement({"src": "https://cdn.test/strip.png"})
    confirm, result, reload_button = FakeElement(), FakeElement({"class": "show-success"}), FakeElement()
    frame = FakeFrame({rainyun_slider.BACKGROUND_SELECTOR: background,
                       rainyun_slider.SPRITE_SELECTOR: sprite,
                       rainyun_slider.CONFIRM_XPATH: confirm,
                       rainyun_slider.RESULT_SELECTOR: result,
                       rainyun_slider.RELOAD_SELECTOR: reload_button})
    return frame, {"background": background, "confirm": confirm, "reload": reload_button}


@pytest.fixture(autouse=True)
def deterministic_solver(monkeypatch):
    monkeypatch.setattr(rainyun_slider, "_sleep", lambda seconds: None)
    monkeypatch.setattr(rainyun_slider, "random",
                        SimpleNamespace(randint=lambda low, high: 0, uniform=lambda low, high: 0.0))


def test_solve_clicks_the_three_matches_and_confirms(monkeypatch):
    frame, elements = captcha_frame()
    monkeypatch.setattr(rainyun_slider, "_download",
                        lambda url: {"https://cdn.test/bg.png": b"bg",
                                     "https://cdn.test/strip.png": b"strip"}[url])
    assert rainyun_slider.solve(SolvePage(frame), deadline=time.monotonic() + 60,
                                lib=FakeLibraries(scores=_scores())) is True
    assert elements["background"].clicks == [{"x": 30, "y": 30}, {"x": 90, "y": 30},
                                             {"x": 150, "y": 30}]
    assert len(elements["confirm"].clicks) == 1


def test_solve_refreshes_and_recovers_when_the_first_round_is_unusable(monkeypatch):
    frame, elements = captcha_frame()
    downloads = iter([None, None, b"bg", b"strip"])
    monkeypatch.setattr(rainyun_slider, "_download", lambda url: next(downloads))
    assert rainyun_slider.solve(SolvePage(frame), deadline=time.monotonic() + 60,
                                attempts=2, lib=FakeLibraries(scores=_scores())) is True
    assert len(elements["reload"].clicks) == 1


def test_solve_gives_up_after_the_last_attempt(monkeypatch):
    frame, elements = captcha_frame()
    monkeypatch.setattr(rainyun_slider, "_download", lambda url: None)
    assert rainyun_slider.solve(SolvePage(frame), deadline=time.monotonic() + 60,
                                attempts=1, lib=FakeLibraries(scores=_scores())) is False
    assert elements["reload"].clicks == []


def test_solve_refuses_an_invalid_deadline():
    with pytest.raises(ValueError):
        rainyun_slider.solve(SolvePage(captcha_frame()[0]), deadline=0)


RAINYUN = SiteConfig("rainyun", "Rainyun", "https://app.rainyun.com", family="rainyun",
                     login_path="/auth/login", user_path="", checkin_path="", status_path="",
                     page_path="/account/reward/earn")


class SettlePage:
    """The login page with a mounted captcha iframe, then a settled login."""

    def __init__(self, url, sliders):
        self.url, self.remaining = url, sliders
        self.waits = []

    def add_init_script(self, script):
        pass

    def route(self, pattern, handler):
        pass

    def on(self, name, handler):
        pass

    def is_closed(self):
        return False

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)

    def query_selector(self, selector):
        if selector == _RAINYUN_SLIDER and self.remaining > 0:
            self.remaining -= 1
            return object()
        return None


def settle(page):
    return BrowserTransport(RAINYUN, page)._rainyun_login_settle()


def test_a_slider_without_the_solver_still_fails_closed(monkeypatch):
    monkeypatch.setattr(rainyun_slider, "enabled", lambda: False)
    with pytest.raises(CheckinError) as error:
        settle(SettlePage(RAINYUN.origin + "/auth/login", sliders=2))
    assert error.value.state == "needs_verification"


def test_a_solved_slider_lets_the_login_settle(monkeypatch):
    monkeypatch.setattr(rainyun_slider, "enabled", lambda: True)
    monkeypatch.setattr(rainyun_slider, "solve", lambda page, deadline: True)
    page = SettlePage(RAINYUN.origin + "/console", sliders=1)
    assert settle(page) is True


def test_an_unsolved_slider_fails_closed(monkeypatch):
    monkeypatch.setattr(rainyun_slider, "enabled", lambda: True)
    monkeypatch.setattr(rainyun_slider, "solve", lambda page, deadline: False)
    with pytest.raises(CheckinError) as error:
        settle(SettlePage(RAINYUN.origin + "/auth/login", sliders=2))
    assert error.value.state == "needs_verification"


def test_a_login_without_a_slider_settles_as_before():
    assert settle(SettlePage(RAINYUN.origin + "/console", sliders=0)) is True
