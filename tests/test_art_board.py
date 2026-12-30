"""CLI checks for Cycles and Bevy preview boards."""
import subprocess
import sys
from pathlib import Path

from PIL import Image

BOARD = Path(__file__).resolve().parents[1] / "bin" / "wb-art-board"


def run_board(out, *images):
    return subprocess.run(
        [sys.executable, BOARD, "--out", out, *images], text=True, capture_output=True
    )


def test_order_fitting_and_alpha(tmp_path):
    ref = tmp_path / "z.png"
    cand = tmp_path / "a.png"
    out = tmp_path / "board"
    Image.new("RGB", (2400, 1500), "red").save(ref)
    small = Image.new("RGBA", (4, 1), (255, 255, 255, 0))
    small.putpixel((0, 0), (0, 0, 0, 255))
    small.putpixel((1, 0), (255, 255, 255, 255))
    small.save(cand)
    result = run_board(out, ref, cand)
    assert result.returncode == 0, result.stderr
    assert result.stdout.index("z.png") < result.stdout.index("a.png")
    assert "54/54/54" in result.stdout
    assert "<15 50.00%" in result.stdout and ">240 50.00%" in result.stdout
    with Image.open(out / "01-1080p.png") as preview:
        assert preview.size == (1728, 1080)
    with Image.open(out / "01-800p.png") as preview:
        assert preview.size == (1280, 800)
    with Image.open(out / "02-800p.png") as preview:
        assert preview.size == small.size
        assert preview.getpixel((3, 0))[3] == 0
    with Image.open(out / "contact.png") as sheet:
        assert sheet.getpixel((sheet.width // 4, sheet.height // 2)) == (255, 0, 0)
        assert sheet.getpixel((sheet.width * 3 // 4, sheet.height // 2)) != (255, 0, 0)


def test_transparent_image_with_duplicate_basename(tmp_path):
    a = tmp_path / "frame.png"
    b = tmp_path / "another" / "frame.png"
    b.parent.mkdir()
    Image.new("RGBA", (40, 80)).save(a)
    Image.new("RGB", (40, 80), "blue").save(b)
    out = tmp_path / "board"
    result = run_board(out, a, b)
    assert result.returncode == 0, result.stderr
    assert "Fully transparent" in result.stdout
    assert "another/frame.png" in result.stdout
    with Image.open(out / "02-1080p.png") as preview:
        assert preview.getpixel((0, 0)) == (0, 0, 255, 255)


def test_no_overwrite_or_bad_frame(tmp_path):
    out = tmp_path / "board"
    out.mkdir()
    existing = out / "contact.png"
    existing.write_bytes(b"keep")
    src = tmp_path / "image.png"
    Image.new("RGB", (2, 2)).save(src)
    assert run_board(out, src).returncode != 0
    assert existing.read_bytes() == b"keep"
    bad = run_board(tmp_path / "bad", existing)
    assert bad.returncode != 0 and "contact.png" in bad.stderr
    assert "Traceback" not in bad.stderr
