"""Rainyun's Tencent icon-click captcha, ported from the reference MIT project.

The reference implementation (LMTXQ/Rainyun-QingLong) meets the Tencent
TCaptcha that sometimes guards the Rainyun login: three sprite fragments are
matched against the background image with ddddocr detection and OpenCV
feature matching, and the matched spots are clicked inside the captcha
iframe. The heavy dependencies (ddddocr, opencv-python) stay optional --
when they are missing, or DAILY_CHECKIN_RAINYUN_SLIDER names a falsy
value, enabled() is False and the login fails closed exactly as before.
"""

import os
import random
import re
import time
from types import SimpleNamespace

import httpx

#: browser.py's _RAINYUN_SLIDER; one selector, two homes, kept in sync by tests.
IFRAME_SELECTOR = "#tcaptcha_iframe_dy"
BACKGROUND_SELECTOR = "#slideBg"
SPRITE_SELECTOR = "#instruction img"
CONFIRM_XPATH = "//div[@id='tcStatus']/div[2]/div[2]/div/div"
RESULT_SELECTOR = "#tcOperation"
SUCCESS_MARK = "show-success"
RELOAD_SELECTOR = "#reload"
#: The captcha image CDN expects this referer, as observed by the reference.
REFERER = "https://app.rainyun.com/"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
#: A match ratio below this rejects a fragment (the reference default).
SIMILARITY_THRESHOLD = 0.4
#: The reference OCR labels a broken fragment "0" or "1".
BROKEN_FRAGMENTS = ("0", "1")
DISABLE_ENV = "DAILY_CHECKIN_RAINYUN_SLIDER"
ATTEMPTS_ENV = "DAILY_CHECKIN_RAINYUN_SLIDER_ATTEMPTS"
DEFAULT_ATTEMPTS = 5
MAX_ATTEMPTS = 50
DOWNLOAD_TIMEOUT = 10.0
RESULT_TIMEOUT = 8.0
ELEMENT_TIMEOUT = 5000
#: Exponential backoff between attempts, capped as in the reference.
BACKOFF_BASE = 3.0
BACKOFF_CAP = 60.0
#: The human-like pause between two fragment clicks.
CLICK_PAUSE = (0.4, 0.9)
CLICK_JITTER = 1

_URL = re.compile(r"url\([\"']?(.*?)[\"']?\)")
_WIDTH = re.compile(r"width:\s*([\d.]+)px")
_HEIGHT = re.compile(r"height:\s*([\d.]+)px")
_FALSY = {"0", "false", "no", "off"}

_sleep = time.sleep
_libraries = None


def enabled() -> bool:
    """Whether the solver may run: not disabled and its libraries importable."""
    if os.environ.get(DISABLE_ENV, "").strip().lower() in _FALSY:
        return False
    return libraries() is not None


def libraries():
    """The ddddocr + OpenCV calls the solver needs, or None when not installed."""
    global _libraries
    if _libraries is None:
        _libraries = _load_libraries()
    return _libraries


def _load_libraries():
    try:
        import cv2
        import ddddocr
        import numpy
    except ImportError:
        return None

    def decode(blob, flag):
        try:
            return cv2.imdecode(numpy.frombuffer(blob, numpy.uint8), flag)
        except Exception:
            return None

    def similarity(first, second):
        """The reference's SIFT (or ORB) ratio test between two gray images."""
        if first is None or second is None:
            return 0.0
        try:
            detector, norm = cv2.SIFT_create(), cv2.NORM_L2
        except AttributeError:
            detector, norm = cv2.ORB_create(), cv2.NORM_HAMMING
        _, first_descriptors = detector.detectAndCompute(first, None)
        _, second_descriptors = detector.detectAndCompute(second, None)
        if first_descriptors is None or second_descriptors is None:
            return 0.0
        matches = cv2.BFMatcher(norm, crossCheck=False).knnMatch(
            first_descriptors, second_descriptors, k=2)
        if not matches:
            return 0.0
        good = sum(1 for pair in matches
                   if len(pair) == 2 and pair[0].distance < 0.8 * pair[1].distance)
        return good / len(matches)

    def split_thirds(image):
        width = image.shape[1]
        return [image[:, width // 3 * index: width // 3 * (index + 1)] for index in range(3)]

    detector = ddddocr.DdddOcr(det=True, show_ad=False)
    reader = ddddocr.DdddOcr(ocr=True, show_ad=False)
    return SimpleNamespace(
        detection=lambda blob: list(detector.detection(blob)) if blob else [],
        classification=lambda blob: reader.classification(blob) if blob else "",
        decode_color=lambda blob: decode(blob, cv2.IMREAD_COLOR),
        decode_gray=lambda blob: decode(blob, cv2.IMREAD_GRAYSCALE),
        gray=lambda image: cv2.cvtColor(image, cv2.COLOR_BGR2GRAY),
        crop=lambda image, box: image[box[1]:box[3], box[0]:box[2]],
        split_thirds=split_thirds,
        encode=lambda image: cv2.imencode(".jpg", image)[1].tobytes(),
        similarity=similarity,
    )


def url_from_style(style: str) -> str | None:
    """The background image URL out of the slideBg style attribute."""
    if not isinstance(style, str):
        return None
    match = _URL.search(style)
    return match.group(1) if match else None


def display_size_from_style(style: str) -> tuple[float, float] | None:
    """The background's on-screen (width, height), or None when unstated."""
    if not isinstance(style, str):
        return None
    width, height = _WIDTH.search(style), _HEIGHT.search(style)
    if width is None or height is None:
        return None
    return float(width.group(1)), float(height.group(1))


def click_position(center, raw_size, display_size) -> tuple[int, int]:
    """A raw-image center scaled into the displayed background's pixels."""
    x, y = center
    raw_width, raw_height = raw_size
    shown_width, shown_height = display_size
    return int(x / raw_width * shown_width), int(y / raw_height * shown_height)


def _center(box) -> tuple[int, int]:
    return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2


def answer_valid(answer: dict, threshold: float = SIMILARITY_THRESHOLD) -> bool:
    """The reference's acceptance rules: strong and pairwise distinct matches."""
    if len(answer["similarities"]) < 3 or min(answer["similarities"]) < threshold:
        return False
    return len(set(map(tuple, answer["positions"]))) == 3


def recognize(background: bytes, strip: bytes, lib, *, threshold: float = SIMILARITY_THRESHOLD) -> dict | None:
    """One captcha's answer: three click positions in background pixels.

    None means this round is unusable -- unreadable images, a broken
    fragment, or no confident match -- and the caller should refresh and
    retry, never click a guess.
    """
    if not background or not strip:
        return None
    boxes = lib.detection(background)
    if not boxes:
        return None
    background_image, strip_image = lib.decode_color(background), lib.decode_color(strip)
    background_gray = lib.decode_gray(background)
    if background_image is None or strip_image is None or background_gray is None:
        return None
    fragments = lib.split_thirds(strip_image)
    if len(fragments) != 3:
        return None
    for fragment in fragments:
        if lib.classification(lib.encode(fragment)) in BROKEN_FRAGMENTS:
            return None
    matched = []
    for fragment in fragments:
        best = (0.0, None)
        for box in boxes:
            score = lib.similarity(lib.gray(fragment), lib.crop(background_gray, box))
            if score > best[0]:
                best = (score, box)
        if best[1] is None:
            return None
        matched.append(best)
    answer = {"raw_size": (background_image.shape[1], background_image.shape[0]),
              "positions": [_center(box) for _, box in matched],
              "similarities": [score for score, _ in matched]}
    return answer if answer_valid(answer, threshold) else None


def solve(page, *, deadline: float, attempts: int | None = None, lib=None) -> bool:
    """Try to clear the mounted Tencent captcha; False means give it up."""
    if not isinstance(deadline, (int, float)) or deadline <= 0:
        raise ValueError("Invalid slider deadline")
    lib = lib if lib is not None else libraries()
    if lib is None:
        return False
    total = attempts if attempts is not None else _attempts()
    for attempt in range(1, total + 1):
        if time.monotonic() >= deadline:
            return False
        if _attempt(page, lib, deadline):
            return True
        if attempt >= total or not _refresh(page):
            return False
        _sleep(min(BACKOFF_BASE * 2 ** (attempt - 1), BACKOFF_CAP,
                   max(deadline - time.monotonic(), 0.0)))
    return False


def _attempts() -> int:
    raw = os.environ.get(ATTEMPTS_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_ATTEMPTS
    except ValueError:
        value = DEFAULT_ATTEMPTS
    return max(1, min(value, MAX_ATTEMPTS))


def _frame(page):
    handle = page.query_selector(IFRAME_SELECTOR)
    if handle is None:
        return None
    try:
        return handle.content_frame()
    except Exception:
        return None


def _wait(frame, selector):
    try:
        return frame.wait_for_selector(selector, timeout=ELEMENT_TIMEOUT)
    except Exception:
        return None


def _find(frame, selector):
    try:
        return frame.query_selector(selector)
    except Exception:
        return None


def _download(url: str) -> bytes | None:
    """Fetch one captcha image; the referer is what the CDN expects."""
    if not isinstance(url, str) or not url:
        return None
    try:
        response = httpx.get(url, headers={"Referer": REFERER, "User-Agent": USER_AGENT},
                            timeout=DOWNLOAD_TIMEOUT, follow_redirects=True)
    except httpx.HTTPError:
        return None
    return response.content if response.status_code == 200 and response.content else None


def _attempt(page, lib, deadline: float) -> bool:
    frame = _frame(page)
    if frame is None:
        return False
    background_element, sprite_element = _wait(frame, BACKGROUND_SELECTOR), _wait(frame, SPRITE_SELECTOR)
    if background_element is None or sprite_element is None:
        return False
    style = background_element.get_attribute("style")
    background_url, sprite_url = url_from_style(style), sprite_element.get_attribute("src")
    if background_url is None or not sprite_url:
        return False
    answer = recognize(_download(background_url), _download(sprite_url), lib)
    if answer is None:
        return False
    display = display_size_from_style(style)
    if display is None:
        box = background_element.bounding_box()
        if box is None:
            return False
        display = (box["width"], box["height"])
    for center in answer["positions"]:
        x, y = click_position(center, answer["raw_size"], display)
        try:
            background_element.click(position={
                "x": x + random.randint(-CLICK_JITTER, CLICK_JITTER),
                "y": y + random.randint(-CLICK_JITTER, CLICK_JITTER)})
        except Exception:
            return False
        _sleep(random.uniform(*CLICK_PAUSE))
    return _submit(frame, deadline)


def _submit(frame, deadline: float) -> bool:
    confirm = _wait(frame, CONFIRM_XPATH)
    if confirm is None:
        return False
    try:
        confirm.click()
    except Exception:
        return False
    until = min(time.monotonic() + RESULT_TIMEOUT, deadline)
    while time.monotonic() < until:
        element = _find(frame, RESULT_SELECTOR)
        if element is not None and SUCCESS_MARK in (element.get_attribute("class") or ""):
            return True
        _sleep(0.4)
    return False


def _refresh(page) -> bool:
    """Click the captcha's reload button so the next attempt gets new images."""
    frame = _frame(page)
    button = _find(frame, RELOAD_SELECTOR) if frame is not None else None
    if button is None:
        return False
    try:
        button.click()
    except Exception:
        return False
    _sleep(2.0)
    return True
