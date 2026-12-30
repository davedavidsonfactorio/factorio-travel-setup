"""CLI contract with a local stand-in for the optional Khronos executable."""
import json
import os
from pathlib import Path
import struct
import subprocess

CHECK = Path(__file__).resolve().parents[1] / "bin" / "wb-glb-check"


def run_check(tmp_path, *args):
    validator = tmp_path / "gltf_validator"
    validator.write_text("""#!/usr/bin/env python3
import sys
assert sys.argv[1] == '-o'
if 'bad.glb' in sys.argv[-1]:
    print('invalid buffer', file=sys.stderr)
    sys.exit(1)
print('{"issues":{"numErrors":0,"numWarnings":0},"info":{"totalTriangleCount":2}}')
""")
    validator.chmod(0o755)
    return subprocess.run([CHECK, *args], text=True, capture_output=True,
                          env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"))


def fixture(path, **extra):
    attrs = dict(POSITION=0, NORMAL=1, TANGENT=2, TEXCOORD_0=3, **extra)
    chunk = json.dumps({"meshes": [{"primitives": [{"attributes": attrs}]}]}).encode()
    chunk += b" " * (-len(chunk) % 4)
    path.write_bytes(struct.pack("<4sIII4s", b"glTF", 2, len(chunk) + 20, len(chunk), b"JSON") + chunk)


def test_repeat(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        root.mkdir()
        fixture(root / "kit.glb", COLOR_0=4)
    result = run_check(tmp_path, a, "--repeat", b, "--trim")
    assert result.returncode == 0, result.stderr
    assert "2 tris" in result.stdout
    assert run_check(tmp_path, a, "--repeat", a).returncode
    fixture(b / "extra.glb")
    assert run_check(tmp_path, a, "--repeat", b).returncode
    (b / "extra.glb").unlink()
    fixture(b / "kit.glb", COLOR_0=5)
    assert run_check(tmp_path, a, "--repeat", b).returncode


def test_bad_streams_and_validator_failure(tmp_path):
    assert run_check(tmp_path, tmp_path).returncode
    path = tmp_path / "plain.glb"
    fixture(path)
    assert run_check(tmp_path, path).returncode == 0
    missing = run_check(tmp_path, path, "--trim")
    assert missing.returncode and "COLOR_0" in missing.stderr
    fixture(tmp_path / "bad.glb")
    failure = run_check(tmp_path, tmp_path)
    assert failure.returncode and "invalid buffer" in failure.stderr


def test_invalid_or_external(tmp_path):
    path = tmp_path / "asset.glb"
    path.write_bytes(b"glTF")
    result = run_check(tmp_path, path)
    assert result.returncode and "Traceback" not in result.stderr
    chunk = b'{"buffers":[{"uri":"linked.bin"}]}  '
    path.write_bytes(struct.pack("<4sIII4s", b"glTF", 2, len(chunk) + 20, len(chunk), b"JSON") + chunk)
    result = run_check(tmp_path, path)
    assert result.returncode and "external resource" in result.stderr
    assert list(tmp_path.glob("*.report.json")) == []
