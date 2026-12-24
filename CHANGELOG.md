# Changelog

All notable changes to GAIA are listed here. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/). The version lives in \`pyproject.toml\` only.

## [Unreleased]

## [0.3.7] - 2026-12-24

### Added
- Song prompts in Russian and Chinese (`prompts/i18n`): the lyrics as sung, and the native, stress-marked and first translated variants they came from.
- The Aperture icon in the README, with its files, colors and usage note in `assets/brand`.

### Fixed
- `gen_vertical_batch.py`, `prompts/i18n/make_prompts.py` and the scripts in `prompts/hyperstaranie` find the repo by their own location. They held one fixed folder and stopped working when the checkout moved.
- `make_prompts.py` writes to the `_old` files, so a new run no longer replaces the lyrics as sung.

## [0.3.6] - 2026-12-24

### Fixed
- The browser makes no sound any more. AI Studio plays every new recording by itself, and the headless browser sent it to the speakers of the machine. Downloaded audio and video files stay as they were.

## [0.3.5] - 2026-12-24

### Fixed
- AI Studio speech in the browser (`aistudio_ui_tts.py`): when a run ends without audio, the job presses Run again, up to three times in all, and prints what the page says. It used to stop at once with "UI changed: no Download button in the player", although the same text was spoken on the next press. (#9)
- The same job waits up to 20 more seconds for the voice list to load. It used to look once and report that the voice does not exist.
- When the page says that a limit is reached, the job stops after the first run. A run without audio now ends with exit code 5, not 50.

## [0.3.4] - 2026-12-24

### Fixed
- Questions about an audio file (`gemini_audio_ask.py`): the job waits until Gemini marks its answer as complete. It used to take a text that stood still for 12 seconds as final, so a long transcript could come back as its first line.
- The same job ends with an error when the answer is not complete in time, and writes no partial text. The default timeout is 360 seconds instead of 240.

## [0.3.3] - 2026-12-24

### Fixed
- Music: when the page falls back to the empty start page while a track is being made, the job returns to the conversation and picks the track up there. It used to wait on the empty page until the timeout, and the finished track was lost.
- Music: the refusals "I wasn't able to" and "I'm not able to" also stop the job at once.

## [0.3.2] - 2026-12-24

### Fixed
- Music: when Gemini answers with a refusal or an error instead of a track, the job stops after a few seconds. It used to wait for the whole timeout, about six minutes.
- Music: the model picker is found by its label. The old search for "Pro" among all buttons also matched the "Business promo" template card, clicked it and attached the template to the request.
- Music: a model that is already selected is left alone, and the log lists the models Gemini offers.

## [0.3.1] - 2026-12-22

### Fixed
- Browser jobs no longer stop with "This profile was last used with a newer version of this application" after another project switches the active Camoufox build. GAIA now opens its profile with the installed build that used it last (#1).

## [0.3.0] - 2026-12-07

### Changed
- Browser jobs now run headless by default, in every script and in the MCP server. A visible window opens only with `--headed` (MCP: `headed: true`), meant for the cases where the user has to act in it (login, captcha). `--headless` still works as a no-op. `make_camoufox` defaults to headless.

### Fixed
- Music: the Gemini "Upload & tools" menu is no longer a `role=menu` element, so `generate_music` could not open it and failed with "Create music not available". The menu is now found by its items, and the opener retries with a full pointer-event click.
- Music: the model picker also recognises the current Hydrogen, Neon and Carbon names.

## [0.2.0] - 2026-12-06

### Added
- MCP server \`gaia_mcp.py\`: Claude Code, Codex and any other MCP client can now generate images, videos, Flow clips, NotebookLM overviews and music, upload to YouTube and run AI Studio speech as tools, without a shell.
- Generations run as background jobs: a tool returns a job id at once, \`job_status\` waits up to 50 s per call, so long renders fit any client's tool timeout and survive a client restart.
- One shared queue for browser jobs across all connected clients, in arrival order, so two agents never open two Google sessions at once.
- Exit codes come back with their meaning (for example "session not signed in, call login"), and YouTube uploads stay private unless visibility is set.
- \`pyproject.toml\` as the single version source; the MCP server reports this version.
- Offline test suite \`tests/mcp/\` (fake scripts, no browser or network).

## [0.1.0] - 2026-11-22

First tagged state: everything built from 2026-06-01 to 2026-11-22.

### Added
- Gemini through Camoufox and your own logged-in Google session, no API keys: text to image (with reference images), image to video and text to video (Veo), one-time login helper with Firefox cookie bootstrap.
- Google Flow: Veo clips in a Flow project through its Omni agent.
- NotebookLM: notebooks from text, URLs, files or web discovery; Audio Overviews, Slide Decks and Video Overviews (including vertical Shorts) in any language; optional slide checks for Ukrainian text and fake QR codes; the "Google NotebookLM" outro cut off videos.
- YouTube upload through YouTube Studio with title, description, tags, thumbnail, audience and visibility, no Data API.
- Music through Gemini "Create music" and Labs MusicFX, with a model picker (experimental).
- AI Studio speech (\`aistudio_speech.py\`): speech to text, text to speech and replication of your own voice through the Gemini API with your own key, with privacy guards and an offline test suite.
- Diagnostics: \`probe_notebook_url.py\`, DOM explorer, Gemini composer probes.
- MIT license, disclaimer, Content Factory pipeline description.

### Fixed
- NotebookLM kept working through the Gemini Notebook rebrand and its 2026 UI changes: new home and create card, Fast Research import, overlays that intercept clicks, artifact type selection, audio length and format selection, non-Latin output languages, video download retries, current audio generation UI.
- YouTube "Verify it's you" gate detection in shadow DOM, overlay dismissal, hidden file input.
- Gemini music result card and empty-result reload; image generation no longer takes attached references for results.
- Camoufox and Playwright versions aligned with the current browser protocol (Python 3.11 to 3.13).

[Unreleased]: https://github.com/suenot/gaia/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/suenot/gaia/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/suenot/gaia/releases/tag/v0.1.0
