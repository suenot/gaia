#!/usr/bin/env python3
"""
Text to speech in the Google AI Studio web UI (aistudio.google.com/generate-speech)
through GAIA's logged-in Camoufox session. No API key: the Playground runs on the
account's own Google AI plan.

Flow: open the speech Playground, "Create new dialog", pick the voice in Speaker
settings (search box, 2,000+ voices incl. the 30 prebuilt ones such as Charon),
optionally set a custom style, paste the text, Run, wait until generation ends
(the Stop button goes away), then save the WAV through the player's Download
button.

Usage
-----
    python3 aistudio_ui_tts.py --text-file /abs/script.txt --voice Charon \
        --style "Calm, confident narrator" --out-dir /abs/out --name vo

Exit codes: 0 saved, 2 bad arguments, 3 not signed in to Google,
5 no audio produced, 6 AI Studio terms not accepted yet (rerun with
--accept-terms), 50 a control was not found (the UI changed; see ./debug).

Note: driving a Google web UI with an automated browser may breach Google's
Terms; the account can be rate-limited or suspended. The API route
(aistudio_speech.py, needs GEMINI_API_KEY) is the documented one.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from pathlib import Path
from typing import List, Optional

from gemini_common import load_cookies, log, make_camoufox, prepare_persistent_page, shot, hold

URL = "https://aistudio.google.com/generate-speech"

LIMIT = re.compile(r"quota|rate.?limit|limit (reached|exceeded)|reached your|too many requests", re.I)


class UIChanged(Exception):
    pass


class NoAudio(Exception):
    pass


async def click(locator, what: str, timeout_ms: int = 15_000) -> None:
    try:
        await locator.first.click(timeout=timeout_ms)
    except Exception as exc:  # noqa: BLE001
        raise UIChanged(f"{what}: {exc}") from exc


async def pick_voice(page, voice: str, debug: bool) -> None:
    await click(page.locator("button", has_text=re.compile(r"^\s*Speaker 1")), "speaker button")
    await page.wait_for_timeout(1200)
    search = page.locator("input[aria-label='Search voices'], ms-input-field.voice-search-input input")
    try:
        await search.first.fill(voice, timeout=10_000)
    except Exception as exc:  # noqa: BLE001
        raise UIChanged(f"voice search box: {exc}") from exc
    await page.wait_for_timeout(2500)
    cand = page.get_by_role("button", name=re.compile(rf"^{re.escape(voice)}( \(Current\))?$", re.I))
    for _ in range(20):  # the library loads from the network, on a busy day for many seconds
        if await cand.count():
            break
        await page.wait_for_timeout(1000)
    await shot(page, "aistudio_tts_10_voice_search", debug)
    if not await cand.count():
        raise UIChanged(f"voice '{voice}' not found in the voice library")
    await cand.first.click()
    await page.wait_for_timeout(1200)
    await click(page.get_by_role("button", name="Close panel"), "close speaker panel")
    await page.wait_for_timeout(800)
    label = await page.locator("button", has_text=re.compile(r"^\s*Speaker 1")).first.inner_text()
    if voice.lower() not in label.lower():
        raise UIChanged(f"voice not applied, speaker button says: {label!r}")
    log(f"  voice: {label.strip()}")


async def set_style(page, style: str, debug: bool) -> None:
    await click(page.get_by_role("button", name="Style"), "style button")
    await page.wait_for_timeout(1000)
    box = page.get_by_label("Describe the voice style")
    try:
        await box.first.fill(style, timeout=10_000)
    except Exception as exc:  # noqa: BLE001
        raise UIChanged(f"style box: {exc}") from exc
    await box.first.press("Enter")
    await page.wait_for_timeout(1000)
    if await box.count() and await box.first.is_visible():
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(600)
    await shot(page, "aistudio_tts_20_style", debug)
    log(f"  style: {style[:80]}")


async def wait_done(page, timeout_s: int) -> bool:
    """True once generation ends: the Stop button is gone and Run is back. The
    player streams chunk by chunk while Stop is up, so nothing is read before."""
    deadline = time.time() + timeout_s
    stop = page.get_by_role("button", name=re.compile(r"^\s*Stop|Cancel generation", re.I))
    run_btn = page.get_by_role("button", name=re.compile(r"^Run"))
    await page.wait_for_timeout(2500)
    calm = 0
    while time.time() < deadline:
        await page.wait_for_timeout(1500)
        busy = await stop.count() and await stop.first.is_visible()
        ready = await run_btn.count() and await run_btn.first.is_visible()
        calm = calm + 1 if (ready and not busy) else 0
        if calm >= 2:
            return True
    return False


async def notice(page) -> str:
    """What the page says in its pop-ups and error boxes, in one line."""
    texts = await page.locator("mat-snack-bar-container, [role=alert], ms-callout").all_inner_texts()
    return " | ".join(" ".join(t.split()) for t in texts if t.strip())[:300]


async def generate(page, timeout_s: int, tries: int = 3) -> bool:
    """Press Run until the player has a track. AI Studio now and then ends a run
    without audio and without a reason; the same text is spoken on the next press.
    A limit is not pressed against."""
    run_btn = page.get_by_role("button", name=re.compile(r"^Run"))
    download = page.get_by_role("button", name="Download")
    for attempt in range(1, tries + 1):
        await click(run_btn, "Run button")
        log("  generating..." + (f" (try {attempt} of {tries})" if attempt > 1 else ""))
        if not await wait_done(page, timeout_s):
            return False
        if await download.count():
            return True
        said = await notice(page)
        log(f"  the run ended without audio; the page says: {said or 'nothing'}")
        if LIMIT.search(said):
            raise NoAudio(said)
        await shot(page, f"aistudio_tts_35_no_audio_{attempt}", True)
        if attempt < tries:
            await page.wait_for_timeout(5000 * attempt)
    raise NoAudio(f"{tries} runs ended without audio")


async def run(args) -> int:
    text = Path(args.text_file).read_text(encoding="utf-8").strip()
    if not text:
        log("ERROR: empty text")
        return 2
    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        log("ERROR: --out-dir must be absolute")
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    name = args.name or time.strftime("tts_ui_%Y%m%d-%H%M%S")
    dest = out_dir / f"{name}.wav"
    if dest.exists() and not args.overwrite:
        log(f"ERROR: {dest} exists (use --overwrite)")
        return 2

    _, cookies = load_cookies(args.profile)
    log(f"Text: {len(text)} chars; voice {args.voice}")
    async with make_camoufox(not args.headed) as context:
        page = await prepare_persistent_page(context, cookies)
        try:
            await page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
            await page.wait_for_timeout(7000)
            if "accounts.google.com" in page.url:
                log("NOT signed in to Google (redirected to sign-in).")
                return 3
            welcome = page.get_by_role("button", name="Continue")
            if await welcome.count() and await page.get_by_text("Welcome to AI Studio").count():
                if not args.accept_terms:
                    log("AI Studio shows its first-run terms dialog; rerun with --accept-terms to accept them.")
                    await shot(page, "aistudio_tts_00_terms", True)
                    return 6
                await welcome.first.click()
                await page.wait_for_timeout(2000)
            await click(page.locator("mat-card", has_text="Create new dialog"), "Create new dialog")
            await page.wait_for_timeout(2500)
            await pick_voice(page, args.voice, args.debug)
            if args.style:
                await set_style(page, args.style, args.debug)
            box = page.get_by_label("Speech block text")
            try:
                await box.first.fill(text, timeout=10_000)
            except Exception as exc:  # noqa: BLE001
                raise UIChanged(f"text box: {exc}") from exc
            await page.wait_for_timeout(800)
            await shot(page, "aistudio_tts_30_filled", args.debug)
            if not await generate(page, args.timeout):
                await shot(page, "aistudio_tts_40_timeout", True)
                log("Generation did not finish before the timeout.")
                return 5
            await shot(page, "aistudio_tts_40_result", args.debug)
            dl_btn = page.get_by_role("button", name="Download")
            async with page.expect_download(timeout=60_000) as info:
                await dl_btn.last.click()
            dl = await info.value
            tmp = out_dir / f".{name}.part"
            await dl.save_as(str(tmp))
            data = tmp.read_bytes()
            tmp.unlink(missing_ok=True)
            log(f"  downloaded {dl.suggested_filename} ({len(data)} bytes)")
            if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
                log(f"Unexpected audio payload (starts {data[:12]!r})")
                return 5
            if len(data) < 48_000:  # under 1 s of 24 kHz 16-bit mono
                log(f"Audio too short ({len(data)} bytes): generation failed or was cut.")
                return 5
            dest.write_bytes(data)
            log(f"SAVED {dest} ({len(data)} bytes)")
            if args.keep_open:
                await hold(page)
            return 0
        except NoAudio as exc:
            log(f"No audio: {exc}")
            return 5
        except UIChanged as exc:
            log(f"UI changed: {exc}")
            await shot(page, "aistudio_tts_99_ui_changed", True)
            return 50


def parse_args(argv: Optional[List[str]] = None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--text-file", required=True, help="UTF-8 text to speak")
    p.add_argument("--voice", default="Charon", help="Voice name from the AI Studio library (default Charon)")
    p.add_argument("--style", default="", help="Custom voice style: tone, mood, pace")
    p.add_argument("--out-dir", required=True, help="Absolute output folder")
    p.add_argument("--name", default="", help="Output file name without extension")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--accept-terms", action="store_true", help="Accept AI Studio's first-run terms dialog")
    p.add_argument("--timeout", type=int, default=240, help="Max seconds to wait for audio")
    p.add_argument("--profile", default="default-release", help="Firefox profile logged into Google")
    p.add_argument("--headed", action="store_true",
        help="Visible browser window. Only when the user must act in it (login, captcha). Default: headless")
    p.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)  # no-op, kept for old callers
    p.add_argument("--keep-open", action="store_true")
    p.add_argument("--debug", action="store_true", help="Save step screenshots to ./debug")
    return p.parse_args(argv)


def main() -> int:
    args = parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
