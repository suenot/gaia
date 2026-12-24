#!/usr/bin/env python3
"""Ask Gemini (web app, new chat) a question about an audio file: attach audio, send prompt, print the reply.
Headless by default; one Google session at a time. Used by the song stress judge (collections/tools/song_stress_judge.py).
usage: gemini_audio_ask.py --audio /abs/a.mp3 --prompt-file p.txt --out reply.txt [--timeout 360] [--headed]"""
import argparse, asyncio, sys
from pathlib import Path
from gemini_common import *


async def attach_audio(page, path):
    if await attach_files(page, [path]):
        return True
    # fallback: new Gemini menu is plain spans in the cdk overlay
    if not await open_upload_menu(page):
        return False
    try:
        async with page.expect_file_chooser(timeout=15000) as fc:
            await page.locator(".cdk-overlay-container span:text-is('Upload files')").first.click()
        await (await fc.value).set_files([str(path)])
        await page.wait_for_timeout(4000)
        return True
    except Exception as e:  # noqa: BLE001
        log(f"  fallback attach failed: {str(e).splitlines()[0]}")
        return False


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--timeout", type=int, default=360)
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--profile", default="qba575oo.default-release")
    a = ap.parse_args()
    prompt = Path(a.prompt_file).read_text(encoding="utf-8").strip()
    pp, cookies = load_cookies(a.profile)
    async with make_camoufox(not a.headed) as ctx:
        page = await open_app(ctx, cookies)   # a fresh chat every call
        await wait_for_editor(page)
        if not await attach_audio(page, a.audio):
            print("ERROR: attach failed", flush=True); sys.exit(5)
        if not await fill_prompt(page, prompt):
            print("ERROR: prompt not filled", flush=True); sys.exit(6)
        if not await send_message(page):
            print("ERROR: not sent", flush=True); sys.exit(7)
        # The answer comes in bursts with long pauses, so a text that stands still may be only its first line.
        # Gemini adds the row of buttons under an answer (copy, like) when the answer is complete.
        answer, last, done = page.locator("model-response").last, "", False
        for _ in range(a.timeout // 2):
            await page.wait_for_timeout(2000)
            done = await answer.locator("message-actions").count() > 0
            last = (await answer.inner_text()).strip() if await answer.count() else ""
            if done and last: break
        if not done or not last:
            print(f"ERROR: the answer was not complete after {a.timeout} s, {len(last)} characters so far", flush=True); sys.exit(8)
        Path(a.out).write_text(last, encoding="utf-8")
        print("REPLY:", last, flush=True)

asyncio.run(main())
