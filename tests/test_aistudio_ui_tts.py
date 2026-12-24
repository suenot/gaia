"""generate() of aistudio_ui_tts.py against a page that answers from a list."""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aistudio_ui_tts as tts  # noqa: E402


class Button:
    def __init__(self, count, on_click=lambda: None, texts=()):
        self._count, self._on_click, self._texts, self.first = count, on_click, texts, self

    async def count(self):
        return self._count()

    async def is_visible(self):
        return self._count() > 0

    async def click(self, timeout=0):
        self._on_click()

    async def all_inner_texts(self):
        return self._texts()


class Page:
    """Every press of Run takes the next answer: True is a track, a string is what the page says instead."""

    def __init__(self, *answers):
        self.answers, self.now, self.presses = list(answers), None, 0

    def press(self):
        self.presses += 1
        self.now = self.answers.pop(0)

    def get_by_role(self, role, name):
        kind = getattr(name, "pattern", name)
        if "Stop" in kind:
            return Button(lambda: 0)
        if "Run" in kind:
            return Button(lambda: 1, self.press)
        return Button(lambda: int(self.now is True))

    def locator(self, css):
        return Button(lambda: 1, texts=lambda: [self.now] if isinstance(self.now, str) else [])

    async def wait_for_timeout(self, ms):
        pass


@pytest.fixture(autouse=True)
def no_pictures(monkeypatch):
    async def shot(*a, **k):
        pass

    monkeypatch.setattr(tts, "shot", shot)


def test_a_track_at_once_is_one_press():
    page = Page(True)
    assert asyncio.run(tts.generate(page, 5))
    assert page.presses == 1


def test_run_is_pressed_again_after_an_empty_run():
    page = Page("", "An internal error has occurred.", True)
    assert asyncio.run(tts.generate(page, 5))
    assert page.presses == 3


def test_three_empty_runs_end_the_job():
    page = Page("", "", "")
    with pytest.raises(tts.NoAudio):
        asyncio.run(tts.generate(page, 5))
    assert page.presses == 3


def test_a_limit_is_not_pressed_against():
    page = Page("You've reached your rate limit. Please try again later.", True)
    with pytest.raises(tts.NoAudio):
        asyncio.run(tts.generate(page, 5))
    assert page.presses == 1
