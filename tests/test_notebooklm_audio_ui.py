"""Regression checks for both NotebookLM Audio Overview entry points."""

import asyncio
import unittest
from unittest.mock import patch

import notebooklm_gen as nlm


class Locator:
    def __init__(self, page, name):
        self.page = page
        self.name = name

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    async def count(self):
        if self.name == "old":
            return int(self.page.old_ui)
        if self.name == "tile":
            return int(self.page.studio_open)
        if self.name == "studio":
            return 1
        if self.name == "new_generate":
            return int(not self.page.old_ui)
        if self.name in ("language", "focus", "old_generate"):
            return 1
        return 0

    async def click(self):
        self.page.clicked.append(self.name)
        if self.name == "studio":
            self.page.studio_open = True

    async def inner_text(self):
        return self.page.language

    async def fill(self, value):
        self.page.focus = value


class Page:
    def __init__(self, old_ui=False, language="Русский"):
        self.old_ui = old_ui
        self.language = language
        self.studio_open = old_ui
        self.clicked = []
        self.focus = None

    def locator(self, selector):
        if selector.startswith("button[aria-label='Customize"):
            return Locator(self, "old")
        if selector.startswith("[role='button'][aria-label="):
            return Locator(self, "missing")
        if selector.startswith("mat-select,"):
            return Locator(self, "language")
        if selector.startswith("textarea["):
            return Locator(self, "focus")
        if selector.startswith("button:has-text"):
            return Locator(self, "old_generate")
        return Locator(self, "missing")

    def get_by_text(self, value, exact=True):
        return Locator(self, {
            "Studio": "studio",
            "Audio Overview": "tile",
            "Generate now": "new_generate",
        }.get(value, "missing"))

    async def wait_for_timeout(self, _milliseconds):
        pass


async def noop(*_args, **_kwargs):
    pass


async def click(locator):
    await locator.click()


class AudioUiTests(unittest.TestCase):
    def generate(self, page, fmt="Deep Dive", format_ok=True, length_ok=True,
                 language="Russian"):
        with (patch.object(nlm, "_set_language", noop),
              patch.object(nlm, "_select_format_tile", return_value=format_ok),
              patch.object(nlm, "_select_audio_length", return_value=length_ok),
              patch.object(nlm, "robust_click", click),
              patch.object(nlm, "shot", noop),
              patch.object(nlm, "dismiss_dialogs", noop)):
            return asyncio.run(nlm.generate_artifact(
                page, "audio", language, "Lesson focus", fmt, "Short", False))

    def test_new_ui_returns_from_note_and_submits(self):
        page = Page()
        self.assertTrue(self.generate(page))
        self.assertEqual(page.clicked, ["studio", "tile", "new_generate"])
        self.assertEqual(page.focus, "Lesson focus")

    def test_wrong_language_blocks_submission(self):
        page = Page(language="English")
        self.assertFalse(self.generate(page))
        self.assertNotIn("new_generate", page.clicked)

    def test_simplified_chinese_does_not_confirm_traditional(self):
        page = Page(language="中文（简体）")
        self.assertFalse(self.generate(page, language="Chinese (Traditional)"))
        self.assertNotIn("new_generate", page.clicked)

    def test_unconfirmed_format_blocks_submission(self):
        page = Page()
        self.assertFalse(self.generate(page, format_ok=False))
        self.assertNotIn("new_generate", page.clicked)

    def test_unconfirmed_length_blocks_submission(self):
        page = Page()
        self.assertFalse(self.generate(page, length_ok=False))
        self.assertNotIn("new_generate", page.clicked)

    def test_old_customize_button_still_works(self):
        page = Page(old_ui=True)
        self.assertTrue(self.generate(page))
        self.assertEqual(page.clicked, ["old", "old_generate"])


if __name__ == "__main__":
    unittest.main()
