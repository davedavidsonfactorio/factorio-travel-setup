"""Exercise the actual CLI, Git index, Cargo dep-info and UDS protocol in isolation."""
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile

import pytest

VIEWER = Path(__file__).resolve().parents[1] / "bin" / "wb-viewer"

CONFIG = """
[shots]
canonical_stems = ["hud", "hero", "detail"]
[[shots.rules]]
globs = ["shaders/*.wesl", "assets/glb/*.glb", "src/main.rs", "input bytes"]
shots = [{stem="hero", res="both"}, {stem="hero", res="800p"}]
[[shots.rules]]
globs = ["assets/glb/overlay/*.glb"]
shots = [{stem="detail", view="xray"}]
[[shots.rules]]
globs = ["hud/launcher.rs"]
shots = [{stem="hud", res="1080p", view="z+1"}]
[[shots.rules]]
globs = ["scripts/blender/export_*.py"]
requires_export_globs = ["assets/glb/item*.glb"]
shots = [{stem="hero"}]
[[shots.rules]]
globs = ["hud/pause.rs"]
uncovered = true
shots = []
"""

CARGO = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
home = Path.home()
if sys.argv[1] == "metadata":
    print(json.dumps({"packages": [{"name": "demo", "targets": [
        {"kind": ["bin"], "name": "demo-viewer"}]}], "target_directory": str(home)}))
else:
    assert sys.argv[1:] == ["build", "-p", "demo", "--bin", "demo-viewer"]
    with (home / "events").open("a") as log:
        print(json.dumps({"op":"build", "debug":os.getenv("CARGO_PROFILE_DEV_DEBUG")}), file=log)
    # Leave executable mtime unchanged to isolate the compiled-input guard.
    (home / "debug/demo-viewer.d").write_text(
        "demo-viewer: " + str(Path.cwd() / "src/main.rs").replace(" ", "\\ ") +
        " \\\n input\\ bytes\n")
"""

DAEMON = r"""#!/usr/bin/env python3
import json, os, socket, struct, time, zlib
from pathlib import Path
home = Path.home()
for key in ["VIEWER_SOCKET", "DEV_DISK_ASSETS", "DEV_GLB_OVERLAY_DIR"]:
    assert os.environ["WB_" + key] == os.environ["SKYFOUNDRY_" + key]
sock = socket.socket(socket.AF_UNIX)
sock.bind(os.environ["WB_VIEWER_SOCKET"])
sock.listen()
sock.settimeout(15)
mtime = Path(__file__).stat().st_mtime_ns
def chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag+data))
while True:
    conn, _ = sock.accept()
    with conn:
        req = json.loads(conn.makefile("rb").readline())
        op = req["op"]
        if op != "ping":
            with (home / "events").open("a") as log:
                print(json.dumps(dict(req, pid=os.getpid())), file=log)
        resp = {"ok": True}
        if op == "ping":
            resp.update(pid=os.getpid(), bin_mtime_ns=mtime, selected_adapter={
                "name":"Mock NVIDIA", "device_type":"DiscreteGpu", "backend":"Vulkan"})
        if op == "capture":
            w, h = (1280,800) if req["res"] == "800p" else (1920,1080)
            if (home / "small").exists(): w = h = 2
            data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR",struct.pack(">IIBBBBB",w,h,8,0,0,0,0))
                    + chunk(b"IDAT",zlib.compress(bytes((w+1)*h))) + chunk(b"IEND",b""))
            if (home / "corrupt").exists(): data = data[:-1] + b"\0"
            Path(req["out"]).write_bytes(data)
        if (home/op).exists():
            resp = json.loads((home/op).read_text())
            time.sleep(resp.pop("delay", 0))
        try:
            conn.sendall((json.dumps(resp)+"\n").encode())
        except BrokenPipeError:
            pass
        if op == "shutdown": break
"""


class Workspace:
    def __init__(self, home):
        self.home = home
        self.repo = home / "repo with spaces"
        self.repo.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "WB_", "CARGO_"))}
        self.env.update(HOME=str(home), PATH=f"{home}:{os.environ['PATH']}", WB_NO_SCCACHE="1",
                        WB_VIEWER_RUNTIME_DIR=str(home / "rt"), WB_PREVIEW_OVERLAY_ROOT=str(home / "ov"),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for name, script in [("cargo", CARGO), ("debug/demo-viewer", DAEMON)]:
            p = home / name
            p.parent.mkdir(exist_ok=True)
            p.write_text(script)
            p.chmod(0o755)
        self.git("init", "-q", "-b", "main")
        self.write("Cargo.toml", "[workspace]")
        for path in ["src/main.rs", "input bytes", "hud/launcher.rs", "assets/glb/item.glb"]:
            self.write(path)
        self.write(".wb.toml", CONFIG)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "feature")

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.org", *args],
                       cwd=self.repo, env=self.env, check=True)

    def write(self, name, data="initial"):
        p = self.repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)

    def run(self, *args, code=0):
        result = subprocess.run([VIEWER, *args, "--repo", self.repo], cwd=self.home, env=self.env,
                                timeout=10, capture_output=True, text=True)
        assert result.returncode == code, result.stdout + result.stderr
        return result

    def events(self):
        return [json.loads(line) for line in (self.home / "events").read_text().splitlines()]


@pytest.fixture
def ws():
    # Keep socket paths below the Linux sockaddr_un limit.
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        workspace = Workspace(Path(tmp))
        try:
            yield workspace
        finally:
            if list((workspace.home / "rt").glob("*.sock")):
                workspace.run("stop")


def test_selection_and_capture(ws):
    ws.write("shaders/new one.wesl")
    ws.git("add", ".")
    ws.git("commit", "-qm", "shader")
    ws.write("assets/glb/item.glb", "staged")
    ws.git("add", ".")
    ws.write("hud/launcher.rs", "dirty")
    ws.write("shaders/other.wesl")
    overlay = Path(ws.run("overlay-dir").stdout.strip())
    (overlay / "overlay").mkdir()
    (overlay / "overlay/extra.glb").touch()
    ws.env.update(GIT_DIR="/nonexistent", GIT_INDEX_FILE="/nonexistent")
    plan = json.loads(ws.run("--changed-shots", "--explain", "--json").stdout)
    expected = [("hud", "1080p", "z+1"), ("hero", "800p", "z0"),
                ("hero", "1080p", "z0"), ("detail", "800p", "xray")]
    assert [(s["stem"], s["res"], s["view"]) for s in plan["selected_shots"]] == expected
    assert list(plan["provenance"]) == sorted(["shaders/new one.wesl", "assets/glb/item.glb",
                                               "hud/launcher.rs", "shaders/other.wesl",
                                               "assets/glb/overlay/extra.glb"])
    assert plan["provenance"]["shaders/new one.wesl"] == plan["selected_shots"][1:3]
    assert not plan["requires_export"] and not plan["uncovered_paths"]
    assert not (ws.home / "events").exists()
    assert "extra.glb" not in ws.run("changed-shots", "--no-overlay", "--explain").stdout
    assert "new one.wesl" not in ws.run("changed-shots", "--base", "HEAD", "--explain").stdout
    ws.run("changed-shots", "--base", "missing-ref", code=2)
    out = ws.home / "out"
    ws.run("changed-shots", "--capture", "--out-dir", out, "--board")
    events = ws.events()
    assert [e["op"] for e in events] == ["build", "reload"] + ["capture"] * 4
    assert [(e["shot"], e["res"], e["view"]) for e in events[2:] if not e["reload"]] == expected
    assert len(list(out.glob("*.png"))) == 4
    assert (out / "board/contact.png").is_file()


def test_refuse_missing_exports_and_uncovered(ws):
    for name in ("README.md", "AGENTS.md", "DECISIONS.md", "docs/a", "tests/b", "scripts/test_x.py", "src/foo_tests.rs"):
        ws.write(name)
    assert json.loads(ws.run("changed-shots", "--json", "--capture").stdout)["status"] == "no_visual_impact"
    ws.write("scripts/blender/export_r34_a.py")
    assert json.loads(ws.run("changed-shots", "--json").stdout)["requires_export"]
    assert "item*.glb" in ws.run("changed-shots", "--capture", code=2).stderr
    (ws.repo / "assets/glb/item.glb").unlink()
    ws.run("changed-shots", "--capture", code=2)
    (Path(ws.run("overlay-dir").stdout.strip())/"item.glb").touch()
    ws.run("changed-shots", "--no-overlay", "--capture", code=2)
    ws.write("hud/pause.rs")
    ws.write("other.rs")
    plan = json.loads(ws.run("changed-shots", "--json").stdout)
    assert not plan["requires_export"] and plan["uncovered_paths"] == ["hud/pause.rs", "other.rs"]
    assert "fixture" in ws.run("changed-shots", "--capture", code=2).stderr
    assert not (ws.home / "events").exists()
    ws.run("changed-shots", "--capture", "--allow-partial")
    assert list((ws.home / "rt").glob("shots-*/*.png"))


def test_rebuild_even_if_mtime_unchanged(ws):
    ws.run("shot", "hero")
    ws.run("shot", "hero")
    ws.write("input bytes", "included")
    ws.run("shot", "hero")
    ws.write("src/main.rs", "compiled")
    ws.run("changed-shots", "--capture")
    ws.write(".cargo/config.toml", "[build]")
    ws.run("shot", "hero")
    events = ws.events()
    assert [e["op"] for e in events] == [
        "build", "capture", "capture", "build", "shutdown", "capture",
        "build", "shutdown", "reload", "capture", "capture", "build", "shutdown", "capture"]
    assert all(e["debug"] == "line-tables-only" for e in events if e["op"] == "build")
    assert len({e["pid"] for e in events if e["op"] == "capture"}) == 4
    assert len(json.loads(next((ws.home / "rt").glob("*.build.json")).read_text())["compiled_inputs_sha256"]) == 64


def test_dirty_rpc_refusal_and_timeout(ws):
    ws.write("shaders/x.wesl")
    error = {"ok": False, "error": "reload_failed_dirty_disk_asset", "detail": "WESL type error line 42"}
    (ws.home / "capture").write_text(json.dumps(error))
    (ws.home / "reload").write_text(json.dumps(error))
    for args in [("shot", "hero"), ("changed-shots", "--capture"), ("reload",)]:
        result = ws.run(*args, code=1)
        assert error["error"] in result.stderr and error["detail"] in result.stderr
    assert [e["op"] for e in ws.events()] == ["build", "capture", "reload", "reload"]
    (ws.home / "reload").unlink()
    for flag in [{"stale_generation": True}, {"active_reload_error": {"detail": "GLB invalid"}}]:
        (ws.home / "capture").write_text(json.dumps(dict(flag, ok=True)))
        assert next(iter(flag)) in ws.run("changed-shots", "--capture", code=1).stderr
    (ws.home / "capture").write_text('{"ok":true,"delay":0.35}')
    ws.run("shot", "hero", "--timeout", "0.1", code=1)
    assert not list((ws.home / "rt").rglob("*.png"))


@pytest.mark.parametrize("flag,diagnostic", [("small", "dimensions"), ("corrupt", "CRC")])
def test_bad_png(ws, flag, diagnostic):
    ws.write("shaders/x.wesl")
    (ws.home/flag).touch()
    assert diagnostic in ws.run("changed-shots", "--capture", code=1).stderr
    assert not list((ws.home / "rt").rglob("*.png"))


def test_startup_timeout(ws):
    (ws.home / "ping").write_text('{"ok":true,"delay":0.6}')
    assert "timed out waiting 0.1s" in ws.run("start", "--timeout", "0.1", code=2).stderr
    assert not list((ws.home / "rt").glob("*.build.json"))


@pytest.fixture
def viewer(ws, monkeypatch):
    # Keep in-process CLI imports isolated just like the subprocess tests.
    monkeypatch.setenv("HOME", str(ws.home))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    return runpy.run_path(str(VIEWER))


def test_cli_and_owner_checks(ws, viewer, monkeypatch):
    assert "--view" in ws.run("shot", "hero", "--view", "z3", code=2).stderr
    ws.run("start", "--timeout", "nan", code=2)
    assert not (ws.home / "events").exists()
    overlay = Path(ws.run("overlay-dir").stdout.strip())
    rt = ws.home / "rt"
    rt.mkdir(exist_ok=True)
    for path, sub in [(rt, "status"), (overlay, "overlay-dir")]:
        path.chmod(0o500)
        ws.run(sub, code=1 if sub == "status" else 0)
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        path.rmdir()
        path.symlink_to(ws.repo)
        assert "symlink" in ws.run(sub, code=2).stderr
        path.unlink()
        path.mkdir(mode=0o700)
    other_uid = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: other_uid)
    for path in [rt, overlay]:
        with pytest.raises(ValueError, match="owned"):
            viewer["_ensure_owner_0700_dir"](str(path))


def test_missing_dep_info_hashes_dirty_rust(ws, viewer, monkeypatch):
    fingerprint = viewer["compiled_inputs_sha256"]
    ws.write("src/main.rs", "first")
    before = fingerprint(ws.repo, ws.home / "no-dep")
    ws.write("src/main.rs", "second")
    after_src = fingerprint(ws.repo, ws.home / "no-dep")
    assert before != after_src
    # Changing member Cargo.toml or RUSTFLAGS also invalidates fingerprint, while external registry path in .d is skipped.
    ws.write("crates/sub/Cargo.toml", '[package]\nname = "sub"\nversion = "0.1.0"\n')
    after_member = fingerprint(ws.repo, ws.home / "no-dep")
    assert after_member != after_src
    monkeypatch.setenv("RUSTFLAGS", "-C target-cpu=native")
    assert fingerprint(ws.repo, ws.home / "no-dep") != after_member
