#!/usr/bin/env python3
"""
Automate NotebookLM (https://notebooklm.google.com) end-to-end through Camoufox +
Playwright, reusing the persistent Camoufox Google session (see gemini_common:
make_camoufox / prepare_persistent_page).

Capabilities
------------
  * Create a notebook (or operate on an existing one with --notebook URL).
  * Add sources, any combination of:
      --source-text "..."            paste text
      --source-url URL               add a website/YouTube URL  (repeatable)
      --source-file PATH             add a file (repeatable; .txt/.md/.csv are
                                     pasted, others uploaded via the file chooser)
      --discover "query"             let NotebookLM web-search & add sources
  * Generate artifacts via their Customize popover, in a chosen language and with
    a steering prompt:
      --audio                        Audio Overview   (--instructions, --audio-format, --audio-length)
      --slides                       Slide Deck       (--slides-prompt)
      --video                        Video Overview   (--video-format Cinematic|Explainer|Short,
                                                       --video-prompt = storyboard / focus)
                                     The trailing "Google NotebookLM" outro (~2s) is
                                     detected and cut off; --keep-outro disables that.
      --language "Russian"           output language for the artifacts
  * Download the generated artifacts to ./output/.

Discovered selectors (2026 NotebookLM "Studio" UI, English aria-labels)
-----------------------------------------------------------------------
  Home create        : button[aria-label='Create new notebook']
  Add-source chips    : button:has-text('Copied text'|'Upload files'|'Websites'|'Drive')
  Paste text          : textarea[aria-label='Pasted text']  (+ button 'Insert')
  Discover sources    : textarea[aria-label='Discover sources based on the inputted query']
  Studio customize    : button[aria-label='Customize Audio Overview' | 'Customize Slide Deck' ...]
  Popover (audio)     : format tiles 'Deep Dive'/'Brief'/'Critique'/'Debate',
                        'Choose language' dropdown, length 'Short'/'Default'/'Long',
                        textarea[aria-label="What should the AI hosts focus on in this episode?"],
                        button 'Generate'
  Popover (slides)    : textarea[aria-label='Describe the slide deck you want to create'], 'Generate'

Usage
-----
  python3 notebooklm_gen.py --source-text "..." --audio --language Russian \
      --instructions "Focus on the engineering challenges"
  python3 notebooklm_gen.py --discover "history of the Voyager program" --audio --slides
  python3 notebooklm_gen.py --source-file paper.pdf --slides --slides-prompt "10 concise slides"
  python3 notebooklm_gen.py --notebook <url> --download-only        # grab ready artifacts
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional

from gemini_common import (
    OUTPUT_DIR, load_cookies, log, shot, hold,
    make_camoufox, prepare_persistent_page,
)

HOME = "https://notebooklm.google.com"

SAMPLE_TEXT = (
    "The Voyager 1 space probe, launched by NASA on September 5, 1977, is the "
    "most distant human-made object from Earth. After flybys of Jupiter and "
    "Saturn it crossed into interstellar space in 2012. It carries the Golden "
    "Record, a phonograph record of sounds and images portraying life on Earth, "
    "and its radioisotope generators should power at least one instrument into "
    "the late 2020s."
)

# --------------------------------------------------------------------------- #
# Deep dump (shadow-DOM piercing) for discovering controls.
# --------------------------------------------------------------------------- #
JS_DEEP_DUMP = r"""
() => {
  const out=[]; const seen=new Set();
  function walk(root){
    let els; try{els=root.querySelectorAll('*')}catch(e){return}
    for(const el of els){
      if(seen.has(el))continue; seen.add(el);
      const tag=el.tagName.toLowerCase();
      const role=el.getAttribute&&el.getAttribute('role');
      const aria=el.getAttribute&&el.getAttribute('aria-label');
      const interesting=['button','audio','input','textarea','a','mat-select','mat-option'].includes(tag)
        ||role==='button'||role==='tab'||role==='menuitem'||role==='option'||aria;
      if(interesting){
        const r=el.getBoundingClientRect?el.getBoundingClientRect():{x:0,y:0,width:0,height:0};
        if(r.width>0&&r.height>0)
          out.push({tag,role:role||'',aria:(aria||'').slice(0,60),
            text:(el.innerText||el.textContent||'').trim().slice(0,45),
            x:Math.round(r.x),y:Math.round(r.y)});
      }
      if(el.shadowRoot)walk(el.shadowRoot);
    }
  }
  walk(document); return out;
}
"""


async def dump_ui(page, tag: str) -> None:
    try:
        items = await page.evaluate(JS_DEEP_DUMP)
    except Exception as e:  # noqa: BLE001
        log(f"  dump failed: {e}")
        return
    log(f"=== deep dump [{tag}]: {len(items)} ===")
    for i in items:
        log(f"  <{i['tag']}> role='{i['role']}' aria='{i['aria']}' text='{i['text']}' @({i['x']},{i['y']})")


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
async def goto_retry(page, url: str, tries: int = 3) -> None:
    last = None
    for a in range(tries):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"  goto attempt {a + 1} failed: {str(e).splitlines()[0][:60]}")
            await page.wait_for_timeout(1500)
    if last:
        raise last


async def robust_click(locator, timeout_ms: int = 4000) -> bool:
    """Click a locator, falling back to a JS click when a cdk-overlay-backdrop
    intercepts pointer events (recurring on the 2026 Gemini Notebook UI)."""
    try:
        await locator.click(timeout=timeout_ms)
        return True
    except Exception:  # noqa: BLE001
        try:
            await locator.evaluate("el => el.click()")
            return True
        except Exception:  # noqa: BLE001
            return False


async def click_text(page, words: List[str], timeout_ms: int = 4000) -> bool:
    """Click the first visible button/role=button/menuitem matching any word."""
    sel = "button, [role=button], [role=menuitem], [role=option], a"
    try:
        await page.wait_for_selector(sel, timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        pass
    n = await page.locator(sel).count()
    for i in range(n):
        el = page.locator(sel).nth(i)
        try:
            if not await el.is_visible():
                continue
            hay = ((await el.get_attribute("aria-label") or "") + " " + (await el.inner_text() or "")).lower()
            if any(w.lower() in hay for w in words):
                if await robust_click(el, 3000):
                    return True
        except Exception:  # noqa: BLE001
            continue
    return False


async def dismiss_dialogs(page) -> None:
    for txt in ("Got it", "Not now", "No thanks", "Maybe later", "Skip", "Dismiss"):
        b = page.locator(f"button:has-text('{txt}')")
        try:
            if await b.count() > 0 and await b.first.is_visible():
                await b.first.click(timeout=1500)
                await page.wait_for_timeout(300)
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# Login + notebook
# --------------------------------------------------------------------------- #
# NotebookLM was rebranded to "Gemini Notebook" (2026-07): a one-time modal
# ("Let's go") blocks the page and button labels may say "notebook" with either
# branding. Keep both generations of selectors.
CREATE_BTN_SEL = ("button[aria-label='Create new notebook'], "
                  "button[aria-label='New notebook'], "
                  "button[aria-label='Create notebook'], "
                  "button[aria-label='Create new'], "
                  "button.create-new-button, "
                  # 2026-07 Gemini Notebook home: create action is a card tile,
                  # not a <button> — match anything clickable with the label text
                  "[role='button']:has-text('Create new notebook'), "
                  "mat-card:has-text('Create new notebook'), "
                  "div.create-notebook-card")


async def _dismiss_rebrand_dialog(page):
    for label in ("Let's go", "Got it", "Continue", "OK"):
        try:
            btn = page.locator(f"button:has-text(\"{label}\")")
            if await btn.count() > 0 and await btn.first.is_visible():
                await btn.first.click(timeout=3000)
                log(f"  dismissed dialog via '{label}'")
                await page.wait_for_timeout(1000)
                return
        except Exception:  # noqa: BLE001
            continue


async def open_home(page, debug: bool) -> bool:
    log(f"Navigating to {HOME}")
    await goto_retry(page, HOME)
    try:
        await page.wait_for_load_state("networkidle", timeout=20_000)
    except Exception:  # noqa: BLE001
        pass
    try:
        await page.wait_for_selector(CREATE_BTN_SEL, state="visible", timeout=30_000)
    except Exception:  # noqa: BLE001
        pass
    await _dismiss_rebrand_dialog(page)
    await page.wait_for_timeout(2000)
    await shot(page, "nlm_01_home", debug)
    if "accounts.google.com" in page.url or "signin" in page.url:
        log(f"ERROR: sign-in wall: {page.url}")
        return False
    if await page.locator(CREATE_BTN_SEL).count() == 0:
        log("WARNING: 'Create new notebook' not found — may not be logged in.")
        return False
    log("Logged in ✓ (NotebookLM home)")
    return True


async def _click_create_notebook(page) -> bool:
    """Click a *visible* 'Create new notebook' button (there can be duplicates)."""
    await _dismiss_rebrand_dialog(page)
    for sel in ("button[aria-label='Create new notebook']", "button:has-text('Create new')",
                "button[aria-label='Create notebook']", "button:has-text('Create notebook')",
                "button[aria-label='New notebook']", "button:has-text('New notebook')",
                "button.create-new-button",
                # 2026-07 Gemini Notebook home: create action is a card tile
                "[role='button']:has-text('Create new notebook')",
                "mat-card:has-text('Create new notebook')"):
        loc = page.locator(sel)
        for i in range(await loc.count()):
            b = loc.nth(i)
            try:
                if await b.is_visible():
                    await b.click(timeout=4000)
                    return True
            except Exception:  # noqa: BLE001
                # A transient cdk-overlay-backdrop sometimes intercepts pointer
                # events even though the button is visible. Fall back to a direct
                # JS click that bypasses actionability/overlay checks.
                try:
                    if await b.is_visible():
                        await b.evaluate("el => el.click()")
                        return True
                except Exception:  # noqa: BLE001
                    continue
    return False


async def create_notebook(page, debug: bool) -> bool:
    for attempt in range(3):
        if "/notebook/" in page.url or await page.locator("button:has-text('Copied text')").count() > 0:
            break
        if not await _click_create_notebook(page):
            log("ERROR: create-notebook button not found.")
            return False
        # Wait for the notebook to actually open (URL -> /notebook/...) or the
        # add-source dialog to appear.
        for _ in range(25):
            await page.wait_for_timeout(1000)
            if "/notebook/" in page.url or await page.locator("button:has-text('Copied text')").count() > 0:
                break
        if "/notebook/" in page.url or await page.locator("button:has-text('Copied text')").count() > 0:
            break
        log(f"  create attempt {attempt + 1}: notebook didn't open, retrying...")
        await page.wait_for_timeout(1500)
    ok = "/notebook/" in page.url or await page.locator("button:has-text('Copied text')").count() > 0
    await page.wait_for_timeout(1500)
    await shot(page, "nlm_02_notebook_created", debug)
    log(f"  notebook url: {page.url} (opened={ok})")
    return ok


async def ensure_add_source_dialog(page) -> bool:
    if await page.locator("button:has-text('Copied text')").count() > 0:
        return True
    add = page.locator("button:has-text('Add sources'), button[aria-label*='Add source' i]")
    try:
        if await add.count() > 0 and await add.first.is_visible():
            await add.first.click(timeout=4000)
            await page.wait_for_selector("button:has-text('Copied text')", state="visible", timeout=10_000)
            return True
    except Exception:  # noqa: BLE001
        pass
    return await page.locator("button:has-text('Copied text')").count() > 0


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #
async def add_source_text(page, text: str, debug: bool) -> bool:
    if not await ensure_add_source_dialog(page):
        log("ERROR: add-source dialog not available."); return False
    await robust_click(page.locator("button:has-text('Copied text')").first)
    ta = page.locator("textarea[aria-label='Pasted text'], textarea[placeholder*='Paste' i]")
    try:
        await ta.first.wait_for(state="visible", timeout=10_000)
    except Exception:  # noqa: BLE001
        ta = page.locator("textarea")
    await ta.first.fill(text)
    log(f"  pasted {len(text)} chars")
    await page.wait_for_timeout(600)
    if not await click_text(page, ["Insert"]):
        log("ERROR: 'Insert' not found."); return False
    return await _wait_source(page, debug)


async def add_source_url(page, url: str, debug: bool) -> bool:
    if not await ensure_add_source_dialog(page):
        return False
    await robust_click(page.locator("button:has-text('Websites')").first)
    await page.wait_for_timeout(1500)
    field = None
    for sel in ("input[type='url']", "textarea[aria-label*='URL' i]", "input[aria-label*='URL' i]",
                "input[placeholder*='URL' i]", "textarea[placeholder*='URL' i]", "textarea", "input.mat-mdc-input-element"):
        loc = page.locator(sel)
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                field = loc.first; break
        except Exception:  # noqa: BLE001
            continue
    if field is None:
        log("ERROR: URL field not found."); return False
    await field.fill(url)
    log(f"  entered URL: {url}")
    await page.wait_for_timeout(500)
    if not await click_text(page, ["Insert", "Add"]):
        log("ERROR: submit URL failed."); return False
    return await _wait_source(page, debug, timeout_s=150)


async def add_source_file(page, path: Path, debug: bool) -> bool:
    if not await ensure_add_source_dialog(page):
        return False
    # Newer NotebookLM keeps the native input in the dialog DOM.  Setting it
    # directly avoids the animated Material button entirely and is equivalent
    # to selecting a file in the native chooser.
    file_input = page.locator("input[type='file']")
    try:
        if await file_input.count() > 0:
            await file_input.first.set_input_files(str(path))
            log(f"  uploaded file through input: {path.name}")
            return await _wait_source(page, debug, timeout_s=180)
    except Exception as e:  # noqa: BLE001
        log(f"  direct file-input upload failed: {str(e).splitlines()[0][:80]}")
    up = page.locator("button:has-text('Upload files')")
    try:
        async with page.expect_file_chooser(timeout=10_000) as fc:
            try:
                # NotebookLM's upload button can keep its ripple animation alive
                # indefinitely, which makes Playwright's regular click wait for
                # actionability even though the native chooser is available.
                await up.first.click(timeout=6_000)
            except Exception as e:  # noqa: BLE001
                log(f"  upload click stalled ({str(e).splitlines()[0][:50]}); JS click")
                await up.first.evaluate("el => el.click()")
        chooser = await fc.value
        await chooser.set_files(str(path))
        log(f"  uploaded file: {path.name}")
    except Exception as e:  # noqa: BLE001
        log(f"  file chooser failed: {str(e).splitlines()[0]}"); return False
    return await _wait_source(page, debug, timeout_s=180)


async def add_source_discover(page, query: str, debug: bool, max_add: int = 10) -> bool:
    """Use NotebookLM's 'Discover sources' web search to find & add sources."""
    box = page.locator("textarea[aria-label='Discover sources based on the inputted query']")
    if await box.count() == 0:
        log("ERROR: Discover sources box not found."); return False
    await box.first.click()
    await box.first.fill(query)
    log(f"  discover query: {query}")
    await page.wait_for_timeout(500)
    await box.first.press("Enter")
    await shot(page, "nlm_03_discover_sent", debug)
    # 2026-07 Gemini Notebook "Fast Research": results land in a panel with an
    # explicit "Import" button that appears only once research completes. Wait
    # for that button specifically (research can take 1-3 min), then click it.
    log("  waiting for Fast Research to complete (Import button)...")
    deadline = time.time() + 240
    imported = False
    while time.time() < deadline:
        btn = page.get_by_role("button", name=re.compile(r"^Import$", re.I))
        try:
            for i in range(await btn.count()):
                b = btn.nth(i)
                if await b.is_visible():
                    await b.click(timeout=6000)
                    imported = True
                    break
        except Exception:  # noqa: BLE001
            pass
        if imported:
            break
        await page.wait_for_timeout(3000)
    await dismiss_dialogs(page)
    await shot(page, "nlm_03_discover_results", debug)
    if imported:
        log("  discovered sources imported ✓")
        await page.wait_for_timeout(10000)
    else:
        # Fallback: try the older label variants, then don't hard-fail —
        # the primary source (URL/file) is enough to generate artifacts.
        if not await click_text(page, ["Add sources", "Add", "Insert"]):
            log("  WARNING: no Import button for discovered sources; "
                "continuing with primary source only.")
    # Any existing source row (incl. the primary URL/file) means we can proceed.
    if await _wait_source(page, debug, timeout_s=60):
        return True
    return imported


async def _wait_source(page, debug: bool, timeout_s: int = 120) -> bool:
    sel = ("mat-checkbox, [role='checkbox'], .single-source-container, .source-container, "
           "[class*='source-item' i], [data-test-id*='source' i]")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if await page.locator(sel).count() > 0:
                await page.wait_for_timeout(2500)
                await shot(page, "nlm_04_source_added", debug)
                log("  source ingested ✓")
                return True
        except Exception:  # noqa: BLE001
            pass
        await page.wait_for_timeout(1500)
    log("  WARNING: source row not detected within timeout.")
    await shot(page, "nlm_04_source_timeout", True)
    return False


# --------------------------------------------------------------------------- #
# Artifact generation (Customize popover)
# --------------------------------------------------------------------------- #
# Map a few language names to their likely native option labels in NotebookLM.
# The dropdown lists languages by their ENDONYM (Deutsch, not German), so an
# English name alone finds nothing. Non-Latin scripts sort after the Latin ones
# and are far enough down the virtualized list that they aren't in the DOM until
# the panel is scrolled — see _set_language.
LANG_ALIASES = {
    "russian": ["Русский", "Russian"],
    "english": ["English"],
    "spanish": ["Español", "Spanish"],
    "german": ["Deutsch", "German"],
    "french": ["Français", "French"],
    "chinese": ["中文（简体）", "简体中文", "中文", "Chinese (Simplified)", "Chinese"],
    "chinese (simplified)": ["中文（简体）", "简体中文", "中文"],
    "chinese (traditional)": ["中文（繁體）", "繁體中文", "中文"],
    "japanese": ["日本語", "Japanese"],
    "korean": ["한국어", "Korean"],
    "arabic": ["العربية", "Arabic"],
    "hindi": ["हिन्दी", "Hindi"],
    "portuguese": ["português (Brasil)", "Português", "Portuguese"],
    "italian": ["italiano", "Italian"],
    "turkish": ["Türkçe", "Turkish"],
    "vietnamese": ["Tiếng Việt", "Vietnamese"],
    "thai": ["ไทย", "Thai"],
    "indonesian": ["Indonesia", "Bahasa Indonesia", "Indonesian"],
}


async def _set_language(page, language: str, debug: bool = False) -> None:
    """Set the 'Choose language' dropdown inside an open Customize popover."""
    if not language:
        return
    trigger = None
    for sel in ("mat-select", "[role='combobox']", "div.mat-mdc-select-trigger"):
        loc = page.locator(sel)
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                trigger = loc.first; break
        except Exception:  # noqa: BLE001
            continue
    if trigger is None:
        log("  (language dropdown not found; leaving default)"); return
    names = LANG_ALIASES.get(language.lower(), [language])
    # Skip the whole open-select-click dance if the target language is already
    # the current value — the dropdown shows it as the trigger's text.
    try:
        current = (await trigger.inner_text()).strip()
    except Exception:  # noqa: BLE001
        current = ""
    if current and any(current.lower() == n.lower() for n in names):
        log(f"  language already {current}; skipping select")
        return
    try:
        await trigger.click(timeout=3000)
        await page.wait_for_timeout(900)
        if debug:
            try:
                opts = await page.evaluate(
                    "() => Array.from(document.querySelectorAll(\"mat-option, [role='option']\"))"
                    ".map(o => (o.innerText||'').trim()).filter(Boolean).slice(0,40)"
                )
                log(f"  language options: {opts}")
            except Exception:  # noqa: BLE001
                pass
        # The panel is virtualized: only the visible slice exists in the DOM, and
        # non-Latin scripts sort last, so 中文 / Русский / 日本語 are simply absent
        # until scrolled to. Scroll the panel down in steps, retrying the match
        # each time, until it appears or the list stops moving.
        panel = page.locator("div.mat-mdc-select-panel, div[role='listbox']").first
        seen_bottom = 0
        for step in range(40):
            for name in names:
                opt = page.locator(
                    f"mat-option:has-text('{name}'), [role='option']:has-text('{name}')")
                if await opt.count() > 0:
                    await opt.first.scroll_into_view_if_needed(timeout=3000)
                    await opt.first.click(timeout=3000)
                    log(f"  language set to {name}")
                    return
            try:
                pos = await panel.evaluate(
                    "el => { el.scrollTop += el.clientHeight * 0.8; return el.scrollTop; }")
            except Exception:  # noqa: BLE001
                break
            if pos == seen_bottom:      # reached the end, nothing more to load
                break
            seen_bottom = pos
            await page.wait_for_timeout(250)
        log(f"  language '{language}' not in list; leaving default")
        await page.keyboard.press("Escape")
    except Exception as e:  # noqa: BLE001
        log(f"  language set failed: {str(e).splitlines()[0][:50]}")


async def _select_audio_length(page, length: str) -> bool:
    """Pick the Audio Overview length (Short / Default / Long) and CONFIRM it.

    The length control is an Angular Material button-toggle group: each option is
    a `button[role='radio']`, NOT a plain button — so the generic click_text
    (which only scans button/[role=button]/menuitem/option/a) silently missed it
    and left the default 'Default', producing 20-minute audio despite Short being
    requested. Click the radio directly and verify aria-checked flipped."""
    radio = page.locator("button[role='radio']").filter(has_text=length)
    for attempt in range(3):
        if await radio.count() == 0:
            log(f"  length '{length}': radio not found")
            return False
        try:
            await radio.first.click(timeout=4000)
        except Exception:  # noqa: BLE001
            await radio.first.evaluate("el => el.click()")
        await page.wait_for_timeout(600)
        if (await radio.first.get_attribute("aria-checked")) == "true":
            log(f"  audio length set: {length}")
            return True
    log(f"  WARNING: could not confirm audio length '{length}' (may fall back to Default)")
    return False


async def _select_format_tile(page, fmt: str) -> bool:
    """Pick a format tile by its label. Used for Audio Overview
    (Deep Dive / Brief / Critique / Debate) and Video Overview
    (Cinematic / Explainer / Short) — both render the same mat-radio tiles.

    Formats used to be mat-radio tiles whose visible text lived in a
    `span.tile-label`. The current Video Overview dialog renders plain cards,
    so select by the visible label and tolerate its immediate DOM re-render."""
    label = page.locator("span.tile-label").filter(has_text=fmt)
    if await label.count() == 0:
        label = page.get_by_text(fmt, exact=True)
    for attempt in range(3):
        if await label.count() == 0:
            log(f"  format '{fmt}': tile not found")
            return False
        clicked = False
        try:
            await label.first.click(timeout=6_000, force=True)
            clicked = True
        except Exception:  # noqa: BLE001
            # The Video Overview card is sometimes re-rendered between locator
            # resolution and click. Find its current text node in the live DOM
            # and invoke the card's component click handler directly.
            clicked = await page.evaluate(
                """fmt => {
                    const wanted = fmt.trim().toLowerCase();
                    const all = [...document.querySelectorAll('div, button, span')];
                    const leaf = all.find(e =>
                        e.textContent.trim().toLowerCase() === wanted &&
                        ![...e.children].some(c => c.textContent.trim()));
                    const target = leaf && (leaf.closest('[role=radio], [role=button]')
                        || leaf.parentElement || leaf);
                    if (!target) return false;
                    target.click();
                    return true;
                }""",
                fmt,
            )
        if not clicked:
            continue
        await page.wait_for_timeout(600)
        try:
            checked = await label.first.evaluate(
                "el => { let n=el; for(let i=0;i<6&&n;i++){ n=n.parentElement;"
                " if(n && /mat-mdc-radio-checked/.test(n.className||'')) return true; } return false; }")
        except Exception:  # noqa: BLE001
            # Current Video Overview cards re-render immediately on selection.
            # A successful click that detaches the old label is the positive
            # selection signal for that UI.
            checked = True
        if checked:
            log(f"  format set: {fmt}")
            return True
    log(f"  WARNING: could not confirm format '{fmt}'")
    return False


async def generate_artifact(page, kind: str, language: str, instructions: str,
                            fmt: str, length: str, debug: bool) -> bool:
    """kind: 'audio' (Audio Overview) or 'slides' (Slide Deck)."""
    _labels = {"audio": ("Customize Audio Overview", "Audio Overview"),
               "slides": ("Customize Slide Deck", "Slide Deck"),
               "video": ("Customize Video Overview", "Video Overview")}
    label, tile = _labels.get(kind, _labels["slides"])
    btn = page.locator(f"button[aria-label='{label}']")
    if await btn.count() == 0:
        # Gemini Notebook (2026-07 rebrand): Studio artifacts are tiles with
        # aria-label 'Audio Overview' / 'Slide Deck' / 'Video Overview'; clicking
        # the tile opens the customize popover directly.
        btn = page.locator(f"[role='button'][aria-label='{tile}'], button[aria-label='{tile}']")
    if await btn.count() == 0:
        # Adding pasted text can leave the new Notebook UI inside its Note
        # panel. Return to Studio before looking for the visible artifact tile.
        studio = page.get_by_text("Studio", exact=True)
        if await studio.count():
            await studio.first.click()
            await page.wait_for_timeout(600)
        btn = page.get_by_text(tile, exact=True)
    if await btn.count() == 0:
        log(f"ERROR: '{label}' button not found in Studio.");
        await dump_ui(page, f"no {label}")
        return False
    await robust_click(btn.first)
    await page.wait_for_timeout(2000)
    await shot(page, f"nlm_05_{kind}_popover", debug)

    # Language (both popovers expose 'Choose language').
    await _set_language(page, language, debug)
    if kind == "audio" and language:
        chosen = page.locator("mat-select, [role='combobox']")
        visible = (await chosen.first.inner_text()).strip() if await chosen.count() else ""
        names = LANG_ALIASES.get(language.lower(), [language])
        if language.lower() in ("chinese (simplified)", "chinese (traditional)"):
            names = [name for name in names if name != "中文"]
        if not any(visible.lower() == name.lower() for name in names):
            log(f"ERROR: audio language selection not confirmed: {visible!r}")
            return False

    if kind == "audio":
        if fmt:
            if not await _select_format_tile(page, fmt):
                return False
        if length and fmt != "Brief":
            if not await _select_audio_length(page, length):
                return False
        if instructions:
            ta = page.locator("textarea[aria-label*='focus on in this episode' i]")
            if await ta.count() > 0:
                await ta.first.fill(instructions)
                log("  set audio focus instructions")
    elif kind == "video":
        # Video Overview: format tiles are Cinematic / Explainer / Short (a
        # vertical bite-sized clip). The steering box is 'What should the video
        # focus on?' — this is where the storyboard goes. There is no separate
        # language selector; language follows the sources + steering text.
        if fmt:
            await _select_format_tile(page, fmt)   # Cinematic / Explainer / Short
        if instructions:
            ta = page.locator("textarea[aria-label*='focus on' i], textarea[placeholder*='Describe your own' i]")
            if await ta.count() > 0:
                await ta.first.fill(instructions)
                log("  set video focus/storyboard")
    else:  # slides
        if instructions:
            ta = page.locator("textarea[aria-label*='Describe the slide deck' i]")
            if await ta.count() > 0:
                await ta.first.fill(instructions)
                log("  set slide-deck description")

    await page.wait_for_timeout(500)
    await shot(page, f"nlm_05_{kind}_ready", debug)
    # Click Generate (the popover's primary button).
    gen = page.get_by_text("Generate now", exact=True)
    if await gen.count() == 0:
        gen = page.locator("button:has-text('Generate')")
    if await gen.count() == 0:
        log("ERROR: Generate button not found in popover.");
        await dump_ui(page, f"{kind} popover no-generate")
        return False
    await robust_click(gen.last)
    log(f"  {kind}: Generate clicked — generation started (a few minutes)...")
    await page.wait_for_timeout(3000)
    await dismiss_dialogs(page)
    await shot(page, f"nlm_06_{kind}_generating", debug)
    return True


# --------------------------------------------------------------------------- #
# Wait for ready + download
# --------------------------------------------------------------------------- #
JS_MEDIA = r"""
() => {
  const out=[]; const seen=new Set();
  function walk(root){
    let els; try{els=root.querySelectorAll('audio, source, video')}catch(e){els=[]}
    for(const el of els){
      if(seen.has(el))continue; seen.add(el);
      const src = el.currentSrc || el.src || '';
      if(src) out.push(src);
    }
    let all; try{all=root.querySelectorAll('*')}catch(e){all=[]}
    for(const el of all){ if(el.shadowRoot) walk(el.shadowRoot); }
  }
  walk(document);
  return out;
}
"""


async def wait_artifact_ready(page, kind: str, timeout_s: int, debug: bool,
                              baseline_artifact_count: Optional[int] = None) -> bool:
    """Wait until the artifact card reports ready (a Play / Download / More control
    appears, or 'Generating...' text disappears)."""
    label_word = {"audio": "Audio Overview", "video": "Video Overview"}.get(kind, "Slide Deck")
    deadline = time.time() + timeout_s
    last = 0.0
    start = time.time()
    while time.time() < deadline:
        # A ready AUDIO or VIDEO card exposes a Play control (independent of other
        # cards still generating). A ready SLIDE deck no longer shows its
        # "Generating Slide Deck" placeholder and exposes an artifact More/open
        # control.
        if kind in ("audio", "video"):
            cards = page.locator("artifact-library-item")
            card_count = await cards.count()
            # Studio tiles are also implemented as artifact-library-item in the
            # current NotebookLM UI. A genuine playable artifact is the one that
            # exposes a Play control; counting a tile alone falsely marks a new
            # request as ready after a few seconds.
            has_playable_media = bool(await _play_button_rows(page))
            try:
                body = (await page.evaluate("() => document.body.innerText || ''")).lower()
            except Exception:  # noqa: BLE001
                body = ""
            generating = f"generating {'short ' if kind == 'video' else ''}{label_word}".lower()
            if baseline_artifact_count is not None:
                ready = card_count > baseline_artifact_count and generating not in body and has_playable_media
            else:
                ready = generating not in body and has_playable_media and await _artifact_card(page, kind) is not None
        else:
            try:
                body = (await page.evaluate("() => document.body.innerText || ''")).lower()
            except Exception:  # noqa: BLE001
                body = ""
            ready = ("generating slide deck" not in body) and (await _artifact_more_button(page, "slides") is not None)
        if ready and (time.time() - start) > 8:
            log(f"  {kind} appears ready")
            await shot(page, f"nlm_07_{kind}_ready", debug)
            return True
        now = time.time()
        if now - last > 20:
            log(f"  ...waiting for {kind} ({int(now - start)}s)")
            last = now
            if debug and int(now - start) % 60 < 2:
                await shot(page, f"nlm_wait_{kind}_{int(now-start)}s", True)
            await dismiss_dialogs(page)
        await page.wait_for_timeout(3000)
    log(f"  {kind} not confirmed ready within timeout.")
    await dump_ui(page, f"{kind} wait timeout")
    await shot(page, f"nlm_07_{kind}_timeout", True)
    return False


JS_FETCH_B64 = r"""
async (src) => {
  const r = await fetch(src);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  const b = await r.blob(); const buf = await b.arrayBuffer();
  const bytes = new Uint8Array(buf); let bin=''; const ch=0x8000;
  for (let i=0;i<bytes.length;i+=ch) bin += String.fromCharCode.apply(null, bytes.subarray(i,i+ch));
  return { b64: btoa(bin), type: b.type||'', size: bytes.length };
}
"""


def _ext(kind: str, ctype: str, src: str) -> str:
    ct = (ctype or "").lower(); s = (src or "").lower()
    if kind == "audio":
        if "wav" in ct or ".wav" in s: return "wav"
        return "mp3"
    if kind == "video":
        if "webm" in ct or ".webm" in s: return "webm"
        return "mp4"
    # slides
    if "pdf" in ct or ".pdf" in s: return "pdf"
    if "presentation" in ct or ".pptx" in s: return "pptx"
    return "pdf"


async def _play_button_rows(page) -> list:
    """Y-centres of all visible Play buttons (each marks an *audio* artifact row)."""
    ys = []
    play = page.locator(PLAY_SEL)
    for i in range(await play.count()):
        try:
            if not await play.nth(i).is_visible():
                continue
            box = await play.nth(i).bounding_box()
            if box:
                ys.append(box["y"] + box["height"] / 2)
        except Exception:  # noqa: BLE001
            continue
    return ys


# The audio play control's aria-label varies across NotebookLM UI revisions
# ("Play" on the Studio card, "Play audio" on the expanded player).
PLAY_SEL = "button[aria-label='Play'], button[aria-label='Play audio']"


async def _artifact_card(page, kind: str):
    """Return the newest Studio artifact card for *kind*.

    NotebookLM does not expose a stable aria-label on generated cards. Its card
    text does expose stable material-icon tokens: ``audio_magic_eraser`` for
    audio and ``tablet`` for slide decks. Video cards are the remaining playable
    media cards. Generated artifacts are newest-first.
    """
    cards = page.locator("artifact-library-item")
    for i in range(await cards.count()):
        card = cards.nth(i)
        try:
            if not await card.is_visible():
                continue
            text = (await card.inner_text()).lower()
            is_audio = "audio_magic_eraser" in text
            is_slides = "tablet" in text
            if ((kind == "audio" and is_audio) or
                    (kind == "slides" and is_slides) or
                    (kind == "video" and not is_audio and not is_slides)):
                return card
        except Exception:  # noqa: BLE001
            continue
    return None


async def _artifact_more_button(page, kind: str):
    """Return the More(⋮) button of the wanted *artifact card* in the Studio panel.

    Audio: the More right after a Play control. Slides/other: a Studio-side More
    that is NOT on the same row as ANY Play button (every audio card has its own
    Play, so excluding all Play rows leaves the non-audio artifacts)."""
    card = await _artifact_card(page, kind)
    if card is not None:
        more = card.locator("button[aria-label='More'], button[aria-label*='more options' i]")
        for i in range(await more.count()):
            try:
                if await more.nth(i).is_visible():
                    return more.nth(i)
            except Exception:  # noqa: BLE001
                continue

    if kind in ("audio", "video"):
        # The expanded audio player exposes its own overflow button whose
        # aria-label is "See more options for audio player" (not "More"). The
        # video card, like audio, carries a Play control, so anchor the More
        # button to the Play row the same way.
        for lbl in ("See more options for audio player",
                    "More options for Audio Overview",
                    "More options for Video Overview"):
            m = page.locator(f"button[aria-label='{lbl}']")
            try:
                visible = []
                for i in range(await m.count()):
                    if await m.nth(i).is_visible():
                        box = await m.nth(i).bounding_box()
                        if box:
                            visible.append((box["y"], m.nth(i)))
                if visible:
                    return max(visible, key=lambda item: item[0])[1]
            except Exception:  # noqa: BLE001
                continue
        # Generic aria-label='More' also exists on source cards. Match it to a
        # Play control on the same Studio artifact row, then take the newest
        # (bottom-most) artifact rather than the first old ready card.
        play_ys = await _play_button_rows(page)
        mores = page.locator("button[aria-label='More']")
        cands = []
        for i in range(await mores.count()):
            button = mores.nth(i)
            try:
                if not await button.is_visible():
                    continue
                box = await button.bounding_box()
                if not box or box["x"] < 900:
                    continue
                y = box["y"] + box["height"] / 2
                if any(abs(y - play_y) < 28 for play_y in play_ys):
                    cands.append((y, button))
            except Exception:  # noqa: BLE001
                continue
        return max(cands, key=lambda item: item[0])[1] if cands else None

    play_ys = await _play_button_rows(page)
    mores = page.locator("button[aria-label='More']")
    cands = []
    for i in range(await mores.count()):
        b = mores.nth(i)
        try:
            if not await b.is_visible():
                continue
            box = await b.bounding_box()
            if not box or box["x"] < 1150:   # Studio panel only (right side)
                continue
            my = box["y"] + box["height"] / 2
            if any(abs(my - py) < 28 for py in play_ys):
                continue  # same row as a Play -> it's an audio card, skip
            cands.append((box["y"], b))
        except Exception:  # noqa: BLE001
            continue
    cands.sort(key=lambda t: t[0])  # top-most non-audio Studio artifact (the slide deck)
    return cands[0][1] if cands else None


MIN_BYTES = 20_000  # anything smaller is a failed/empty download


async def _grab_download(page, dl, kind: str):
    """Materialize a Playwright download reliably. Prefer fetching its URL with
    context.request (avoids Camoufox's flaky browser 'could not be saved' temp
    write); fall back to save_as with a size check. Returns (bytes, ext) or (None, ext)."""
    suggested = dl.suggested_filename or ""
    ext = suggested.rsplit(".", 1)[-1] if "." in suggested else _ext(kind, "", suggested)
    allowed = {
        "audio": {"m4a", "mp3", "wav", "aac", "ogg"},
        "video": {"mp4", "webm", "mov"},
        "slides": {"pdf", "pptx"},
    }
    if ext.lower() not in allowed.get(kind, {ext.lower()}):
        log(f"  rejected {suggested or 'download'}: .{ext} is not {kind}")
        return None, ext
    url = dl.url or ""
    if url.startswith("http"):
        try:
            resp = await page.context.request.get(url, timeout=120_000)
            if resp.ok:
                body = await resp.body()
                if len(body) > MIN_BYTES:
                    return body, (ext or _ext(kind, resp.headers.get("content-type", ""), url))
        except Exception:  # noqa: BLE001
            pass
    try:
        tmp = OUTPUT_DIR / f".tmp_{int(time.time()*1000)}"
        await dl.save_as(str(tmp))
        if tmp.exists() and tmp.stat().st_size > MIN_BYTES:
            data = tmp.read_bytes()
            tmp.unlink()
            return data, ext
        if tmp.exists():
            tmp.unlink()
    except Exception:  # noqa: BLE001
        pass
    return None, ext


async def _download_via_media_src(page, stamp: str, kind: str = "audio") -> Optional[Path]:
    """Audio/video: click Play to instantiate the <audio>/<video> element, then
    fetch its src directly (context.request for http, in-page fetch for blob:).
    No browser download, so the Camoufox 'could not be saved' temp dialog never
    appears. JS_MEDIA scans audio, source AND video elements."""
    try:
        play = page.locator(PLAY_SEL)
        if await play.count() > 0:
            await play.first.click(timeout=4000)
            await page.wait_for_timeout(3000)
    except Exception:  # noqa: BLE001
        pass
    try:
        srcs = await page.evaluate(JS_MEDIA)
    except Exception:  # noqa: BLE001
        srcs = []
    for src in srcs:
        try:
            if src.startswith("http"):
                resp = await page.context.request.get(src, timeout=180_000)
                if resp.ok:
                    body = await resp.body()
                    if len(body) > MIN_BYTES:
                        out = OUTPUT_DIR / f"notebooklm_{kind}_{stamp}.{_ext(kind, resp.headers.get('content-type',''), src)}"
                        out.write_bytes(body)
                        log(f"  saved {out.name} via <{kind}> http src ({len(body):,} bytes)")
                        return out
            elif src.startswith("blob:"):
                res = await page.evaluate(JS_FETCH_B64, src)
                if res.get("size", 0) > MIN_BYTES:
                    out = OUTPUT_DIR / f"notebooklm_{kind}_{stamp}.{_ext(kind, res.get('type',''), src)}"
                    out.write_bytes(base64.b64decode(res["b64"]))
                    log(f"  saved {out.name} via <{kind}> blob ({res['size']:,} bytes)")
                    return out
        except Exception:  # noqa: BLE001
            pass
    return None


async def _download_via_more_menu(page, kind: str, stamp: str, debug: bool) -> Optional[Path]:
    """Open the artifact card's More(⋮) menu and pick a Download item, fetching the
    bytes via download.url/context.request (size-checked)."""
    more = await _artifact_more_button(page, kind)
    if more is None:
        return None
    try:
        async with page.expect_download(timeout=45_000) as dl_info:
            if not await robust_click(more):
                raise RuntimeError("More(⋮) button not clickable")
            await page.wait_for_timeout(1000)
            if debug:
                await dump_ui(page, f"{kind} more-menu")
            if kind == "slides":
                items = ["Download PDF", "Download PowerPoint", "Download"]
            elif kind == "video":
                items = ["Download video", "Download .mp4", "Download mp4", "Download"]
            else:
                items = ["Download audio", "Download .m4a", "Download m4a", "Download"]
            if not await click_text(page, items):
                raise RuntimeError("no Download item in More menu")
            await page.wait_for_timeout(600)
        dl = await dl_info.value
        data, ext = await _grab_download(page, dl, kind)
        if data:
            out = OUTPUT_DIR / f"notebooklm_{kind}_{stamp}.{ext}"
            out.write_bytes(data)
            log(f"  saved {out.name} via card More->Download ({len(data):,} bytes)")
            return out
        log("  More->Download produced no usable bytes.")
    except Exception as e:  # noqa: BLE001
        log(f"  More->Download failed: {str(e).splitlines()[0][:70]}")
    try:
        await page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001
        pass
    return None


# --------------------------------------------------------------------------- #
# Video post-processing: strip the trailing "Google NotebookLM" outro
# --------------------------------------------------------------------------- #
OUTRO_SCAN_S = 9.0        # how far back from the end to sample
OUTRO_STEP_S = 0.2        # sampling resolution
OUTRO_BASELINE_FROM_S = 4.5  # frames older than this are assumed to be content
OUTRO_MARGIN_DB = 2.5     # how far above the content baseline counts as outro/fade
OUTRO_MAX_S = 5.0         # refuse to trim more than this (guards against false hits)
OUTRO_TYPICAL_S = 2.1     # measured outro length, very consistent across videos
OUTRO_STATIC_PSNR = 35.0  # frame 0.7s from the end this close to the final one = static card


def _ffprobe_duration(path: Path) -> Optional[float]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60)
        return float(out.stdout.strip())
    except Exception:  # noqa: BLE001
        return None


def _extract_frame(video: Path, t: float, dest: Path) -> bool:
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video),
             "-frames:v", "1", str(dest), "-y"],
            capture_output=True, timeout=60)
        return r.returncode == 0 and dest.is_file()
    except Exception:  # noqa: BLE001
        return False


def _frame_psnr(a: Path, b: Path) -> Optional[float]:
    """PSNR between two stills; higher = more similar (inf -> 100)."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "info", "-i", str(a), "-i", str(b),
             "-lavfi", "psnr", "-f", "null", "-"],
            capture_output=True, text=True, timeout=60)
        m = re.search(r"average:([\d.]+|inf)", r.stderr)
        if not m:
            return None
        return 100.0 if m.group(1) == "inf" else float(m.group(1))
    except Exception:  # noqa: BLE001
        return None


def trim_video_outro(path: Path) -> Path:
    """Cut the trailing 'Google NotebookLM' branded outro off a Video Overview.

    Every generated video ends with a fade into a static Google NotebookLM
    card (~2.2s). In a Short that is dead air at the very moment retention
    matters, so cut it off.

    Detection, rather than a hardcoded 2.1s, so it survives NotebookLM changing
    the outro: take the final frame as a reference (it is always pure outro) and
    walk backwards comparing each sampled frame to it by PSNR. How similar the
    content is to the outro varies per video (a dark deck scores ~5 dB, a light
    paper-styled one ~21 dB), so the cutoff is derived per video from a baseline
    of known-content frames rather than being a fixed number.

    Returns the path (trimmed in place); on any failure the original is kept.

    NOT idempotent: run it once, on a freshly downloaded file. A video whose
    final slide is itself static can look like it still has an outro, so a
    second pass may cut real footage. The pipeline calls this exactly once.
    """
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        log("  outro trim skipped: ffmpeg/ffprobe not found")
        return path
    dur = _ffprobe_duration(path)
    if not dur or dur < 8:
        return path

    samples = []  # (t, psnr), newest first
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        ref = tmp / "ref.png"
        if not _extract_frame(path, dur - 0.15, ref):
            return path
        # Bail out unless the tail actually IS the static branded card. Without
        # this the detector happily invents a boundary inside ordinary content —
        # re-running on an already-trimmed video would chop off real footage.
        near = tmp / "near.png"
        if _extract_frame(path, dur - 0.7, near):
            tail = _frame_psnr(near, ref)
            if tail is not None and tail < OUTRO_STATIC_PSNR:
                log(f"  no static outro card at the end ({tail:.1f} dB); keeping full video")
                return path
        t = dur - 0.4
        while t > dur - OUTRO_SCAN_S and t > 0:
            cur = tmp / "cur.png"
            if _extract_frame(path, t, cur):
                p = _frame_psnr(cur, ref)
                if p is not None:
                    samples.append((t, p))
            t -= OUTRO_STEP_S

    # How similar content is to the outro varies hugely per video (a dark deck
    # scores ~5 dB, a light paper-styled one ~21 dB), so an absolute cutoff
    # misfires. Take frames older than OUTRO_BASELINE_FROM_S as known content,
    # use their median as the baseline, and treat anything meaningfully above it
    # as outro or fade. Walking backwards, the first frame back at baseline is
    # the last real content frame.
    # Don't use "largest PSNR drop" either — the biggest jump sits inside the
    # outro itself (identical final frames score inf vs ~45 dB just before).
    base_vals = sorted(p for t, p in samples if t <= dur - OUTRO_BASELINE_FROM_S)
    if len(base_vals) < 3:
        log("  outro trim skipped: not enough frames to establish a baseline")
        return path
    baseline = base_vals[len(base_vals) // 2]
    threshold = baseline + OUTRO_MARGIN_DB

    cut_at, last_psnr = None, None
    for i, (t, p) in enumerate(samples):
        if p <= threshold:
            prev_t = samples[i - 1][0] if i else dur
            cut_at, last_psnr = (t + prev_t) / 2, p
            break
    if cut_at is None:
        log("  outro boundary not found (no content-like frame in scan window); "
            "keeping full video")
        return path
    if dur - cut_at < 0.4:
        log("  outro candidate too close to the end; keeping full video")
        return path
    if dur - cut_at > OUTRO_MAX_S:
        # No clean step was found — happens when the closing slide is itself pale
        # and near-empty, so content scores almost as high as the outro and the
        # PSNR curve slopes instead of stepping. The outro length is very stable
        # (2.07-2.09s measured across generated videos), so fall back to it, but
        # only after confirming the tail really is the static branded card:
        # a frame 0.7s from the end must be nearly identical to the final frame.
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ref, near = tmp / "r.png", tmp / "n.png"
            ok = (_extract_frame(path, dur - 0.15, ref)
                  and _extract_frame(path, dur - 0.7, near))
            tail_psnr = _frame_psnr(near, ref) if ok else None
        if tail_psnr is not None and tail_psnr >= OUTRO_STATIC_PSNR:
            cut_at = dur - OUTRO_TYPICAL_S
            log(f"  no clean boundary (candidate {dur - cut_at:.1f}s out); tail is static "
                f"({tail_psnr:.1f} dB) so trimming the typical {OUTRO_TYPICAL_S}s")
        else:
            log(f"  outro candidate at {dur - cut_at:.1f}s from end looks too long "
                f"and the tail isn't static; keeping full video")
            return path

    out = path.with_name(path.stem + "_trimmed" + path.suffix)
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-t", f"{cut_at:.2f}",
             "-c", "copy", "-movflags", "+faststart", str(out), "-y"],
            capture_output=True, timeout=300)
        if r.returncode != 0 or not out.is_file() or out.stat().st_size < MIN_BYTES:
            log("  outro trim failed; keeping full video")
            out.unlink(missing_ok=True)
            return path
        out.replace(path)
        log(f"  trimmed NotebookLM outro: {dur:.1f}s -> {cut_at:.1f}s "
            f"(-{dur - cut_at:.1f}s; content baseline {baseline:.1f} dB, "
            f"last content frame {last_psnr:.1f} dB)")
        return path
    except Exception as e:  # noqa: BLE001
        log(f"  outro trim error: {str(e).splitlines()[0][:60]}")
        out.unlink(missing_ok=True)
        return path


async def download_artifact(page, kind: str, debug: bool) -> Optional[Path]:
    """Download the artifact. Audio: prefer the <audio> src (download-free, avoids
    the Camoufox temp-save dialog); slides: the card More -> 'Download PDF'."""
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")

    if kind in ("audio", "video"):
        # A freshly-finished Video Overview reports ready before its card is
        # actually usable: the <video> element has no src yet and the More menu
        # has no Download item, so both paths fail. Re-running the script with
        # --download-only always worked, which means it just needs time and a
        # reload — so do that inline instead of losing the generation.
        attempts = 3 if kind == "video" else 1
        for attempt in range(attempts):
            # Video cards do not share the audio player's reliable media-src
            # semantics. Use the kind-scoped card menu first so a neighboring
            # Audio Overview can never be downloaded as ``video``.
            p = await _download_via_more_menu(page, kind, stamp, debug)
            if p:
                return p
            if kind == "audio":
                p = await _download_via_media_src(page, stamp, kind)
                if p:
                    return p
            if attempt < attempts - 1:
                log(f"  {kind} not downloadable yet; waiting and reloading "
                    f"(attempt {attempt + 1}/{attempts})")
                await page.wait_for_timeout(20_000)
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60_000)
                    await page.wait_for_timeout(8000)
                    await dismiss_dialogs(page)
                except Exception:  # noqa: BLE001
                    pass
    else:
        # Downloading audio first opens/expands the audio player, whose card then
        # gets mistaken for the slide card's More menu (slides download grabs the
        # audio file). Close the player first so the layout resets.
        for lbl in ("Close audio player", "Close"):
            try:
                c = page.locator(f"button[aria-label='{lbl}']")
                if await c.count() > 0 and await c.first.is_visible():
                    await c.first.click(timeout=2500)
                    await page.wait_for_timeout(800)
                    break
            except Exception:  # noqa: BLE001
                continue
        p = await _download_via_more_menu(page, "slides", stamp, debug)
        if p:
            return p

    log(f"  could not download {kind} automatically.")
    await dump_ui(page, f"{kind} download failed")
    await shot(page, f"nlm_08_{kind}_download_failed", True)
    return None


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
async def run(args) -> int:
    _, cookies = load_cookies(args.profile)

    artifacts = []
    if args.audio:
        artifacts.append("audio")
    if args.slides:
        artifacts.append("slides")
    if getattr(args, "video", False):
        artifacts.append("video")
    if not artifacts:
        # --download-only with no explicit kind: grab whatever the notebook has.
        artifacts = ["audio", "slides", "video"] if args.download_only else ["audio"]

    async with make_camoufox(not args.headed) as context:
        page = await prepare_persistent_page(context, cookies)
        # Auto-dismiss any native dialog (e.g. a download-save error popup) so it
        # can't block the page.
        page.on("dialog", lambda d: asyncio.create_task(d.accept()))

        if args.notebook:
            await goto_retry(page, args.notebook)
            await page.wait_for_timeout(6000)
            await shot(page, "nlm_01_notebook", args.debug)
            log(f"  opened existing notebook: {page.url}")
        else:
            if not await open_home(page, args.debug):
                if args.keep_open:
                    await hold(page)
                return 3
            if not await create_notebook(page, args.debug):
                if args.keep_open:
                    await hold(page)
                return 4
            await dismiss_dialogs(page)

            # Sources.
            ok_any = False
            if args.source_text:
                ok_any |= await add_source_text(page, args.source_text, args.debug)
            for url in args.source_url or []:
                ok_any |= await add_source_url(page, url, args.debug)
            for f in args.source_file or []:
                p = Path(f).expanduser()
                if not p.is_file():
                    log(f"  --source-file not found: {p}"); continue
                if p.suffix.lower() in (".txt", ".md", ".markdown", ".csv"):
                    ok_any |= await add_source_text(page, p.read_text(encoding="utf-8", errors="replace"), args.debug)
                else:
                    ok_any |= await add_source_file(page, p, args.debug)
            if args.discover:
                ok_any |= await add_source_discover(page, args.discover, args.debug)
            if not args.source_text and not args.source_url and not args.source_file and not args.discover:
                ok_any |= await add_source_text(page, SAMPLE_TEXT, args.debug)  # default sample
            if not ok_any:
                log("ERROR: no source was added.")
                if args.keep_open:
                    await hold(page)
                return 5
            await dismiss_dialogs(page)

        # Generate artifacts (skip if download-only). Remember how many ready
        # media cards existed first, so an older Play button cannot satisfy the
        # wait for the new generation.
        baseline_artifact_counts = {}
        if not args.download_only:
            for kind in artifacts:
                if kind in ("audio", "video"):
                    baseline_artifact_counts[kind] = await page.locator(
                        "artifact-library-item").count()
                if kind == "audio":
                    instr, fmt = args.instructions, args.audio_format
                elif kind == "video":
                    instr = args.video_prompt or args.instructions
                    fmt = args.video_format
                else:  # slides
                    instr, fmt = (args.slides_prompt or args.instructions), args.audio_format
                if not await generate_artifact(page, kind, args.language, instr,
                                               fmt, args.audio_length, args.debug):
                    log(f"  {kind}: generation could not be started.")

        # Wait + download each.
        saved = []
        for kind in artifacts:
            baseline = baseline_artifact_counts.get(kind)
            if await wait_artifact_ready(page, kind, args.timeout, args.debug,
                                         baseline):
                p = await download_artifact(page, kind, args.debug)
                if p:
                    if kind == "video" and not args.keep_outro:
                        p = trim_video_outro(p)
                    saved.append(p)

        if saved:
            log(f"Done. Saved: {', '.join(str(p) for p in saved)}")
        else:
            log("No artifacts downloaded. See debug/nlm_*.png.")

        checks_ok = run_slide_checks(saved, args)

        await shot(page, "nlm_09_final", args.debug)
        if args.keep_open:
            await hold(page)
        if not saved:
            return 8
        return 0 if checks_ok else 9


# Cyrillic letters that exist in Ukrainian but NOT in Russian. NotebookLM
# occasionally slips one of these into a "Russian" slide deck.
_UA_ONLY = "іїєґ"
_UA_ONLY += _UA_ONLY.upper()


# Cyrillic letters whose glyphs are near-identical to Latin ones (OCR of Latin
# text frequently yields these when rus/ukr models are loaded).
_LATIN_TWINS = set("аеорсухкіїєтгпнимвдзбАЕОРСУХКІЇЄТГПНИМВДЗБ")


def _latin_misread(part):
    """True if `part` is likely an OCR mis-read of a Latin word: nearly every
    Cyrillic letter in it has a Latin glyph twin (Ргодисіїоп <- Production)."""
    letters = [c for c in part if c.isalpha()]
    if len(letters) < 3:
        return False
    cyr = [c for c in letters if "Ѐ" <= c <= "ӿ"]
    if not cyr:
        return False
    twins = [c for c in cyr if c in _LATIN_TWINS]
    return len(twins) >= 0.85 * len(cyr)


def check_ukrainian_in_pdf(pdf_path):
    """Scan a slide-deck PDF for Ukrainian-only Cyrillic characters. NotebookLM
    slides carry no text layer (they are rendered images), so this OCRs each page
    with tesseract (rus+ukr) and scans the result. Returns the list of offending
    words (empty if clean). Requires `pdftoppm` + `tesseract` with rus & ukr."""
    import subprocess, tempfile, glob, os
    bad = []
    with tempfile.TemporaryDirectory() as td:
        try:
            subprocess.run(["pdftoppm", "-png", "-r", "200", str(pdf_path),
                            os.path.join(td, "pg")], check=True, capture_output=True)
        except Exception as e:  # noqa: BLE001
            log(f"  (Ukrainian check skipped — pdftoppm failed: {e})")
            return []
        for img in sorted(glob.glob(os.path.join(td, "pg*.png"))):
            try:
                # eng too, so Latin text (INPUT, ACTION, PPO) stays Latin instead
                # of being mis-read as Cyrillic look-alikes.
                out = subprocess.run(
                    ["tesseract", img, "-", "-l", "eng+rus+ukr"],
                    capture_output=True, text=True, check=True).stdout
            except Exception:  # noqa: BLE001
                continue
            for raw in out.split():
                word = raw.strip(".,:;()[]{}«»\"'—-–")
                if not any(ch in _UA_ONLY for ch in word):
                    continue
                cyr = [c for c in word if "Ѐ" <= c <= "ӿ"]
                # A genuine Russian/Ukrainian word: mostly Cyrillic, has a
                # lowercase letter (skip ALL-CAPS headers, which OCR mangles).
                # The per-slide "NotebookLM" watermark OCRs as Cyrillic garbage
                # like "Моїероок"/"ріероок" — not real Ukrainian text.
                if "ероок" in word.lower() or "оок" in word.lower()[-4:]:
                    continue
                # Latin words on slides (Production, limit, market...) OCR as
                # Cyrillic look-alikes with і/ї. If a hyphen-part containing the
                # Ukrainian letter is almost fully mappable to Latin glyph
                # twins, it is a mis-read Latin word, not Ukrainian text.
                if any(_latin_misread(part) for part in word.split("-")
                       if any(ch in _UA_ONLY for ch in part)):
                    log(f"  (RU slide check: skipping likely Latin mis-read: {word})")
                    continue
                if (len(word) >= 4 and len(cyr) >= 3
                        and len(cyr) >= 0.6 * len(word)
                        and any(c.islower() for c in cyr)):
                    bad.append(word)
    return sorted({w for w in bad if w})


def check_qr_in_pdf(pdf_path):
    """Render each PDF page and detect QR codes. Returns the list of 1-based page
    numbers that contain a QR code (empty if none). NotebookLM invents fake/
    decorative QR codes (usually on the last slide) — those decks are unusable.
    Requires `pdftoppm` (poppler) and cv2."""
    import subprocess, tempfile, glob, os, re
    try:
        import cv2
    except Exception:  # noqa: BLE001
        log("  (QR check skipped — cv2 not available)")
        return []
    pages = []
    with tempfile.TemporaryDirectory() as td:
        try:
            subprocess.run(["pdftoppm", "-png", "-r", "150", str(pdf_path),
                            os.path.join(td, "pg")], check=True,
                           capture_output=True)
        except Exception as e:  # noqa: BLE001
            log(f"  (QR check skipped — pdftoppm failed: {e})")
            return []
        det = cv2.QRCodeDetector()
        for img_path in sorted(glob.glob(os.path.join(td, "pg*.png"))):
            img = cv2.imread(img_path)
            if img is None:
                continue
            # Require an actual DECODE (non-empty payload), not just a detected
            # finder pattern — dense diagrams/grids trip the loose detector.
            try:
                ok, decoded, _, _ = det.detectAndDecodeMulti(img)
                ok = bool(ok) and any((d or "").strip() for d in decoded)
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                m = re.search(r"pg[-_]?(\d+)", os.path.basename(img_path))
                pages.append(int(m.group(1)) if m else len(pages) + 1)
    return sorted(set(pages))


def run_slide_checks(saved, args):
    """Run the optional slide-deck quality checks on any downloaded PDF. Returns
    True if all enabled checks passed (or none enabled), False if a check found a
    problem — the deck should be regenerated."""
    ok = True
    for p in saved:
        if str(p).lower().endswith(".pdf"):
            if args.check_ru_slides:
                bad = check_ukrainian_in_pdf(p)
                if bad:
                    ok = False
                    log(f"  SLIDE CHECK FAILED [Ukrainian]: {p.name} contains "
                        f"Ukrainian-only letters in: {', '.join(bad[:12])}")
                else:
                    log(f"  slide check [Ukrainian] OK: {p.name}")
            if args.check_qr:
                qr = check_qr_in_pdf(p)
                if qr:
                    ok = False
                    log(f"  SLIDE CHECK FAILED [QR]: {p.name} has QR code(s) on "
                        f"page(s) {qr} — regenerate (fake decorative QR)")
                else:
                    log(f"  slide check [QR] OK: {p.name}")
    return ok


def parse_args(argv=None):
    default_title = f"Auto NB {time.strftime('%Y-%m-%d %H:%M')}"
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--profile", default="default-release")
    p.add_argument("--notebook", default="", help="Operate on an existing notebook URL (skip create/source)")
    p.add_argument("--title", default=default_title)
    p.add_argument("--source-text", default="")
    p.add_argument("--source-url", action="append", help="Website/YouTube URL (repeatable)")
    p.add_argument("--source-file", action="append", help="File path to add as a source (repeatable)")
    p.add_argument("--discover", default="", help="Web-search query for NotebookLM to find & add sources")
    p.add_argument("--language", default="", help="Output language for artifacts, e.g. 'Russian'")
    p.add_argument("--audio", action="store_true", help="Generate an Audio Overview")
    p.add_argument("--slides", action="store_true", help="Generate a Slide Deck")
    p.add_argument("--video", action="store_true", help="Generate a Video Overview")
    p.add_argument("--instructions", default="", help="Focus/steering prompt for the Audio Overview")
    p.add_argument("--slides-prompt", default="", help="Description prompt for the Slide Deck")
    p.add_argument("--video-prompt", default="",
                   help="'What should the video focus on?' steering prompt for the "
                        "Video Overview — put the storyboard here")
    p.add_argument("--video-format", default="Short",
                   help="Video Overview format: Cinematic | Explainer | Short (default Short)")
    p.add_argument("--keep-outro", action="store_true",
                   help="Keep the trailing 'Google NotebookLM' outro on Video "
                        "Overviews (it is detected and cut off by default)")
    p.add_argument("--audio-format", default="", help="Deep Dive | Brief | Critique | Debate")
    p.add_argument("--audio-length", default="", help="Short | Default | Long")
    p.add_argument("--download-only", action="store_true", help="Skip generation; just download ready artifacts")
    p.add_argument("--timeout", type=int, default=600, help="Max seconds to wait per artifact (default 600)")
    p.add_argument("--headed", action="store_true",
        help="Visible browser window. Only when the user must act in it (login, captcha). Default: headless")
    p.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)  # no-op, kept for old callers
    p.add_argument("--keep-open", action="store_true")
    p.add_argument("--debug", action="store_true")
    p.add_argument("--check-ru-slides", action="store_true",
                   help="Scan the slide-deck PDF for Ukrainian-only letters "
                        "(NotebookLM sometimes slips them into Russian decks); "
                        "exit 9 if found")
    p.add_argument("--check-qr", action="store_true",
                   help="Detect QR codes in the slide-deck PDF (NotebookLM "
                        "invents fake decorative ones); exit 9 if found")
    return p.parse_args(argv)


def main() -> int:
    try:
        return asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
