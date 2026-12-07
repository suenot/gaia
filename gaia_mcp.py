#!/usr/bin/env python3
"""GAIA MCP server: lets Claude Code, Codex and any other MCP client drive GAIA.

Transport: stdio, JSON-RPC 2.0, one JSON message per line (MCP stdio transport).
Standard library only, so it starts with any Python 3.10+ and never touches the
Camoufox / Playwright pins of requirements.txt.

How it works
------------
* Every generation is a background *job*. A generation tool queues the job and
  returns its id at once; `job_status` waits for it (up to 50 s per call, under
  Codex's default 60 s tool timeout) and reports the saved files.
* A job runs in a detached runner process (this file with `--run-job`), so it
  survives a client restart, and any client can read its state from disk.
* Browser jobs take an exclusive file lock first. That keeps GAIA's
  single-session rule across every client at once: one Camoufox at a time,
  the rest wait in the queue.
* Job scripts run in GAIA's own Python runtime: $GAIA_PYTHON, else a venv in the
  repo (venv/ or .venv/), else `uv run --with-requirements` (see `runtime_command`).

Environment
-----------
GAIA_HOME         GAIA checkout (default: the directory of this file)
GAIA_MCP_STATE    jobs, logs and the session lock (default: ~/.local/state/gaia-mcp)
GAIA_PYTHON       interpreter with GAIA's dependencies installed
GAIA_PY_VERSION   Python for the uv fallback (default 3.12)
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

SERVER_NAME = "gaia"
REPO = Path(os.environ.get("GAIA_HOME") or Path(__file__).resolve().parent).resolve()
STATE = Path(
    os.environ.get("GAIA_MCP_STATE")
    or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "gaia-mcp"
).expanduser()
JOBS = STATE / "jobs"
SESSION_LOCK = STATE / "session.lock"
OUTPUT_DIR = REPO / "output"

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_WAIT_S = 50
ACTIVE = ("queued", "running")
TERMINAL = ("done", "failed", "cancelled", "lost")


def server_version() -> str:
    """The version from pyproject.toml: the single source, never a second copy."""
    try:
        text = (Path(__file__).resolve().parent / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return "0.0.0"
    m = re.search(r'(?ms)^\[project\].*?^version\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else "0.0.0"


INSTRUCTIONS = """GAIA drives Google's creative AI (Gemini, Flow, NotebookLM, YouTube Studio) through
the owner's own logged-in Google session in Camoufox, plus AI Studio speech through an API key.

Workflow:
1. Call a generation tool (generate_image, generate_video, flow_video, notebooklm,
   generate_music, youtube_upload, speech_tts, speech_stt). It returns a job_id at once.
2. Call job_status(job_id, wait_s=45) until state is done, failed or cancelled. Generation
   takes 1-3 min for images and clips, 5-20 min for NotebookLM audio, slides and video.
3. Read the absolute file paths in outputs. Look at images before using them.

Rules:
- One Google session: browser jobs run one at a time, the rest wait in the queue. Do not
  start many browser jobs in parallel; queue only what you need.
- Exit code 3 means the Google session is not logged in: call login and ask the user to
  sign in in the Camoufox window that opens.
- youtube_upload publishes to the owner's channel. Keep visibility private unless the user
  asked for unlisted or public.
- Paths given to tools must be absolute. Speech tools write only to an absolute out_dir
  outside the GAIA repo.
- Call status first if unsure whether the runtime and the session are set up."""


# --------------------------------------------------------------------------- #
# Runtime
# --------------------------------------------------------------------------- #
def _find_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    for cand in (Path.home() / ".local/bin/uv", Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def runtime_command(requirements: tuple[str, ...]) -> tuple[list[str], str]:
    """Command prefix that runs a GAIA script, and where it came from."""
    explicit = os.environ.get("GAIA_PYTHON")
    if explicit:
        return [explicit], "GAIA_PYTHON"
    for venv in ("venv", ".venv"):
        py = REPO / venv / "bin" / "python"
        if py.is_file():
            return [str(py)], f"{venv}/"
    uv = _find_uv()
    if uv:
        cmd = [uv, "run", "--no-project", "--quiet", "--python", os.environ.get("GAIA_PY_VERSION", "3.12")]
        for req in requirements:
            cmd += ["--with-requirements", str(REPO / req)]
        return cmd + ["python"], "uv"
    raise ToolError("No runtime for GAIA: set GAIA_PYTHON, create venv/ in the repo, or install uv.")


# --------------------------------------------------------------------------- #
# Tool errors and argument helpers
# --------------------------------------------------------------------------- #
class ToolError(Exception):
    """A problem the caller can fix; returned as an isError tool result."""


def _str(args: dict, key: str, default: str = "", required: bool = False, max_len: int = 200_000) -> str:
    val = args.get(key, default)
    if val is None:
        val = default
    if not isinstance(val, str):
        raise ToolError(f"{key} must be a string")
    val = val.strip()
    if required and not val:
        raise ToolError(f"{key} is required")
    if len(val) > max_len:
        raise ToolError(f"{key} is longer than {max_len} characters")
    return val


def _bool(args: dict, key: str, default: bool = False) -> bool:
    val = args.get(key, default)
    if not isinstance(val, bool):
        raise ToolError(f"{key} must be true or false")
    return val


def _int(args: dict, key: str, default: int, lo: int, hi: int) -> int:
    val = args.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ToolError(f"{key} must be a number")
    return max(lo, min(hi, int(val)))


def _list(args: dict, key: str) -> list[str]:
    val = args.get(key) or []
    if isinstance(val, str):
        val = [val]
    if not isinstance(val, list) or not all(isinstance(v, str) for v in val):
        raise ToolError(f"{key} must be a list of strings")
    return [v.strip() for v in val if v.strip()]


def _choice(args: dict, key: str, choices: tuple[str, ...], default: str = "") -> str:
    val = _str(args, key, default)
    if val and val not in choices:
        raise ToolError(f"{key} must be one of: {', '.join(choices)}")
    return val


def _abs_file(path: str, key: str) -> str:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ToolError(f"{key} must be an absolute path: {path}")
    if not p.is_file():
        raise ToolError(f"{key} not found: {path}")
    return str(p.resolve())


def _abs_dir(path: str, key: str) -> str:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ToolError(f"{key} must be an absolute path: {path}")
    return str(p)


# --------------------------------------------------------------------------- #
# Job specs: what each generation tool runs
# --------------------------------------------------------------------------- #
BROWSER_CODES = {
    0: "ok",
    2: "bad arguments or empty prompt",
    3: "Google session not logged in: call login and ask the user to sign in",
    4: "page or input problem (UI may have changed): retry with debug=true and read the log",
    5: "nothing was produced (quota, refusal or changed UI)",
    6: "could not attach the input file",
}
NOTEBOOKLM_CODES = {
    0: "ok",
    3: "NotebookLM home did not open (not logged in or URL changed)",
    4: "could not create the notebook",
    5: "no source could be added",
    8: "no artifact was downloaded",
    9: "artifacts saved but a slide check failed (Ukrainian letters or a fake QR code): regenerate",
}
YOUTUBE_CODES = {
    0: "ok: uploaded",
    2: "bad arguments (video not found)",
    3: "Google session not logged in: call login",
    4: "could not start the upload",
    5: "details step failed",
    6: "upload submitted but the video URL was not read: check YouTube Studio",
    7: "Google 'Verify it's you' challenge: the user must clear it once (run youtube_upload.py --keep-open by hand)",
}
LOGIN_CODES = {0: "logged in: the session is ready", 3: "timed out waiting for the user to sign in"}
SPEECH_CODES = {
    0: "ok",
    1: "unexpected error (see log)",
    2: "bad arguments",
    3: "no API key or auth failed: the user must set GEMINI_API_KEY (see README, AI Studio speech)",
    4: "audio or privacy preflight failed",
    5: "API refused (region, quota, consent, server error)",
    6: "output not produced",
}
RUNNER_CODES = {124: "hard time limit reached: the runner stopped the job", 130: "interrupted"}


def _common_browser(args: dict, argv: list[str]) -> None:
    if _bool(args, "headed"):
        argv.append("--headed")
    if _bool(args, "debug"):
        argv.append("--debug")


def spec_generate_image(args: dict) -> dict:
    prompt = _str(args, "prompt", required=True)
    argv = ["gemini_image_gen.py", "--prompt-file", "{job}/prompt.txt"]
    for ref in _list(args, "references"):
        argv += ["--ref", _abs_file(ref, "references")]
    timeout = _int(args, "timeout_s", 240, 60, 1800)
    argv += ["--timeout", str(timeout)]
    _common_browser(args, argv)
    return {"argv": argv, "files": {"prompt.txt": prompt}, "browser": True, "codes": BROWSER_CODES,
            "limit_s": timeout + 300, "summary": prompt[:120]}


def spec_generate_video(args: dict) -> dict:
    prompt = _str(args, "prompt", required=True)
    argv = ["gemini_video_gen.py", "--prompt-file", "{job}/prompt.txt"]
    image = _str(args, "image")
    if image:
        argv += ["--image", _abs_file(image, "image")]
    timeout = _int(args, "timeout_s", 600, 60, 3600)
    argv += ["--timeout", str(timeout)]
    _common_browser(args, argv)
    return {"argv": argv, "files": {"prompt.txt": prompt}, "browser": True, "codes": BROWSER_CODES,
            "limit_s": timeout + 300, "summary": prompt[:120]}


def spec_flow_video(args: dict) -> dict:
    prompt = _str(args, "prompt", required=True)
    argv = ["flow_gen.py", "--prompt-file", "{job}/prompt.txt"]
    project = _str(args, "project")
    if project:
        argv += ["--project", project]
    image = _str(args, "image")
    if image:
        argv += ["--image", _abs_file(image, "image")]
    mode = _choice(args, "mode", ("auto", "agent", "classic"))
    if mode:
        argv += ["--mode", mode]
    if _bool(args, "keep_session"):
        argv.append("--keep-session")
    timeout = _int(args, "timeout_s", 600, 60, 3600)
    argv += ["--timeout", str(timeout)]
    _common_browser(args, argv)
    return {"argv": argv, "files": {"prompt.txt": prompt}, "browser": True, "codes": BROWSER_CODES,
            "limit_s": timeout + 300, "summary": prompt[:120]}


def spec_notebooklm(args: dict) -> dict:
    argv = ["notebooklm_gen.py"]
    notebook = _str(args, "notebook")
    if notebook:
        argv += ["--notebook", notebook]
    title = _str(args, "title", max_len=300)
    if title:
        argv += ["--title", title]
    source_text = _str(args, "source_text")
    if source_text:
        argv += ["--source-text", source_text]
    for url in _list(args, "source_urls"):
        argv += ["--source-url", url]
    for f in _list(args, "source_files"):
        argv += ["--source-file", _abs_file(f, "source_files")]
    discover = _str(args, "discover", max_len=2000)
    if discover:
        argv += ["--discover", discover]
    kinds = [k for k in ("audio", "slides", "video") if _bool(args, k)]
    if not kinds and not _bool(args, "download_only"):
        raise ToolError("choose at least one of audio, slides, video")
    if not notebook and not (source_text or args.get("source_urls") or args.get("source_files") or discover):
        raise ToolError("give a source (source_text, source_urls, source_files or discover) or an existing notebook")
    argv += [f"--{k}" for k in kinds]
    for key, flag in (("language", "--language"), ("instructions", "--instructions"),
                      ("slides_prompt", "--slides-prompt"), ("video_prompt", "--video-prompt")):
        val = _str(args, key, max_len=20_000)
        if val:
            argv += [flag, val]
    for key, flag, choices in (
        ("audio_format", "--audio-format", ("Deep Dive", "Brief", "Critique", "Debate")),
        ("audio_length", "--audio-length", ("Short", "Default", "Long")),
        ("video_format", "--video-format", ("Cinematic", "Explainer", "Short")),
    ):
        val = _choice(args, key, choices)
        if val:
            argv += [flag, val]
    for key, flag in (("keep_outro", "--keep-outro"), ("download_only", "--download-only"),
                      ("check_ru_slides", "--check-ru-slides"), ("check_qr", "--check-qr")):
        if _bool(args, key):
            argv.append(flag)
    timeout = _int(args, "timeout_s", 1200, 120, 3600)
    argv += ["--timeout", str(timeout)]
    _common_browser(args, argv)
    n = max(1, len(kinds) or 3)
    summary = title or discover or notebook or (source_text[:80] if source_text else "sources")
    return {"argv": argv, "files": {}, "browser": True, "codes": NOTEBOOKLM_CODES,
            "limit_s": timeout * n + 900, "summary": f"{'+'.join(kinds) or 'download'}: {summary}"[:120]}


def spec_generate_music(args: dict) -> dict:
    prompt = _str(args, "prompt", required=True)
    argv = ["music_gen.py", "--prompt-file", "{job}/prompt.txt"]
    surface = _choice(args, "surface", ("gemini", "musicfx", "auto"))
    if surface:
        argv += ["--surface", surface]
    for key, flag in (("length", "--length"), ("model", "--model"), ("vocals", "--vocals")):
        val = _str(args, key, max_len=200)
        if val:
            argv += [flag, val]
    timeout = _int(args, "timeout_s", 300, 60, 1800)
    argv += ["--timeout", str(timeout)]
    _common_browser(args, argv)
    return {"argv": argv, "files": {"prompt.txt": prompt}, "browser": True, "codes": BROWSER_CODES,
            "limit_s": timeout + 300, "summary": prompt[:120]}


def spec_youtube_upload(args: dict) -> dict:
    argv = ["youtube_upload.py", "--video", _abs_file(_str(args, "video", required=True), "video")]
    metadata = _str(args, "metadata")
    if metadata:
        argv += ["--metadata", _abs_file(metadata, "metadata")]
    thumbnail = _str(args, "thumbnail")
    if thumbnail:
        argv += ["--thumbnail", _abs_file(thumbnail, "thumbnail")]
    for key, flag in (("title", "--title"), ("description", "--description")):
        val = _str(args, key, max_len=10_000)
        if val:
            argv += [flag, val]
    tags = _list(args, "tags")
    if tags:
        argv += ["--tags", ",".join(tags)]
    visibility = _choice(args, "visibility", ("private", "unlisted", "public"), "private") or "private"
    argv += ["--visibility", visibility]
    if _bool(args, "made_for_kids"):
        argv.append("--made-for-kids")
    timeout = _int(args, "timeout_s", 120, 60, 1800)
    argv += ["--timeout", str(timeout)]
    _common_browser(args, argv)
    return {"argv": argv, "files": {}, "browser": True, "codes": YOUTUBE_CODES,
            "limit_s": timeout + 1800, "summary": f"{visibility}: {Path(argv[2]).name}", "find_urls": True}


def spec_login(args: dict) -> dict:
    wait = _int(args, "wait_s", 300, 30, 1800)
    return {"argv": ["login_camoufox.py", "--wait", str(wait)], "files": {}, "browser": True,
            "codes": LOGIN_CODES, "limit_s": wait + 180, "summary": "check or restore the Google session"}


def spec_speech_tts(args: dict) -> dict:
    text = _str(args, "text")
    text_file = _str(args, "text_file")
    if bool(text) == bool(text_file):
        raise ToolError("give exactly one of text or text_file")
    out_dir = _abs_dir(_str(args, "out_dir", required=True), "out_dir")
    argv = ["aistudio_speech.py", "tts"]
    files: dict[str, str] = {}
    if text:
        files["tts.txt"] = text
        argv += ["--text-file", "{job}/tts.txt"]
    else:
        argv += ["--text-file", _abs_file(text_file, "text_file")]
    voice = _str(args, "voice", max_len=200)
    speakers = _list(args, "speakers")
    if voice and speakers:
        raise ToolError("use voice or speakers, not both")
    if voice:
        argv += ["--voice", voice]
    for sp in speakers:
        argv += ["--speaker", sp]
    for key, flag in (("style", "--style"), ("model", "--model"), ("lang", "--lang"), ("name", "--name")):
        val = _str(args, key, max_len=500)
        if val:
            argv += [flag, val]
    fmt = _choice(args, "format", ("wav", "mp3", "flac", "ogg", "l16"))
    if fmt:
        argv += ["--format", fmt]
    argv += ["--out-dir", out_dir]
    if _bool(args, "overwrite"):
        argv.append("--overwrite")
    if _bool(args, "dry_run"):
        argv.append("--dry-run")
    return {"argv": argv, "files": files, "private_files": True, "browser": False, "codes": SPEECH_CODES,
            "limit_s": 3600, "watch": [out_dir], "requirements": ("requirements-aistudio.txt",),
            "summary": "text to speech"}


def spec_speech_stt(args: dict) -> dict:
    out_dir = _abs_dir(_str(args, "out_dir", required=True), "out_dir")
    argv = ["aistudio_speech.py", "stt", "--input", _abs_file(_str(args, "input", required=True), "input")]
    for lang in _list(args, "langs"):
        argv += ["--lang", lang]
    for key, flag in (("diarize", "--diarize"), ("words", "--words"), ("smart", "--smart"),
                      ("overwrite", "--overwrite"), ("dry_run", "--dry-run")):
        if _bool(args, key):
            argv.append(flag)
    for term in _list(args, "terms"):
        argv += ["--term", term]
    for fmt in _list(args, "formats"):
        if fmt not in ("txt", "json", "srt", "vtt"):
            raise ToolError("formats items must be txt, json, srt or vtt")
        argv += ["--format", fmt]
    for key, flag in (("model", "--model"), ("name", "--name")):
        val = _str(args, key, max_len=200)
        if val:
            argv += [flag, val]
    argv += ["--out-dir", out_dir]
    return {"argv": argv, "files": {}, "browser": False, "codes": SPEECH_CODES, "limit_s": 3600,
            "watch": [out_dir], "requirements": ("requirements-aistudio.txt",), "summary": "speech to text"}


# --------------------------------------------------------------------------- #
# Job store
# --------------------------------------------------------------------------- #
_write_lock = threading.Lock()


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


_children: list[subprocess.Popen] = []


def create_job(tool: str, spec: dict) -> dict:
    JOBS.mkdir(parents=True, exist_ok=True)
    job_id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    job_dir = JOBS / job_id
    job_dir.mkdir(mode=0o700)
    for name, content in spec.get("files", {}).items():
        path = job_dir / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    prefix, runtime = runtime_command(tuple(spec.get("requirements", ("requirements.txt",))))
    argv = [a.replace("{job}", str(job_dir)) for a in spec["argv"]]
    argv[0] = str(REPO / argv[0])
    record = {
        "id": job_id,
        "tool": tool,
        "summary": spec.get("summary", ""),
        "command": prefix + argv,
        "runtime": runtime,
        "cwd": str(REPO),
        "browser": spec["browser"],
        "limit_s": spec["limit_s"],
        "codes": {str(k): v for k, v in spec["codes"].items()},
        "watch": spec.get("watch", [str(OUTPUT_DIR)]),
        "private_files": sorted(spec.get("files", {})) if spec.get("private_files") else [],
        "find_urls": bool(spec.get("find_urls")),
        "created_at": _now(),
        "created_ts": time.time(),
    }
    _write_json(job_dir / "job.json", record)
    _write_json(job_dir / "state.json", {"state": "queued", "pid": None})
    err = open(job_dir / "runner.err", "ab")
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--run-job", str(job_dir)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
        start_new_session=True, close_fds=True, cwd=str(REPO),
    )
    err.close()
    _children.append(proc)
    return job_view(job_id)


def _reap() -> None:
    for p in list(_children):
        if p.poll() is not None:
            _children.remove(p)


def _log_tail(job_dir: Path, lines: int) -> list[str]:
    if lines <= 0:
        return []
    try:
        with open(job_dir / "log.txt", "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64_000))
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = [ln.rstrip() for ln in data.replace("\r", "\n").splitlines() if ln.strip()]
    return out[-lines:]


def _all_jobs() -> list[Path]:
    if not JOBS.is_dir():
        return []
    return sorted((p for p in JOBS.iterdir() if (p / "job.json").is_file()), key=lambda p: p.name)


def _browser_queue() -> list[tuple[float, str]]:
    """Queued and running browser jobs whose runner is alive, oldest first."""
    queue = []
    now = time.time()
    for job_dir in _all_jobs():
        job = _read_json(job_dir / "job.json")
        if not job.get("browser"):
            continue
        st = _read_json(job_dir / "state.json")
        if st.get("state") not in ACTIVE:
            continue
        pid = st.get("pid")
        if _pid_alive(pid) or (not pid and now - job.get("created_ts", 0) < 30):
            queue.append((job.get("created_ts", 0), job_dir.name))
    return sorted(queue)


def job_view(job_id: str, log_lines: int = 0) -> dict:
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", job_id or ""):
        raise ToolError(f"unknown job id: {job_id}")
    job_dir = JOBS / job_id
    job = _read_json(job_dir / "job.json")
    if not job:
        raise ToolError(f"unknown job id: {job_id}")
    st = _read_json(job_dir / "state.json")
    state = st.get("state", "queued")
    if state in ACTIVE and st.get("pid") and not _pid_alive(st.get("pid")):
        state = "lost"
    if state == "queued" and not st.get("pid") and time.time() - job.get("created_ts", 0) > 30:
        state = "lost"
    view = {
        "job_id": job_id,
        "tool": job.get("tool"),
        "summary": job.get("summary"),
        "state": state,
        "created_at": job.get("created_at"),
        "started_at": st.get("started_at"),
        "finished_at": st.get("finished_at"),
        "exit_code": st.get("exit_code"),
        "meaning": st.get("meaning"),
        "outputs": st.get("outputs", []),
    }
    if st.get("urls"):
        view["urls"] = st["urls"]
    if state == "queued" and job.get("browser"):
        view["jobs_ahead"] = sum(1 for ts, other in _browser_queue() if (ts, other) < (job.get("created_ts", 0), job_id))
    if state == "lost":
        view["meaning"] = "the runner process is gone (machine restart or killed); start the job again"
    view["log_tail"] = _log_tail(job_dir, log_lines)
    view["log_file"] = str(job_dir / "log.txt")
    return view


def wait_job(job_id: str, wait_s: int, log_lines: int) -> dict:
    deadline = time.time() + wait_s
    while True:
        view = job_view(job_id, 0)
        if view["state"] in TERMINAL or time.time() >= deadline:
            return job_view(job_id, log_lines)
        time.sleep(1.0)


def cancel_job(job_id: str) -> dict:
    view = job_view(job_id)
    if view["state"] not in ACTIVE:
        return {**view, "note": "job is not running"}
    job_dir = JOBS / job_id
    (job_dir / "cancel").write_text(_now(), encoding="utf-8")
    pid = _read_json(job_dir / "state.json").get("pid")
    if _pid_alive(pid):
        os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        if job_view(job_id)["state"] not in ACTIVE:
            break
        time.sleep(0.5)
    return job_view(job_id, 10)


# --------------------------------------------------------------------------- #
# Runner: one detached process per job
# --------------------------------------------------------------------------- #
def _snapshot(dirs: list[str]) -> dict[str, float]:
    seen: dict[str, float] = {}
    for d in dirs:
        root = Path(d)
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if p.is_file() and not p.name.startswith("."):
                try:
                    seen[str(p)] = p.stat().st_mtime
                except OSError:
                    pass
    return seen


def run_job(job_dir: Path) -> int:
    import fcntl

    job = _read_json(job_dir / "job.json")
    state_path = job_dir / "state.json"
    child: dict[str, subprocess.Popen | None] = {"p": None}
    cancelled = {"v": False}

    def set_state(**kw: Any) -> None:
        st = _read_json(state_path)
        st.update(kw)
        _write_json(state_path, st)

    def on_term(signum, frame):  # noqa: ARG001
        cancelled["v"] = True
        p = child["p"]
        if p is not None and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass
        else:
            set_state(state="cancelled", finished_at=_now(), meaning="cancelled while queued")
            os._exit(143)

    signal.signal(signal.SIGTERM, on_term)
    set_state(state="queued", pid=os.getpid())

    lock_fh = None
    if job.get("browser"):
        STATE.mkdir(parents=True, exist_ok=True)
        lock_fh = open(SESSION_LOCK, "a+")
        me = (job.get("created_ts", 0), job.get("id", ""))
        while True:  # FIFO: only the oldest live browser job may take the lock
            queue = _browser_queue()
            if not queue or queue[0] >= me:
                try:
                    fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    pass
            time.sleep(0.5)
        lock_fh.seek(0)
        lock_fh.truncate()
        lock_fh.write(job.get("id", ""))
        lock_fh.flush()
    if (job_dir / "cancel").exists():
        set_state(state="cancelled", finished_at=_now(), meaning="cancelled while queued")
        return 143

    before = _snapshot(job.get("watch", []))
    started = time.time()
    set_state(state="running", started_at=_now())
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    exit_code: int
    with open(job_dir / "log.txt", "ab") as log:
        try:
            p = subprocess.Popen(job["command"], cwd=job.get("cwd"), stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        except OSError as exc:
            log.write(f"failed to start: {exc}\n".encode())
            set_state(state="failed", exit_code=127, finished_at=_now(), meaning=f"failed to start: {exc}")
            return 127
        child["p"] = p
        try:
            exit_code = p.wait(timeout=job.get("limit_s", 3600))
        except subprocess.TimeoutExpired:
            log.write(b"\n[gaia-mcp] hard time limit reached, stopping the job\n")
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait()
            exit_code = 124
        else:
            if cancelled["v"]:
                try:
                    p.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)

    after = _snapshot(job.get("watch", []))
    outputs = sorted(path for path, mtime in after.items()
                     if (path not in before or before[path] != mtime) and mtime >= started - 2)
    for name in job.get("private_files", []):
        try:
            (job_dir / name).unlink()
        except OSError:
            pass
    urls: list[str] = []
    if job.get("find_urls"):
        urls = sorted(set(re.findall(r"https://(?:www\.)?(?:youtu\.be|youtube\.com)/[^\s'\")]+",
                                     "\n".join(_log_tail(job_dir, 80)))))
    codes = job.get("codes", {})
    if cancelled["v"]:
        state, meaning = "cancelled", "cancelled by the user"
    else:
        state = "done" if exit_code == 0 else "failed"
        meaning = codes.get(str(exit_code)) or RUNNER_CODES.get(exit_code) or f"exit code {exit_code}: read log_tail"
    set_state(state=state, exit_code=exit_code, meaning=meaning, outputs=outputs, urls=urls, finished_at=_now())
    if lock_fh is not None:
        lock_fh.close()
    return 0


# --------------------------------------------------------------------------- #
# Read-only tools
# --------------------------------------------------------------------------- #
def tool_status(args: dict) -> dict:
    try:
        prefix, runtime = runtime_command(("requirements.txt",))
        runtime_info = {"source": runtime, "command": prefix}
    except ToolError as exc:
        runtime_info = {"source": None, "error": str(exc)}
    active = [job_view(p.name) for p in reversed(_all_jobs()[-50:])]
    active = [v for v in active if v["state"] in ACTIVE]
    return {
        "server": SERVER_NAME,
        "version": server_version(),
        "repo": str(REPO),
        "state_dir": str(STATE),
        "output_dir": str(OUTPUT_DIR),
        "runtime": runtime_info,
        "session": {
            "profile_present": (REPO / ".camoufox_profile").is_dir(),
            "fingerprint_present": (REPO / ".camoufox_fp.pkl").is_file(),
            "note": "Presence only. Exit code 3 from a job, or the login tool, tells whether Google still accepts it.",
        },
        "active_jobs": active,
    }


def tool_list_jobs(args: dict) -> dict:
    limit = _int(args, "limit", 10, 1, 100)
    active_only = _bool(args, "active_only")
    views = []
    for p in reversed(_all_jobs()):
        v = job_view(p.name)
        if active_only and v["state"] not in ACTIVE:
            continue
        v.pop("log_tail", None)
        views.append(v)
        if len(views) >= limit:
            break
    return {"jobs": views}


def tool_list_outputs(args: dict) -> dict:
    limit = _int(args, "limit", 20, 1, 200)
    files = []
    if OUTPUT_DIR.is_dir():
        for p in OUTPUT_DIR.rglob("*"):
            if p.is_file() and not p.name.startswith("."):
                st = p.stat()
                files.append((st.st_mtime, str(p), st.st_size))
    files.sort(reverse=True)
    return {"output_dir": str(OUTPUT_DIR), "files": [
        {"path": path, "bytes": size, "modified": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(mt))}
        for mt, path, size in files[:limit]]}


def tool_job_status(args: dict) -> dict:
    return wait_job(_str(args, "job_id", required=True), _int(args, "wait_s", 0, 0, MAX_WAIT_S),
                    _int(args, "log_lines", 15, 0, 200))


def tool_cancel_job(args: dict) -> dict:
    return cancel_job(_str(args, "job_id", required=True))


def job_tool(builder: Callable[[dict], dict], tool: str) -> Callable[[dict], dict]:
    def call(args: dict) -> dict:
        view = create_job(tool, builder(args))
        view["next"] = f"call job_status with job_id={view['job_id']} and wait_s=45 until state is done or failed"
        return view
    return call


# --------------------------------------------------------------------------- #
# Tool catalog
# --------------------------------------------------------------------------- #
S = {"type": "string"}
B = {"type": "boolean"}
ABS = {"type": "string", "description": "absolute path"}
STRS = {"type": "array", "items": {"type": "string"}}
BROWSER_PROPS = {
    "headed": {**B, "description": "show the browser window. Only when the user must act in it (login, captcha); default false = headless"},
    "debug": {**B, "description": "save step screenshots to debug/ in the repo; default false"},
}
JOB_NOTE = " Returns a job_id at once; poll job_status for the result."


def _schema(props: dict, required: list[str] | None = None) -> dict:
    out = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = required
    return out


TOOLS: list[dict] = [
    {
        "name": "status",
        "title": "GAIA status",
        "description": "Server version, repo, runtime, whether the Camoufox session files exist, and active jobs. Call first when unsure.",
        "inputSchema": _schema({}),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": tool_status,
    },
    {
        "name": "generate_image",
        "title": "Gemini: text to image",
        "description": "Generate images with Gemini from a text prompt, optionally with reference images. Saves PNGs to output/." + JOB_NOTE,
        "inputSchema": _schema({
            "prompt": {**S, "description": "image prompt, any length, multi-line allowed"},
            "references": {**STRS, "description": "absolute paths of reference images to attach"},
            "timeout_s": {"type": "integer", "description": "max seconds to wait for images (default 240)"},
            **BROWSER_PROPS,
        }, ["prompt"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_generate_image, "generate_image"),
    },
    {
        "name": "generate_video",
        "title": "Gemini Veo: text or image to video",
        "description": "Generate a ~8-10 s 720p video with Gemini Veo. Text to video: prompt only, ask explicitly for a video. Image to video: add image. Saves an .mp4 to output/." + JOB_NOTE,
        "inputSchema": _schema({
            "prompt": {**S, "description": "motion or video prompt"},
            "image": {**ABS, "description": "absolute path of a source image to animate (optional)"},
            "timeout_s": {"type": "integer", "description": "max seconds to wait (default 600)"},
            **BROWSER_PROPS,
        }, ["prompt"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_generate_video, "generate_video"),
    },
    {
        "name": "flow_video",
        "title": "Google Flow: Veo clip",
        "description": "Make a Veo clip in a Google Flow project through its Omni agent (approves the proposal itself). Saves an .mp4 to output/." + JOB_NOTE,
        "inputSchema": _schema({
            "prompt": S,
            "project": {**S, "description": "Flow project URL or id (else GAIA_FLOW_PROJECT)"},
            "image": {**ABS, "description": "absolute path of a source image (experimental)"},
            "mode": {"type": "string", "enum": ["auto", "agent", "classic"]},
            "keep_session": {**B, "description": "reuse the current agent chat instead of a fresh one"},
            "timeout_s": {"type": "integer", "description": "max seconds to wait (default 600)"},
            **BROWSER_PROPS,
        }, ["prompt"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_flow_video, "flow_video"),
    },
    {
        "name": "notebooklm",
        "title": "NotebookLM: podcast, slides, video overview",
        "description": "Create a NotebookLM notebook from sources (text, URLs, files or a web search) and download an Audio Overview (.m4a podcast), a Slide Deck (.pdf) and/or a Video Overview (.mp4), in any language, to output/. Takes 5-20 min." + JOB_NOTE,
        "inputSchema": _schema({
            "source_text": {**S, "description": "text pasted as a source"},
            "source_urls": {**STRS, "description": "website or YouTube URLs"},
            "source_files": {**STRS, "description": "absolute paths; PDF and audio are uploaded, .txt/.md/.csv pasted"},
            "discover": {**S, "description": "web-search query: NotebookLM finds and adds sources itself"},
            "notebook": {**S, "description": "existing notebook URL: skip creating and adding sources"},
            "title": S,
            "audio": {**B, "description": "make an Audio Overview (podcast)"},
            "slides": {**B, "description": "make a Slide Deck"},
            "video": {**B, "description": "make a Video Overview"},
            "language": {**S, "description": "output language, e.g. Russian, English"},
            "instructions": {**S, "description": "focus prompt for the Audio Overview"},
            "slides_prompt": {**S, "description": "prompt for the Slide Deck"},
            "video_prompt": {**S, "description": "what the Video Overview should focus on"},
            "audio_format": {"type": "string", "enum": ["Deep Dive", "Brief", "Critique", "Debate"]},
            "audio_length": {"type": "string", "enum": ["Short", "Default", "Long"]},
            "video_format": {"type": "string", "enum": ["Cinematic", "Explainer", "Short"]},
            "keep_outro": {**B, "description": "keep the ~2 s NotebookLM outro of a video"},
            "download_only": {**B, "description": "with notebook: just download ready artifacts"},
            "check_ru_slides": {**B, "description": "OCR check: Ukrainian-only letters in Russian slides (exit 9)"},
            "check_qr": {**B, "description": "flag fake QR codes in slides (exit 9)"},
            "timeout_s": {"type": "integer", "description": "max seconds per artifact (default 1200)"},
            **BROWSER_PROPS,
        }),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_notebooklm, "notebooklm"),
    },
    {
        "name": "generate_music",
        "title": "Gemini music (experimental)",
        "description": "Generate a music track with Gemini 'Create music' or Labs MusicFX. Experimental. Saves audio to output/." + JOB_NOTE,
        "inputSchema": _schema({
            "prompt": S,
            "surface": {"type": "string", "enum": ["gemini", "musicfx", "auto"]},
            "length": {**S, "description": "Gemini Music length chip, e.g. Short or Standard"},
            "model": {**S, "description": "Gemini Music model picker option"},
            "vocals": {**S, "description": "Gemini Music vocals option"},
            "timeout_s": {"type": "integer", "description": "max seconds to wait (default 300)"},
            **BROWSER_PROPS,
        }, ["prompt"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_generate_music, "generate_music"),
    },
    {
        "name": "youtube_upload",
        "title": "YouTube Studio upload",
        "description": "Upload a video to the owner's YouTube channel through YouTube Studio (no Data API). Publishes outside: keep visibility private unless the user asked otherwise. The video URL comes back in urls." + JOB_NOTE,
        "inputSchema": _schema({
            "video": ABS,
            "metadata": {**ABS, "description": "JSON {title, description, tags[]} from video-maker"},
            "thumbnail": {**ABS, "description": "PNG or JPG thumbnail"},
            "title": S,
            "description": S,
            "tags": STRS,
            "visibility": {"type": "string", "enum": ["private", "unlisted", "public"], "default": "private"},
            "made_for_kids": B,
            "timeout_s": {"type": "integer", "description": "max seconds for the details step (default 120)"},
            **BROWSER_PROPS,
        }, ["video"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_youtube_upload, "youtube_upload"),
    },
    {
        "name": "login",
        "title": "Check or restore the Google session",
        "description": "Open GAIA's Camoufox window on Gemini. Exit 0 at once when the session is valid; otherwise the user signs into Google in that window within wait_s seconds. Tell the user to look for the window." + JOB_NOTE,
        "inputSchema": _schema({"wait_s": {"type": "integer", "description": "seconds to wait for the sign-in (default 300)"}}),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_login, "login"),
    },
    {
        "name": "speech_tts",
        "title": "AI Studio text to speech",
        "description": "Text to speech through the Gemini API (needs the owner's GEMINI_API_KEY; billed by Google). 30 prebuilt voices (Kore, Puck, ...), the Voice Library or the owner's replicated voice alias. Writes to out_dir, which must be absolute and outside the GAIA repo." + JOB_NOTE,
        "inputSchema": _schema({
            "text": {**S, "description": "text to speak (or use text_file)"},
            "text_file": {**ABS, "description": "UTF-8 text file"},
            "voice": {**S, "description": "prebuilt voice (Kore), local alias or voice id"},
            "speakers": {**STRS, "description": "NAME=VOICE pairs for dialogue lines 'NAME: ...'"},
            "style": {**S, "description": "delivery, e.g. 'calm, warm'"},
            "model": {**S, "description": "flash-lite (default) or flash"},
            "lang": {**S, "description": "BCP-47 hint, e.g. ru-RU"},
            "format": {"type": "string", "enum": ["wav", "mp3", "flac", "ogg", "l16"]},
            "name": {**S, "description": "output base name (slug)"},
            "out_dir": ABS,
            "overwrite": B,
            "dry_run": {**B, "description": "print the request shape and a cost estimate; send nothing"},
        }, ["out_dir"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_speech_tts, "speech_tts"),
    },
    {
        "name": "speech_stt",
        "title": "AI Studio speech to text",
        "description": "Transcribe an audio file through the Gemini API (needs GEMINI_API_KEY and GAIA_AISTUDIO_PAID_PROJECT=1). Input and out_dir must be absolute and outside the GAIA repo." + JOB_NOTE,
        "inputSchema": _schema({
            "input": ABS,
            "out_dir": ABS,
            "langs": {**STRS, "description": "BCP-47 hints, e.g. ru-RU (default auto)"},
            "diarize": {**B, "description": "speaker labels, max 30 min of audio"},
            "words": {**B, "description": "word timestamps (needed for srt/vtt), max 30 min"},
            "smart": {**B, "description": "no disfluencies, formatted numbers"},
            "terms": {**STRS, "description": "custom vocabulary"},
            "formats": {"type": "array", "items": {"type": "string", "enum": ["txt", "json", "srt", "vtt"]}},
            "model": S,
            "name": S,
            "overwrite": B,
            "dry_run": B,
        }, ["input", "out_dir"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "handler": job_tool(spec_speech_stt, "speech_stt"),
    },
    {
        "name": "job_status",
        "title": "Job status",
        "description": "State of a job (queued, running, done, failed, cancelled, lost), exit code with its meaning, saved files (outputs) and the log tail. wait_s (max 50) waits for the job to finish first.",
        "inputSchema": _schema({
            "job_id": S,
            "wait_s": {"type": "integer", "description": "seconds to wait for completion, 0-50 (default 0)"},
            "log_lines": {"type": "integer", "description": "log lines to return (default 15)"},
        }, ["job_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": tool_job_status,
    },
    {
        "name": "list_jobs",
        "title": "List jobs",
        "description": "Recent jobs, newest first.",
        "inputSchema": _schema({"limit": {"type": "integer"}, "active_only": B}),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": tool_list_jobs,
    },
    {
        "name": "cancel_job",
        "title": "Cancel a job",
        "description": "Stop a queued or running job and close its browser.",
        "inputSchema": _schema({"job_id": S}, ["job_id"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        "handler": tool_cancel_job,
    },
    {
        "name": "list_outputs",
        "title": "List saved media",
        "description": "Newest files in GAIA's output/ folder (images, videos, audio, slide PDFs).",
        "inputSchema": _schema({"limit": {"type": "integer"}}),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "handler": tool_list_outputs,
    },
]
TOOL_BY_NAME = {t["name"]: t for t in TOOLS}


# --------------------------------------------------------------------------- #
# JSON-RPC over stdio
# --------------------------------------------------------------------------- #
class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def call_tool(name: str, arguments: Any) -> dict:
    tool = TOOL_BY_NAME.get(name)
    if tool is None:
        raise RpcError(-32602, f"unknown tool: {name}")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise RpcError(-32602, "arguments must be an object")
    _reap()
    try:
        data = tool["handler"](arguments)
        is_error = False
    except ToolError as exc:
        data, is_error = {"error": str(exc)}, True
    except Exception as exc:  # noqa: BLE001 - report, keep serving
        data, is_error = {"error": f"{type(exc).__name__}: {exc}"}, True
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
        "structuredContent": data,
        "isError": is_error,
    }


def handle(msg: Any) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method = msg.get("method")
    if "id" not in msg:
        return None  # notification: initialized, cancelled, ...
    rid = msg["id"]
    if method is None:
        return None  # a response to us; we send no requests
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "GAIA (Google AI Automation)", "version": server_version()},
                "instructions": INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{k: v for k, v in t.items() if k != "handler"} for t in TOOLS]}
        elif method == "tools/call":
            result = call_tool(params.get("name"), params.get("arguments"))
        else:
            raise RpcError(-32601, f"method not found: {method}")
    except RpcError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": exc.code, "message": str(exc)}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve() -> int:
    out = sys.stdout
    sys.stdout = sys.stderr  # nothing but protocol messages may reach stdout
    send_lock = threading.Lock()
    pool = ThreadPoolExecutor(max_workers=8)

    def send(obj: Any) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with send_lock:
            out.write(line + "\n")
            out.flush()

    def process(raw: Any) -> None:
        if isinstance(raw, list):
            replies = [r for r in (handle(m) for m in raw) if r is not None]
            if replies:
                send(replies)
        else:
            reply = handle(raw)
            if reply is not None:
                send(reply)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        slow = isinstance(raw, dict) and raw.get("method") == "tools/call"
        if slow:
            pool.submit(process, raw)
        else:
            process(raw)
    pool.shutdown(wait=True)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "--run-job":
        return run_job(Path(argv[1]))
    if argv and argv[0] in ("--version", "-V"):
        print(server_version())
        return 0
    if argv and argv[0] in ("--help", "-h"):
        print(__doc__)
        return 0
    return serve()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
