#!/usr/bin/env python3
"""Flow Music (flowmusic.app, Lyria) song generator: prompt -> chat with the Producer -> download the MP3.
Uses the same persistent Camoufox Google session as the other GAIA scripts. Headless by default, --headed only
when the user must act in the window (login).
usage: flowmusic_gen.py --prompt-file p.txt --out /abs/song.mp3 [--timeout 420] [--headed]"""
import argparse, asyncio, re, sys
from pathlib import Path
from gemini_common import *


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--out", required=True, help="absolute path of the .mp3 to write")
    ap.add_argument("--timeout", type=int, default=420)
    ap.add_argument("--headed", action="store_true", help="visible window (only when the user must act)")
    ap.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--profile", default="qba575oo.default-release")
    args = ap.parse_args()
    prompt = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True)
    pp, cookies = load_cookies(args.profile)
    async with make_camoufox(not args.headed) as ctx:
        page = await prepare_persistent_page(ctx, cookies)
        await page.goto("https://www.flowmusic.app/", wait_until="domcontentloaded")
        await page.wait_for_timeout(7000)
        # every song starts in a NEW chat: the Producer keeps the context of the session (earlier lyrics leak in)
        ns = page.get_by_role("button", name=re.compile("New session", re.I))
        if await ns.count():
            await ns.first.click()
            await page.wait_for_timeout(3000)
        print("start url:", page.url, flush=True)
        ta = page.locator("textarea[aria-label='Chat message']")
        if not await ta.count():
            print("ERROR: no chat box (not logged in to Flow Music?)", flush=True); sys.exit(3)
        seen = set(await page.evaluate("""() => [...document.querySelectorAll("a[href^='/song/']")].map(e => e.getAttribute('href'))"""))
        await ta.fill(prompt)
        await page.wait_for_timeout(500)
        await page.get_by_role("button", name="Send message").click()
        await page.wait_for_timeout(4000)
        print("sent prompt; session url:", page.url, flush=True)
        href = None
        for i in range(args.timeout // 10):
            await page.wait_for_timeout(10000)
            href = await page.evaluate("""(seen) => { const a = [...document.querySelectorAll("a[href^='/song/']")].find(e => !seen.includes(e.getAttribute('href'))); return a ? a.getAttribute('href') : null }""", list(seen))
            print(i * 10 + 10, "s song link:", href, flush=True)
            if href: break
        if not href:
            print("ERROR: no song appeared", flush=True); sys.exit(4)
        await page.wait_for_timeout(5000)
        await page.goto("https://www.flowmusic.app" + href, wait_until="domcontentloaded")
        await page.wait_for_timeout(8000)
        more = page.locator("button[aria-label^='More options for']").first
        await more.wait_for(state="visible", timeout=120000)
        await page.wait_for_timeout(3000)
        await more.click()
        await page.wait_for_timeout(1200)
        await page.locator("div:text-is('Download')").first.click()
        await page.wait_for_timeout(1200)
        async with page.expect_download(timeout=120000) as di:
            await page.locator("div:text-is('MP3')").first.click()
        d = await di.value
        await d.save_as(str(out))
        print("SAVED", out, "song", href, flush=True)

asyncio.run(main())
