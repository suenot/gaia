# Changelog

All notable changes to GAIA are listed here. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/). The version lives in \`pyproject.toml\` only.

## [Unreleased]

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
