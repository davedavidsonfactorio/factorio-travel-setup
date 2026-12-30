"""Exercise probe exit handling without Blender or a physical GPU."""
import os
import subprocess
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "bin" / "blender-gpu-check"


def run_probe(tmp_path, mode):
    home = tmp_path / "artist's home"
    lib = home / ".local/share/factorio-workbench/lib"
    lib.mkdir(parents=True)
    (lib / "blender_gpu.py").write_text(
        "def probe_devices(): return []\ndef configure_cycles(scene): return 'CPU'\n"
    )
    gpu = tmp_path / "nvidia-smi"
    gpu.write_text("#!/bin/sh\nexit 0\n")
    gpu.chmod(0o755)
    blender = tmp_path / "blender"
    blender.write_text("""#!/usr/bin/env python3
import os, sys
from types import SimpleNamespace
if '--version' in sys.argv:
    print('Blender 5.3.1', 'build', 'x' * 262144, sep='\\n')
    sys.exit(0)
mode = os.environ['MODE']
if mode == 'error':
    print('driver failed', file=sys.stderr)
    sys.exit(17)
if mode == 'missing':
    print('CYCLES_BACKENDS: []')
    sys.exit(0)
assert sys.argv.index('--python-exit-code') < sys.argv.index('--python-expr')
scene = SimpleNamespace(cycles=SimpleNamespace())
sys.modules['bpy'] = SimpleNamespace(context=SimpleNamespace(scene=scene))
exec(sys.argv[sys.argv.index('--python-expr') + 1])
""")
    blender.chmod(0o755)
    return subprocess.run(
        [CHECK], text=True, capture_output=True,
        env=dict(os.environ, HOME=str(home), MODE=mode, PATH=f"{tmp_path}:{os.environ['PATH']}"),
    )


def test_cpu_fallback_and_quoted_path(tmp_path):
    result = run_probe(tmp_path, "cpu")
    assert result.returncode == 0, result.stderr
    assert "CYCLES_SELECTED: CPU" in result.stdout


def test_blender_failure(tmp_path):
    result = run_probe(tmp_path, "error")
    assert result.returncode == 17
    assert "driver failed" in result.stderr


def test_missing_result(tmp_path):
    result = run_probe(tmp_path, "missing")
    assert result.returncode != 0
    assert "CYCLES_SELECTED" in result.stderr
