"""Offline tests for gaia_mcp.py: MCP protocol, job queue, session lock, cancel.

The server runs as a real stdio subprocess against a fake GAIA checkout whose
scripts only write files and exit, so no browser, network or Google session is used.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[2] / "gaia_mcp.py"

FAKE_BROWSER_SCRIPT = textwrap.dedent('''
    import sys, time, pathlib
    args = sys.argv[1:]
    prompt = ""
    if "--prompt-file" in args:
        prompt = pathlib.Path(args[args.index("--prompt-file") + 1]).read_text()
    print("fake start", flush=True)
    if "SLEEP" in prompt:
        time.sleep(float(prompt.split("SLEEP")[1].split()[0]))
    if "FAIL3" in prompt:
        print("not logged in", flush=True)
        sys.exit(3)
    out = pathlib.Path(__file__).parent / "output"
    out.mkdir(exist_ok=True)
    f = out / f"{time.time_ns()}_1.png"
    f.write_text(prompt)
    print(f"Done. Saved 1 file(s) to {out}", flush=True)
''')

FAKE_YT = textwrap.dedent('''
    print("Done. Uploaded (private): https://youtu.be/abc123XYZ", flush=True)
''')

FAKE_SPEECH = textwrap.dedent('''
    import sys, pathlib
    args = sys.argv[1:]
    out = pathlib.Path(args[args.index("--out-dir") + 1])
    out.mkdir(parents=True, exist_ok=True)
    text = pathlib.Path(args[args.index("--text-file") + 1]).read_text()
    (out / "tts-0001.wav").write_bytes(b"RIFF" + str(len(text)).encode())
    print("wrote 1 file", flush=True)
''')


@pytest.fixture()
def env(tmp_path):
    home = tmp_path / "gaia"
    home.mkdir()
    for name in ("gemini_image_gen.py", "gemini_video_gen.py", "login_camoufox.py"):
        (home / name).write_text(FAKE_BROWSER_SCRIPT)
    (home / "youtube_upload.py").write_text(FAKE_YT)
    (home / "aistudio_speech.py").write_text(FAKE_SPEECH)
    e = dict(os.environ, GAIA_HOME=str(home), GAIA_MCP_STATE=str(tmp_path / "state"),
             GAIA_PYTHON=sys.executable)
    return {"home": home, "env": e, "tmp": tmp_path}


class Client:
    def __init__(self, env):
        self.p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
        self.n = 0

    def send_raw(self, line: str):
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()

    def recv(self):
        line = self.p.stdout.readline()
        assert line, self.p.stderr.read()
        return json.loads(line)

    def request(self, method, params=None):
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg))
        reply = self.recv()
        assert reply["id"] == self.n
        return reply

    def tool(self, name, **arguments):
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        return reply["result"]

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=10)


@pytest.fixture()
def client(env):
    c = Client(env["env"])
    c.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "pytest", "version": "0"}})
    c.send_raw(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    yield c
    c.close()


def wait_done(client, job_id, limit=40):
    deadline = time.time() + limit
    while time.time() < deadline:
        res = client.tool("job_status", job_id=job_id, wait_s=5, log_lines=20)["structuredContent"]
        if res["state"] not in ("queued", "running"):
            return res
    raise AssertionError(f"job {job_id} did not finish")


def test_initialize_negotiates_and_reports_version(env):
    c = Client(env["env"])
    try:
        r = c.request("initialize", {"protocolVersion": "2025-06-18"})["result"]
        assert r["protocolVersion"] == "2025-06-18"
        assert r["serverInfo"]["name"] == "gaia"
        assert r["serverInfo"]["version"] not in ("", "0.0.0")
        assert "job_status" in r["instructions"]
        assert r["capabilities"] == {"tools": {"listChanged": False}}
        r2 = c.request("initialize", {"protocolVersion": "1999-01-01"})["result"]
        assert r2["protocolVersion"] == "2025-11-25"
    finally:
        c.close()


def test_tools_list_schemas(client):
    tools = client.request("tools/list")["result"]["tools"]
    names = [t["name"] for t in tools]
    assert len(names) == len(set(names))
    for t in tools:
        assert "handler" not in t
        s = t["inputSchema"]
        assert s["type"] == "object"
        for req in s.get("required", []):
            assert req in s["properties"], (t["name"], req)
    assert {"status", "generate_image", "generate_video", "flow_video", "notebooklm", "generate_music",
            "youtube_upload", "login", "speech_tts", "speech_stt", "job_status", "list_jobs",
            "cancel_job", "list_outputs"} <= set(names)


def test_protocol_errors(client):
    assert client.request("ping")["result"] == {}
    assert client.request("resources/list")["error"]["code"] == -32601
    assert client.request("tools/call", {"name": "nope", "arguments": {}})["error"]["code"] == -32602
    client.send_raw("{not json")
    assert client.recv()["error"]["code"] == -32700


def test_validation_errors_are_tool_errors(client):
    r = client.tool("generate_image", prompt="  ")
    assert r["isError"] and "prompt is required" in r["structuredContent"]["error"]
    r = client.tool("generate_video", prompt="x", image="relative.png")
    assert r["isError"] and "absolute" in r["structuredContent"]["error"]
    r = client.tool("notebooklm", audio=True)
    assert r["isError"] and "source" in r["structuredContent"]["error"]
    r = client.tool("youtube_upload", video="/nonexistent/clip.mp4")
    assert r["isError"]
    r = client.tool("job_status", job_id="../../etc")
    assert r["isError"]


def test_image_job_saves_output(client, env):
    prompt = "a red fox\nin deep snow"
    r = client.tool("generate_image", prompt=prompt)
    assert not r["isError"]
    job = r["structuredContent"]
    assert job["state"] in ("queued", "running")
    done = wait_done(client, job["job_id"])
    assert done["state"] == "done" and done["exit_code"] == 0 and done["meaning"] == "ok"
    assert len(done["outputs"]) == 1
    out = Path(done["outputs"][0])
    assert out.parent == env["home"] / "output" and out.read_text() == prompt
    assert any("Done." in ln for ln in done["log_tail"])
    listed = client.tool("list_outputs")["structuredContent"]["files"]
    assert listed[0]["path"] == str(out)


def test_exit_code_meaning(client):
    job = client.tool("generate_image", prompt="FAIL3")["structuredContent"]
    done = wait_done(client, job["job_id"])
    assert done["state"] == "failed" and done["exit_code"] == 3
    assert "login" in done["meaning"]


def test_browser_jobs_run_one_at_a_time(client):
    a = client.tool("generate_image", prompt="first SLEEP 2")["structuredContent"]
    b = client.tool("generate_video", prompt="second SLEEP 0.1")["structuredContent"]
    time.sleep(1.0)
    mid = client.tool("job_status", job_id=b["job_id"])["structuredContent"]
    assert mid["state"] == "queued" and mid["jobs_ahead"] == 1
    da, db = wait_done(client, a["job_id"]), wait_done(client, b["job_id"])
    assert da["state"] == db["state"] == "done"
    assert db["started_at"] >= da["finished_at"]


def test_cancel_running_and_queued(client):
    a = client.tool("generate_image", prompt="SLEEP 60")["structuredContent"]
    b = client.tool("generate_image", prompt="SLEEP 60")["structuredContent"]
    time.sleep(1.5)
    cb = client.tool("cancel_job", job_id=b["job_id"])["structuredContent"]
    assert cb["state"] == "cancelled"
    t0 = time.time()
    ca = client.tool("cancel_job", job_id=a["job_id"])["structuredContent"]
    assert ca["state"] == "cancelled" and time.time() - t0 < 15
    c = client.tool("generate_image", prompt="after cancel")["structuredContent"]
    assert wait_done(client, c["job_id"])["state"] == "done"


def test_youtube_url_and_private_default(client, env):
    video = env["tmp"] / "clip.mp4"
    video.write_bytes(b"0")
    job = client.tool("youtube_upload", video=str(video))["structuredContent"]
    done = wait_done(client, job["job_id"])
    assert done["urls"] == ["https://youtu.be/abc123XYZ"]
    spec = json.loads((Path(env["env"]["GAIA_MCP_STATE"]) / "jobs" / job["job_id"] / "job.json").read_text())
    cmd = spec["command"]
    assert cmd[cmd.index("--visibility") + 1] == "private"


def test_tts_text_file_is_private_and_removed(client, env):
    out_dir = env["tmp"] / "speech-out"
    job = client.tool("speech_tts", text="secret words", voice="Kore", out_dir=str(out_dir))["structuredContent"]
    done = wait_done(client, job["job_id"])
    assert done["state"] == "done"
    assert done["outputs"] == [str(out_dir / "tts-0001.wav")]
    job_dir = Path(env["env"]["GAIA_MCP_STATE"]) / "jobs" / job["job_id"]
    assert not (job_dir / "tts.txt").exists()
    assert "secret words" not in (job_dir / "job.json").read_text()


def test_lost_runner_is_reported(client, env):
    job = client.tool("generate_image", prompt="x")["structuredContent"]
    wait_done(client, job["job_id"])
    state = Path(env["env"]["GAIA_MCP_STATE"]) / "jobs" / job["job_id"] / "state.json"
    state.write_text(json.dumps({"state": "running", "pid": 999_999}))
    assert client.tool("job_status", job_id=job["job_id"])["structuredContent"]["state"] == "lost"


def test_status_tool(client, env):
    s = client.tool("status")["structuredContent"]
    assert s["repo"] == str(env["home"]) and s["runtime"]["source"] == "GAIA_PYTHON"
    assert s["session"]["profile_present"] is False
