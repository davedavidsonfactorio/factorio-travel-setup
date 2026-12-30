"""Shared utilities for workbench tests in isolated temporary homes."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

NL = chr(10)
EM_DASH = chr(0x2014)
REPO = Path(__file__).resolve().parent.parent
_REAL_HOME = Path(os.environ.get("HOME") or os.path.expanduser("~")).resolve()


_HOST_KEYS = (
    "REVIEW_SKIP",
    "FACTORIO_AGENT_LAB_DIR",
    "FACTORIO_BIN",
    "CARGO_HOME",
    "CARGO_TARGET_DIR",
    "RUSTUP_HOME",
    "XDG_STATE_HOME",
    "AGY_STUB_LOG",
    "AGY_STUB_STATUS",
    "VIEWER_RAN_MARKER",
    "EXPECT_FAST_DEV",
    "DBUS_SESSION_BUS_ADDRESS",
    "ORCA_CLI_COMMAND",
    "ORCA_PANE_KEY",
    "ORCA_AGENT_PANE",
    "ORCA_TERMINAL_HANDLE",
    "ORCA_TASK_ID",
    "ORCA_DISPATCH_ID",
)


_REQUIRED_FAST_STUBS = (
    "orca",
    "orca-ide",
    "systemctl",
    "codex",
    "agy",
    "gemini",
    "claude",
    "blender",
    "nvidia-smi",
)


def _validate_stubs_dir(stubs: Path) -> None:
    if stubs.is_symlink() or not stubs.is_dir():
        raise ValueError(f"Invalid or symlinked host stubs directory at {stubs}")
    for name in _REQUIRED_FAST_STUBS:
        cand = stubs / name
        if cand.is_symlink():
            raise ValueError(f"Refusing symlinked stub executable at {cand}")
        if not cand.exists():
            raise ValueError(f"Missing required host stub executable at {cand}")
        st = cand.lstat()
        if not stat.S_ISREG(st.st_mode) or not os.access(cand, os.X_OK):
            raise ValueError(f"Non-regular or non-executable host stub at {cand}")


def _ensure_fast_host_stubs(base: Path) -> Path:
    if base.is_symlink():
        raise ValueError(f"Refusing symlinked stub base directory at {base}")
    stubs = base / ".wb-fast-host-stubs"
    if stubs.is_symlink():
        raise ValueError(f"Refusing symlinked host stubs directory at {stubs}")
    if stubs.exists():
        _validate_stubs_dir(stubs)
        return stubs
    stage = Path(tempfile.mkdtemp(dir=base, prefix=".wb-stubs-stage-"))
    try:
        for tool in ("orca", "orca-ide"):
            _stub(
                stage / tool,
                """#!/bin/sh
case "${1:-}" in
    --help|-h) echo 'orca worktree agent-context' ;;
    --version|-V) echo '1.4.312' ;;
    skills)
        case "${2:-}" in
            install|get) exit 0 ;;
            *) echo "unexpected unstubbed orca skills op: $*" >&2; exit 97 ;;
        esac
        ;;
    status) echo '{"ok":true,"result":{"app":{"running":false}}}' ;;
    agent)
        case "${2:-}" in
            list|installed) echo '{"ok":true,"result":{"agents":[]}}' ;;
            *) echo "unexpected unstubbed orca agent op: $*" >&2; exit 97 ;;
        esac
        ;;
    worktree)
        case "${2:-}" in
            list) echo '{"ok":true,"result":{"worktrees":[]}}' ;;
            ps) echo '{"ok":true,"result":{"worktrees":[],"terminals":[],"agents":[]}}' ;;
            agent-context) echo '{"ok":true,"result":{}}' ;;
            *) echo "unexpected unstubbed orca worktree op: $*" >&2; exit 97 ;;
        esac
        ;;
    *) echo "unexpected unstubbed orca invocation: $*" >&2; exit 97 ;;
esac
""",
            )
        _stub(
            stage / "systemctl",
            """#!/bin/sh
if [ "${1:-}" = "--version" ]; then
    echo "systemd 255 (test-stub)"
    exit 0
fi
if [ "${1:-}" != "--user" ]; then
    echo "unexpected non-user systemctl invocation in test: $*" >&2
    exit 97
fi
case "${2:-}" in
    daemon-reload|enable|disable|start|stop|restart|status|list-timers|show)
        if [ -n "${WB_TEST_SYSTEMCTL_LOG:-}" ]; then
            echo "$@" >> "$WB_TEST_SYSTEMCTL_LOG"
        fi
        exit 0
        ;;
    is-enabled)
        if [ -n "${WB_TEST_SYSTEMCTL_LOG:-}" ]; then
            echo "$@" >> "$WB_TEST_SYSTEMCTL_LOG"
        fi
        echo "enabled"
        exit 0
        ;;
    is-active)
        if [ -n "${WB_TEST_SYSTEMCTL_LOG:-}" ]; then
            echo "$@" >> "$WB_TEST_SYSTEMCTL_LOG"
        fi
        echo "active"
        exit 0
        ;;
    *)
        echo "unexpected unstubbed systemctl --user op in test: $*" >&2
        exit 97
        ;;
esac
""",
        )
        for tool in ("codex", "agy", "gemini", "claude"):
            _stub(
                stage / tool,
                f"""#!/bin/sh
if [ "${{1:-}}" = "--version" ] || [ "${{1:-}}" = "-V" ]; then
    echo "{tool} 0.0.0-test-stub"
    exit 0
fi
echo "unexpected unstubbed {tool} reviewer invocation in test: $*" >&2
exit 97
""",
            )
        for tool in ("blender", "nvidia-smi"):
            _stub(stage / tool, "#!/bin/sh\nexit 0\n")
        os.replace(stage, stubs)
    except OSError:
        shutil.rmtree(stage, ignore_errors=True)
        if not stubs.exists():
            raise
    _validate_stubs_dir(stubs)
    return stubs


def _isolated_paths(root: Path) -> dict:
    if os.pathsep in str(root):
        raise ValueError(f"Refusing test root containing PATH separator ({os.pathsep!r}): {root}")
    if root.is_symlink():
        raise ValueError(f"Refusing symlinked test root at {root}")
    runtime = root / ".runtime"
    if runtime.is_symlink():
        raise ValueError(f"Refusing symlinked runtime directory at {runtime}")
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime.chmod(0o700)
    stubs = _ensure_fast_host_stubs(root)
    rest = [
        entry
        for entry in os.get_exec_path()
        if entry
        and "linux-orca-cli-shim" not in entry
        and Path(entry).resolve() != _REAL_HOME / ".local/bin"
    ]
    paths = [str(root / ".local/bin"), str(stubs), *rest]
    return {"PATH": os.pathsep.join(dict.fromkeys(paths)), "XDG_RUNTIME_DIR": str(runtime)}


def _host_override(key: str) -> bool:
    import re

    return (
        key in _HOST_KEYS
        or key.startswith(("GIT_", "WB_", "WBTEST_", "FACTORIO_WB_", "STUB_", "FAKE_", "ORCA_"))
        or bool(re.match(r"^W[0-9]+_", key))
    )


def _ec(home: Path) -> dict:
    return _env(home, {"CODEX_HOME": str(home / ".codex")})


def _env(tmp_path: Path, extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["XDG_DATA_HOME"] = str(tmp_path / ".local" / "share")
    env.update(_isolated_paths(tmp_path))
    for k in (
        "AGY_DISABLE_AUTO_MEMORY",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "GEMINI_CLI",
        "GEMINI_CLI_HOME",
        "VAULT_DIR",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CODEX_DISABLE_AUTO_MEMORY",
        "GEMINI_CLI_DISABLE_AUTO_MEMORY",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CODEX_HOME",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CODEX_SANDBOX",
        "CODEX_CI",
    ):
        env.pop(k, None)
    for k in list(env):
        if _host_override(k):
            env.pop(k, None)
    if extra:
        env.update(extra)
    return env


@contextlib.contextmanager
def _inproc_env(env_dict: dict, extra: dict | None = None):
    saved = dict(os.environ)
    merged = dict(env_dict)
    if extra:
        merged.update(extra)
    os.environ.clear()
    os.environ.update(merged)
    try:
        yield merged
    finally:
        os.environ.clear()
        os.environ.update(saved)


AGY_STUB = NL.join(
    [
        "#!/usr/bin/env python3",
        "import json, os, sys",
        "args = sys.argv[1:]",
        "log = os.environ.get('AGY_STUB_LOG')",
        "if log:",
        "    tmp = f'{log}.{os.getpid()}.tmp'",
        "    open(tmp, 'w').write(json.dumps(args))",
        "    os.replace(tmp, log)",
        "line = sys.stdin.readline()",
        "evt = json.loads(line)",
        "assert evt['event'] == 'user' and evt['message']['content'], evt",
        "status = os.environ.get('AGY_STUB_STATUS', 'SUCCESS')",
        "print(json.dumps({'event': 'init', 'conversation_id': 'c1', 'init': {}}))",
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': status,",
        "    'response': 'Verdict: OK' + chr(10) if status == 'SUCCESS' else '', 'error': '' if status == 'SUCCESS' else 'quota exceeded'}}))",
        "",
    ]
)


def _stub(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _load_script(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


REAL_GIT = shutil.which("git") or "git"


def _g(git_bin, repo_p, env_d, *gargs):
    return subprocess.run([git_bin, "-C", str(repo_p), *gargs], env=env_d, check=True)


def _gac(repo_p, env_d, msg, *paths):
    _g(REAL_GIT, repo_p, env_d, "add", *(paths or (".",)))
    _g(REAL_GIT, repo_p, env_d, "commit", "-q", "-m", msg)


def _valid_png(pad=0):
    import struct as _s
    import zlib as _z

    def _c(t, d):
        return _s.pack(">I", len(d)) + t + d + _s.pack(">I", _z.crc32(t + d) & 0xFFFFFFFF)

    p = _c(b"tEXt", b"Comment\x00" + b"p" * pad) if pad > 0 else b""
    return (
        b"\x89PNG\r\n\x1a\n"
        + _c(b"IHDR", _s.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + p
        + _c(b"IDAT", _z.compress(b"\x00\x13\x4b\xa7"))
        + _c(b"IEND", b"")
    )


def _stub_cdx_ok(h):
    _stub(
        h / ".local" / "bin" / "codex",
        "#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n",
    )


def _run_ok(cmd, env_d, **kw):
    return subprocess.run(cmd, env=env_d, check=True, **kw)


def _run_t(cmd, env_d, **kw):
    return subprocess.run(cmd, env=env_d, capture_output=True, text=True, **kw)


def _inst_ok(env_d):
    return subprocess.run([str(REPO / "install.sh")], env=env_d, check=True, capture_output=True)


def _init_bare(b_p, env_d):
    return subprocess.run(
        [REAL_GIT, "init", "--bare", "-q", "-b", "main", str(b_p)], env=env_d, check=True
    )


def _setup_repo_cfg(r_p, b_p, env_d):
    _g(REAL_GIT, r_p, env_d, "config", "user.email", "t@example.com")
    _g(REAL_GIT, r_p, env_d, "config", "user.name", "T")
    _g(REAL_GIT, r_p, env_d, "remote", "add", "origin", str(b_p))


def _rc0(cmd, env_d, **kw):
    kw.setdefault("capture_output", True)
    return subprocess.run(cmd, env=env_d, **kw).returncode == 0


def _lbin(h, name):
    return str(h / ".local" / "bin" / name)


def _push_seed(r_p, env_d, br="main"):
    _run_ok(
        [REAL_GIT, "-C", str(r_p), "push", "-q", "-u", "origin", br],
        dict(env_d, REVIEW_SKIP="seed"),
    )


def _run_c(c, e, **k):
    return subprocess.run(c, env=e, capture_output=True, **k)


def _fast_no_orca(h):
    (h / ".local/bin").mkdir(parents=True, exist_ok=True)
    for a in ("orca", "orca-ide"):
        _stub(
            h / ".local/bin" / a,
            """#!/bin/sh
case "${1:-}" in
    --help|-h|--version|-V) exit 1 ;;
    *) echo "unexpected orca invocation under _fast_no_orca: $*" >&2; exit 97 ;;
esac
""",
        )
    for a in ("blender", "nvidia-smi"):
        _stub(h / ".local/bin" / a, "#!/bin/sh\nexit 0\n")
