"""Diff-aware workbench test selection and reusable clean-tree receipts."""

from __future__ import annotations

import fcntl
import hashlib
import json
from optparse import OptionParser
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

_SELF_LIB_DIR = str(Path(__file__).resolve().parent)
if _SELF_LIB_DIR not in sys.path:
    sys.path.insert(0, _SELF_LIB_DIR)

import wbconf


SCHEMA = 1
INTEGRATION_REFS = (
    "refs/remotes/origin/main",
    "refs/heads/main",
    "refs/remotes/origin/master",
    "refs/heads/master",
)
PYTEST_CONFIGS = (
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
    "pyproject.toml", "setup.cfg", "tox.ini",
)
PYTHON_SHARED = {
    "install.py", "install.sh", "bootstrap-ubuntu.sh", "lib/wbconf.py",
    "lib/wbhook.py", "tests/conftest.py", "tests/_wb_test_helpers.py",
    "tests/test_setup.py", *PYTEST_CONFIGS,
}
RUST_SHARED = {"Cargo.toml", "Cargo.lock", "config.toml", ".config/nextest.toml"}
DEFAULT_PYTEST_NORECURSEDIRS = (
    ".*", "build", "dist", "CVS", "_darcs", "{arch}", "*.egg", "venv", "node_modules",
)


def _abs_nonresolving(base, raw):
    return os.path.normpath(os.path.join(str(base), raw))


def _abs_search_path(root, raw_path):
    if not raw_path:
        return raw_path
    base = os.path.abspath(str(root))
    out = []
    for entry in raw_path.split(os.pathsep):
        if entry == "":
            out.append(base)
        else:
            expanded = os.path.expanduser(entry)
            if os.path.isabs(expanded):
                out.append(os.path.normpath(expanded))
            else:
                out.append(_abs_nonresolving(base, expanded))
    return os.pathsep.join(out)


def normalized_repo_env(root):
    base = os.path.abspath(str(root))
    env = wbconf.scrub_git_context_env()
    for internal_key in list(env):
        if internal_key.startswith("WBTEST_"):
            env.pop(internal_key, None)
    if "PATH" in env:
        env["PATH"] = _abs_search_path(base, env["PATH"])
    if env.get("PYTHONPATH"):
        env["PYTHONPATH"] = _abs_search_path(base, env["PYTHONPATH"])
    for key in ("FACTORIO_BIN", "CARGO_HOME", "RUSTUP_HOME"):
        val = env.get(key)
        if val:
            expanded = os.path.expanduser(val)
            if not os.path.isabs(expanded):
                env[key] = _abs_nonresolving(base, expanded)
    return env


def resolve_exec_in_repo(root, name, env=None):
    """Preserve symlink pathname for argv[0] dispatch (venv python, cargo->rustup)."""
    if not name:
        return None
    base = os.path.abspath(str(root))
    expanded = os.path.expanduser(name)
    if os.path.dirname(expanded):
        cand = os.path.normpath(expanded) if os.path.isabs(expanded) else _abs_nonresolving(base, expanded)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
        return None
    search_path = (env if env is not None else normalized_repo_env(base)).get("PATH")
    found = shutil.which(expanded, path=search_path)
    return os.path.abspath(found) if found else None


def git(root, *args, optional=False):
    env = wbconf.scrub_git_context_env()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    result = subprocess.run(
        ["git", "--no-replace-objects", *args], cwd=root, env=env,
        capture_output=True,
    )
    if result.returncode:
        if optional:
            return ""
        raise ValueError(os.fsdecode(result.stderr).strip() or f"git {args[0]} failed")
    return os.fsdecode(result.stdout).removesuffix("\n")


def snapshot(root):
    """Return one commit/tree pair, including a sentinel for an unborn branch."""
    pair = git(root, "rev-parse", "HEAD", "HEAD^{tree}", optional=True)
    if not pair:
        return "", ""
    head, tree = pair.splitlines()
    return head, tree


def clean(root):
    if git(root, "status", "--porcelain", "--ignore-submodules=none", "--untracked-files=normal"):
        return False
    if git(root, "config", "--bool", "core.sparseCheckout", optional=True).strip().lower() == "true":
        return False
    if git(root, "for-each-ref", "--format=%(refname)", "refs/replace", optional=True).strip():
        return False
    tracked = git(root, "ls-files", "-v", "--stage", "-z")
    for entry in tracked.split("\0"):
        if not entry:
            continue
        if not entry.startswith("H "):
            return False
        if not entry.startswith("H 160000 "):
            continue
        meta, sep, sub_rel = entry.partition("\t")
        if not sep or not sub_rel:
            return False
        parts = meta.split()
        if len(parts) < 3:
            return False
        expected_oid = parts[2]
        sub_dir = root / sub_rel
        if not (sub_dir / ".git").exists():
            return False
        if git(sub_dir, "rev-parse", "HEAD", optional=True) != expected_oid:
            return False
        if not clean(sub_dir):
            return False
    return True


class InvalidBase(ValueError):
    pass


def integration_base(root, head, explicit):
    if explicit is not None:
        oid = git(root, "rev-parse", "--verify", "--end-of-options",
                  f"{explicit}^{{commit}}", optional=True)
        if not oid:
            raise InvalidBase(f"invalid --base {explicit!r}")
        mb = git(root, "merge-base", oid, head, optional=True) if head else ""
        if head and not mb:
            raise InvalidBase(f"--base {explicit!r} has no merge-base with HEAD")
        return mb
    if not head:
        return ""
    raw_refs = git(
        root, "for-each-ref", "--format=%(refname) %(objectname)",
        *INTEGRATION_REFS, optional=True,
    )
    found = {}
    for line in raw_refs.splitlines():
        parts = line.split()
        if len(parts) == 2:
            found[parts[0]] = parts[1]
    for ref in INTEGRATION_REFS:
        oid = found.get(ref)
        if oid:
            return git(root, "merge-base", oid, head, optional=True)
    return ""


def changed_paths(root, base, head):
    paths = set()

    def include_diff(*args):
        raw = git(
            root, "diff", "--name-status", "-z", "--ignore-submodules=none",
            "--find-copies-harder", "--no-rename-empty", *args, "--",
        )
        fields = iter(raw.split("\0"))
        for status in fields:
            if status:
                paths.add(next(fields))
                if status.startswith(("R", "C")):
                    paths.add(next(fields))

    if base and base != head:
        include_diff(f"{base}..{head}")
    include_diff("--cached")
    include_diff()
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    paths.update(filter(None, untracked.split("\0")))
    return sorted(paths)


def read_object(path):
    try:
        data = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_toml(text, name):
    for module in ("tomllib", "tomli"):
        try:
            parser = __import__(module)
        except ImportError:
            continue
        try:
            return parser.loads(text)
        except ValueError as error:
            raise ValueError(f"invalid {name}: {error}") from error
    raise ValueError(f"cannot validate {name} without tomllib or tomli")


def is_pytest_module(name):
    base = name.rsplit("/", 1)[-1] if "/" in name else name
    return base.endswith(".py") and (base.startswith("test_") or base.endswith("_test.py"))


def is_doctest_file(name):
    base = name.rsplit("/", 1)[-1] if "/" in name else name
    return base.startswith("test") and base.endswith(".txt")


def list_non_ignored(root):
    raw = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return {rel for rel in raw.split("\0") if rel}


def check_base_stacks(root, base, mod, has_tests):
    """A surviving stack may not stand in for one lost since integration."""
    lab_markers = {"src/factorio_agent_lab", "sandbox/scenarios"}
    all_base_files = [
        name for name in git(root, "ls-tree", "-r", "--name-only", "-z", base).split("\0") if name
    ]
    top_markers = {name.split("/", 1)[0] for name in all_base_files}
    has_lab_base = all(
        any(name == m or name.startswith(m + "/") for name in all_base_files)
        for m in lab_markers
    )
    if "info.json" in top_markers and not mod:
        try:
            old = json.loads(git(root, "show", f"{base}:info.json"))
        except json.JSONDecodeError:
            old = None
        if isinstance(old, dict) and "factorio_version" in old:
            raise ValueError("missing or invalid Factorio info.json")
    if "Cargo.toml" in top_markers:
        manifest = root / "Cargo.toml"
        if not manifest.is_file():
            raise ValueError("missing Cargo.toml")
        original = git(root, "show", f"{base}:Cargo.toml")
        current = manifest.read_text(encoding="utf-8")
        if current.rstrip("\n") != original:
            cargo = parse_toml(current, "Cargo.toml")
            valid = any(isinstance(cargo.get(k), dict) for k in ("package", "workspace"))
            if original.strip() and not valid:
                raise ValueError("Cargo.toml lost its package or workspace")
    if has_lab_base:
        for directory in sorted(lab_markers):
            if not (root / directory).is_dir():
                raise ValueError(f"missing Factorio lab directory {directory}")
    if not has_tests and any(is_pytest_module(name) or is_doctest_file(name) for name in all_base_files):
        raise ValueError("missing Python tests present in integration base (e.g. tests/)")


_WB_HINTS_MEMO = {}
_MANIFEST_SIDECAR_SUFFIXES = (
    ".asc", ".sig", ".gpg", ".pgp", ".minisig", ".ots", ".pem",
    ".crt", ".cer", ".der", ".p7s", ".cms", ".pub", ".dsse", ".bundle",
)


def _fast_is_manifest_basename(bname):
    if bname.endswith("glb_manifest.json") or bname == "ARCHIVE_MANIFEST.json":
        return True
    if bname == "SHA256SUMS" or bname.startswith(("SHA256SUMS.", "SHA256SUMS-", "SHA256SUMS_")):
        return not bname.lower().endswith(_MANIFEST_SIDECAR_SUFFIXES)
    return False


def _load_validated_wb_hints(root):
    toml_p = os.path.join(str(root), ".wb.toml")
    try:
        st = os.lstat(toml_p)
    except FileNotFoundError:
        return {}
    except OSError:
        st = None
    memo_key = (
        (toml_p, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        if st is not None and not os.path.islink(toml_p)
        else None
    )
    if memo_key is not None and memo_key in _WB_HINTS_MEMO:
        hints = _WB_HINTS_MEMO[memo_key]
    else:
        hints = wbconf.load_repo_config(root)
        if memo_key is not None:
            if len(_WB_HINTS_MEMO) > 64:
                _WB_HINTS_MEMO.clear()
            _WB_HINTS_MEMO[memo_key] = hints
    inv = hints.get("invariants")
    if isinstance(inv, dict) and inv.get("brand_check_script"):
        if not wbconf.is_trusted_repo(root):
            raise ValueError(
                f"untrusted repository {root} cannot execute invariants.brand_check_script"
            )
    return hints


_GLOB_REGEX_CACHE = {}


def _glob_match(rel_posix, pattern):
    rx = _GLOB_REGEX_CACHE.get(pattern)
    if rx is None:
        pat = pattern.strip("/")
        i = 0
        n = len(pat)
        parts = ["^"]
        while i < n:
            if pat.startswith("**/", i):
                parts.append("(?:.+/)?")
                i += 3
            elif pat.startswith("/**", i) and i + 3 == n:
                parts.append("(?:/.*)?")
                i += 3
            elif pat.startswith("**", i):
                parts.append(".*")
                i += 2
            elif pat[i] == "*":
                parts.append("[^/]*")
                i += 1
            elif pat[i] == "?":
                parts.append("[^/]")
                i += 1
            elif pat[i] == "[":
                j = pat.find("]", i + 1)
                if j > i:
                    inner = pat[i + 1 : j]
                    if inner.startswith("!"):
                        inner = "^" + inner[1:]
                    parts.append("[" + inner + "]")
                    i = j + 1
                else:
                    parts.append(re.escape(pat[i]))
                    i += 1
            else:
                parts.append(re.escape(pat[i]))
                i += 1
        parts.append("$")
        rx = re.compile("".join(parts))
        _GLOB_REGEX_CACHE[pattern] = rx
    return bool(rx.match(rel_posix))


def _matching_unittest_modules(root, non_ignored=None, hints=None):
    if hints is None:
        hints = _load_validated_wb_hints(root)
    globs = ((hints.get("slicing") or {}).get("python_unittest_globs") or [])
    if not globs:
        return set()
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    return {
        rel
        for rel in non_ignored
        if rel.endswith(".py") and (root / rel).is_file() and any(_glob_match(rel, g) for g in globs)
    }


def _repo_has_manifests(root, non_ignored=None, hints=None):
    if hints is None:
        hints = _load_validated_wb_hints(root)
    if isinstance(hints.get("manifests"), dict) and hints["manifests"]:
        return True
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    root_s = str(root)
    for rel in non_ignored:
        bname = rel.rsplit("/", 1)[-1] if "/" in rel else rel
        if _fast_is_manifest_basename(bname) and os.path.isfile(os.path.join(root_s, rel)):
            return True
    return False


def _wesl_report_status(root, non_ignored=None, hints=None):
    if hints is None:
        hints = _load_validated_wb_hints(root)
    notes = []
    wesl_status = None
    has_wb_toml = (root / ".wb.toml").is_file()
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    has_wesl_files = any(rel.endswith(".wesl") for rel in non_ignored)
    if isinstance(hints.get("wesl"), dict):
        if resolve_exec_in_repo(root, "wb-wesl-check"):
            wesl_status = "enabled"
        else:
            wesl_status = "skipped_missing_binary"
            notes.append("skipped_missing_wesl_binary")
    elif has_wb_toml or has_wesl_files:
        wesl_status = "skipped_no_wesl_config"
        notes.append("skipped_no_wesl_config")
    return wesl_status, notes


def _strip_rust_comments(text):
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    out_lines = []
    for ln in text.splitlines():
        pos = ln.find("//")
        out_lines.append(ln[:pos] if pos >= 0 else ln)
    return "\n".join(out_lines)


def _parse_int_or_ident(expr):
    s = expr.strip().rstrip(",").strip()
    while s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
    m_num = re.fullmatch(
        r"([+-]?(?:0x[0-9a-fA-F_]+|0b[01_]+|0o[0-7_]+|\d[\d_]*))(?:[iu](?:8|16|32|64|128|size))?",
        s,
    )
    if m_num:
        raw_lit = m_num.group(1).replace("_", "")
        return ("int", int(raw_lit, 0))
    m_cast = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s+as\s+[A-Za-z0-9_]+$", s)
    if m_cast:
        return ("ident", m_cast.group(1))
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
        return ("ident", s)
    return (None, None)


def check_declarative_invariants(repo_root):
    import wbverify

    root = Path(repo_root).resolve()
    hints = _load_validated_wb_hints(root)
    inv = hints.get("invariants")
    if not isinstance(inv, dict):
        return

    core_crates = inv.get("core_crates_no_engine_deps") or []
    if core_crates:
        disallowed = tuple(inv.get("disallowed_dep_prefixes") or ["bevy", "wgpu"])
        lock_path = root / "Cargo.lock"
        if not lock_path.is_file():
            raise ValueError("invariant failed: Cargo.lock missing for core_crates_no_engine_deps")
        lock_doc = parse_toml(lock_path.read_text(encoding="utf-8"), "Cargo.lock")
        pkg_deps = {}
        by_name = {}
        for pkg in lock_doc.get("package") or ():
            if not isinstance(pkg, dict):
                continue
            pname = pkg.get("name")
            pver = str(pkg.get("version") or "")
            if not isinstance(pname, str) or not pname:
                continue
            key = (pname, pver)
            by_name.setdefault(pname, []).append(key)
            pkg_deps[key] = [d for d in (pkg.get("dependencies") or ()) if isinstance(d, str) and d.strip()]
        for cc in core_crates:
            seeds = by_name.get(cc)
            if not seeds:
                raise ValueError(f"invariant failed: core crate {cc!r} not found in Cargo.lock")
            visited = set(seeds)
            queue = list(seeds)
            while queue:
                cur = queue.pop(0)
                for raw_dep in pkg_deps.get(cur, ()):
                    parts = raw_dep.split()
                    if not parts:
                        continue
                    dname = parts[0]
                    for pfx in disallowed:
                        if dname.startswith(pfx):
                            raise ValueError(
                                f"invariant failed: core crate {cc!r} transitively depends on disallowed crate {dname!r} (prefix {pfx!r})"
                            )
                    if len(parts) >= 2 and not parts[1].startswith("(") and (dname, parts[1]) in pkg_deps:
                        targets = [(dname, parts[1])]
                    else:
                        targets = by_name.get(dname, [])
                    for tgt in targets:
                        if tgt not in visited:
                            visited.add(tgt)
                            queue.append(tgt)

    ssc = inv.get("save_schema_check")
    if isinstance(ssc, dict):
        sf = root / ssc["file"]
        if sf.is_symlink() or not sf.is_file() or not sf.resolve().is_relative_to(root):
            raise ValueError(f"invariant failed: save_schema_check file {ssc['file']!r} missing or invalid")
        cleaned = _strip_rust_comments(sf.read_text(encoding="utf-8"))
        bindings = {}
        for m_rust in re.finditer(
            r"(?:\bpub(?:\s*\([^)]*\))?\s+)?\bconst\s+([A-Za-z_][A-Za-z0-9_]*)\s*:[^=;]+=\s*([^;]+);",
            cleaned,
        ):
            bindings[m_rust.group(1)] = m_rust.group(2)
        for m_py in re.finditer(
            r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?::\s*[A-Za-z0-9_]+\s*)?=\s*([^\n#;]+)",
            cleaned,
            flags=re.MULTILINE,
        ):
            bindings.setdefault(m_py.group(1), m_py.group(2))
        cur_sym = ssc["const"]
        resolved_val = None
        seen_syms = set()
        for _ in range(12):
            if cur_sym in seen_syms or cur_sym not in bindings:
                break
            seen_syms.add(cur_sym)
            kind, val = _parse_int_or_ident(bindings[cur_sym])
            if kind == "int":
                resolved_val = val
                break
            if kind == "ident":
                cur_sym = val
            else:
                break
        if resolved_val is None:
            raise ValueError(
                f"invariant failed: constant {ssc['const']!r} not found or non-integer in {ssc['file']!r}"
            )
        if resolved_val != ssc["value"]:
            raise ValueError(
                f"invariant failed: {ssc['file']}:{ssc['const']} == {resolved_val} (expected {ssc['value']})"
            )

    if "max_wesl_files" in inv:
        wdir_rel = (inv.get("wesl_dir") or (hints.get("wesl") or {}).get("shader_dir") or "shaders").rstrip("/")
        wdir = root / wdir_rel
        if wdir.is_symlink() or not wdir.is_dir() or not wdir.resolve().is_relative_to(root):
            raise ValueError(f"invariant failed: wesl_dir {wdir_rel!r} missing or outside repository")
        wesl_files = [p for p in wdir.rglob("*.wesl") if p.is_file() or p.is_symlink()]
        if len(wesl_files) > inv["max_wesl_files"]:
            raise ValueError(
                f"invariant failed: {len(wesl_files)} .wesl files in {wdir_rel!r} exceeds max_wesl_files={inv['max_wesl_files']}"
            )

    tracked_glbs = [
        p for p in git(root, "ls-files", "-z", "--", "*.glb", ":(glob)**/*.glb", optional=True).split("\0") if p
    ]
    asset_pfxs = [p.rstrip("/") for p in ((hints.get("slicing") or {}).get("asset_prefixes") or [])]
    if asset_pfxs:
        for rel in list_non_ignored(root):
            if rel.endswith(".glb") and any(rel == pfx or rel.startswith(pfx + "/") for pfx in asset_pfxs):
                if rel not in tracked_glbs:
                    tracked_glbs.append(rel)
    for rel_glb in sorted(set(tracked_glbs)):
        gpath = root / rel_glb
        if not os.path.lexists(gpath):
            continue
        state_g, detail_g = wbverify.inspect_glb_preview_file(str(gpath), strict_glb=True)
        if state_g != "clean":
            raise ValueError(f"invariant failed: GLB {rel_glb!r} ({state_g}): {detail_g}")


def detect(root, base, non_ignored=None):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    hints = _load_validated_wb_hints(root)
    unittest_mods = _matching_unittest_modules(root, non_ignored=non_ignored, hints=hints)
    lab = (root / "src/factorio_agent_lab").is_dir() and (
        root / "sandbox/scenarios"
    ).is_dir()
    info = read_object(root / "info.json")
    mod = "factorio_version" in info
    has_tests = bool(
        _non_ignored_python_test_modules(root, non_ignored)
        or _non_ignored_doctests(root, non_ignored)
    )
    if base:
        check_base_stacks(root, base, mod, has_tests or bool(unittest_mods))
    if mod and not lab:
        mod_name = info.get("name")
        if not isinstance(mod_name, str) or not mod_name.strip():
            raise ValueError("missing or invalid Factorio mod name in info.json")
    stacks = []
    if lab or mod:
        stacks.append("factorio")
    if (root / "Cargo.toml").is_file():
        stacks.append("rust")
    has_py_cfg = any((root / cfg).is_file() for cfg in ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"))
    if not has_py_cfg:
        for multi_cfg in ("pyproject.toml", "setup.cfg", "tox.ini"):
            cand_mc = root / multi_cfg
            if cand_mc.is_file() and any(bool(sec) for sec in pytest_config_sections(cand_mc)):
                has_py_cfg = True
                break
    if has_py_cfg or has_tests:
        stacks.append("python")
    elif not stacks and unittest_mods:
        stacks.append("python-unittest")
    if not stacks:
        raise ValueError("no supported Python, Cargo or Factorio stack found")
    return stacks, lab


def _target_required_features(target):
    if not isinstance(target, dict):
        return ()
    return tuple(sorted({
        feat.strip()
        for feat in (target.get("required-features") or ())
        if isinstance(feat, str) and feat.strip()
    }))


def _target_is_testable(target):
    if not isinstance(target, dict):
        return True
    kinds = set(target.get("kind") or ())
    if kinds == {"custom-build"}:
        return False
    if target.get("doctest") is True:
        return True
    if "test" in target:
        return target["test"] is not False
    return True


def _package_has_untested_default_targets(package):
    targets = package.get("targets")
    if not isinstance(targets, list) or not targets:
        return False
    for target in targets:
        if not isinstance(target, dict):
            continue
        kinds = set(target.get("kind") or ())
        if kinds == {"custom-build"} or _target_required_features(target):
            continue
        if target.get("test") is False and target.get("doctest") is not True:
            return True
    return False


def _package_has_testable_targets(package):
    targets = package.get("targets")
    if not isinstance(targets, list) or not targets:
        return True
    return any(_target_is_testable(target) for target in targets)


def _package_has_default_testable_targets(package):
    targets = package.get("targets")
    if not isinstance(targets, list) or not targets:
        return True
    return any(
        _target_is_testable(target) and not _target_required_features(target)
        for target in targets
    )


def _canonical_cargo_target_kind(target):
    kinds = [str(k) for k in (target.get("kind") or ()) if isinstance(k, str)]
    lib_kinds = {"lib", "rlib", "dylib", "cdylib", "staticlib", "proc-macro"}
    if any(k in lib_kinds for k in kinds):
        return "lib"
    for known in ("test", "bin", "example", "bench", "custom-build"):
        if known in kinds:
            return known
    return kinds[0] if kinds else "lib"


def _package_target_feature_sets(package):
    targets = package.get("targets")
    if not isinstance(targets, list) or not targets:
        return {}, []
    pkg_name = str(package.get("name") or "")
    testable_sets = {}
    untested_sets = set()
    for target in targets:
        if not isinstance(target, dict):
            continue
        t_kind = _canonical_cargo_target_kind(target)
        if t_kind == "custom-build":
            continue
        req = _target_required_features(target)
        if not req:
            continue
        raw_tname = target.get("name")
        t_name = raw_tname if isinstance(raw_tname, str) and raw_tname else pkg_name
        if _target_is_testable(target):
            testable_sets.setdefault(req, set()).add((t_kind, t_name))
        if target.get("test") is False and target.get("doctest") is not True:
            untested_sets.add(req)
    return {k: sorted(v) for k, v in sorted(testable_sets.items())}, sorted(untested_sets)


def _resolve_transitive_workspace_members(start_dir, directories):
    visited = {start_dir}
    pending = [start_dir]
    reached = set()
    while pending:
        cur = pending.pop()
        manifest = cur / "Cargo.toml"
        if not manifest.is_file():
            raise ValueError(f"missing Cargo.toml for local path dependency {cur}")
        parsed = parse_toml(manifest.read_text(encoding="utf-8"), str(manifest))
        dep_dirs, _ = _extract_cargo_dep_dirs_and_target_files(parsed)
        for rel_dep in dep_dirs:
            nxt = (cur / rel_dep).resolve()
            if nxt in directories:
                reached.add(directories[nxt])
            elif nxt not in visited:
                visited.add(nxt)
                pending.append(nxt)
    return reached


def _populate_reverse_from_resolve(meta_doc, members_set, reverse):
    resolve_obj = meta_doc.get("resolve")
    if not isinstance(resolve_obj, dict) or not isinstance(resolve_obj.get("nodes"), list):
        return False
    pkg_id_to_member = {
        p["id"]: p["name"]
        for p in (meta_doc.get("packages") or ())
        if isinstance(p, dict) and p.get("id") in members_set and isinstance(p.get("name"), str)
    }
    forward_adj = {}
    for node in resolve_obj["nodes"]:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str):
            continue
        nid = node["id"]
        outs = set()
        for d in (node.get("deps") or ()):
            if isinstance(d, dict) and isinstance(d.get("pkg"), str):
                outs.add(d["pkg"])
        for d in (node.get("dependencies") or ()):
            if isinstance(d, str):
                outs.add(d)
        forward_adj[nid] = outs
    if not all(mid in forward_adj for mid in pkg_id_to_member):
        return False
    for start_id, start_member in pkg_id_to_member.items():
        seen = {start_id}
        stack = list(forward_adj.get(start_id) or ())
        while stack:
            cur_id = stack.pop()
            if cur_id in seen:
                continue
            seen.add(cur_id)
            target_member = pkg_id_to_member.get(cur_id)
            if target_member and target_member != start_member and target_member in reverse:
                reverse[target_member].add(start_member)
            stack.extend(forward_adj.get(cur_id) or ())
    return True


def _cargo_metadata_env(root, env=None):
    base_env = dict(env if env is not None else normalized_repo_env(root))
    meta_cache = Path(wbconf.state_root()) / "test-receipts" / "cargo-meta-cache"
    base_env["CARGO_TARGET_DIR"] = str(meta_cache)
    base_env["CARGO_BUILD_BUILD_DIR"] = str(meta_cache / "build-dir")
    return base_env


def _cargo_meta_cache_key(root, env, cache, ws_tree_sig=None):
    if env.get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") == "1":
        return None
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env)
    if not cargo_exe or _is_authorized_synthetic_pytest(cargo_exe, env):
        return None
    resolved_root = root.resolve()
    toolchains = {}
    for tname in ("rust-toolchain.toml", "rust-toolchain"):
        ltc = resolved_root / tname
        if ltc.is_file():
            toolchains[f"repo:{tname}"] = digest(ltc.read_bytes())
    for anc in resolved_root.parents:
        for tname in ("rust-toolchain.toml", "rust-toolchain"):
            atc = anc / tname
            if atc.is_file():
                toolchains[f"ancestor:{atc}"] = digest(atc.read_bytes())
    eff_cargo = active_rustup_tool(root, "cargo", cargo_exe, toolchains, cache, env=env)
    cargo_id = executable_identity(eff_cargo, cache)
    ext_cfgs = {}
    cargo_home = Path(env.get("CARGO_HOME") or (Path.home() / ".cargo")).expanduser()
    for cname in ("config.toml", "config"):
        ch_f = cargo_home / cname
        if ch_f.is_file():
            ext_cfgs[f"ch:{ch_f}"] = digest(ch_f.read_bytes())
    for anc in resolved_root.parents:
        for cname in ("config.toml", "config"):
            anc_f = anc / ".cargo" / cname
            if anc_f.is_file():
                ext_cfgs[f"anc:{anc_f}"] = digest(anc_f.read_bytes())
    if ws_tree_sig is None:
        ws_tree_sig = _walk_package_dir_signature(root, cache, in_repo=True)
    return json.dumps(["cargo_meta_v1", cargo_id, ws_tree_sig, sorted(toolchains.items()), sorted(ext_cfgs.items())])


def _deserialize_cached_cargo_workspace(resolved_root, entry):
    directories = {
        (resolved_root / rel_m).resolve().parent: pkg_name
        for rel_m, pkg_name in entry["rel_directories"]
    }
    reverse = {k: set(v) for k, v in entry["reverse"].items()}
    testable_req = {
        pkg: {tuple(ft): [tuple(tid) for tid in tids] for ft, tids in pairs}
        for pkg, pairs in entry["testable_req_features"].items()
    }
    untested_req = {
        pkg: [tuple(ft) for ft in fts]
        for pkg, fts in entry["untested_req_features"].items()
    }
    target_kinds = {
        pkg: {tn: set(ks) for tn, ks in tk_map.items()}
        for pkg, tk_map in entry["target_kinds_by_pkg"].items()
    }
    return {
        "directories": directories,
        "reverse": reverse,
        "reverse_complete": bool(entry["reverse_complete"]),
        "testable": set(entry["testable"]),
        "default_testable": set(entry["default_testable"]),
        "untested_targets": set(entry["untested_targets"]),
        "testable_req_features": testable_req,
        "untested_req_features": untested_req,
        "target_kinds_by_pkg": target_kinds,
    }


def _try_populate_cargo_meta_cache(root, env, cache, ws_tree_sig=None, cargo_cfg_files=None):
    ckey = _cargo_meta_cache_key(root, env, cache, ws_tree_sig=ws_tree_sig)
    if not ckey:
        return None, None
    existing = cache.get(ckey)
    if isinstance(existing, dict) and isinstance(existing.get("rel_manifests"), list):
        return ckey, existing
    if _extract_cargo_config_patch_dirs(cargo_cfg_files):
        return ckey, None
    resolved_root = root.resolve()
    ws = cargo_workspace(root, _bypass_cache=True)
    for p_dir in ws["directories"]:
        if not _is_covered_by_workspace_tree(resolved_root, p_dir):
            return ckey, None
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env)
    if not cargo_exe:
        return ckey, None
    meta_env = _cargo_metadata_env(root, env)
    full_meta_ok = False
    for extra_mflags in (("--offline", "--locked", "--all-features"), ("--offline", "--locked")):
        res_full = subprocess.run(
            [cargo_exe, "metadata", "--format-version", "1", *extra_mflags],
            cwd=root, env=meta_env, capture_output=True, text=True,
        )
        if res_full.returncode == 0:
            try:
                meta_full = json.loads(res_full.stdout)
            except ValueError:
                return ckey, None
            for pkg in meta_full.get("packages") or ():
                if pkg.get("source") is None and isinstance(pkg.get("manifest_path"), str):
                    p_dir = Path(pkg["manifest_path"]).resolve().parent
                    if p_dir.is_dir() and not _is_covered_by_workspace_tree(resolved_root, p_dir):
                        return ckey, None
            full_meta_ok = True
            break
    if not full_meta_ok:
        return ckey, None
    for p_dir in ws["directories"]:
        mpath = p_dir / "Cargo.toml"
        if not mpath.is_file():
            return ckey, None
        try:
            parsed = parse_toml(mpath.read_text(encoding="utf-8"), str(mpath))
        except (OSError, ValueError):
            return ckey, None
        dep_dirs, target_files = _extract_cargo_dep_dirs_and_target_files(parsed)
        for rel_dep in dep_dirs:
            ddir = (p_dir / rel_dep).resolve()
            if not ddir.is_dir() or not _is_covered_by_workspace_tree(resolved_root, ddir):
                return ckey, None
        for rel_tf in target_files:
            tf = (p_dir / rel_tf).resolve()
            if not tf.is_file() or not _is_covered_by_workspace_tree(resolved_root, tf):
                return ckey, None
    rel_dirs = sorted(
        [(p_dir / "Cargo.toml").relative_to(resolved_root).as_posix(), pkg_name]
        for p_dir, pkg_name in ws["directories"].items()
    )
    rel_manifests = [ pair[0] for pair in rel_dirs ]
    if (resolved_root / "Cargo.toml").is_file() and "Cargo.toml" not in rel_manifests:
        rel_manifests.append("Cargo.toml")
    entry = {
        "rel_manifests": rel_manifests,
        "rel_directories": rel_dirs,
        "reverse": {k: sorted(v) for k, v in ws["reverse"].items()},
        "reverse_complete": bool(ws["reverse_complete"]),
        "testable": sorted(ws["testable"]),
        "default_testable": sorted(ws["default_testable"]),
        "untested_targets": sorted(ws["untested_targets"]),
        "testable_req_features": {
            pkg: [[list(ft), [list(tid) for tid in tids]] for ft, tids in sorted(fmap.items())]
            for pkg, fmap in sorted(ws["testable_req_features"].items())
        },
        "untested_req_features": {
            pkg: [list(ft) for ft in fts]
            for pkg, fts in sorted(ws["untested_req_features"].items())
        },
        "target_kinds_by_pkg": {
            pkg: {tn: sorted(ks) for tn, ks in sorted(tk_map.items())}
            for pkg, tk_map in sorted(ws["target_kinds_by_pkg"].items())
        },
    }
    cache[ckey] = entry
    return ckey, entry


def cargo_workspace(root, _bypass_cache=False, mem_cache=None):
    """Build workspace membership, target feature sets, and resolved reverse dependency closure."""
    env = normalized_repo_env(root)
    if not _bypass_cache and env.get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
        cache_p = Path(wbconf.state_root()) / "test-receipts" / "tool-fp-cache.json"
        cache_obj = mem_cache if isinstance(mem_cache, dict) else read_object(cache_p)
        ckey = _cargo_meta_cache_key(root, env, cache_obj)
        if ckey and isinstance(cache_obj.get(ckey), dict) and isinstance(cache_obj[ckey].get("rel_directories"), list):
            return _deserialize_cached_cargo_workspace(root.resolve(), cache_obj[ckey])
    meta_env = _cargo_metadata_env(root, env)
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env) or "cargo"
    is_synth = bool(cargo_exe and _is_authorized_synthetic_pytest(cargo_exe, env))
    result = subprocess.run(
        [cargo_exe, "metadata", "--no-deps", "--format-version", "1"],
        cwd=root, env=meta_env, capture_output=True, check=True,
    )
    metadata = json.loads(result.stdout)
    members = set(metadata["workspace_members"])
    packages = [p for p in metadata["packages"] if p["id"] in members]
    directories = {
        Path(p["manifest_path"]).resolve().parent: p["name"] for p in packages
    }
    testable = {
        p["name"] for p in packages if _package_has_testable_targets(p)
    }
    default_testable = {
        p["name"] for p in packages if _package_has_default_testable_targets(p)
    }
    untested_targets = {
        p["name"] for p in packages if _package_has_untested_default_targets(p)
    }
    testable_req_features = {}
    untested_req_features = {}
    target_kinds_by_pkg = {}
    for p in packages:
        t_sets, u_sets = _package_target_feature_sets(p)
        if t_sets:
            testable_req_features[p["name"]] = t_sets
        if u_sets:
            untested_req_features[p["name"]] = u_sets
        tk_map = {}
        for tgt in p.get("targets") or ():
            if isinstance(tgt, dict):
                tk = _canonical_cargo_target_kind(tgt)
                tn = tgt.get("name")
                if isinstance(tn, str) and tn and tk != "custom-build":
                    tk_map.setdefault(tn, set()).add(tk)
        target_kinds_by_pkg[p["name"]] = tk_map
    reverse = {name: set() for name in directories.values()}
    reverse_complete = (len(packages) <= 1) or _populate_reverse_from_resolve(metadata, members, reverse)
    if not is_synth and not reverse_complete:
        res_full = subprocess.run(
            [cargo_exe, "metadata", "--format-version", "1", "--offline", "--locked", "--all-features"],
            cwd=root, env=meta_env, capture_output=True,
        )
        if res_full.returncode == 0:
            try:
                meta_full = json.loads(res_full.stdout)
            except ValueError:
                meta_full = {}
            full_members = set(meta_full.get("workspace_members") or members)
            if _populate_reverse_from_resolve(meta_full, full_members, reverse):
                reverse_complete = True
    for package in packages:
        for dep in package.get("dependencies") or ():
            dep_path = dep.get("path")
            if dep_path:
                resolved_dep = Path(dep_path).resolve()
                if resolved_dep in directories:
                    reverse[directories[resolved_dep]].add(package["name"])
                else:
                    try:
                        for trans_member in _resolve_transitive_workspace_members(resolved_dep, directories):
                            reverse[trans_member].add(package["name"])
                    except ValueError:
                        if is_synth:
                            raise
                        reverse_complete = False
            else:
                name = dep.get("name")
                if name in reverse:
                    reverse[name].add(package["name"])
    if is_synth:
        reverse_complete = True
    return {
        "directories": directories,
        "reverse": reverse,
        "reverse_complete": reverse_complete,
        "testable": testable,
        "default_testable": default_testable,
        "untested_targets": untested_targets,
        "testable_req_features": testable_req_features,
        "untested_req_features": untested_req_features,
        "target_kinds_by_pkg": target_kinds_by_pkg,
    }


def dependents(touched, reverse):
    affected = set(touched)
    pending = list(touched)
    while pending:
        for name in reverse[pending.pop()] - affected:
            affected.add(name)
            pending.append(name)
    return sorted(affected)


PYTHON_TEST_ALIASES = {
    "bin/wb-pack": "tests/test_packs_and_rename.py",
    "bin/wb-worktree-setup": "tests/test_packs_and_rename.py",
    "bin/wb-worktree-archive": "tests/test_packs_and_rename.py",
    "lib/wbpacks.py": "tests/test_packs_and_rename.py",
    "bin/wb-wrap": "tests/test_wbwrap.py",
    "bin/wb-resume": "tests/test_wbwrap.py",
    "bin/wb-test": "tests/test_wbtest.py",
    "bin/factorio-run": "tests/test_runners_and_vault.py",
    "bin/wb-art-board": "tests/test_art_board.py",
    "bin/wb-glb-check": "tests/test_glb_check.py",
    "bin/blender-gpu-check": "tests/test_blender_gpu_check.py",
}


def python_targets(path, tests):
    if path.startswith("tests/"):
        return {path} & tests
    file = Path(path)
    if file.parent.as_posix() not in {"bin", "lib", "hooks"}:
        return set()
    if path.startswith("lib/") and not path.endswith(".py"):
        return set()
    stem = file.stem.replace("-", "_")
    candidates = {f"tests/test_{stem}.py", PYTHON_TEST_ALIASES.get(path)}
    matches = tests & candidates
    return matches if len(matches) == 1 else set()


def _build_script_import_graph(root, non_ignored, unittest_mods, pytest_mods):
    import ast

    all_py = {
        rel
        for rel in non_ignored
        if rel.endswith(".py")
        and (root / rel).is_file()
        and (rel.startswith("scripts/") or rel in unittest_mods or rel in pytest_mods)
    }
    by_basename = {}
    for rel in all_py:
        by_basename.setdefault(Path(rel).name, set()).add(rel)

    def _resolve_mod(importer_rel, mod_dotted, level):
        found = set()
        imp_dir = Path(importer_rel).parent
        if level > 0:
            cur_d = imp_dir
            ok = True
            for _ in range(level - 1):
                if cur_d == Path("."):
                    ok = False
                    break
                cur_d = cur_d.parent
            base_dirs = [cur_d] if ok else []
        else:
            base_dirs = [Path("."), Path("scripts"), imp_dir]
        parts = [p for p in (mod_dotted or "").split(".") if p]
        if not parts:
            return found
        for bdir in base_dirs:
            for end_idx in range(1, len(parts) + 1):
                sub = Path(*parts[:end_idx])
                for cand_p in (bdir / f"{sub.as_posix()}.py", bdir / sub / "__init__.py"):
                    norm = os.path.normpath(cand_p.as_posix()).replace("\\", "/")
                    if norm.startswith("./"):
                        norm = norm[2:]
                    if norm in all_py and norm != importer_rel:
                        found.add(norm)
        return found

    reverse_importers = {rel: set() for rel in all_py}
    parse_failed = set()
    for py_rel in sorted(all_py):
        try:
            src = (root / py_rel).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=py_rel)
        except (OSError, UnicodeDecodeError, SyntaxError):
            parse_failed.add(py_rel)
            continue
        deps = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name:
                        deps.update(_resolve_mod(py_rel, alias.name, 0))
            elif isinstance(node, ast.ImportFrom):
                lvl = node.level or 0
                base_m = node.module or ""
                if base_m:
                    deps.update(_resolve_mod(py_rel, base_m, lvl))
                for alias in node.names:
                    if alias.name and alias.name != "*":
                        comb = f"{base_m}.{alias.name}" if base_m else alias.name
                        deps.update(_resolve_mod(py_rel, comb, lvl))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and 1 <= len(node.value) <= 256:
                sval = node.value.strip().replace("\\", "/").lstrip("./")
                if sval in all_py and sval != py_rel:
                    deps.add(sval)
                elif sval.endswith(".py") and "/" not in sval:
                    cands_bn = by_basename.get(sval) or set()
                    if len(cands_bn) == 1:
                        only = next(iter(cands_bn))
                        if only != py_rel:
                            deps.add(only)
        for dep in deps:
            reverse_importers.setdefault(dep, set()).add(py_rel)

    test_pool = unittest_mods | pytest_mods
    for py_rel in all_py:
        raw_stem = Path(py_rel).stem
        clean_stem = raw_stem.lstrip("_") or raw_stem
        p_dir = Path(py_rel).parent
        for stem_cand in {raw_stem, clean_stem}:
            for t_cand in (
                f"scripts/test_{stem_cand}.py",
                (p_dir / f"test_{stem_cand}.py").as_posix(),
                f"tests/test_{stem_cand}.py",
            ):
                if t_cand in test_pool:
                    reverse_importers.setdefault(py_rel, set()).add(t_cand)
    return reverse_importers, parse_failed


def _resolve_script_closure(path, reverse_importers, parse_failed, unittest_mods, pytest_mods):
    if path in parse_failed:
        return set(), set(), False
    reached = set()
    if path in unittest_mods or path in pytest_mods or path in reverse_importers:
        reached.add(path)
    queue = list(reached)
    while queue:
        cur = queue.pop(0)
        if cur in parse_failed:
            return set(), set(), False
        for imp in reverse_importers.get(cur, ()):
            if imp not in reached:
                reached.add(imp)
                queue.append(imp)
    ut_hits = reached & unittest_mods
    pt_hits = reached & pytest_mods
    return ut_hits, pt_hits, bool(ut_hits or pt_hits)


def _mapped_python_diff_modules(root, diff_paths, non_ignored=None):
    if not diff_paths:
        return set()
    ni = list_non_ignored(root) if non_ignored is None else non_ignored
    hints = _load_validated_wb_hints(root)
    unittest_mods = _matching_unittest_modules(root, non_ignored=ni, hints=hints)
    tests = _non_ignored_python_test_modules(root, ni)
    mapped = set()
    rev_graph = None
    parse_failed = set()
    for p in diff_paths:
        if hits := python_targets(p, tests):
            mapped.update(hits)
        elif unittest_mods and (p in unittest_mods or (p.startswith("scripts/") and p.endswith(".py"))):
            if rev_graph is None:
                rev_graph, parse_failed = _build_script_import_graph(root, ni, unittest_mods, tests)
            _, pt_hits, _ = _resolve_script_closure(p, rev_graph, parse_failed, unittest_mods, tests)
            mapped.update(pt_hits)
    return mapped


DOC_ROOT_STEMS = {
    "README", "CHANGELOG", "CONTRIBUTING", "LICENSE", "NOTICE", "COPYING",
    "LICENSE-MIT", "LICENSE-APACHE",
}


def documentation(path):
    file = Path(path)
    if path.startswith("docs/"):
        return file.suffix in {".md", ".rst", ".adoc"}
    return (
        file.parent == Path(".")
        and file.stem in DOC_ROOT_STEMS
        and file.suffix in {"", ".md", ".txt", ".rst", ".adoc"}
    )


def _non_regular_doc_paths(root, base, candidate_docs):
    bad = set()
    if not candidate_docs:
        return bad
    for path in candidate_docs:
        cand = root / path
        if cand.is_symlink() or (cand.exists() and (not cand.is_file() or os.access(cand, os.X_OK))):
            bad.add(path)
    for raw in (
        git(root, "ls-files", "-s", "-z", "--", *candidate_docs, optional=True),
        git(root, "ls-tree", "-z", base, "--", *candidate_docs, optional=True) if base else "",
    ):
        for rec in raw.split("\0"):
            if not rec or "\t" not in rec:
                continue
            meta, rel = rec.split("\t", 1)
            parts = meta.split()
            mode = parts[0] if parts else ""
            if mode and mode != "100644":
                bad.add(rel)
    return bad


def check_untracked_docs(root):
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    for name in untracked.split("\0"):
        if not name or not documentation(name):
            continue
        path = root / name
        if path.is_symlink() or not path.is_file() or os.access(path, os.X_OK):
            raise ValueError(f"cannot check untracked documentation file {name}")
        with path.open("rb") as stream:
            for number, line in enumerate(stream, 1):
                if line.rstrip(b"\r\n").endswith((b" ", b"\t")):
                    raise ValueError(f"{name}:{number}: trailing whitespace")


def shared(path, stacks):
    if path == ".wb.toml":
        return True
    if "python" in stacks and (
        path in PYTHON_SHARED or Path(path).match("requirements*.txt")
        or (path.startswith("skills/") and path.endswith("/SKILL.md"))
    ):
        return True
    if "rust" in stacks and (
        path in RUST_SHARED or path.startswith((".cargo/", "rust-toolchain"))
    ):
        return True
    return "factorio" in stacks and (
        path == "info.json" or path.startswith(("workbench/", "src/factorio_agent_lab/"))
        or (path.startswith(("data", "settings")) and path.endswith(".lua"))
    )


def python_smoke(root, tests):
    fast = re.compile(rb"^\s*(?:async\s+)?def test_fast_", re.MULTILINE)
    if any(fast.search((root / test).read_bytes()) for test in sorted(tests)):
        return ["pytest", "-q", "-k", "test_fast_"]
    return ["pytest", "-q"]


def python_static(root, paths):
    sources = []
    for path in paths:
        file = root / path
        if not file.is_file():
            continue
        if path.endswith(".py"):
            sources.append(path)
        elif path.startswith(("bin/", "hooks/")):
            with file.open("rb") as stream:
                if b"python" in stream.readline(256):
                    sources.append(path)
    if not sources:
        return []
    # compile() leaves no untracked bytecode in the checkout.
    code = (
        "import sys, pathlib\n"
        "for p in sys.argv[1:]:\n"
        "    compile(pathlib.Path(p).read_bytes(), p, 'exec')"
    )
    return [[sys.executable, "-c", code, *sources]]


def _cargo_target_flags(target_specs, pkg_targets_by_name=None):
    flags = []
    seen = set()
    for spec in target_specs:
        if spec in seen:
            continue
        seen.add(spec)
        if spec in ("lib", "bins", "tests", "doc"):
            flags.append(f"--{spec}")
        elif ":" in spec:
            tk, tn = spec.split(":", 1)
            flags.extend([f"--{tk}", tn])
        else:
            kind = "test"
            if pkg_targets_by_name and spec in pkg_targets_by_name:
                kinds_for_name = pkg_targets_by_name[spec]
                for cand_k in ("test", "bin", "bench", "example"):
                    if cand_k in kinds_for_name:
                        kind = cand_k
                        break
            flags.extend([f"--{kind}", spec])
    return flags


def rust_commands(
    tier, packages, reverse, smoke,
    all_members=None, testable_rust=None, default_testable_rust=None,
    untested_targets=None, testable_req_features=None, untested_req_features=None,
    slice_test_targets=None, full_test_targets=None, target_kinds_by_pkg=None,
    extra_pkg_slice_targets=None,
):
    runner = ["wb-run", "cargo-test"]
    scope = [arg for pkg in sorted(packages) for arg in ("-p", pkg)]
    untested_set = set(untested_targets or ())
    test_feat_map = dict(testable_req_features or {})
    untested_feat_map = dict(untested_req_features or {})
    slice_tgt_map = dict(slice_test_targets or {})
    full_tgt_map = dict(full_test_targets or {})
    tk_by_pkg = dict(target_kinds_by_pkg or {})
    extra_slice_map = dict(extra_pkg_slice_targets or {})

    def _pkg_runner_cmd(pkg_name, target_specs=None):
        if target_specs is not None:
            flags = _cargo_target_flags(target_specs, tk_by_pkg.get(pkg_name))
            return [*runner, "-p", pkg_name, *flags] if flags else None
        return [*runner, "-p", pkg_name]

    def req_feat_check_cmds(target_pkgs, include_testable=False):
        cmds = []
        for pkg in sorted(target_pkgs):
            sets = set(untested_feat_map.get(pkg) or ())
            if include_testable:
                sets |= set((test_feat_map.get(pkg) or {}).keys())
            for feat_tuple in sorted(sets):
                cmds.append(["cargo", "check", "--all-targets", "-p", pkg, "--features", ",".join(feat_tuple)])
        return cmds

    def req_feat_test_cmds(target_pkgs, fast=False):
        cmds = []
        prefix = runner + (["--fast"] if fast else [])
        for pkg in sorted(target_pkgs):
            for feat_tuple in sorted((test_feat_map.get(pkg) or {}).keys()):
                cmds.append([*prefix, "-p", pkg, "--features", ",".join(feat_tuple)])
        return cmds

    if tier == "static":
        base_cmds = [["cargo", "check", "--all-targets"] + (["--workspace"] if smoke or not scope else scope)]
        target_set = set(all_members or ()) if (smoke or not scope) else set(packages)
        return [*base_cmds, *req_feat_check_cmds(target_set, include_testable=True)]
    if tier == "full":
        all_set = set(all_members or ()) | set(test_feat_map.keys()) | set(untested_feat_map.keys())
        t_set = testable_rust if testable_rust is not None else set(all_members or ())
        def_t_set = default_testable_rust if default_testable_rust is not None else t_set
        has_custom_full = bool(full_tgt_map and all_members and (set(full_tgt_map.keys()) & set(all_members)))
        cmds = []
        if has_custom_full or (all_members and ((set(all_members) - set(def_t_set)) or untested_set)):
            cmds.append(["cargo", "check", "--all-targets", "--workspace"])
        elif (testable_rust is not None and len(testable_rust) == 0) or untested_set:
            cmds.append(["cargo", "check", "--all-targets", "--workspace"])
        cmds.extend(req_feat_check_cmds(all_set))
        if has_custom_full:
            for member_name in sorted(all_members):
                if member_name in full_tgt_map:
                    custom_cmd = _pkg_runner_cmd(member_name, full_tgt_map[member_name])
                    if custom_cmd:
                        cmds.append(custom_cmd)
                elif member_name in def_t_set:
                    cmds.append([*runner, "-p", member_name])
        else:
            cmds.append(runner + ["--workspace"])
            if packages and reverse and all_members and len(all_members) > 1:
                dep_names_full = dependents(packages, reverse)
                isolated_pkgs = [name for name in dep_names_full if name in def_t_set]
                cmds.extend(runner + ["-p", name] for name in isolated_pkgs)
        cmds.extend(req_feat_test_cmds(all_set))
        return cmds
    if tier == "fast":
        pkg_cmds = [runner + ["--fast", "-p", pkg] for pkg in sorted(packages)]
        feat_checks = req_feat_check_cmds(packages)
        feat_tests = req_feat_test_cmds(packages, fast=True)
        if smoke:
            return [runner + ["--fast"], *pkg_cmds, *feat_checks, *feat_tests]
        return [*(pkg_cmds or [runner + ["--fast"]]), *feat_checks, *feat_tests]
    if smoke or (not packages and not extra_slice_map):
        return [runner + ["--fast"]]
    dep_names = dependents(packages, reverse) if packages else []
    dep_set = set(dep_names)
    extra_only_pkgs = sorted(p for p in extra_slice_map if p not in dep_set and extra_slice_map[p])
    if testable_rust is not None:
        def_t_set = default_testable_rust if default_testable_rust is not None else testable_rust
        check_needed = [name for name in dep_names if name not in def_t_set or name in untested_set]
        test_slice = [name for name in dep_names if name in def_t_set]
        cmds = []
        if check_needed:
            check_scope = [arg for pkg in check_needed for arg in ("-p", pkg)]
            cmds.append(["cargo", "check", "--all-targets", *check_scope])
        cmds.extend(req_feat_check_cmds(dep_names))
        for name in test_slice:
            if name in slice_tgt_map:
                merged_specs = list(slice_tgt_map[name]) + [
                    s for s in (extra_slice_map.get(name) or ()) if s not in slice_tgt_map[name]
                ]
                scmd = _pkg_runner_cmd(name, merged_specs)
                if scmd:
                    cmds.append(scmd)
            else:
                cmds.append([*runner, "-p", name])
        for ename in extra_only_pkgs:
            ecmd = _pkg_runner_cmd(ename, extra_slice_map[ename])
            if ecmd:
                cmds.append(ecmd)
        cmds.extend(req_feat_test_cmds(dep_names))
        return cmds
    cmds = [*req_feat_check_cmds(dep_names)]
    for name in dep_names:
        if name in slice_tgt_map:
            merged_specs = list(slice_tgt_map[name]) + [
                s for s in (extra_slice_map.get(name) or ()) if s not in slice_tgt_map[name]
            ]
            scmd = _pkg_runner_cmd(name, merged_specs)
            if scmd:
                cmds.append(scmd)
        else:
            cmds.append([*runner, "-p", name])
    for ename in extra_only_pkgs:
        ecmd = _pkg_runner_cmd(ename, extra_slice_map[ename])
        if ecmd:
            cmds.append(ecmd)
    cmds.extend(req_feat_test_cmds(dep_names))
    return cmds


def factorio_commands(root, lab, tier, base, docs_only, slugs):
    lua = ["factorio-run", "lua-check", str(root)]
    if tier in {"fast", "static"}:
        if lab and tier == "fast":
            scope = ["--changed-since", base] if base else []
            return [lua, ["lab", "lint", *scope]]
        return [lua]
    if not lab:
        return [lua, ["factorio-run", "test-load", str(root)]]
    if tier == "full":
        return [["lab", "test", "--all"]]
    if docs_only:
        valid_slugs = sorted(lab_scenario_slugs(root))
        return [["lab", "test", *(valid_slugs[:1] or ["--all"]), "--no-bench"]]
    if not slugs:
        return [["lab", "test", "--all"]]
    return [["lab", "test", *sorted(slugs), "--no-bench"]]


def pytest_config_sections(path):
    import configparser

    text = path.read_text(encoding="utf-8")
    if path.name in {"pyproject.toml", "pytest.toml", ".pytest.toml"}:
        config = parse_toml(text, path.name)
        if path.name == "pyproject.toml":
            for key in ("tool", "pytest"):
                config = config.get(key, {})
                if not isinstance(config, dict):
                    raise ValueError(f"invalid pytest configuration in {path.name}")
            sections = [config, config.get("ini_options", {})]
        else:
            pytest_tbl = config.get("pytest", {})
            if not isinstance(pytest_tbl, dict):
                raise ValueError(f"invalid pytest configuration in {path.name}")
            sections = [pytest_tbl, pytest_tbl.get("ini_options", {})]
    else:
        config = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            config.read_string(text)
        except configparser.Error as error:
            raise ValueError(f"invalid {path.name}: {error}") from error
        sections = [config[key] for key in ("pytest", "tool:pytest") if key in config]
    return [sec for sec in sections if hasattr(sec, "get")]


def _split_cfg_values(raw):
    import shlex
    if isinstance(raw, str):
        return shlex.split(raw)
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return list(raw)
    raise ValueError("invalid pytest configuration value type")


def _non_ignored_doctests(root, non_ignored=None):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    return {
        rel for rel in non_ignored
        if Path(rel).name.startswith("test") and rel.endswith(".txt") and (root / rel).is_file()
    }


def _check_virtualenv_test_dirs(root, inventory):
    test_dirs = {
        parent
        for mod in inventory
        for parent in Path(mod).parents
        if parent != Path(".")
    }
    for rel_dir in sorted(test_dirs):
        abs_d = root / rel_dir
        if (
            (abs_d / "pyvenv.cfg").is_file()
            or (abs_d / "conda-meta").is_dir()
            or (abs_d / "bin/activate").is_file()
            or (abs_d / "Scripts/activate").is_file()
        ):
            raise ValueError(f"pytest skips virtual environment directory containing tracked tests: {rel_dir.as_posix()}")


def _check_norecursedirs_patterns(root, pats, source_label, inventory):
    import fnmatch

    resolved_root = root.resolve()
    test_dirs = ({"tests"} if (root / "tests").is_dir() else set()) | {
        parent.as_posix()
        for mod in inventory
        for parent in Path(mod).parents
        if parent != Path(".")
    }
    for tdir in sorted(test_dirs):
        leaf = Path(tdir).name
        abs_posix = (resolved_root / tdir).resolve().as_posix()
        for pat in pats:
            norm_pat = pat.replace("\\", "/")
            if "/" in norm_pat:
                matched = (
                    fnmatch.fnmatch(tdir, norm_pat)
                    or fnmatch.fnmatch(f"/{tdir}", norm_pat)
                    or fnmatch.fnmatch(abs_posix, norm_pat)
                )
            else:
                matched = fnmatch.fnmatch(leaf, norm_pat)
            if matched:
                raise ValueError(f"{source_label} norecursedirs excludes test directory {tdir}")


def validate_pytest_discovery_sections(root, path, sections, non_ignored=None):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    cfg_dir = path.resolve().parent
    all_mods = _non_ignored_python_test_modules(root, non_ignored)
    all_doctests = _non_ignored_doctests(root, non_ignored)
    inventory = all_mods | all_doctests
    required_targets = set()
    if (root / "tests").is_dir():
        required_targets.add((root / "tests").resolve())
    for rel in inventory:
        required_targets.add((root / rel).resolve())
    saw_norecursedirs = False
    for sec in sections:
        if "assert" in sec and str(sec["assert"]).strip() != "rewrite":
            raise ValueError(f"{path} disables pytest assertion rewriting: {sec['assert']!r}")
        if "python_files" in sec:
            pats = set(_split_cfg_values(sec["python_files"]))
            if not ({"test_*.py", "*_test.py"} <= pats):
                raise ValueError(f"{path.name} python_files restricts pytest discovery: {pats}")
        if "python_classes" in sec:
            pats = set(_split_cfg_values(sec["python_classes"]))
            if not ({"Test", "Test*"} & pats):
                raise ValueError(f"{path.name} python_classes restricts pytest discovery: {pats}")
        if "python_functions" in sec:
            pats = set(_split_cfg_values(sec["python_functions"]))
            if not ({"test", "test*"} & pats):
                raise ValueError(f"{path.name} python_functions restricts pytest discovery: {pats}")
        if "testpaths" in sec and required_targets:
            raw_tpaths = _split_cfg_values(sec["testpaths"])
            resolved_tps = []
            for raw_tp in raw_tpaths:
                tp = Path(raw_tp)
                if tp.is_absolute():
                    raise ValueError(f"{path} testpaths uses absolute path: {raw_tp}")
                resolved_tps.append((cfg_dir / tp).resolve())
            for req in sorted(required_targets):
                if not any(req == rtp or req.is_relative_to(rtp) for rtp in resolved_tps):
                    raise ValueError(f"{path} testpaths omits {req}: {raw_tpaths}")
        if "norecursedirs" in sec:
            saw_norecursedirs = True
            pats = _split_cfg_values(sec["norecursedirs"])
            _check_norecursedirs_patterns(root, pats, path.name, inventory)
    return saw_norecursedirs


def _raw_pytest_addopts(path):
    tokens = []
    for section in pytest_config_sections(path):
        if "addopts" in section:
            tokens.extend(_split_cfg_values(section.get("addopts", "")))
    return tokens


def pytest_addopts(root, path, non_ignored=None):
    sections = pytest_config_sections(path)
    saw_norecursedirs = validate_pytest_discovery_sections(root, path, sections, non_ignored=non_ignored)
    tokens = []
    for section in sections:
        if "addopts" in section:
            tokens.extend(_split_cfg_values(section.get("addopts", "")))
    return tokens, saw_norecursedirs


def _non_ignored_python_test_modules(root, non_ignored=None):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    hints = _load_validated_wb_hints(root)
    if not hints:
        return {
            rel
            for rel in non_ignored
            if is_pytest_module(rel) and (root / rel).is_file()
        }
    unittest_mods = _matching_unittest_modules(root, non_ignored=non_ignored, hints=hints)
    pytest_globs = ((hints.get("slicing") or {}).get("python_pytest_globs") or [])
    return {
        rel
        for rel in non_ignored
        if rel not in unittest_mods
        and (
            is_pytest_module(rel)
            or (pytest_globs and rel.endswith(".py") and any(_glob_match(rel, g) for g in pytest_globs))
        )
        and (root / rel).is_file()
    }


def relevant_pytest_conftests(root, non_ignored=None):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    resolved_root = root.resolve()
    found = {}
    for rel in sorted(non_ignored):
        if Path(rel).name == "conftest.py" and (root / rel).is_file():
            found[f"repo:{rel}"] = root / rel
    for parent in resolved_root.parents:
        cand = parent / "conftest.py"
        if cand.is_file():
            found[f"ancestor:{cand}"] = cand
    return found


def _collection_ancestor_dirs(root, non_ignored=None):
    dirs = {Path(".")}
    if (root / "tests").is_dir():
        dirs.add(Path("tests"))
    for mod in _non_ignored_python_test_modules(root, non_ignored):
        for parent in Path(mod).parents:
            dirs.add(parent)
    return dirs


def relevant_pytest_configs(root, non_ignored=None):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    resolved_root = root.resolve()
    found = {}
    for name in PYTEST_CONFIGS:
        top = root / name
        if top.is_file():
            found[f"root:{name}"] = top
    cfg_set = set(PYTEST_CONFIGS)
    for rel in sorted(non_ignored):
        if "/" in rel and Path(rel).name in cfg_set and (root / rel).is_file():
            found[f"nested:{rel}"] = root / rel
    for rel_dir in sorted(_collection_ancestor_dirs(root, non_ignored)):
        if rel_dir == Path("."):
            continue
        abs_dir = root / rel_dir
        if not abs_dir.is_dir():
            continue
        for name in PYTEST_CONFIGS:
            cand = abs_dir / name
            if cand.is_file():
                rel = cand.relative_to(root).as_posix()
                found[f"nested:{rel}"] = cand
    for parent in resolved_root.parents:
        for name in PYTEST_CONFIGS:
            cand = parent / name
            if cand.is_file():
                found[f"ancestor:{cand}"] = cand
    return found


def _check_ignored_pytest_files(root, non_ignored=None):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    for rel_dir in sorted(_collection_ancestor_dirs(root, non_ignored)):
        abs_dir = root / rel_dir
        if not abs_dir.is_dir():
            continue
        for entry in abs_dir.iterdir():
            if not entry.is_file():
                continue
            rel = entry.relative_to(root).as_posix()
            if rel in non_ignored:
                continue
            if entry.name == "conftest.py" or is_pytest_module(rel):
                raise ValueError(f"ignored Python test or conftest file present: {rel}")
    if (root / "tests").is_dir():
        ignored_in_tests = git(
            root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard",
            "--", "tests",
        )
        for rel in ignored_in_tests.split("\0"):
            if not rel:
                continue
            parts = Path(rel).parts
            if any(part in {"__pycache__", ".pytest_cache"} for part in parts):
                continue
            if rel.endswith(".py") and (root / rel).is_file():
                raise ValueError(f"ignored Python test or conftest file present: {rel}")


def _active_root_pytest_config(root):
    always_pytest = {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
    order = ("pytest.ini", ".pytest.ini", "pyproject.toml", "pytest.toml", ".pytest.toml", "tox.ini", "setup.cfg")
    for base in (root.resolve(), *root.resolve().parents):
        for name in order:
            cand = base / name
            if not cand.is_file():
                continue
            secs = pytest_config_sections(cand)
            if name in always_pytest or any(bool(s) for s in secs):
                return cand.resolve()
    return None


def _validate_conftest_ast(label, cf_path):
    import ast

    safe_hooks = {"pytest_report_header"}
    forbidden_names = {"collect_ignore", "collect_ignore_glob", "pytest_plugins"}
    try:
        source = cf_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(cf_path))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise ValueError(f"{label} cannot be parsed safely: {exc}") from exc
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if (node.name.startswith("pytest_") and node.name not in safe_hooks) or node.name in forbidden_names:
                raise ValueError(f"{label} defines restricted pytest hook or symbol: {node.name}")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            if (node.id.startswith("pytest_") and node.id not in safe_hooks) or node.id in forbidden_names:
                raise ValueError(f"{label} assigns restricted pytest hook or symbol: {node.id}")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    raise ValueError(f"{label} uses wildcard import that may inject pytest hooks")
                bound = (alias.asname or alias.name).split(".", 1)[0]
                if (bound.startswith("pytest_") and bound not in safe_hooks) or bound in forbidden_names:
                    raise ValueError(f"{label} imports restricted pytest hook or symbol: {bound}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in {
                "globals", "locals", "vars", "setattr", "exec", "eval", "__import__",
            }:
                raise ValueError(f"{label} uses dynamic symbol mutation ({node.func.id})")
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"register", "import_module"}:
                raise ValueError(f"{label} dynamically registers or imports pytest plugins")


def _pytest_executable_runs_optimized(pytest_exe):
    import shlex

    try:
        with Path(pytest_exe).open("rb") as stream:
            first = stream.readline(256)
    except OSError:
        return False
    if not first.startswith(b"#!"):
        return False
    parts = shlex.split(first[2:].decode("utf-8", errors="replace").strip())
    for token in parts[1:]:
        if token == "--":
            break
        if token.startswith("-") and not token.startswith("--") and "O" in token[1:]:
            return True
    return False


def check_unsafe_pytest_options(root, extra_args=(), non_ignored=None):
    """Reject destructive pytest options (such as --basetemp) on EVERY tier including --fast."""
    import shlex

    known_zero_short = {"x", "V", "h", "v", "q", "l", "s"}
    known_value_short = {"k", "m", "W", "p", "r"}
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    pending_sources = [
        ("PYTEST_ADDOPTS", shlex.split(os.getenv("PYTEST_ADDOPTS", ""))),
        ("CLI", list(extra_args or ())),
    ]
    visited_cfgs = set()
    for label, cfg_path in relevant_pytest_configs(root, non_ignored=non_ignored).items():
        visited_cfgs.add(cfg_path.resolve())
        pending_sources.append((label, _raw_pytest_addopts(cfg_path)))

    while pending_sources:
        name, tokens = pending_sources.pop(0)
        if name.count(":-o:addopts") > 8:
            raise ValueError(f"{name} exceeds nested pytest addopts override depth")

        def inspect_ini_override(expr, src_label):
            key, sep, rhs = expr.partition("=")
            if not sep:
                return
            k_clean = key.strip()
            if k_clean in {"basetemp", "cache_dir"}:
                raise ValueError(f"{src_label} addopts set destructive pytest {k_clean} override: {expr}")
            if k_clean == "addopts":
                pending_sources.append((f"{src_label}:-o:addopts", shlex.split(rhs)))

        def inspect_cfg_file(cfg_arg, src_label):
            cand_cfg = Path(cfg_arg) if os.path.isabs(cfg_arg) else (root / cfg_arg)
            if not cand_cfg.is_file():
                raise ValueError(f"{src_label} references missing pytest config file: {cfg_arg}")
            res_cfg = cand_cfg.resolve()
            if res_cfg not in visited_cfgs:
                visited_cfgs.add(res_cfg)
                pending_sources.append((f"{src_label}:-c:{cfg_arg}", _raw_pytest_addopts(res_cfg)))

        def inspect_positional_path(pos_arg, src_label):
            raw_path = pos_arg.split("::", 1)[0]
            if not raw_path:
                return
            cand_p = Path(raw_path) if os.path.isabs(raw_path) else (root / raw_path)
            try:
                if not cand_p.exists():
                    return
                res_p = cand_p.resolve()
            except OSError:
                return
            start_d = res_p if res_p.is_dir() else res_p.parent
            always_py = {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
            for anc_d in (start_d, *start_d.parents):
                for cfg_name in PYTEST_CONFIGS:
                    cfg_cand = anc_d / cfg_name
                    if not cfg_cand.is_file():
                        continue
                    res_c = cfg_cand.resolve()
                    if res_c in visited_cfgs:
                        continue
                    secs = pytest_config_sections(cfg_cand)
                    if cfg_name in always_py or any(bool(s) for s in secs):
                        visited_cfgs.add(res_c)
                        pending_sources.append((f"{src_label}:pos:{cfg_cand}", _raw_pytest_addopts(cfg_cand)))

        for raw_tok in tokens:
            if raw_tok.startswith("@") or "=@" in raw_tok or "= @" in raw_tok:
                raise ValueError(f"{name} addopts response file rejected: {raw_tok}")

        known_long_value_opts = {
            "--color", "--tb", "--durations", "--durations-min",
            "--capture", "--log-level", "--log-format", "--log-date-format",
            "--pythonwarnings", "--code-highlight", "--show-capture",
            "--confcutdir", "--rootdir", "--import-mode", "-W",
        }
        idx = 0
        after_dd = False
        while idx < len(tokens):
            raw_tok = tokens[idx]
            if after_dd:
                inspect_positional_path(raw_tok, name)
                idx += 1
                continue
            if raw_tok == "--":
                after_dd = True
                idx += 1
                continue
            if raw_tok.startswith("--"):
                flag, has_eq, val = raw_tok.partition("=")
                if flag in {"--basetemp", "--cache-clear"}:
                    raise ValueError(f"{name} addopts set destructive pytest {flag} option: {raw_tok}")
                if flag == "--override-ini":
                    if has_eq:
                        inspect_ini_override(val, name)
                        idx += 1
                    else:
                        if idx + 1 >= len(tokens):
                            raise ValueError(f"{name} missing argument for {flag}")
                        inspect_ini_override(tokens[idx + 1], name)
                        idx += 2
                    continue
                if flag == "--config-file":
                    if has_eq:
                        inspect_cfg_file(val, name)
                        idx += 1
                    else:
                        if idx + 1 >= len(tokens):
                            raise ValueError(f"{name} missing path for {flag}")
                        inspect_cfg_file(tokens[idx + 1], name)
                        idx += 2
                    continue
                if flag in known_long_value_opts and not has_eq:
                    idx += 2
                    continue
                idx += 1
                continue
            if raw_tok.startswith("-") and len(raw_tok) > 1:
                body = raw_tok[1:]
                pos = 0
                advanced = False
                while pos < len(body):
                    ch = body[pos]
                    rest = body[pos + 1:]
                    if ch in known_zero_short:
                        if rest.startswith("="):
                            raise ValueError(f"{name} invalid value attached to short pytest flag -{ch}: {raw_tok}")
                        pos += 1
                        continue
                    if ch in known_value_short:
                        idx += 1 if rest else 2
                        advanced = True
                        break
                    if ch == "o":
                        if rest:
                            inspect_ini_override(rest[1:] if rest.startswith("=") else rest, name)
                            idx += 1
                        else:
                            if idx + 1 >= len(tokens):
                                raise ValueError(f"{name} missing argument for -o")
                            inspect_ini_override(tokens[idx + 1], name)
                            idx += 2
                        advanced = True
                        break
                    if ch == "c":
                        if rest:
                            inspect_cfg_file(rest[1:] if rest.startswith("=") else rest, name)
                            idx += 1
                        else:
                            if idx + 1 >= len(tokens):
                                raise ValueError(f"{name} missing path for -c")
                            inspect_cfg_file(tokens[idx + 1], name)
                            idx += 2
                        advanced = True
                        break
                    if "c" in rest or "o" in rest:
                        raise ValueError(
                            f"{name} ambiguous short-option cluster containing -c/-o after unknown flag -{ch}: {raw_tok}"
                        )
                    idx += 1
                    advanced = True
                    break
                if not advanced:
                    idx += 1
                continue
            inspect_positional_path(raw_tok, name)
            idx += 1


def check_pytest_selection(root, non_ignored=None):
    import shlex

    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    check_unsafe_pytest_options(root, non_ignored=non_ignored)
    py_opt = os.getenv("PYTHONOPTIMIZE", "").strip()
    if sys.flags.optimize > 0 or (py_opt and py_opt != "0"):
        raise ValueError("PYTHONOPTIMIZE disables Python assertions during gated pytest runs")
    if os.getenv("PYTEST_PLUGINS", "").strip():
        raise ValueError("PYTEST_PLUGINS injects external plugins during gated pytest runs")
    pytest_exe = resolve_exec_in_repo(root, "pytest")
    if pytest_exe and _pytest_executable_runs_optimized(pytest_exe):
        raise ValueError("pytest interpreter shebang enables -O optimization")

    _check_ignored_pytest_files(root, non_ignored=non_ignored)

    safe_flag_opts = {
        "--quiet", "--verbose", "--showlocals", "--strict-markers",
        "--strict-config", "--strict", "--no-header",
        "--full-trace",
    }
    safe_value_opts = {
        "--color", "--tb", "--durations", "--durations-min",
        "--capture", "--log-level", "--log-format", "--log-date-format",
        "-W", "--pythonwarnings", "--code-highlight", "--show-capture",
    }
    safe_ini_keys = {
        "cache_dir", "console_output_style", "junit_family",
        "log_cli", "log_cli_level", "xfail_strict",
    }

    def check_ini_override(expr, source_name):
        key, sep, _ = expr.partition("=")
        if not sep or key.strip() not in safe_ini_keys:
            raise ValueError(f"{source_name} addopts override restricted pytest ini key: {expr}")

    for label, cf in relevant_pytest_conftests(root, non_ignored=non_ignored).items():
        _validate_conftest_ast(label, cf)
    sources = {"PYTEST_ADDOPTS": shlex.split(os.getenv("PYTEST_ADDOPTS", ""))}
    active_root_cfg = _active_root_pytest_config(root)
    active_root_overrides_norecursedirs = False
    for label, cfg_path in relevant_pytest_configs(root, non_ignored=non_ignored).items():
        tokens_cfg, saw_nr = pytest_addopts(root, cfg_path, non_ignored=non_ignored)
        sources[label] = tokens_cfg
        if saw_nr and active_root_cfg is not None and cfg_path.resolve() == active_root_cfg:
            active_root_overrides_norecursedirs = True
    inventory_all = _non_ignored_python_test_modules(root, non_ignored) | _non_ignored_doctests(root, non_ignored)
    _check_virtualenv_test_dirs(root, inventory_all)
    if not active_root_overrides_norecursedirs:
        _check_norecursedirs_patterns(root, DEFAULT_PYTEST_NORECURSEDIRS, "default pytest", inventory_all)
    for name, tokens in sources.items():
        for raw_tok in tokens:
            if raw_tok.startswith("@") or "=@" in raw_tok or "= @" in raw_tok:
                raise ValueError(f"{name} addopts response file rejected: {raw_tok}")
        idx = 0
        while idx < len(tokens):
            token = tokens[idx]
            if token.startswith("@") or not token.startswith("-") or token == "--":
                raise ValueError(f"{name} addopts restrict pytest selection: {token}")
            flag, has_eq, attached_val = token.partition("=")
            if flag in {"-o", "--override-ini"}:
                if has_eq:
                    check_ini_override(attached_val, name)
                else:
                    idx += 1
                    if idx >= len(tokens):
                        raise ValueError(f"{name} addopts missing argument for {flag}")
                    check_ini_override(tokens[idx], name)
                idx += 1
                continue
            if flag.startswith("-o") and len(flag) > 2 and not flag.startswith("--"):
                check_ini_override(token[2:], name)
                idx += 1
                continue
            if not has_eq and re.fullmatch(r"-(?:[qvsl]+|r[aAfEpPsSxXwW]*)", token):
                idx += 1
                continue
            if not has_eq and flag in safe_flag_opts:
                idx += 1
                continue
            if flag in safe_value_opts:
                if not has_eq:
                    idx += 1
                    if idx >= len(tokens):
                        raise ValueError(f"{name} addopts missing argument for {flag}")
                idx += 1
                continue
            raise ValueError(f"{name} addopts restrict pytest selection: {token}")


def check_nextest_selection(root):
    profile = os.getenv("NEXTEST_PROFILE", "")
    if profile not in {"", "default", "ci"}:
        raise ValueError(f"NEXTEST_PROFILE={profile!r} restricts gated test selection")
    cfg_path = root / ".config/nextest.toml"
    if cfg_path.is_file():
        cfg = parse_toml(cfg_path.read_text(encoding="utf-8"), ".config/nextest.toml")
        profiles = cfg.get("profile")
        if isinstance(profiles, dict):
            for name in dict.fromkeys(("default", profile or "default")):
                active = profiles.get(name)
                if isinstance(active, dict) and active.get("default-filter"):
                    raise ValueError(f".config/nextest.toml profile.{name}.default-filter restricts gated test selection")


def python_tests(root, non_ignored=None):
    hints = _load_validated_wb_hints(root)
    pytest_globs = ((hints.get("slicing") or {}).get("python_pytest_globs") or [])
    has_tests_dir = (root / "tests").is_dir()
    if not has_tests_dir and not pytest_globs:
        return set()
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    unittest_mods = _matching_unittest_modules(root, non_ignored=non_ignored, hints=hints) if hints else set()
    out = set()
    if has_tests_dir:
        out.update(
            rel
            for rel in non_ignored
            if rel not in unittest_mods
            and rel.startswith("tests/")
            and is_pytest_module(rel)
            and (root / rel).is_file()
        )
    if pytest_globs:
        out.update(
            rel
            for rel in non_ignored
            if rel not in unittest_mods
            and rel.endswith(".py")
            and any(_glob_match(rel, g) for g in pytest_globs)
            and (root / rel).is_file()
        )
    return out


def full_pytest(root, tests, jobs, non_ignored=None, already_checked=False):
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    if not already_checked:
        check_pytest_selection(root, non_ignored=non_ignored)
    unittest_mods = _matching_unittest_modules(root, non_ignored=non_ignored)
    if unittest_mods:
        scoped_targets = sorted(
            _non_ignored_python_test_modules(root, non_ignored=non_ignored)
            | tests
            | _non_ignored_doctests(root, non_ignored=non_ignored)
        )
        return [["pytest", "-q", *scoped_targets]] if scoped_targets else []
    if jobs <= 1 or len(tests) < 4:
        return [["pytest", "-q"]]
    # Fall back to serial collection whenever pytest config customizes discovery/options,
    # nested pytest config files exist, or conftest defines custom collection hooks.
    discovery_keys = {"python_files", "python_classes", "python_functions", "testpaths", "norecursedirs", "addopts"}
    for label, cfg_path in relevant_pytest_configs(root, non_ignored=non_ignored).items():
        if label.startswith("nested:"):
            return [["pytest", "-q"]]
        for sec in pytest_config_sections(cfg_path):
            if any(k in sec for k in discovery_keys):
                return [["pytest", "-q"]]
    for _, cf in relevant_pytest_conftests(root, non_ignored=non_ignored).items():
        if re.search(rb"\bpytest_(?:collect_file|ignore_collect|pycollect_makemodule|collection_modifyitems)\b", cf.read_bytes()):
            return [["pytest", "-q"]]
    if _non_ignored_doctests(root, non_ignored=non_ignored):
        return [["pytest", "-q"]]
    modules = _non_ignored_python_test_modules(root, non_ignored=non_ignored) | tests
    if any(not name.startswith("tests/") for name in modules):
        return [["pytest", "-q"]]

    # Collect helper-only compatibility files with a real module. Running such a
    # file alone would exit 5, and skipping collection could hide import errors.
    commands = []
    helpers = []
    test_definition = re.compile(rb"^\s*(?:(?:async\s+)?def test|class Test)", re.M)
    # Start larger modules first so long-running files do not wait behind small ones.
    for name in sorted(modules, key=lambda p: (-(root / p).stat().st_size, p)):
        if test_definition.search((root / name).read_bytes()):
            commands.append(["pytest", "-q", name])
        else:
            helpers.append(name)
    if not commands:
        return [["pytest", "-q"]]
    commands[-1].extend(helpers)
    return commands


def python_commands(root, tier, paths, targets, tests, smoke, jobs):
    if tier == "static":
        if not paths or smoke:
            tracked_py = git(
                root, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                "--", "*.py", ":(glob)**/*.py", "bin/*", "hooks/*",
            )
            all_candidates = sorted(f for f in tracked_py.split("\0") if f)
            return python_static(root, all_candidates or sorted(tests))
        return python_static(root, paths)
    if tier == "full":
        return full_pytest(root, tests, jobs)
    if tier == "slice":
        check_pytest_selection(root)
        commands = [["pytest", "-q", target] for target in sorted(targets)]
    else:
        check_unsafe_pytest_options(root)
        commands = [["pytest", "-q", *sorted(targets)]] if targets else []
    if smoke:
        command = python_smoke(root, tests)
        if command == ["pytest", "-q"]:
            return [command]
        commands.append(command)
    return commands


def owning_cargo_package(root, path, directories, stacks):
    resolved_root = root.resolve()
    full_path = (resolved_root / path).resolve()
    owner_dir = next((d for d in full_path.parents if d in directories), None)
    if owner_dir is None:
        return None
    rel = full_path.relative_to(owner_dir)
    if rel.as_posix() == "Cargo.toml":
        return None
    if rel.as_posix() == "build.rs":
        return directories[owner_dir]
    if rel.suffix != ".rs":
        return None
    top = rel.parts[0]
    if top in {"src", "tests", "benches", "examples"}:
        return directories[owner_dir]
    return None


def doc_whitespace_commands(base, head):
    cmds = []
    if base and base != head:
        cmds.append(["git", "diff", "--check", f"{base}..{head}", "--"])
    cmds.append(["git", "diff", "--check", "--cached", "--"])
    cmds.append(["git", "diff", "--check", "--"])
    return cmds


def select(root, stacks, lab, tier, base, paths, jobs, non_ignored=None, return_rust_meta=False):
    """Map each path once. A single uncovered path widens the entire slice."""
    hints = _load_validated_wb_hints(root)
    inv_cfg = hints.get("invariants") if isinstance(hints.get("invariants"), dict) else None
    wesl_cfg = hints.get("wesl") if isinstance(hints.get("wesl"), dict) else None
    slicing_cfg = hints.get("slicing") if isinstance(hints.get("slicing"), dict) else {}
    if non_ignored is None and ("python" in stacks or "python-unittest" in stacks or hints):
        non_ignored = list_non_ignored(root)
    unittest_mods = _matching_unittest_modules(root, non_ignored=non_ignored, hints=hints)
    tests = python_tests(root, non_ignored=non_ignored) if "python" in stacks else set()
    directories, reverse = {}, {}
    reverse_complete = True
    testable_rust, default_testable_rust = None, None
    untested_rust, test_req_feat_rust, untested_req_feat_rust = set(), {}, {}
    target_kinds_by_pkg = {}
    if "rust" in stacks:
        try:
            ws_info = cargo_workspace(root)
            directories = ws_info["directories"]
            reverse = ws_info["reverse"]
            reverse_complete = ws_info["reverse_complete"]
            testable_rust = ws_info["testable"]
            default_testable_rust = ws_info["default_testable"]
            untested_rust = ws_info["untested_targets"]
            test_req_feat_rust = ws_info["testable_req_features"]
            untested_req_feat_rust = ws_info["untested_req_features"]
            target_kinds_by_pkg = ws_info.get("target_kinds_by_pkg") or {}
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            env_cur = normalized_repo_env(root)
            cargo_bin = resolve_exec_in_repo(root, "cargo", env=env_cur)
            if tier in {"slice", "full"} and not (cargo_bin and _is_authorized_synthetic_pytest(cargo_bin, env_cur)):
                raise ValueError(f"cannot inspect Cargo workspace metadata: {exc}") from exc
            # Synthetic or non-certifying fallback cannot justify a package-scoped run.
            directories = {}
            reverse_complete = False
            testable_rust = None
            default_testable_rust = None
            untested_rust = set()
            test_req_feat_rust = {}
            untested_req_feat_rust = {}
            target_kinds_by_pkg = {}

    wesl_dirs = set()
    if wesl_cfg and wesl_cfg.get("shader_dir"):
        wesl_dirs.add(wesl_cfg["shader_dir"].rstrip("/"))
    if inv_cfg and inv_cfg.get("wesl_dir"):
        wesl_dirs.add(inv_cfg["wesl_dir"].rstrip("/"))
    if not wesl_dirs and (wesl_cfg or slicing_cfg.get("wesl_package") or slicing_cfg.get("wesl_slice_targets")):
        wesl_dirs.add("shaders")
    has_wesl_slicing = bool(
        slicing_cfg and (wesl_cfg or slicing_cfg.get("wesl_package") or slicing_cfg.get("wesl_slice_targets"))
    )
    asset_prefixes = [p.rstrip("/") for p in (slicing_cfg.get("asset_prefixes") or []) if p.rstrip("/")]

    script_rev_graph = None
    script_parse_failed = set()

    valid_scenarios = lab_scenario_slugs(root) if lab else set()
    doc_candidates = [p for p in paths if documentation(p)]
    non_regular_docs = _non_regular_doc_paths(root, base, doc_candidates)
    uncovered = []
    targets = set()
    unittest_targets = set()
    packages = set()
    wesl_touched = False
    assets_touched = False
    factorio = False
    slugs = set()
    docs = []
    for path in paths:
        if shared(path, stacks):
            uncovered.append(path)
        elif lab and path.startswith("sandbox/scenarios/"):
            parts = path.split("/")
            if (
                len(parts) < 4
                or parts[2].startswith(("-", "_"))
                or parts[2] not in valid_scenarios
                or not (root / path).is_file()
            ):
                uncovered.append(path)
            else:
                slugs.add(parts[2])
                factorio = True
        elif documentation(path) and path not in non_regular_docs:
            docs.append(path)
        elif path.startswith("docs/") or Path(path).suffix == ".txt":
            uncovered.append(path)
        elif has_wesl_slicing and path.endswith(".wesl") and any(path.startswith(wd + "/") for wd in wesl_dirs):
            wesl_touched = True
        elif asset_prefixes and any(path == pfx or path.startswith(pfx + "/") for pfx in asset_prefixes):
            assets_touched = True
        elif slicing_cfg.get("python_unittest_globs") and (
            path in unittest_mods or (path.startswith("scripts/") and path.endswith(".py"))
        ):
            if script_rev_graph is None:
                ni_cur = list_non_ignored(root) if non_ignored is None else non_ignored
                script_rev_graph, script_parse_failed = _build_script_import_graph(
                    root, ni_cur, unittest_mods, tests
                )
            ut_hits, pt_hits, covered_py = _resolve_script_closure(
                path, script_rev_graph, script_parse_failed, unittest_mods, tests
            )
            if covered_py:
                unittest_targets.update(ut_hits)
                targets.update(pt_hits)
            else:
                uncovered.append(path)
        elif matches := python_targets(path, tests):
            targets.update(matches)
        elif "factorio" in stacks and not lab and path.endswith(".lua"):
            factorio = True
        else:
            package = owning_cargo_package(root, path, directories, stacks)
            if package:
                packages.add(package)
            else:
                uncovered.append(path)

    smoke = bool(uncovered or not paths or not base)
    all_rust_members = set(directories.values())
    affected_rust = dependents(packages, reverse) if (packages and reverse) else []
    testless_rust = []
    if testable_rust is not None and affected_rust:
        testless_rust = sorted(pkg for pkg in affected_rust if pkg not in testable_rust)
    full_testless_rust = (
        sorted(all_rust_members - testable_rust)
        if testable_rust is not None and len(all_rust_members) > 1
        else []
    )
    if tier == "slice" and (
        smoke
        or (packages and not reverse_complete)
        or (affected_rust and len(testless_rust) == len(affected_rust))
    ):
        tier = "full"
    docs_only = bool(paths) and len(docs) == len(paths) and bool(base)
    head_oid, _ = snapshot(root)
    ws_cmds = doc_whitespace_commands(base, head_oid)
    if docs_only and tier in {"fast", "static"}:
        if return_rust_meta:
            return tier, ws_cmds, uncovered, [], {
                "expected_testable": set(),
                "default_testable": set(),
                "all_members": all_rust_members,
                "req_feature_targets": {},
            }
        return tier, ws_cmds, uncovered, []

    commands = []
    all_stacks = smoke or docs_only or tier in {"full", "static"}
    is_clean_tree = clean(root)
    manifest_flag = "--check-working-tree" if (tier == "fast" or not is_clean_tree) else "--check"
    has_wesl_bin = bool(resolve_exec_in_repo(root, "wb-wesl-check"))
    has_manifest_bin = bool(resolve_exec_in_repo(root, "wb-manifest-sync"))
    has_manifests = _repo_has_manifests(root, non_ignored=non_ignored, hints=hints) if hints or assets_touched or tier in {"static", "full"} else False
    release_gates = set(slicing_cfg.get("full_release_gates") or ())

    inv_script_cmd = [sys.executable, "-P", str(Path(__file__).resolve()), "--check-invariants"]
    if tier == "static" and inv_cfg is not None:
        commands.append(list(inv_script_cmd))
        if inv_cfg.get("brand_check_script"):
            commands.append([sys.executable, "-P", inv_cfg["brand_check_script"]])
    elif tier == "fast" and inv_cfg is not None and (wesl_touched or assets_touched):
        commands.append(list(inv_script_cmd))

    if tier == "full":
        if "wesl_check" in release_gates and not has_wesl_bin:
            raise ValueError("configured release gate 'wesl_check' requires wb-wesl-check on PATH")
        if "manifest_sync" in release_gates and not has_manifest_bin:
            raise ValueError("configured release gate 'manifest_sync' requires wb-manifest-sync on PATH")

    run_wesl_gate = bool(
        has_wesl_bin
        and (wesl_cfg is not None or "wesl_check" in release_gates)
        and (
            tier == "static"
            or (tier == "full" and (wesl_cfg is not None or "wesl_check" in release_gates))
            or (tier in {"fast", "slice"} and (wesl_touched or (tier == "fast" and smoke and wesl_cfg is not None)))
        )
    )
    if run_wesl_gate:
        commands.append(["wb-wesl-check", "--repo", str(root)])

    run_manifest_gate = bool(
        has_manifest_bin
        and (has_manifests or "manifest_sync" in release_gates)
        and (
            tier == "static"
            or (tier == "full" and (has_manifests or "manifest_sync" in release_gates))
            or (tier in {"fast", "slice"} and (assets_touched or (tier == "fast" and smoke and has_manifests)))
        )
    )
    if run_manifest_gate:
        commands.append(["wb-manifest-sync", "--repo", str(root), manifest_flag])

    if tier == "full":
        if "lavapipe_luma" in release_gates:
            luma_script = "scripts/biogenesis/run_luma_gate_lavapipe.sh"
            if not (root / luma_script).is_file():
                raise ValueError(f"configured release gate 'lavapipe_luma' missing {luma_script}")
            commands.append(["bash", luma_script])
        if "skyblock_bench_zero_alloc" in release_gates:
            if all_rust_members and "skyblock-bench" not in all_rust_members:
                raise ValueError("configured release gate 'skyblock_bench_zero_alloc' requires package 'skyblock-bench'")
            commands.append([
                "cargo", "run", "--release", "--locked", "-p", "skyblock-bench", "--",
                "--d2-2a", "--d2-2a-eco", "--d2-2b-combat", "--d2-2c-story", "--d2-2d-ashbreak",
            ])

    extra_pkg_slice_targets = {}
    wesl_pkg = slicing_cfg.get("wesl_package")
    if tier == "slice" and wesl_pkg and (not all_rust_members or wesl_pkg in all_rust_members):
        extra_specs = []
        if wesl_touched:
            extra_specs.extend(slicing_cfg.get("wesl_slice_targets") or ())
        if assets_touched:
            for at in slicing_cfg.get("asset_slice_targets") or ():
                if at not in extra_specs:
                    extra_specs.append(at)
        if extra_specs:
            extra_pkg_slice_targets[wesl_pkg] = extra_specs

    slice_tgt_cfg = slicing_cfg.get("slice_test_targets") or {}
    full_tgt_cfg = slicing_cfg.get("full_test_targets") or {}

    if "rust" in stacks and tier in {"slice", "full"}:
        check_nextest_selection(root)
    if "factorio" in stacks and (factorio or all_stacks):
        commands.extend(factorio_commands(root, lab, tier, base, docs_only, slugs))
    expected_testable_rust = set()
    req_feature_targets = {}
    if "rust" in stacks and (packages or all_stacks or (tier == "slice" and extra_pkg_slice_targets)):
        commands.extend(
            rust_commands(
                tier, packages, reverse, smoke,
                all_members=all_rust_members, testable_rust=testable_rust,
                default_testable_rust=default_testable_rust,
                untested_targets=untested_rust,
                testable_req_features=test_req_feat_rust,
                untested_req_features=untested_req_feat_rust,
                slice_test_targets=slice_tgt_cfg,
                full_test_targets=full_tgt_cfg,
                target_kinds_by_pkg=target_kinds_by_pkg,
                extra_pkg_slice_targets=extra_pkg_slice_targets,
            )
        )
        for pkg_n, feat_dict in (test_req_feat_rust or {}).items():
            if isinstance(feat_dict, dict):
                for ft, tids in feat_dict.items():
                    req_feature_targets[(pkg_n, ",".join(ft))] = list(tids)
        if testable_rust is not None:
            if tier == "full":
                expected_testable_rust = {
                    p for p in testable_rust
                    if not (p in full_tgt_cfg and len(full_tgt_cfg[p]) == 0)
                }
            elif tier == "slice" and not smoke:
                slice_expected = {
                    p for p in (set(affected_rust) & set(testable_rust))
                    if not (p in slice_tgt_cfg and len(slice_tgt_cfg[p]) == 0)
                }
                for ep, especs in extra_pkg_slice_targets.items():
                    if especs and ep in testable_rust:
                        slice_expected.add(ep)
                expected_testable_rust = slice_expected
    if unittest_mods:
        if tier == "static":
            if "python" not in stacks:
                cand_py = paths if (paths and not smoke) else sorted(
                    rel for rel in (non_ignored or ()) if rel.endswith(".py")
                )
                commands.extend(python_static(root, cand_py))
        elif tier == "full" or (tier == "fast" and (smoke or docs_only) and "python-unittest" in stacks):
            commands.append(["python3", "-m", "unittest", *sorted(unittest_mods)])
        elif unittest_targets:
            commands.append(["python3", "-m", "unittest", *sorted(unittest_targets)])
    if "python" in stacks and (targets or all_stacks):
        commands.extend(python_commands(
            root, tier, paths, targets, tests, smoke or docs_only, jobs,
        ))
    if not commands and tier == "fast" and (wesl_touched or assets_touched) and wesl_pkg and "rust" in stacks:
        fb_specs = []
        if wesl_touched:
            fb_specs.extend(slicing_cfg.get("wesl_slice_targets") or ())
        if assets_touched:
            for at in slicing_cfg.get("asset_slice_targets") or ():
                if at not in fb_specs:
                    fb_specs.append(at)
        fb_flags = _cargo_target_flags(fb_specs, target_kinds_by_pkg.get(wesl_pkg)) if fb_specs else []
        commands.append(["wb-run", "cargo-test", "--fast", "-p", wesl_pkg, *fb_flags])
    if not commands:
        if tier != "static":
            raise ValueError(f"no tests selected for {tier}")
        commands.extend(ws_cmds)
    active_testless = (
        testless_rust if tier == "slice"
        else (full_testless_rust if tier == "full" else [])
    )
    if return_rust_meta:
        return (
            tier, commands, uncovered, active_testless,
            {
                "expected_testable": expected_testable_rust,
                "default_testable": set(default_testable_rust or ()),
                "all_members": all_rust_members,
                "req_feature_targets": req_feature_targets,
            },
        )
    return tier, commands, uncovered, active_testless


def digest(data):
    return hashlib.sha256(data).hexdigest()


def factorio_binary(root=None):
    env = normalized_repo_env(root) if root is not None else os.environ
    candidates = [
        env.get("FACTORIO_BIN"), wbconf.load().get("factorio_bin"),
        resolve_exec_in_repo(root, "factorio", env=env) if root is not None else shutil.which("factorio"),
        "~/.local/opt/factorio/bin/x64/factorio",
        "~/.local/share/Steam/steamapps/common/Factorio/bin/x64/factorio",
        "/opt/factorio/bin/x64/factorio",
        "~/Library/Application Support/Steam/steamapps/common/Factorio/"
        "factorio.app/Contents/MacOS/factorio",
    ]
    for path in candidates:
        if not path:
            continue
        expanded = os.path.expanduser(path)
        if root is not None and not os.path.isabs(expanded):
            expanded = _abs_nonresolving(os.path.abspath(str(root)), expanded)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return os.path.abspath(expanded)
    return None


def _hash_regular_file(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _lookup_or_store_file_sha(path_str, st, cache, touched=None):
    ckey = f"fsha2:{path_str}"
    if touched is not None:
        touched.add(ckey)
    rec = cache.get(ckey)
    meta = [st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size]
    if isinstance(rec, list) and len(rec) == 6 and rec[:5] == meta and isinstance(rec[5], str) and rec[5]:
        return rec[5]
    fsha = _hash_regular_file(path_str)
    cache[ckey] = [*meta, fsha]
    return fsha


def _prune_fingerprint_cache(cache, touched=None, max_entries=65536):
    active = touched or set()
    stale_keys = [
        k for k in cache
        if k.startswith("fsha:")
        or (k.startswith("fsha2:") and k not in active and not os.path.exists(k[6:]))
    ]
    for k in stale_keys:
        cache.pop(k, None)
    if len(cache) > max_entries:
        removable = [k for k in cache if k.startswith("fsha2:") and k not in active]
        for k in removable[: len(cache) - max_entries]:
            cache.pop(k, None)


def _cached_file_sha256(path, st, cache, direct_max=4 * 1024 * 1024, touched=None):
    import stat as stat_mod

    if not stat_mod.S_ISREG(st.st_mode):
        raise ValueError(f"cannot fingerprint non-regular file {path}")
    if st.st_size <= direct_max or cache is None:
        return _hash_regular_file(path)
    return _lookup_or_store_file_sha(str(path), st, cache, touched=touched)


def executable_identity(exe, cache=None):
    inv_path = os.path.abspath(str(exe))
    path = Path(exe).resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"cannot fingerprint executable {exe}")
    stat = path.stat()
    sha = _cached_file_sha256(path, stat, cache)
    return [inv_path, str(path), stat.st_mtime_ns, stat.st_size, sha]


def tool_output(root, *command, sanitize_pytest=False):
    env = normalized_repo_env(root)
    if sanitize_pytest:
        env = dict(env)
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        env["PYTEST_ADDOPTS"] = ""
        env["PYTEST_PLUGINS"] = ""
    result = subprocess.run(
        command, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        check=True, timeout=10,
    )
    text = os.fsdecode(result.stdout).strip()
    if not text:
        raise ValueError(f"empty fingerprint from {command[0]}")
    return text


def _rustup_settings_override(settings_path, resolved_root):
    if not settings_path.is_file():
        return None
    try:
        doc = parse_toml(settings_path.read_text(encoding="utf-8"), str(settings_path))
    except (OSError, ValueError):
        return str(resolved_root)
    overrides = doc.get("overrides") if isinstance(doc, dict) else None
    if not isinstance(overrides, dict) or not overrides:
        return None
    best = None
    best_len = -1
    for raw_dir, tc in overrides.items():
        if not isinstance(raw_dir, str) or not isinstance(tc, str):
            continue
        try:
            od = Path(raw_dir).resolve()
        except OSError:
            continue
        if resolved_root == od or resolved_root.is_relative_to(od):
            plen = len(od.parts)
            if plen > best_len:
                best_len = plen
                best = [str(od), tc]
    return best


def active_rustup_tool(root, tool_name, proxy, toolchains, cache, env=None):
    if env is None:
        env = normalized_repo_env(root)
    rustup = resolve_exec_in_repo(root, "rustup", env=env)
    if not rustup or not os.path.samefile(proxy, rustup):
        return proxy
    home = Path(env.get("RUSTUP_HOME") or "~/.rustup").expanduser()
    settings = home / "settings.toml"
    resolved_root = root.resolve()
    key = json.dumps([
        f"rustup which {tool_name}", executable_identity(proxy, cache), env.get("RUSTUP_TOOLCHAIN"),
        sorted(toolchains.items()),
        str(home), digest(settings.read_bytes()) if settings.is_file() else None,
        _rustup_settings_override(settings, resolved_root),
    ])
    if not isinstance(cache.get(key), str):
        cache[key] = tool_output(root, rustup, "which", tool_name)
    return cache[key]


def active_rustc(root, proxy, toolchains, cache, env=None):
    return active_rustup_tool(root, "rustc", proxy, toolchains, cache, env=env)


GENERATED_PACKAGE_STATE_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox", ".nox", ".hypothesis", ".wb",
}
IN_REPO_GENERATED_DIRS = GENERATED_PACKAGE_STATE_DIRS | {
    "target", "node_modules", ".venv", "venv",
}


def _is_in_repo_generated_dir(cur_fs, cur_rel, entry_name, entry_path):
    if entry_name in GENERATED_PACKAGE_STATE_DIRS:
        return True
    if entry_name == "target":
        return (
            cur_rel == ""
            or os.path.isfile(os.path.join(cur_fs, "Cargo.toml"))
            or os.path.isfile(os.path.join(entry_path, "CACHEDIR.TAG"))
            or os.path.isfile(os.path.join(entry_path, ".rustc_info.json"))
        )
    if entry_name in {".venv", "venv"}:
        return (
            cur_rel == ""
            or os.path.isfile(os.path.join(entry_path, "pyvenv.cfg"))
            or os.path.isfile(os.path.join(entry_path, "bin", "activate"))
        )
    if entry_name == "node_modules":
        return cur_rel == "" or os.path.isfile(os.path.join(cur_fs, "package.json"))
    return False


def _walk_package_dir_signature(pkg_dir, cache, in_repo=False, touched=None, shared_visited_dirs=None):
    import stat as stat_mod

    entries = []
    root_path = Path(pkg_dir).resolve()
    try:
        root_st = root_path.stat()
    except OSError as exc:
        raise ValueError(f"unreadable Python package directory {pkg_dir}") from exc
    root_dkey = (root_st.st_dev, root_st.st_ino)
    if shared_visited_dirs is not None:
        if root_dkey in shared_visited_dirs:
            return f"ALREADY_VISITED:{root_path}"
        shared_visited_dirs.add(root_dkey)
        visited_dirs = shared_visited_dirs
    else:
        visited_dirs = {root_dkey}
    stack = [(str(root_path), "")]
    while stack:
        cur_fs, cur_rel = stack.pop()
        try:
            with os.scandir(cur_fs) as it:
                children = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise ValueError(f"unreadable Python package directory {cur_fs}") from exc
        for entry in reversed(children):
            if entry.name in GENERATED_PACKAGE_STATE_DIRS:
                continue
            rel = f"{cur_rel}/{entry.name}" if cur_rel else entry.name
            try:
                is_symlink = entry.is_symlink()
                if not is_symlink and entry.is_dir(follow_symlinks=False):
                    if in_repo and _is_in_repo_generated_dir(cur_fs, cur_rel, entry.name, entry.path):
                        continue
                    stack.append((entry.path, rel))
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ValueError(f"unreadable Python package entry {entry.path}") from exc
            if is_symlink:
                try:
                    target_raw = os.readlink(entry.path)
                    target_st = os.stat(entry.path)
                    real_target = os.path.realpath(entry.path)
                except OSError as exc:
                    raise ValueError(f"broken or unreadable symlink in package path: {entry.path}") from exc
                entries.append(f"{rel}:L:{target_raw}")
                if stat_mod.S_ISDIR(target_st.st_mode):
                    if in_repo:
                        real_target_p = Path(real_target)
                        if real_target_p != root_path and not real_target_p.is_relative_to(root_path):
                            if cur_rel == ".agents/skills":
                                import wbpacks

                                if wbpacks.is_managed_skill(root_path, entry.name, target_raw):
                                    signature = _walk_package_dir_signature(
                                        real_target_p, cache, touched=touched
                                    )
                                    entries.append(f"{rel}:SKILL:{signature}")
                                    continue
                            raise ValueError(
                                f"unsupported external directory symlink in workspace: {entry.path}"
                            )
                        if not _is_covered_by_workspace_tree(root_path, real_target_p):
                            raise ValueError(
                                f"unsupported directory symlink into excluded directory: {entry.path}"
                            )
                        rel_inside = real_target_p.relative_to(root_path)
                        entries.append(f"{rel}:LDIR:{rel_inside.as_posix()}")
                    else:
                        dkey = (target_st.st_dev, target_st.st_ino)
                        if dkey not in visited_dirs:
                            visited_dirs.add(dkey)
                            stack.append((real_target, rel))
                        else:
                            entries.append(f"{rel}:CYCLE")
                elif stat_mod.S_ISREG(target_st.st_mode):
                    try:
                        fsha = _lookup_or_store_file_sha(real_target, target_st, cache, touched=touched)
                    except OSError as exc:
                        raise ValueError(f"unreadable symlink target in package path: {entry.path}") from exc
                    entries.append(f"{rel}:LT:{target_st.st_size}:{fsha}")
                else:
                    raise ValueError(f"unsupported symlink target in package path: {entry.path}")
            else:
                if not stat_mod.S_ISREG(st.st_mode):
                    raise ValueError(f"unsupported non-regular file in Python package path: {entry.path}")
                try:
                    fsha = _lookup_or_store_file_sha(entry.path, st, cache, touched=touched)
                except OSError as exc:
                    raise ValueError(f"unreadable Python package file {entry.path}") from exc
                entries.append(f"{rel}:{st.st_size}:{fsha}")
    return digest("\n".join(entries).encode("utf-8"))


def _discover_editable_and_pth_dirs(site_dirs):
    import urllib.parse
    import urllib.request

    extra = []
    for sdir in site_dirs:
        sp = Path(sdir)
        if not sp.is_dir():
            continue
        try:
            children = sorted(sp.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if child.name.endswith(".pth") and child.is_file():
                try:
                    lines = child.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError as exc:
                    raise ValueError(f"unreadable .pth file {child}") from exc
                for raw_line in lines:
                    stripped = raw_line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    if stripped.startswith(("import ", "import\t")):
                        continue
                    cand = Path(stripped) if os.path.isabs(stripped) else (sp / stripped)
                    if cand.is_dir() or cand.is_file():
                        extra.append(str(cand.resolve()))
            elif child.name.endswith(".dist-info") and child.is_dir():
                durl = child / "direct_url.json"
                if durl.is_file():
                    doc = read_object(durl)
                    dir_info = doc.get("dir_info")
                    url = doc.get("url")
                    if isinstance(dir_info, dict) and dir_info.get("editable") and isinstance(url, str):
                        parsed = urllib.parse.urlparse(url)
                        if parsed.scheme == "file":
                            local_dir = Path(urllib.request.url2pathname(parsed.path))
                            if local_dir.is_dir() or local_dir.is_file():
                                extra.append(str(local_dir.resolve()))
    return extra


_PYTEST_SITE_PROBE_PLUGIN_CODE = """\
import hashlib, json, os, pathlib, site, sys, sysconfig


def _excluded_sys_paths():
    excl = set()
    for skey in ("stdlib", "platstdlib", "scripts"):
        sp = sysconfig.get_path(skey)
        if sp:
            sa = os.path.abspath(sp)
            excl.add(sa)
            excl.add(os.path.realpath(sa))
            excl.add(os.path.abspath(os.path.join(sa, "lib-dynload")))
            p_obj = pathlib.Path(sa)
            excl.add(os.path.abspath(str(p_obj.parent / f"{p_obj.name.replace('.', '')}.zip")))
    for bin_cand in (
        "/bin", "/usr/bin", "/usr/local/bin",
        os.path.dirname(os.path.abspath(sys.executable)) if sys.executable else "",
        os.path.dirname(os.path.realpath(sys.executable)) if sys.executable else "",
        os.path.dirname(os.path.abspath(sys.argv[0])) if sys.argv and sys.argv[0] else "",
        os.path.dirname(os.path.realpath(sys.argv[0])) if sys.argv and sys.argv[0] else "",
        os.path.join(os.path.abspath(sys.prefix), "bin"),
        os.path.join(os.path.abspath(sys.base_prefix), "bin"),
    ):
        if bin_cand:
            excl.add(os.path.abspath(bin_cand))
            excl.add(os.path.realpath(bin_cand))
    return excl


def pytest_cmdline_main(config):
    stdlib_exclude = _excluded_sys_paths()
    probe_self_dir = os.path.abspath(os.path.dirname(__file__))
    cwd_abs = os.path.abspath(os.getcwd())
    active = []
    for raw_p in sys.path:
        if not raw_p:
            continue
        ap = os.path.abspath(raw_p)
        rp = os.path.realpath(ap)
        if ap in stdlib_exclude or rp in stdlib_exclude or ap in (probe_self_dir, cwd_abs):
            continue
        active.append(ap)
    cands = list(active)
    for fn in ("getusersitepackages", "getsitepackages"):
        f = getattr(site, fn, None)
        if f:
            try:
                v = f()
                cands.extend([v] if isinstance(v, str) else list(v))
            except Exception:
                pass
    cand_state = {os.path.abspath(p): os.path.isdir(p) for p in cands if isinstance(p, str) and p}
    watch_dirs = sorted({p for p, is_d in cand_state.items() if is_d} | {p for p in active if os.path.isdir(p)})
    startup_files = {}
    has_dynamic_startup = False
    for wdir in watch_dirs:
        try:
            with os.scandir(wdir) as it:
                for ent in it:
                    if ent.name in ("sitecustomize.py", "usercustomize.py") and ent.is_file():
                        raw_b = pathlib.Path(ent.path).read_bytes()
                        startup_files[os.path.abspath(ent.path)] = hashlib.sha256(raw_b).hexdigest()
                        has_dynamic_startup = True
                    elif ent.name.endswith(".pth") and ent.is_file():
                        raw_b = pathlib.Path(ent.path).read_bytes()
                        startup_files[os.path.abspath(ent.path)] = hashlib.sha256(raw_b).hexdigest()
                        for raw_ln in raw_b.decode("utf-8", errors="replace").splitlines():
                            if raw_ln.lstrip().startswith(("import ", "import\\t")):
                                has_dynamic_startup = True
        except OSError:
            pass
    exe_abs = os.path.abspath(sys.executable) if sys.executable else ""
    prefix_abs = os.path.abspath(sys.prefix) if sys.prefix else ""
    cfg_paths = []
    for base_d in {
        pathlib.Path(exe_abs).parent if exe_abs else None,
        pathlib.Path(exe_abs).parent.parent if exe_abs else None,
        pathlib.Path(prefix_abs) if prefix_abs else None,
    }:
        if base_d is not None:
            cand_cfg = base_d / "pyvenv.cfg"
            if cand_cfg.is_file():
                cfg_paths.append(os.path.abspath(str(cand_cfg)))
    startup_module_files = {}
    for sm_name in ("sitecustomize", "usercustomize", "apport_python_hook"):
        sm_obj = sys.modules.get(sm_name)
        sm_f = getattr(sm_obj, "__file__", None) if sm_obj is not None else None
        if isinstance(sm_f, str) and sm_f:
            try:
                sm_res = pathlib.Path(sm_f).resolve()
                if sm_res.is_file():
                    startup_module_files[str(sm_res)] = hashlib.sha256(sm_res.read_bytes()).hexdigest()
            except OSError:
                pass
    payload = {
        "python_exe": exe_abs,
        "sys_prefix": prefix_abs,
        "optimize": int(sys.flags.optimize),
        "pyvenv_cfg_paths": sorted(set(cfg_paths)),
        "active": active,
        "candidates": cand_state,
        "startup_watch_dirs": watch_dirs,
        "startup_files": startup_files,
        "startup_module_files": startup_module_files,
        "has_dynamic_startup": has_dynamic_startup,
    }
    pathlib.Path(os.environ["WBTEST_SITE_PROBE_JSON"]).write_text(
        json.dumps(payload), encoding="utf-8"
    )
    return 0
"""


def _is_authorized_synthetic_pytest(pytest_exe, env):
    if (env or os.environ).get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
        return False
    try:
        with open(pytest_exe, "rb") as fh:
            head = fh.read(256)
    except OSError:
        return False
    return b"# wb-test-synthetic-runner" in head


def _scan_startup_files(watch_dirs):
    out = {}
    for wdir in watch_dirs:
        if not os.path.isdir(wdir):
            continue
        try:
            with os.scandir(wdir) as it:
                for ent in it:
                    if ent.name.endswith(".pth") or ent.name in ("sitecustomize.py", "usercustomize.py"):
                        if ent.is_file():
                            out[os.path.abspath(ent.path)] = digest(Path(ent.path).read_bytes())
        except OSError:
            pass
    return out


def _is_direct_python_shebang(pytest_exe, expected_py_exe):
    try:
        with Path(pytest_exe).open("rb") as fh:
            first = fh.readline(512)
    except OSError:
        return False
    if not first.startswith(b"#!"):
        return False
    shebang = first[2:].decode("utf-8", errors="replace").strip().split()
    if not shebang or not shebang[0].startswith("/"):
        return False
    return os.path.abspath(shebang[0]) == os.path.abspath(expected_py_exe)


def _probe_live_pytest_runtime(root, pytest_exe, cache, env):
    import tempfile

    launcher_id = executable_identity(pytest_exe, cache)
    launcher_dir = Path(os.path.abspath(str(pytest_exe))).parent
    launcher_cfgs = {}
    for cfg_cand in (launcher_dir / "pyvenv.cfg", launcher_dir.parent / "pyvenv.cfg"):
        if cfg_cand.is_file():
            launcher_cfgs[os.path.abspath(str(cfg_cand))] = digest(cfg_cand.read_bytes())
    path_py_res = [
        resolve_exec_in_repo(root, py_name, env=env) or ""
        for py_name in ("python", "python3")
    ]
    cwd_startup_scope = (
        str(root.resolve())
        if ((root / "sitecustomize.py").exists() or (root / "usercustomize.py").exists())
        else ""
    )
    cache_key = json.dumps([
        "py_site_probe_v9", *launcher_id, sorted(launcher_cfgs.items()),
        cwd_startup_scope, env.get("PATH"), path_py_res, env.get("VIRTUAL_ENV"),
        env.get("PYTHONHOME"), env.get("PYTHONUSERBASE"), env.get("PYTHONNOUSERSITE"),
    ])
    cached = cache.get(cache_key)
    if (
        isinstance(cached, dict)
        and cached.get("has_dynamic_startup") is False
        and isinstance(cached.get("python_exe"), str) and cached["python_exe"]
        and _is_direct_python_shebang(pytest_exe, cached["python_exe"])
        and isinstance(cached.get("sys_prefix"), str) and cached["sys_prefix"]
        and isinstance(cached.get("python_id"), list)
        and isinstance(cached.get("pyvenv_cfgs"), dict)
        and isinstance(cached.get("active"), list)
        and isinstance(cached.get("candidates"), dict)
        and isinstance(cached.get("startup_watch_dirs"), list)
        and isinstance(cached.get("startup_files"), dict)
        and isinstance(cached.get("startup_module_files"), dict)
    ):
        py_exe = cached["python_exe"]
        try:
            cur_py_id = executable_identity(py_exe, cache)
        except ValueError:
            cur_py_id = None
        if cur_py_id == cached["python_id"]:
            py_dir = Path(py_exe).parent
            live_cfgs = {}
            for cfg_p in {
                *cached["pyvenv_cfgs"].keys(),
                os.path.abspath(str(py_dir / "pyvenv.cfg")),
                os.path.abspath(str(py_dir.parent / "pyvenv.cfg")),
                os.path.abspath(str(Path(cached["sys_prefix"]) / "pyvenv.cfg")),
            }:
                cp = Path(cfg_p)
                if cp.is_file():
                    live_cfgs[cfg_p] = digest(cp.read_bytes())
            if (
                live_cfgs == cached["pyvenv_cfgs"]
                and all(
                    os.path.isdir(cpath) is bool(was_dir)
                    for cpath, was_dir in cached["candidates"].items()
                )
                and _scan_startup_files(cached["startup_watch_dirs"]) == cached["startup_files"]
                and all(
                    Path(sm_p).is_file() and digest(Path(sm_p).read_bytes()) == sm_sha
                    for sm_p, sm_sha in cached["startup_module_files"].items()
                )
            ):
                if cached.get("optimize", 0) > 0:
                    raise ValueError("pytest interpreter enables -O optimization")
                return cached

    with tempfile.TemporaryDirectory(prefix="wbtest-site-probe-") as td:
        tdir = Path(td)
        (tdir / "_wbtest_site_probe.py").write_text(_PYTEST_SITE_PROBE_PLUGIN_CODE, encoding="utf-8")
        empty_target = tdir / "empty_target"
        empty_target.mkdir(parents=True, exist_ok=True)
        empty_ini = tdir / "empty_pytest.ini"
        empty_ini.write_text("[pytest]\n", encoding="utf-8")
        out_json = tdir / "probe.json"
        probe_env = dict(env)
        probe_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        probe_env["PYTEST_ADDOPTS"] = ""
        probe_env["PYTEST_PLUGINS"] = ""
        probe_env["PYTHONPATH"] = str(tdir)
        probe_env["PYTHONPYCACHEPREFIX"] = str(tdir / "pycache")
        probe_env["WBTEST_SITE_PROBE_JSON"] = str(out_json)
        try:
            subprocess.run(
                [pytest_exe, "-c", str(empty_ini), "-o", "addopts=", "-p", "_wbtest_site_probe", str(empty_target)],
                cwd=root, env=probe_env, capture_output=True, text=True, timeout=10, check=True,
            )
            probed = json.loads(out_json.read_text(encoding="utf-8"))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError(f"cannot verify pytest runtime environment via {pytest_exe}") from exc
    py_exe = probed.get("python_exe")
    sys_prefix = probed.get("sys_prefix")
    if not (
        isinstance(py_exe, str) and py_exe
        and isinstance(sys_prefix, str) and sys_prefix
        and isinstance(probed.get("active"), list)
        and isinstance(probed.get("candidates"), dict)
    ):
        raise ValueError(f"invalid pytest runtime probe payload from {pytest_exe}")
    if int(probed.get("optimize") or 0) > 0:
        raise ValueError("pytest interpreter enables -O optimization")
    py_exe = os.path.abspath(py_exe)
    sys_prefix = os.path.abspath(sys_prefix)
    py_id = executable_identity(py_exe, cache)
    py_dir = Path(py_exe).parent
    pyvenv_cfgs = {}
    for cfg_p in {
        *(probed.get("pyvenv_cfg_paths") or ()),
        *launcher_cfgs.keys(),
        os.path.abspath(str(py_dir / "pyvenv.cfg")),
        os.path.abspath(str(py_dir.parent / "pyvenv.cfg")),
        os.path.abspath(str(Path(sys_prefix) / "pyvenv.cfg")),
    }:
        cp = Path(cfg_p)
        if cp.is_file():
            pyvenv_cfgs[cfg_p] = digest(cp.read_bytes())
    record = {
        "python_exe": py_exe,
        "sys_prefix": sys_prefix,
        "python_id": py_id,
        "optimize": 0,
        "pyvenv_cfgs": pyvenv_cfgs,
        "active": probed["active"],
        "candidates": probed["candidates"],
        "startup_watch_dirs": probed.get("startup_watch_dirs") if isinstance(probed.get("startup_watch_dirs"), list) else [],
        "startup_files": probed.get("startup_files") if isinstance(probed.get("startup_files"), dict) else {},
        "startup_module_files": probed.get("startup_module_files") if isinstance(probed.get("startup_module_files"), dict) else {},
        "has_dynamic_startup": bool(probed.get("has_dynamic_startup", True)),
    }
    if not record["has_dynamic_startup"]:
        cache[cache_key] = record
    return record


def pytest_runtime_signature(root, pytest_exe, cache, env=None, touched=None):
    import stat as stat_mod

    if env is None:
        env = normalized_repo_env(root)
    norm_pypath = env.get("PYTHONPATH") or ""
    pypath_dirs = [p for p in norm_pypath.split(os.pathsep) if p]
    if _is_authorized_synthetic_pytest(pytest_exe, env):
        stub_id = executable_identity(pytest_exe, cache)
        site_dirs = []
        pyvenv_cfgs = {}
        startup_mod_files = {}
        py_id = ["synthetic_stub", *stub_id]
    else:
        probe_rec = _probe_live_pytest_runtime(root, pytest_exe, cache, env)
        py_id = [probe_rec["python_exe"], probe_rec["sys_prefix"], *probe_rec["python_id"]]
        pyvenv_cfgs = probe_rec["pyvenv_cfgs"]
        startup_mod_files = probe_rec.get("startup_module_files") or {}
        site_dirs = probe_rec["active"]
    extra_editable_dirs = _discover_editable_and_pth_dirs([*pypath_dirs, *site_dirs])
    resolved_root = root.resolve()
    external_dists = []
    in_repo_pypath = []
    shared_ext_visited = set()
    for sdir in dict.fromkeys([*pypath_dirs, *site_dirs, *extra_editable_dirs]):
        sp = Path(sdir)
        if not sp.exists() and not sp.is_symlink():
            external_dists.append([f"missing:{sdir}", ""])
            continue
        try:
            st = sp.stat()
            sp_res = sp.resolve()
        except OSError as exc:
            raise ValueError(f"broken or unreadable Python import path: {sdir}") from exc
        is_in_repo = sp_res == resolved_root or sp_res.is_relative_to(resolved_root)
        if stat_mod.S_ISDIR(st.st_mode):
            if is_in_repo:
                rel_tag = sp_res.relative_to(resolved_root).as_posix()
                walk_in_repo = _is_covered_by_workspace_tree(resolved_root, sp_res)
                in_repo_pypath.append([rel_tag, _walk_package_dir_signature(sp_res, cache, in_repo=walk_in_repo, touched=touched)])
            else:
                external_dists.append([
                    str(sp_res),
                    _walk_package_dir_signature(
                        sp_res, cache, in_repo=False, touched=touched,
                        shared_visited_dirs=shared_ext_visited,
                    ),
                ])
        elif stat_mod.S_ISREG(st.st_mode):
            fsha = _cached_file_sha256(sp_res, st, cache, direct_max=65536, touched=touched)
            external_dists.append([f"file:{sp_res}", fsha])
        else:
            raise ValueError(f"unsupported non-regular Python import path: {sdir}")
    sig_obj = {"interpreter": py_id, "distributions": external_dists}
    if pyvenv_cfgs:
        sig_obj["pyvenv_cfgs"] = pyvenv_cfgs
    if startup_mod_files:
        sig_obj["startup_module_files"] = startup_mod_files
    if in_repo_pypath:
        sig_obj["in_repo_pythonpath"] = in_repo_pypath
    return sig_obj


def _extract_cargo_dep_dirs_and_target_files(doc):
    dep_dirs = []
    target_files = []
    if not isinstance(doc, dict):
        return dep_dirs, target_files

    def collect_dep_table(tbl):
        if not isinstance(tbl, dict):
            return
        for spec in tbl.values():
            if isinstance(spec, dict) and isinstance(spec.get("path"), str) and spec["path"].strip():
                dep_dirs.append(spec["path"].strip())

    for key in ("dependencies", "dev-dependencies", "build-dependencies"):
        collect_dep_table(doc.get(key))
    ws_tbl = doc.get("workspace")
    if isinstance(ws_tbl, dict):
        collect_dep_table(ws_tbl.get("dependencies"))
    patch_tbl = doc.get("patch")
    if isinstance(patch_tbl, dict):
        for reg_tbl in patch_tbl.values():
            collect_dep_table(reg_tbl)
    target_tbl = doc.get("target")
    if isinstance(target_tbl, dict):
        for cfg_tbl in target_tbl.values():
            if isinstance(cfg_tbl, dict):
                for key in ("dependencies", "dev-dependencies", "build-dependencies"):
                    collect_dep_table(cfg_tbl.get(key))

    pkg_tbl = doc.get("package")
    if isinstance(pkg_tbl, dict) and isinstance(pkg_tbl.get("build"), str) and pkg_tbl["build"].strip():
        target_files.append(pkg_tbl["build"].strip())
    lib_tbl = doc.get("lib")
    if isinstance(lib_tbl, dict) and isinstance(lib_tbl.get("path"), str) and lib_tbl["path"].strip():
        target_files.append(lib_tbl["path"].strip())
    for list_key in ("bin", "example", "test", "bench"):
        items = doc.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                    target_files.append(item["path"].strip())
    return dep_dirs, target_files


def _is_covered_by_workspace_tree(resolved_root, candidate_path):
    if candidate_path != resolved_root and not candidate_path.is_relative_to(resolved_root):
        return False
    rel_parts = candidate_path.relative_to(resolved_root).parts
    cur_p = resolved_root
    cur_rel = ""
    for part in rel_parts:
        next_p = cur_p / part
        if next_p.is_dir() and _is_in_repo_generated_dir(str(cur_p), cur_rel, part, str(next_p)):
            return False
        cur_rel = f"{cur_rel}/{part}" if cur_rel else part
        cur_p = next_p
    return True


def _seed_workspace_cargo_manifests(root, cache=None, ws_tree_sig=None):
    env = normalized_repo_env(root)
    if isinstance(cache, dict) and env.get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
        ckey = _cargo_meta_cache_key(root, env, cache, ws_tree_sig=ws_tree_sig)
        if ckey and isinstance(cache.get(ckey), dict) and isinstance(cache[ckey].get("rel_manifests"), list):
            resolved_root = root.resolve()
            return [
                (resolved_root / rel_m).resolve()
                for rel_m in cache[ckey]["rel_manifests"]
                if (resolved_root / rel_m).is_file()
            ]
    meta_env = _cargo_metadata_env(root, env)
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env)
    manifests = []
    if cargo_exe:
        try:
            res = subprocess.run(
                [cargo_exe, "metadata", "--no-deps", "--format-version", "1"],
                cwd=root, env=meta_env, capture_output=True, text=True, check=True,
            )
            meta = json.loads(res.stdout)
            members = set(meta.get("workspace_members") or ())
            for pkg in meta.get("packages") or ():
                if pkg.get("id") in members and isinstance(pkg.get("manifest_path"), str):
                    mp = Path(pkg["manifest_path"]).resolve()
                    if mp.is_file() and mp not in manifests:
                        manifests.append(mp)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
    if (root / "Cargo.toml").is_file():
        top_m = (root / "Cargo.toml").resolve()
        if top_m not in manifests:
            manifests.append(top_m)
    return manifests


def _extract_cargo_config_patch_dirs(cfg_files):
    dirs = []
    for cfg_file in (cfg_files or {}).values():
        if not cfg_file.is_file():
            continue
        try:
            doc = parse_toml(cfg_file.read_text(encoding="utf-8"), str(cfg_file))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        cfg_base = cfg_file.resolve().parent
        if cfg_base.name == ".cargo":
            cfg_base = cfg_base.parent
        patch_tbl = doc.get("patch")
        if isinstance(patch_tbl, dict):
            for reg_tbl in patch_tbl.values():
                if isinstance(reg_tbl, dict):
                    for spec in reg_tbl.values():
                        if isinstance(spec, dict) and isinstance(spec.get("path"), str) and spec["path"].strip():
                            raw_p = os.path.expanduser(spec["path"].strip())
                            dirs.append((Path(raw_p) if os.path.isabs(raw_p) else (cfg_base / raw_p)).resolve())
    return dirs


def _collect_external_cargo_path_deps(
    root, cache, non_ignored=None, touched=None, cargo_cfg_files=None, ws_tree_sig=None
):
    resolved_root = root.resolve()
    env = normalized_repo_env(root)
    if isinstance(cache, dict) and env.get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
        _, cached_entry = _try_populate_cargo_meta_cache(
            root, env, cache, ws_tree_sig=ws_tree_sig, cargo_cfg_files=cargo_cfg_files
        )
        if cached_entry is not None:
            return {}
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env)
    manifests = _seed_workspace_cargo_manifests(root, cache=cache, ws_tree_sig=ws_tree_sig)
    visited_manifests = set(manifests)
    pending = list(manifests)
    seen_dep_dirs = set()
    seen_target_files = set()
    external_sigs = {}

    def register_dep_dir(dep_dir):
        if dep_dir in seen_dep_dirs:
            return
        seen_dep_dirs.add(dep_dir)
        if not dep_dir.is_dir():
            raise ValueError(f"missing Cargo path dependency: {dep_dir}")
        if not _is_covered_by_workspace_tree(resolved_root, dep_dir):
            dep_key = f"dir:{dep_dir}"
            external_sigs[dep_key] = _walk_package_dir_signature(dep_dir, cache, in_repo=True, touched=touched)
        dep_manifest = dep_dir / "Cargo.toml"
        if dep_manifest.is_file() and dep_manifest not in visited_manifests:
            visited_manifests.add(dep_manifest)
            pending.append(dep_manifest)

    for cfg_patch_dir in _extract_cargo_config_patch_dirs(cargo_cfg_files):
        register_dep_dir(cfg_patch_dir)
    if cargo_exe and not _is_authorized_synthetic_pytest(cargo_exe, env):
        meta_env = _cargo_metadata_env(root, env)
        for extra_mflags in (("--offline", "--locked", "--all-features"), ("--offline", "--locked")):
            res_full = subprocess.run(
                [cargo_exe, "metadata", "--format-version", "1", *extra_mflags],
                cwd=root, env=meta_env, capture_output=True, text=True,
            )
            if res_full.returncode == 0:
                try:
                    meta_full = json.loads(res_full.stdout)
                except ValueError:
                    meta_full = {}
                for pkg in meta_full.get("packages") or ():
                    if pkg.get("source") is None and isinstance(pkg.get("manifest_path"), str):
                        p_dir = Path(pkg["manifest_path"]).resolve().parent
                        if p_dir.is_dir():
                            register_dep_dir(p_dir)
                break

    while pending:
        mpath = pending.pop()
        try:
            parsed = parse_toml(mpath.read_text(encoding="utf-8"), str(mpath))
        except OSError as exc:
            raise ValueError(f"unreadable Cargo manifest {mpath}") from exc
        mdir = mpath.parent
        dep_dirs, target_files = _extract_cargo_dep_dirs_and_target_files(parsed)
        for rel_dep in dep_dirs:
            register_dep_dir((mdir / rel_dep).resolve())
        for rel_file in target_files:
            tfile = (mdir / rel_file).resolve()
            if tfile in seen_target_files:
                continue
            seen_target_files.add(tfile)
            if not tfile.is_file():
                raise ValueError(f"missing Cargo target file: {tfile}")
            if not _is_covered_by_workspace_tree(resolved_root, tfile):
                fkey = f"file:{tfile}"
                external_sigs[fkey] = _cached_file_sha256(tfile, tfile.stat(), cache, direct_max=65536, touched=touched)
                tparent = tfile.parent.resolve()
                if not _is_covered_by_workspace_tree(resolved_root, tparent):
                    pkey = f"target_dir:{tparent}"
                    if pkey not in external_sigs:
                        external_sigs[pkey] = _walk_package_dir_signature(tparent, cache, in_repo=True, touched=touched)
    return external_sigs


def _collect_repo_symlink_targets(root, cache, non_ignored, touched=None):
    import stat as stat_mod

    targets = {}
    for rel in sorted(non_ignored):
        entry = root / rel
        if not entry.is_symlink():
            continue
        try:
            st = entry.stat()
            real_target = entry.resolve()
        except OSError as exc:
            raise ValueError(f"broken or unreadable repository symlink: {rel}") from exc
        if stat_mod.S_ISREG(st.st_mode):
            targets[rel] = f"file:{_cached_file_sha256(real_target, st, cache, direct_max=65536, touched=touched)}"
        elif stat_mod.S_ISDIR(st.st_mode):
            targets[rel] = f"dir:{_walk_package_dir_signature(real_target, cache, in_repo=False, touched=touched)}"
        else:
            raise ValueError(f"unsupported repository symlink target: {rel}")
    return targets


def _collect_cargo_config_tools(root, cfg_files, env, cache, touched=None):
    import shlex

    resolved_root = root.resolve()
    config_tools = {}
    for label, cfg_file in sorted(cfg_files.items()):
        try:
            doc = parse_toml(cfg_file.read_text(encoding="utf-8"), str(cfg_file))
        except OSError as exc:
            raise ValueError(f"unreadable Cargo config {cfg_file}") from exc
        if not isinstance(doc, dict):
            continue
        cfg_base = cfg_file.resolve().parent
        if cfg_base.name == ".cargo":
            cfg_base = cfg_base.parent

        def record_tool(slot, raw_spec):
            exe_tok = ""
            if isinstance(raw_spec, str) and raw_spec.strip():
                parts = shlex.split(raw_spec)
                exe_tok = parts[0] if parts else ""
            elif isinstance(raw_spec, list) and raw_spec and isinstance(raw_spec[0], str):
                exe_tok = raw_spec[0].strip()
            if not exe_tok:
                return
            expanded = os.path.expanduser(exe_tok)
            resolved = None
            if os.path.dirname(expanded):
                cand = os.path.normpath(expanded) if os.path.isabs(expanded) else _abs_nonresolving(cfg_base, expanded)
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    resolved = cand
            if resolved is None:
                resolved = resolve_exec_in_repo(root, exe_tok, env=env)
            if not resolved:
                raise ValueError(f"missing executable configured in {label} ({slot}): {exe_tok}")
            res_target = Path(resolved).resolve()
            if res_target.is_relative_to(resolved_root):
                st = res_target.stat()
                sha = _cached_file_sha256(res_target, st, cache, touched=touched)
                rel_tool = res_target.relative_to(resolved_root).as_posix()
                config_tools[f"{label}:{slot}"] = [f"repo:{rel_tool}", st.st_size, sha]
            else:
                config_tools[f"{label}:{slot}"] = executable_identity(resolved, cache)

        build_tbl = doc.get("build")
        if isinstance(build_tbl, dict):
            for bkey in ("rustc", "rustc-wrapper", "rustc-workspace-wrapper", "rustdoc"):
                if bkey in build_tbl:
                    record_tool(f"build.{bkey}", build_tbl[bkey])
        target_tbl = doc.get("target")
        if isinstance(target_tbl, dict):
            for triple, tcfg in sorted(target_tbl.items()):
                if isinstance(tcfg, dict):
                    for tkey in ("runner", "linker"):
                        if tkey in tcfg:
                            record_tool(f"target.{triple}.{tkey}", tcfg[tkey])
    return config_tools


def _collect_pytest_configured_pythonpaths(root, cfg_map, cache, touched=None):
    import stat as stat_mod

    resolved_root = root.resolve()
    configured = {}
    for label, cfg_path in sorted(cfg_map.items()):
        cfg_dir = cfg_path.resolve().parent
        for sec in pytest_config_sections(cfg_path):
            if "pythonpath" not in sec:
                continue
            for idx, raw_pp in enumerate(_split_cfg_values(sec["pythonpath"])):
                cand = (Path(raw_pp) if os.path.isabs(raw_pp) else (cfg_dir / raw_pp))
                key = f"{label}:pythonpath[{idx}]:{raw_pp}"
                if not cand.exists() and not cand.is_symlink():
                    configured[key] = "missing"
                    continue
                try:
                    st = cand.stat()
                    c_res = cand.resolve()
                except OSError as exc:
                    raise ValueError(f"broken or unreadable pytest pythonpath {raw_pp} in {label}") from exc
                in_repo = _is_covered_by_workspace_tree(resolved_root, c_res)
                if stat_mod.S_ISDIR(st.st_mode):
                    configured[key] = f"dir:{_walk_package_dir_signature(c_res, cache, in_repo=in_repo, touched=touched)}"
                elif stat_mod.S_ISREG(st.st_mode):
                    configured[key] = f"file:{_cached_file_sha256(c_res, st, cache, direct_max=65536, touched=touched)}"
                else:
                    raise ValueError(f"unsupported pytest pythonpath target {raw_pp} in {label}")
    return configured


CARGO_TARGET_ARTIFACT_SUBDIRS = {
    "debug", "release", "doc", "tmp", "package", "nextest", "criterion", ".devtools",
}


def _is_cargo_profile_artifact_dir(dir_path):
    return any(
        os.path.isdir(os.path.join(dir_path, marker))
        for marker in (".fingerprint", "deps", "build", "incremental", "examples")
    )


def _discover_excluded_target_dirs(root, non_ignored=None, extra_dep_dirs=(), cache=None, ws_tree_sig=None):
    resolved_root = root.resolve()
    candidates = [resolved_root / "target"]
    for mpath in _seed_workspace_cargo_manifests(root, cache=cache, ws_tree_sig=ws_tree_sig):
        candidates.append(mpath.parent.resolve() / "target")
    if non_ignored:
        for rel in non_ignored:
            if Path(rel).name == "Cargo.toml":
                candidates.append((resolved_root / rel).resolve().parent / "target")
    for ext_d in extra_dep_dirs:
        candidates.append(Path(ext_d).resolve() / "target")
    ordered = []
    seen = set()
    for cand in candidates:
        if not cand.exists() and not cand.is_symlink():
            continue
        if cand.is_symlink():
            raise ValueError(f"unsupported symlinked target directory in workspace: {cand}")
        if not cand.is_dir():
            continue
        rc = cand.resolve()
        if rc not in seen:
            seen.add(rc)
            label = rc.relative_to(resolved_root).as_posix() if rc.is_relative_to(resolved_root) else f"ext:{rc.as_posix()}"
            ordered.append((label, rc))
    return sorted(ordered, key=lambda item: item[0])


def _collect_target_dir_source_signatures(
    root, cache, touched=None, non_ignored=None, extra_dep_dirs=(), return_hashed_paths=False,
    include_factorio=False, ws_tree_sig=None,
):
    import stat as stat_mod

    factorio_exts = {".lua", ".cfg", ".json", ".png", ".jpg", ".ogg", ".wav", ".zip"}
    entries = []
    hashed_paths = set()
    for base_label, target_root in _discover_excluded_target_dirs(
        root, non_ignored=non_ignored, extra_dep_dirs=extra_dep_dirs, cache=cache, ws_tree_sig=ws_tree_sig,
    ):
        stack = [(str(target_root), "", False)]
        while stack:
            cur_fs, cur_rel, factorio_only = stack.pop()
            try:
                with os.scandir(cur_fs) as it:
                    children = sorted(it, key=lambda e: e.name)
            except OSError as exc:
                raise ValueError(f"unreadable workspace target directory {cur_fs}") from exc
            for entry in reversed(children):
                ename = entry.name
                if ename in GENERATED_PACKAGE_STATE_DIRS or ename == "CACHEDIR.TAG" or ename.startswith("."):
                    continue
                is_cargo_skip_top = cur_rel == "" and (ename in CARGO_TARGET_ARTIFACT_SUBDIRS or ename.startswith("flycheck"))
                if is_cargo_skip_top and not include_factorio:
                    continue
                rel = f"{cur_rel}/{ename}" if cur_rel else ename
                try:
                    is_sym = entry.is_symlink()
                    if not is_sym and entry.is_dir(follow_symlinks=False):
                        is_cargo_sub = (
                            is_cargo_skip_top
                            or _is_cargo_profile_artifact_dir(entry.path)
                            or ("/" not in cur_rel and ename in CARGO_TARGET_ARTIFACT_SUBDIRS)
                        )
                        if is_cargo_sub:
                            if include_factorio:
                                stack.append((entry.path, rel, True))
                            continue
                        stack.append((entry.path, rel, factorio_only))
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise ValueError(f"unreadable entry in workspace target directory {entry.path}") from exc
                if is_sym:
                    raise ValueError(f"unsupported symlink in workspace target directory: {entry.path}")
                if not stat_mod.S_ISREG(st.st_mode):
                    continue
                if factorio_only and Path(ename).suffix.lower() not in factorio_exts:
                    continue
                fsha = _lookup_or_store_file_sha(entry.path, st, cache, touched=touched)
                entries.append(f"{base_label}/{rel}:{st.st_size}:{fsha}")
                if return_hashed_paths:
                    hashed_paths.add(Path(entry.path).resolve())
    sig = digest("\n".join(entries).encode("utf-8")) if entries else ""
    return (sig, hashed_paths) if return_hashed_paths else sig


def fingerprint(root, stacks, state, pytest_sharded=False, non_ignored=None, return_pair=False, mem_cache=None):
    import shlex

    env = normalized_repo_env(root)
    if non_ignored is None:
        non_ignored = list_non_ignored(root)
    hints = _load_validated_wb_hints(root)
    unittest_mods = _matching_unittest_modules(root, non_ignored=non_ignored, hints=hints)
    cache_path = state / "tool-fp-cache.json"
    cache = mem_cache if isinstance(mem_cache, dict) else read_object(cache_path)
    before = dict(cache)
    touched = set()
    tools = {}
    files = {".wb.toml"}
    inputs = {
        "receipt_schema_version": SCHEMA,
        "wbtest_sha256": digest(Path(__file__).read_bytes()),
        "stack": stacks[0] if len(stacks) == 1 else stacks,
        "synthetic_runners": bool(env.get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") == "1"),
        "tools": tools,
        "workspace_tree": _walk_package_dir_signature(root, cache, in_repo=True, touched=touched),
    }
    ext_cargo_dep_dirs = []
    names = []
    wrappers = []
    slicing_gates = set(((hints.get("slicing") or {}).get("full_release_gates") or ()))
    if (isinstance(hints.get("wesl"), dict) or "wesl_check" in slicing_gates) and resolve_exec_in_repo(
        root, "wb-wesl-check", env=env
    ):
        wrappers.append("wb-wesl-check")
    if (_repo_has_manifests(root, non_ignored=non_ignored, hints=hints) or "manifest_sync" in slicing_gates) and resolve_exec_in_repo(
        root, "wb-manifest-sync", env=env
    ):
        wrappers.append("wb-manifest-sync")
    if unittest_mods:
        inputs["python_unittest"] = sys.version_info[:3]
        py3_exe = resolve_exec_in_repo(root, "python3", env=env) or sys.executable
        tools["python3"] = executable_identity(py3_exe, cache)
    if "python" in stacks:
        inputs["python"] = sys.version_info[:3]
        inputs["pytest_sharded"] = pytest_sharded
        py_env_keys = (
            "WB_CI_RELAXED_PERF", "WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD",
            "WB_TEST_ALLOW_SYNTHETIC_RUNNERS",
            "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
            "PYTHONHASHSEED", "PYTHONPATH", "PYTHONOPTIMIZE",
            "PYTHONNOUSERSITE", "PYTHONUSERBASE", "PYTHONHOME", "VIRTUAL_ENV",
        )
        py_env_map = {k: env[k] for k in py_env_keys if k in env}
        if env.get("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD") != "1":
            py_env_map["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        norm_addopts = shlex.split(env.get("PYTEST_ADDOPTS", ""))
        if norm_addopts:
            py_env_map["PYTEST_ADDOPTS_TOKENS"] = norm_addopts
        inputs["python_env"] = py_env_map
        names.append("pytest")
        files.update([*PYTEST_CONFIGS, "uv.lock"])
        files.update(p.name for p in root.glob("requirements*.txt"))
        extra_digests = {}
        for label, cf in relevant_pytest_conftests(root, non_ignored=non_ignored).items():
            extra_digests[label] = digest(cf.read_bytes())
        cfg_map = relevant_pytest_configs(root, non_ignored=non_ignored)
        for label, cfg_path in cfg_map.items():
            extra_digests[label] = digest(cfg_path.read_bytes())
        if extra_digests:
            inputs["pytest_ancestors_and_conftests"] = extra_digests
        cfg_pypaths = _collect_pytest_configured_pythonpaths(root, cfg_map, cache, touched=touched)
        if cfg_pypaths:
            inputs["pytest_configured_pythonpaths"] = cfg_pypaths
    if "rust" in stacks:
        names.extend(["rustc", "cargo"])
        if resolve_exec_in_repo(root, "rustdoc", env=env):
            names.append("rustdoc")
        if env.get("WB_NO_NEXTEST") != "1" and resolve_exec_in_repo(root, "cargo-nextest", env=env):
            names.append("cargo-nextest")
        wrappers.append("wb-run")
        rust_env = {
            "RUSTUP_TOOLCHAIN", "RUSTUP_HOME", "CARGO_HOME", "RUSTC", "RUSTDOC",
            "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTFLAGS", "RUSTDOCFLAGS",
            "CARGO_BUILD_TARGET", "CARGO_ENCODED_RUSTFLAGS", "CARGO_ENCODED_RUSTDOCFLAGS",
            "CARGO_INCREMENTAL", "WB_CARGO_FAST_DEV", "WB_NO_NEXTEST", "NEXTEST_PROFILE",
        }
        cargo_env_map = {
            k: v for k, v in env.items()
            if k not in {"CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"}
            and (k in rust_env or k.startswith(("CARGO_PROFILE_", "CARGO_TARGET_", "CARGO_BUILD_", "CARGO_REGISTRIES_")))
        }
        cargo_env_map.setdefault("CARGO_INCREMENTAL", "0")
        inputs["cargo_env"] = cargo_env_map
        for key in (
            "RUSTC", "RUSTDOC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER",
            "CARGO_BUILD_RUSTC", "CARGO_BUILD_RUSTDOC",
            "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
        ):
            override = env.get(key)
            if not override:
                continue
            executable = resolve_exec_in_repo(root, override, env=env)
            if not executable:
                raise ValueError(f"missing executable for {key}: {override}")
            tools[key] = executable_identity(executable, cache)
        for key, raw_val in sorted(env.items()):
            if key.startswith("CARGO_TARGET_") and key.endswith(("_RUNNER", "_LINKER")) and raw_val.strip():
                parts = shlex.split(raw_val)
                if parts:
                    resolved_target_tool = resolve_exec_in_repo(root, parts[0], env=env)
                    if not resolved_target_tool:
                        raise ValueError(f"missing executable for {key}: {parts[0]}")
                    tools[key] = executable_identity(resolved_target_tool, cache)
        files.update(["Cargo.lock", ".cargo/config.toml", ".cargo/config", ".config/nextest.toml"])
        files.update(p.name for p in root.glob("rust-toolchain*"))
        rust_toolchains = {}
        resolved_root = root.resolve()
        for tname in ("rust-toolchain.toml", "rust-toolchain"):
            local_tc = resolved_root / tname
            if local_tc.is_file():
                rust_toolchains[f"repo:{tname}"] = digest(local_tc.read_bytes())
        for anc in resolved_root.parents:
            for tname in ("rust-toolchain.toml", "rust-toolchain"):
                tfile = anc / tname
                if tfile.is_file():
                    rust_toolchains[f"ancestor:{tfile}"] = digest(tfile.read_bytes())
        if rust_toolchains:
            inputs["rust_toolchains"] = rust_toolchains
        cargo_cfgs = {}
        cargo_cfg_files = {}
        for cname in ("config.toml", "config"):
            local_cf = root / ".cargo" / cname
            if local_cf.is_file():
                cargo_cfg_files[f"repo:.cargo/{cname}"] = local_cf
        cargo_home = Path(env.get("CARGO_HOME") or (Path.home() / ".cargo")).expanduser()
        for cname in ("config.toml", "config"):
            ch_file = cargo_home / cname
            if ch_file.is_file():
                cargo_cfgs[f"cargo_home:{ch_file}"] = digest(ch_file.read_bytes())
                cargo_cfg_files[f"cargo_home:{ch_file}"] = ch_file
        for anc in root.resolve().parents:
            for cname in ("config.toml", "config"):
                anc_file = anc / ".cargo" / cname
                if anc_file.is_file():
                    cargo_cfgs[f"ancestor:{anc_file}"] = digest(anc_file.read_bytes())
                    cargo_cfg_files[f"ancestor:{anc_file}"] = anc_file
        if cargo_cfgs:
            inputs["cargo_external_configs"] = cargo_cfgs
        cargo_cfg_tools = _collect_cargo_config_tools(root, cargo_cfg_files, env, cache, touched=touched)
        if cargo_cfg_tools:
            inputs["cargo_config_tools"] = cargo_cfg_tools
        ext_path_deps = _collect_external_cargo_path_deps(
            root, cache, non_ignored=non_ignored, touched=touched, cargo_cfg_files=cargo_cfg_files,
            ws_tree_sig=inputs["workspace_tree"],
        )
        if ext_path_deps:
            inputs["cargo_external_path_deps"] = ext_path_deps
            for dep_k in ext_path_deps:
                if dep_k.startswith("dir:"):
                    ext_cargo_dep_dirs.append(dep_k[4:])
    if "rust" in stacks or "factorio" in stacks:
        tgt_src_sig = _collect_target_dir_source_signatures(
            root, cache, touched=touched, non_ignored=non_ignored,
            extra_dep_dirs=ext_cargo_dep_dirs, include_factorio=("factorio" in stacks),
            ws_tree_sig=inputs["workspace_tree"],
        )
        if tgt_src_sig:
            inputs["target_dir_sources"] = tgt_src_sig
    if "factorio" in stacks:
        names.append("factorio")
        wrappers.append("factorio-run")
        if (root / "src/factorio_agent_lab").is_dir() and (root / "sandbox/scenarios").is_dir():
            wrappers.append("lab")
        files.add("info.json")
    inputs["files"] = {
        name: digest((root / name).read_bytes())
        for name in files if (root / name).is_file()
    }

    for name in wrappers + names:
        exe = factorio_binary(root) if name == "factorio" else resolve_exec_in_repo(root, name, env=env)
        if not exe:
            raise ValueError(f"cannot fingerprint missing executable {name}")
        identity = executable_identity(exe, cache)
        if name in wrappers:
            tools[name] = identity
            continue
        if name in {"rustc", "cargo", "rustdoc"}:
            resolved_tool = active_rustup_tool(
                root, name, exe, inputs.get("rust_toolchains", {}), cache, env=env,
            )
            if resolved_tool != exe:
                tools[f"rustup_proxy_{name}"] = identity
                if name == "rustc":
                    tools["rustup_proxy"] = identity
                exe = resolved_tool
                identity = executable_identity(exe, cache)
        if name == "pytest":
            inputs["pytest_runtime"] = pytest_runtime_signature(root, exe, cache, env=env, touched=touched)
        key = json.dumps([
            name, *identity,
            "no_autoload_v1" if name == "pytest" else "",
        ])
        if not isinstance(cache.get(key), str) or not cache[key]:
            cache[key] = tool_output(root, exe, "--version", sanitize_pytest=(name == "pytest"))
        tools[name] = [*identity, cache[key]]
    _prune_fingerprint_cache(cache, touched=touched)
    if cache != before:
        wbconf.atomic_write_json(cache_path, cache)
    primary_fp = digest(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode())
    if not return_pair:
        return primary_fp
    if "python" not in stacks:
        return primary_fp, None
    alt_inputs = dict(inputs, pytest_sharded=not pytest_sharded)
    alt_fp = digest(json.dumps(alt_inputs, sort_keys=True, separators=(",", ":")).encode())
    return primary_fp, alt_fp


def receipt_path(state, common, tree, tier, fingerprint_id):
    return state / digest(os.fsencode(common)) / tree / f"{tier}-{fingerprint_id[:16]}.json"


def verify_slice(root, receipt, base, head):
    # integration_base() returns a merge base, hence an ancestor of HEAD.
    if not base or base == head:
        raise ValueError("slice requires an older integration base: use --base or a full run")
    tested_base = receipt.get("base_oid")
    if not (
        isinstance(tested_base, str) and len(tested_base) == len(head)
        and re.fullmatch(r"[0-9a-f]+", tested_base)
    ):
        raise ValueError("invalid receipt base")
    if tested_base != base and git(root, "merge-base", tested_base, base) != tested_base:
        raise ValueError("slice receipt starts after or outside the current integration base")
    raw = git(
        root, "diff", "--no-renames", "--ignore-submodules=none",
        "--name-only", "-z", f"{base}..{head}", "--",
    )
    paths = set(filter(None, raw.split("\0")))
    covered = receipt.get("covered_diff_paths")
    if not (
        paths and isinstance(covered, list)
        and all(isinstance(p, str) for p in covered)
        and paths.issubset(covered)
    ):
        raise ValueError("slice receipt does not cover a non-empty current diff")
    return sorted(paths)


def _norm_receipt_cmd(cmd):
    if len(cmd) == 3 and cmd[:2] in (["factorio-run", "lua-check"], ["factorio-run", "test-load"]):
        return (cmd[0], cmd[1], "<REPO>")
    if cmd and cmd[0] in ("wb-wesl-check", "wb-manifest-sync"):
        out = list(cmd)
        for idx, tok in enumerate(out[:-1]):
            if tok == "--repo":
                out[idx + 1] = "<REPO>"
        return tuple(out)
    return tuple(cmd)


def _validate_receipt_payload(root, receipt, tier, report, lab, sharded, non_ignored, minimum="full"):
    allow_synth = os.getenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") == "1"
    if bool(receipt.get("synthetic_runners")) != allow_synth:
        return False
    if not (_is_strict_int(receipt.get("executed_count")) and receipt["executed_count"] > 0):
        return False
    head_rec = receipt.get("head_oid")
    if not (isinstance(head_rec, str) and re.fullmatch(r"[0-9a-f]{40,64}", head_rec)):
        return False
    for num_key, min_val in (("timestamp", 0.000001), ("duration_ms", 0)):
        val = receipt.get(num_key)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or val < min_val:
            return False
    if receipt.get("stacks") != report["stacks"] or receipt.get("pytest_sharded") is not sharded:
        return False
    if receipt.get("error") or receipt.get("no_receipt"):
        return False
    if "rust" in report["stacks"] and not allow_synth:
        rust_env_deps = receipt.get("rust_env_deps")
        if not isinstance(rust_env_deps, dict):
            return False
        cur_env = normalized_repo_env(root)
        cur_env.setdefault("CARGO_INCREMENTAL", "0")
        for k_env, exp_tag in rust_env_deps.items():
            if not isinstance(k_env, str) or not isinstance(exp_tag, str):
                return False
            act_tag = (
                "unset"
                if k_env not in cur_env
                else f"set:{digest(cur_env[k_env].encode('utf-8', errors='surrogateescape'))}"
            )
            if act_tag != exp_tag:
                return False
    cmds = receipt.get("commands_run")
    if not (
        isinstance(cmds, list) and cmds
        and all(
            isinstance(c, list) and c and all(isinstance(t, str) and t for t in c)
            for c in cmds
        )
    ):
        return False
    recorded_norm = {_norm_receipt_cmd(c) for c in cmds}
    if tier == "full":
        diff_paths = []
        if report.get("base_oid") and report["base_oid"] != report.get("head_oid"):
            diff_paths = changed_paths(root, report["base_oid"], report["head_oid"])
        _, req_cmds, _, _, full_rust_meta = select(
            root, report["stacks"], lab, "full", report["base_oid"], diff_paths,
            2 if sharded else 1, non_ignored=non_ignored, return_rust_meta=True,
        )
        if not {_norm_receipt_cmd(c) for c in req_cmds}.issubset(recorded_norm):
            return False
        if diff_paths:
            if "python" in report["stacks"] and not allow_synth:
                exec_py_mods = receipt.get("python_executed_modules")
                if not isinstance(exec_py_mods, list):
                    return False
                exec_py_set = {m for m in exec_py_mods if isinstance(m, str)}
                mapped_py = _mapped_python_diff_modules(root, diff_paths, non_ignored=non_ignored)
                if not mapped_py.issubset(exec_py_set):
                    return False
            sl_tier, sl_cmds, _, _ = select(
                root, report["stacks"], lab, "slice", report["base_oid"], diff_paths,
                1, non_ignored=non_ignored,
            )
            if sl_tier == "slice":
                if minimum == "slice" and "rust" in report["stacks"] and len(full_rust_meta.get("all_members") or ()) > 1:
                    isolated_rust_reqs = {
                        _norm_receipt_cmd(c)
                        for c in sl_cmds
                        if c[:2] == ["wb-run", "cargo-test"] and "-p" in c
                    }
                    if not isolated_rust_reqs.issubset(recorded_norm):
                        return False
                if "python" in report["stacks"] and not allow_synth:
                    for c in sl_cmds:
                        if c[:2] == ["pytest", "-q"] and len(c) > 2 and c != ["pytest", "-q", "-k", "test_fast_"]:
                            if not set(c[2:]).issubset(exec_py_set):
                                return False
        return True
    current_paths = verify_slice(root, receipt, report["base_oid"], report["head_oid"])
    req_tier, req_cmds, _, _ = select(
        root, report["stacks"], lab, "slice", report["base_oid"], current_paths,
        1, non_ignored=non_ignored,
    )
    if req_tier != "slice":
        return False
    valid_py_mods = _non_ignored_python_test_modules(root, non_ignored) if "python" in report["stacks"] else set()
    valid_ut_mods = _matching_unittest_modules(root, non_ignored=non_ignored)
    recorded_py_targets = set()
    recorded_ut_targets = set()
    for c in cmds:
        if c[:3] == ["python3", "-m", "unittest"] and len(c) > 3 and all(arg in valid_ut_mods for arg in c[3:]):
            recorded_ut_targets.update(c[3:])
            continue
        if c[0] != "pytest":
            continue
        if c in (["pytest", "-q"], ["pytest", "-q", "-k", "test_fast_"]):
            continue
        if c[:2] == ["pytest", "-q"] and len(c) > 2 and all(arg in valid_py_mods for arg in c[2:]):
            recorded_py_targets.update(c[2:])
            continue
        return False
    has_full_pytest = ("pytest", "-q") in recorded_norm
    for req in req_cmds:
        if req[:2] == ["pytest", "-q"] and len(req) > 2 and req != ["pytest", "-q", "-k", "test_fast_"]:
            if not (has_full_pytest or set(req[2:]).issubset(recorded_py_targets)):
                return False
        elif req[:3] == ["python3", "-m", "unittest"] and len(req) > 3:
            if not set(req[3:]).issubset(recorded_ut_targets):
                return False
        elif _norm_receipt_cmd(req) not in recorded_norm:
            return False
    return True


def verify(root, state, report, minimum, jobs, lab=False, non_ignored=None):
    before = report["head_oid"], report["tree_oid"]
    if not before[0] or not before[1]:
        raise ValueError("no committed tree")
    if not clean(root):
        raise ValueError("dirty worktree or untracked files")
    tree = report["tree_oid"]
    if "python" in report["stacks"]:
        if os.getenv("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD") == "1":
            raise ValueError("unrestricted pytest plugin autoload cannot verify receipts")
        if non_ignored is None:
            non_ignored = list_non_ignored(root)
        check_pytest_selection(root, non_ignored=non_ignored)
    if "rust" in report["stacks"]:
        check_nextest_selection(root)
    common = report["git_common_dir"]
    sharded = False
    if jobs > 1 and "python" in report["stacks"]:
        sharded = len(
            full_pytest(
                root, python_tests(root, non_ignored=non_ignored), jobs,
                non_ignored=non_ignored, already_checked=True,
            )
        ) > 1
    shared_cache = read_object(state / "tool-fp-cache.json")
    fp = fingerprint(root, report["stacks"], state, sharded, non_ignored=non_ignored, mem_cache=shared_cache)
    for tier in ("full", "slice") if minimum == "slice" else ("full",):
        if tier == "slice" and sharded:
            sharded = False
            fp = fingerprint(root, report["stacks"], state, sharded, non_ignored=non_ignored, mem_cache=shared_cache)
        path = receipt_path(state, common, tree, tier, fp)
        with _with_tree_receipt_lock(state, common, tree):
            wm_pair = _reconcile_watermark_locked(_watermark_path(state, common, tree))
            receipt = read_object(path)
        if wm_pair is None:
            continue
        next_seq, failed_seq = wm_pair
        expected = {
            "schema_version": SCHEMA, "git_common_dir": common,
            "tree_oid": tree, "tier": tier, "env_fingerprint": fp,
        }
        if any(receipt.get(k) != v for k, v in expected.items()):
            continue
        run_seq = receipt.get("run_seq")
        if (
            not isinstance(run_seq, int)
            or isinstance(run_seq, bool)
            or not (0 <= failed_seq < run_seq <= next_seq)
        ):
            continue
        if not _validate_receipt_payload(root, receipt, tier, report, lab, sharded, non_ignored, minimum=minimum):
            continue
        with _with_tree_receipt_lock(state, common, tree):
            fresh_non_ignored = list_non_ignored(root)
            if "python" in report["stacks"]:
                check_pytest_selection(root, non_ignored=fresh_non_ignored)
            fp_ok = fingerprint(root, report["stacks"], state, sharded, non_ignored=fresh_non_ignored, mem_cache=shared_cache) == fp
            if not clean(root) or snapshot(root) != before:
                raise ValueError("worktree, HEAD or tree changed during verification")
            if not fp_ok:
                continue
            wm_final = _reconcile_watermark_locked(_watermark_path(state, common, tree))
            receipt_final = read_object(path)
        if wm_final is None or receipt_final != receipt:
            continue
        if not (0 <= wm_final[1] < run_seq <= wm_final[0]):
            continue
        return dict(report, tier=tier, receipt=str(path), env_fingerprint=fp,
                    pytest_sharded=sharded)
    raise ValueError(f"no matching receipt for this tree and environment (minimum {minimum})")


ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text):
    return ANSI_ESCAPE_RE.sub("", text)


def executed_tests(command, line):
    """Count only anchored runner summary lines, excluding unexecuted xfail(run=False)."""
    cleaned = strip_ansi(line)
    if command[0] == "pytest":
        stripped = cleaned.strip()
        if not re.match(
            r"^(?:=+\s*)?\d+\s+[a-z]+(?:,\s*\d+\s+[a-z]+)*(?:\s*,\s*\d+\s+warnings?)?\s+in\s+\d+(?:\.\d+)?s\b",
            stripped,
        ):
            return 0
        return sum(int(n) for n in re.findall(r"\b(\d+)\s+(?:passed|xpassed)\b", stripped))
    if command[0] == "wb-run":
        stripped_wb = cleaned.strip()
        match = (
            re.match(r"^RESULT:\s+cargo-test\s+exit=0\b.*\bpassed=(\d+)\b", stripped_wb)
            or re.match(r"^test totals: (\d+) passed", stripped_wb)
        )
    elif command[:2] == ["cargo", "nextest"]:
        match = re.search(r"Summary\s+\[[^]]+\]\s+(\d+) tests? run:", cleaned)
    elif command[:2] == ["cargo", "test"]:
        match = re.search(r"test result: ok\. (\d+) passed", cleaned)
    else:
        return int(command[:2] == ["lab", "test"] and cleaned.startswith("PASS "))
    return int(match[1]) if match else 0


def lab_scenario_slugs(root):
    scenarios = root / "sandbox/scenarios"
    if not scenarios.is_dir():
        return set()
    return {
        p.name
        for p in scenarios.iterdir()
        if p.is_dir()
        and not p.name.startswith("_")
        and ((p / "scenario.json").is_file() or (p / "control.lua").is_file())
    }


def _has_exact_factorio_mod_record(text, expected_mod_name):
    if not expected_mod_name:
        return False
    for match in re.finditer(r"\bLoading mod\s+([^\s]+)", text):
        if match.group(1) == expected_mod_name:
            return True
    for match in re.finditer(r"(?:^|\s)mod=([^\s]+)", text):
        if match.group(1) == expected_mod_name:
            return True
    return False


def _pytest_extra_quiet_compensation(root, env, non_ignored=None):
    import shlex

    tokens = list(shlex.split(env.get("PYTEST_ADDOPTS", "")))
    for _, cfg_path in relevant_pytest_configs(root, non_ignored=non_ignored).items():
        try:
            for sec in pytest_config_sections(cfg_path):
                if "addopts" in sec:
                    tokens.extend(_split_cfg_values(sec.get("addopts", "")))
        except ValueError:
            pass
    q_count = 0
    v_count = 0
    for tok in tokens:
        if tok == "--quiet":
            q_count += 1
        elif tok == "--verbose":
            v_count += 1
        elif tok.startswith("-") and not tok.startswith("--") and re.fullmatch(r"-[qvsl]+", tok):
            q_count += tok.count("q")
            v_count += tok.count("v")
    return max(0, q_count - v_count)


_PYTEST_BASETEMP_GUARD_PLUGIN_CODE = """\
import os, pathlib, pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if getattr(config.option, "cacheclear", False):
        raise pytest.UsageError("destructive pytest --cache-clear option rejected")
    exp = os.environ.get("WBTEST_EXPECTED_BASETEMP") or ""
    if exp:
        act = str(getattr(config.option, "basetemp", "") or "")
        if not act or os.path.realpath(act) != os.path.realpath(exp):
            raise pytest.UsageError(f"conflicting pytest basetemp override: {act!r} != {exp!r}")
    exp_c = os.environ.get("WBTEST_EXPECTED_CACHEDIR") or ""
    if exp_c:
        raw_c = str(config.getini("cache_dir") or "")
        root_p = pathlib.Path(str(getattr(config, "rootpath", None) or os.getcwd()))
        act_c = str(pathlib.Path(raw_c) if os.path.isabs(raw_c) else (root_p / raw_c))
        if not raw_c or os.path.realpath(act_c) != os.path.realpath(exp_c):
            raise pytest.UsageError(f"conflicting pytest cache_dir override: {act_c!r} != {exp_c!r}")
"""


_PYTEST_AUDIT_PLUGIN_CODE = """\
import builtins, importlib.machinery, inspect, json, os, pathlib, pytest, sys, sysconfig, zipimport
try:
    from _pytest.assertion.rewrite import AssertionRewritingHook as _AssertionRewritingHook
except Exception:
    _AssertionRewritingHook = None

_COLLECTED = set()
_COLLECTED_NODES = set()
_ACCOUNTED_NODES = set()
_NODE_FILE = {}
_EXECUTED = {}
_FAILED_REPORTS = []
_DESELECTED_COUNT = 0
_UNHANDLED_ASYNC = []
_UNAUTHORIZED_PLUGINS = set()
_INTERRUPTED = []
_LOADED_MODULE_FILES = set()
_ASYNC_PLUGINS = ("asyncio", "anyio", "trio", "twisted")
_ORIG_IMPORT = builtins.__import__
_ORIG_LOADERS = []


def _record_path_str(raw_path):
    if isinstance(raw_path, str) and raw_path and not raw_path.startswith("<"):
        _LOADED_MODULE_FILES.add(raw_path)


def _record_mod_file(mod_obj):
    if mod_obj is None:
        return
    _record_path_str(getattr(mod_obj, "__file__", None))


def _snapshot_loaded_modules():
    for m in list(sys.modules.values()):
        _record_mod_file(m)


def _install_loader_hooks():
    loader_targets = [
        (importlib.machinery.SourceFileLoader, "exec_module"),
        (importlib.machinery.SourcelessFileLoader, "exec_module"),
        (zipimport.zipimporter, "exec_module"),
    ]
    if _AssertionRewritingHook is not None:
        loader_targets.append((_AssertionRewritingHook, "exec_module"))
    for cls, meth in loader_targets:
        orig_fn = getattr(cls, meth, None)
        if orig_fn is None:
            continue
        _ORIG_LOADERS.append((cls, meth, orig_fn))

        def _wrapped_exec(self, module, _orig=orig_fn):
            _record_path_str(getattr(self, "path", None) or getattr(module, "__file__", None))
            res = _orig(self, module)
            _record_mod_file(module)
            return res

        setattr(cls, meth, _wrapped_exec)

    orig_ext = getattr(importlib.machinery.ExtensionFileLoader, "create_module", None)
    if orig_ext is not None:
        _ORIG_LOADERS.append((importlib.machinery.ExtensionFileLoader, "create_module", orig_ext))

        def _wrapped_ext(self, spec, _orig=orig_ext):
            _record_path_str(getattr(spec, "origin", None) or getattr(self, "path", None))
            return _orig(self, spec)

        importlib.machinery.ExtensionFileLoader.create_module = _wrapped_ext


def _auditing_import(name, globals=None, locals=None, fromlist=(), level=0):
    mod = _ORIG_IMPORT(name, globals, locals, fromlist, level)
    _record_mod_file(mod)
    if fromlist:
        pkg_name = getattr(mod, "__name__", "")
        if pkg_name:
            for sub in fromlist:
                if isinstance(sub, str) and sub != "*":
                    _record_mod_file(sys.modules.get(f"{pkg_name}.{sub}"))
    return mod


_install_loader_hooks()
builtins.__import__ = _auditing_import
_snapshot_loaded_modules()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if getattr(config.option, "cacheclear", False):
        raise pytest.UsageError("destructive pytest --cache-clear option rejected")
    exp = os.environ.get("WBTEST_EXPECTED_BASETEMP") or ""
    if exp:
        act = str(getattr(config.option, "basetemp", "") or "")
        if not act or os.path.realpath(act) != os.path.realpath(exp):
            raise pytest.UsageError(f"conflicting pytest basetemp override: {act!r} != {exp!r}")
    exp_c = os.environ.get("WBTEST_EXPECTED_CACHEDIR") or ""
    if exp_c:
        raw_c = str(config.getini("cache_dir") or "")
        root_p = pathlib.Path(str(getattr(config, "rootpath", None) or os.getcwd()))
        act_c = str(pathlib.Path(raw_c) if os.path.isabs(raw_c) else (root_p / raw_c))
        if not raw_c or os.path.realpath(act_c) != os.path.realpath(exp_c):
            raise pytest.UsageError(f"conflicting pytest cache_dir override: {act_c!r} != {exp_c!r}")


def _launcher_bin_excludes():
    bins = set()
    for skey in ("scripts",):
        sp = sysconfig.get_path(skey)
        if sp:
            sa = os.path.abspath(sp)
            bins.add(sa)
            bins.add(os.path.realpath(sa))
    for bin_cand in (
        "/bin", "/usr/bin", "/usr/local/bin",
        os.path.dirname(os.path.abspath(sys.executable)) if sys.executable else "",
        os.path.dirname(os.path.realpath(sys.executable)) if sys.executable else "",
        os.path.dirname(os.path.abspath(sys.argv[0])) if sys.argv and sys.argv[0] else "",
        os.path.dirname(os.path.realpath(sys.argv[0])) if sys.argv and sys.argv[0] else "",
        os.path.join(os.path.abspath(sys.prefix), "bin"),
        os.path.join(os.path.abspath(sys.base_prefix), "bin"),
    ):
        if bin_cand:
            bins.add(os.path.abspath(bin_cand))
            bins.add(os.path.realpath(bin_cand))
    return bins


def _strip_unfingerprinted_launcher_bins():
    bins = _launcher_bin_excludes()
    keep_explicit = set()
    for raw_keep in (os.environ.get("WBTEST_EXPLICIT_IMPORTS") or "").split(os.pathsep):
        if raw_keep:
            keep_explicit.add(os.path.abspath(raw_keep))
            keep_explicit.add(os.path.realpath(raw_keep))
    repo_root = os.environ.get("WBTEST_REPO_ROOT") or ""
    repo_res = pathlib.Path(repo_root).resolve() if repo_root else None
    cleaned_sp = []
    for p in sys.path:
        if not p:
            cleaned_sp.append(p)
            continue
        ap = os.path.abspath(p)
        rp = os.path.realpath(ap)
        if (ap in bins or rp in bins) and ap not in keep_explicit and rp not in keep_explicit:
            if repo_res is not None:
                rp_obj = pathlib.Path(rp)
                if rp_obj == repo_res or rp_obj.is_relative_to(repo_res):
                    cleaned_sp.append(p)
                    continue
            continue
        cleaned_sp.append(p)
    sys.path[:] = cleaned_sp


_strip_unfingerprinted_launcher_bins()


def _excluded_sys_paths():
    excl = _launcher_bin_excludes()
    for skey in ("stdlib", "platstdlib"):
        sp = sysconfig.get_path(skey)
        if sp:
            sa = os.path.abspath(sp)
            excl.add(sa)
            excl.add(os.path.realpath(sa))
            excl.add(os.path.abspath(os.path.join(sa, "lib-dynload")))
            p_obj = pathlib.Path(sa)
            excl.add(os.path.abspath(str(p_obj.parent / f"{p_obj.name.replace('.', '')}.zip")))
    return excl


def _check_plugin_allowed(name, plug, allowed_conftests):
    if plug is None:
        return
    if inspect.ismodule(plug):
        mod_name = getattr(plug, "__name__", "") or ""
        pfile = getattr(plug, "__file__", "") or ""
        if pfile:
            rp = str(pathlib.Path(pfile).resolve())
            if rp in allowed_conftests:
                return
    else:
        mod_name = getattr(type(plug), "__module__", "") or ""
    if mod_name == "_pytest" or mod_name.startswith("_pytest.") or mod_name in ("_wbtest_pytest_audit", "_wbtest_basetemp_guard"):
        return
    if name == "legacypath-tmpdir" and mod_name == "builtins":
        return
    _UNAUTHORIZED_PLUGINS.add(f"{name or '?'}:{mod_name or type(plug).__name__}")


def pytest_plugin_registered(plugin, manager):
    allowed = set(filter(None, (os.environ.get("WBTEST_ALLOWED_CONFTESTS") or "").split(os.pathsep)))
    name = ""
    try:
        name = manager.get_name(plugin) or ""
    except Exception:
        pass
    _check_plugin_allowed(name, plugin, allowed)


def pytest_collection_finish(session):
    pm = session.config.pluginmanager
    allowed = set(filter(None, (os.environ.get("WBTEST_ALLOWED_CONFTESTS") or "").split(os.pathsep)))
    for pname, plug in pm.list_name_plugin():
        _check_plugin_allowed(pname, plug, allowed)
    has_async_plugin = any(pm.hasplugin(name) or pm.hasplugin(f"pytest_{name}") for name in _ASYNC_PLUGINS)
    for item in session.items:
        _COLLECTED_NODES.add(item.nodeid)
        p = getattr(item, "path", None) or getattr(item, "fspath", None)
        if p is not None:
            resolved_p = str(pathlib.Path(str(p)).resolve())
            _COLLECTED.add(resolved_p)
            _NODE_FILE[item.nodeid] = resolved_p
        obj = getattr(item, "obj", None)
        if obj is not None and inspect.iscoroutinefunction(obj) and not has_async_plugin:
            _UNHANDLED_ASYNC.append(item.nodeid)


def pytest_deselected(items):
    global _DESELECTED_COUNT
    _DESELECTED_COUNT += len(items)


def pytest_keyboard_interrupt(excinfo):
    _INTERRUPTED.append(str(getattr(excinfo, "typename", "Interrupted")))


def pytest_warning_recorded(warning_message):
    msg = str(getattr(warning_message, "message", ""))
    cat = getattr(getattr(warning_message, "category", None), "__name__", "")
    if "Coroutine" in cat or "async def functions are not natively supported" in msg or "was never awaited" in msg:
        _UNHANDLED_ASYNC.append(msg[:120] or cat)


def pytest_runtest_logreport(report):
    if report.outcome == "failed":
        _FAILED_REPORTS.append(f"{report.nodeid}:{report.when}")
    if report.when == "call" and report.outcome in ("passed", "failed", "skipped"):
        _ACCOUNTED_NODES.add(report.nodeid)
    elif report.when in ("setup", "teardown") and report.outcome in ("skipped", "failed"):
        _ACCOUNTED_NODES.add(report.nodeid)
    if report.when == "call" and (report.outcome == "passed" or hasattr(report, "wasxfail")):
        key = _NODE_FILE.get(report.nodeid)
        if not key:
            fsp = getattr(report, "fspath", "")
            if fsp:
                key = str(pathlib.Path(str(fsp)).resolve())
        if key:
            _EXECUTED[key] = _EXECUTED.get(key, 0) + 1


def pytest_sessionfinish(session, exitstatus):
    builtins.__import__ = _ORIG_IMPORT
    for _cls, _meth, _orig_fn in reversed(_ORIG_LOADERS):
        setattr(_cls, _meth, _orig_fn)
    _snapshot_loaded_modules()
    out = os.environ.get("WBTEST_AUDIT_JSON")
    if out:
        if getattr(session, "shouldstop", False) or getattr(session, "shouldfail", False):
            _INTERRUPTED.append("shouldstop")
        if int(exitstatus) == 2:
            _INTERRUPTED.append("exitstatus=2")
        excl = _excluded_sys_paths()
        self_dir = os.path.abspath(os.path.dirname(__file__))
        self_dir_res = pathlib.Path(self_dir).resolve()
        stdlib_dirs = []
        for skey in ("stdlib", "platstdlib"):
            sp = sysconfig.get_path(skey)
            if sp:
                stdlib_dirs.append(os.path.abspath(sp))
                stdlib_dirs.append(os.path.realpath(sp))
        eff_imports = []
        for raw_p in sys.path:
            if not raw_p:
                continue
            ap = os.path.abspath(raw_p)
            rp = os.path.realpath(ap)
            if ap in excl or rp in excl or ap == self_dir:
                continue
            eff_imports.append(ap)
        loaded_files = []
        seen_lf = set()
        for raw_mf in sorted(_LOADED_MODULE_FILES):
            mf_abs = os.path.abspath(raw_mf)
            try:
                mf_res_p = pathlib.Path(raw_mf).resolve()
                if mf_res_p.is_relative_to(self_dir_res):
                    continue
                mf_res_s = str(mf_res_p)
            except OSError:
                mf_res_s = mf_abs
            if pathlib.Path(mf_abs).is_relative_to(pathlib.Path(self_dir)):
                continue
            pair_key = (mf_abs, mf_res_s)
            if pair_key not in seen_lf:
                seen_lf.add(pair_key)
                loaded_files.append([mf_abs, mf_res_s])
        cfg = session.config
        inv_params = getattr(cfg, "invocation_params", None)
        inv_args = [str(x) for x in (getattr(inv_params, "args", ()) or ())]
        eff_args = [str(x) for x in (getattr(cfg, "args", ()) or ())]
        tpf = getattr(cfg, "_tmp_path_factory", None)
        bt_obj = getattr(tpf, "_basetemp", None) if tpf is not None else None
        basetemp_str = ""
        if bt_obj is not None:
            try:
                basetemp_str = str(pathlib.Path(bt_obj).resolve())
            except OSError:
                basetemp_str = ""
        opt = getattr(cfg, "option", None)
        pathlib.Path(out).write_text(
            json.dumps({
                "python_exe": os.path.abspath(sys.executable) if sys.executable else "",
                "sys_prefix": os.path.abspath(sys.prefix) if sys.prefix else "",
                "optimize": int(sys.flags.optimize),
                "exitstatus": int(exitstatus),
                "tests_failed": int(getattr(session, "testsfailed", 0) or 0),
                "failed_reports": _FAILED_REPORTS,
                "deselected_count": int(_DESELECTED_COUNT),
                "invocation_args": inv_args,
                "effective_args": eff_args,
                "keyword_expr": str(getattr(opt, "keyword", "") or "") if opt is not None else "",
                "mark_expr": str(getattr(opt, "markexpr", "") or "") if opt is not None else "",
                "collectonly": bool(getattr(opt, "collectonly", False)) if opt is not None else False,
                "maxfail": int(getattr(opt, "maxfail", 0) or 0) if opt is not None else 0,
                "ini_discovery": {
                    k: [str(x) for x in (cfg.getini(k) or ())]
                    for k in ("python_files", "python_classes", "python_functions")
                },
                "session_basetemp": basetemp_str,
                "stdlib_dirs": sorted(set(stdlib_dirs)),
                "interrupted": _INTERRUPTED,
                "unaccounted_nodes": sorted(_COLLECTED_NODES - _ACCOUNTED_NODES),
                "effective_imports": eff_imports,
                "loaded_module_files": loaded_files,
                "collected_files": sorted(_COLLECTED),
                "executed_by_file": _EXECUTED,
                "unhandled_async": _UNHANDLED_ASYNC,
                "unauthorized_plugins": sorted(_UNAUTHORIZED_PLUGINS),
            }),
            encoding="utf-8",
        )
"""


def _cargo_target_index(root, env):
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env)
    idx = {
        "member_names": set(),
        "ident_to_pkgs": {},
        "src_and_ident_to_pkgs": {},
        "exact_src_to_pkgs": {},
        "pkg_lib_name": {},
        "pkg_src_to_kind_name": {},
        "pkg_nonlib_name_to_kind_names": {},
        "pkg_ident_to_kind_names": {},
    }
    if not cargo_exe:
        return idx
    res = subprocess.run(
        [cargo_exe, "metadata", "--no-deps", "--format-version", "1"],
        cwd=root, env=_cargo_metadata_env(root, env), capture_output=True, text=True,
    )
    if res.returncode != 0:
        return idx
    try:
        meta = json.loads(res.stdout)
    except ValueError:
        return idx
    resolved_root = root.resolve()
    members = set(meta.get("workspace_members") or ())
    for pkg in meta.get("packages") or ():
        if not isinstance(pkg, dict) or pkg.get("id") not in members:
            continue
        pname = pkg.get("name")
        if not isinstance(pname, str) or not pname:
            continue
        idx["member_names"].add(pname)
        p_ident = pname.replace("-", "_")
        idx["ident_to_pkgs"].setdefault(p_ident, set()).add(pname)
        mp_raw = pkg.get("manifest_path")
        pkg_dir = Path(mp_raw).resolve().parent if isinstance(mp_raw, str) and mp_raw else None
        for tgt in pkg.get("targets") or ():
            if not isinstance(tgt, dict):
                continue
            tkind = _canonical_cargo_target_kind(tgt)
            if tkind == "custom-build":
                continue
            raw_tname = tgt.get("name")
            tname = raw_tname if isinstance(raw_tname, str) and raw_tname else pname
            t_ident = tname.replace("-", "_")
            idx["ident_to_pkgs"].setdefault(t_ident, set()).add(pname)
            idx["pkg_ident_to_kind_names"].setdefault((pname, t_ident), set()).add((tkind, tname))
            if tkind == "lib":
                idx["pkg_lib_name"][pname] = tname
            else:
                idx["pkg_nonlib_name_to_kind_names"].setdefault((pname, tname), set()).add((tkind, tname))
            src_raw = tgt.get("src_path")
            if isinstance(src_raw, str) and src_raw:
                src_p = Path(src_raw).resolve()
                candidates = {src_raw.replace("\\", "/"), src_p.as_posix()}
                if src_p.is_relative_to(resolved_root):
                    candidates.add(src_p.relative_to(resolved_root).as_posix())
                if pkg_dir and src_p.is_relative_to(pkg_dir):
                    candidates.add(src_p.relative_to(pkg_dir).as_posix())
                for c_src in candidates:
                    idx["exact_src_to_pkgs"].setdefault(c_src, set()).add(pname)
                    idx["src_and_ident_to_pkgs"].setdefault((c_src, t_ident), set()).add(pname)
                    idx["pkg_src_to_kind_name"].setdefault((pname, c_src), set()).add((tkind, tname))
    return idx


def _parse_wbrun_cargo_log_details(root, log_path, env):
    lp = Path(log_path)
    if not lp.is_file():
        return None, None, None
    try:
        raw_lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None, None, None
    idx = _cargo_target_index(root, env)
    member_names = idx["member_names"]
    ident_to_pkgs = idx["ident_to_pkgs"]
    src_and_ident_to_pkgs = idx["src_and_ident_to_pkgs"]
    exact_src_to_pkgs = idx["exact_src_to_pkgs"]
    pkg_lib_name = idx["pkg_lib_name"]
    pkg_src_to_kind_name = idx["pkg_src_to_kind_name"]
    pkg_nonlib_name = idx["pkg_nonlib_name_to_kind_names"]
    pkg_ident_to_kn = idx["pkg_ident_to_kind_names"]
    counts = {}
    kind_target_counts = {}
    filter_stats = {"cargo_filtered_out": 0, "nextest_passed": 0, "nextest_skipped": 0, "failed_records": 0}
    current_pkg = None
    current_kind_name = None
    in_nextest = False
    for raw_ln in raw_lines:
        clean = strip_ansi(raw_ln)
        stripped = clean.strip()
        if stripped.startswith("Nextest run ID ") or re.match(r"^Starting\s+\d+\s+tests?\s+across\s+\d+\s+binaries\b", stripped):
            in_nextest = True
            current_pkg = None
            current_kind_name = None
            continue
        if in_nextest:
            if re.match(r"^\s*(?:FAIL|ABORT|SIG[A-Z0-9]+|TIMEOUT)\s+\[", clean):
                filter_stats["failed_records"] += 1
            if m_nxs := re.match(r"^\s*Summary\s+\[[^\]]+\]\s+\d+\s+tests?\s+run:\s+(\d+)\s+passed\b(.*)$", clean):
                filter_stats["nextest_passed"] += int(m_nxs.group(1))
                if m_sk := re.search(r"\b(\d+)\s+skipped\b", m_nxs.group(2)):
                    filter_stats["nextest_skipped"] += int(m_sk.group(1))
                if m_fl := re.search(r"\b([1-9]\d*)\s+failed\b", m_nxs.group(2)):
                    filter_stats["failed_records"] += int(m_fl.group(1))
                continue
            if m_nx := re.match(r"^\s*PASS\s+\[[^\]]+\]\s+(?:\(\d+/\d+\)\s+)?([^\s]+)", clean):
                bin_id = m_nx.group(1)
                nx_pkg, sep, nx_bin = bin_id.partition("::")
                if not member_names or nx_pkg in member_names:
                    counts[nx_pkg] = counts.get(nx_pkg, 0) + 1
                    kn = None
                    if not sep:
                        kn = ("lib", pkg_lib_name.get(nx_pkg, nx_pkg))
                    elif "/" in nx_bin:
                        pfx, _, bname = nx_bin.partition("/")
                        if pfx in {"bin", "example", "bench", "test"} and bname:
                            kn = (pfx, bname)
                    else:
                        cands_kn = pkg_nonlib_name.get((nx_pkg, nx_bin)) or set()
                        kn = next(iter(cands_kn)) if len(cands_kn) == 1 else ("test", nx_bin)
                    if kn is not None:
                        t_key = (nx_pkg, kn[0], kn[1])
                        kind_target_counts[t_key] = kind_target_counts.get(t_key, 0) + 1
                continue
        if m_doc := re.match(r"^\s*Doc-tests\s+(\S+)", clean):
            in_nextest = False
            doc_ident = m_doc.group(1).strip("`").replace("-", "_")
            cands = ident_to_pkgs.get(doc_ident) or set()
            current_pkg = next(iter(cands)) if len(cands) == 1 else (doc_ident if doc_ident in member_names else None)
            current_kind_name = ("lib", pkg_lib_name.get(current_pkg, current_pkg)) if current_pkg else None
            continue
        m_run = (
            re.match(r"^\s*Running\s+(?:unittests\s+)?(?:([^\s`(]+)\s+)?\(([^)]+)\)", clean)
            or re.match(r"^\s*Running\s+`([^`]+)`", clean)
        )
        if m_run:
            in_nextest = False
            if m_run.lastindex == 2:
                src_hint = (m_run.group(1) or "").replace("\\", "/")
                bin_norm = m_run.group(2).replace("\\", "/")
            else:
                src_hint = ""
                bin_norm = m_run.group(1).replace("\\", "/")
            current_pkg = None
            current_kind_name = None
            base_bin = Path(bin_norm).name.removesuffix(".exe")
            m_stem = re.match(r"^(.+)-[0-9a-f]{8,}$", base_bin)
            stem_ident = (m_stem.group(1) if m_stem else base_bin).replace("-", "_")
            m_bld = re.search(r"(?:^|/)build/([^/]+)/[0-9a-f]+/out/", bin_norm)
            if m_bld and (not member_names or m_bld.group(1) in member_names):
                current_pkg = m_bld.group(1)
            else:
                for cand_set in (
                    src_and_ident_to_pkgs.get((src_hint, stem_ident)) if src_hint else None,
                    exact_src_to_pkgs.get(src_hint) if src_hint else None,
                    ident_to_pkgs.get(stem_ident),
                ):
                    if cand_set and len(cand_set) == 1:
                        current_pkg = next(iter(cand_set))
                        break
            if current_pkg:
                src_kn = pkg_src_to_kind_name.get((current_pkg, src_hint)) if src_hint else None
                if src_kn and len(src_kn) == 1:
                    current_kind_name = next(iter(src_kn))
                else:
                    id_kn = pkg_ident_to_kn.get((current_pkg, stem_ident))
                    if id_kn and len(id_kn) == 1:
                        current_kind_name = next(iter(id_kn))
            continue
        if not in_nextest and re.search(r"\btest result:\s+FAILED\b", clean):
            filter_stats["failed_records"] += 1
            current_pkg = None
            current_kind_name = None
            continue
        if not in_nextest and (m_res := re.search(r"\btest result:\s+ok\.\s+(\d+)\s+passed;", clean)):
            n_pass = int(m_res.group(1))
            if m_fail_n := re.search(r";\s*([1-9]\d*)\s+failed;", clean):
                filter_stats["failed_records"] += int(m_fail_n.group(1))
            if m_flt := re.search(r";\s*(\d+)\s+filtered out\b", clean):
                filter_stats["cargo_filtered_out"] += int(m_flt.group(1))
            if n_pass > 0 and current_pkg:
                counts[current_pkg] = counts.get(current_pkg, 0) + n_pass
                if current_kind_name is not None:
                    t_key = (current_pkg, current_kind_name[0], current_kind_name[1])
                    kind_target_counts[t_key] = kind_target_counts.get(t_key, 0) + n_pass
            current_pkg = None
            current_kind_name = None
    return counts, kind_target_counts, filter_stats


def _build_shared_pytest_context(root, certifying):
    env = normalized_repo_env(root)
    resolved_exe = resolve_exec_in_repo(root, "pytest", env=env)
    is_synth = bool(resolved_exe and _is_authorized_synthetic_pytest(resolved_exe, env))
    non_ignored = list_non_ignored(root)
    cfg_map = relevant_pytest_configs(root, non_ignored=non_ignored)
    conftest_map = relevant_pytest_conftests(root, non_ignored=non_ignored)
    expected_inventory = {
        str((root / rel).resolve())
        for rel in (_non_ignored_python_test_modules(root, non_ignored) | _non_ignored_doctests(root, non_ignored))
        if not _is_helper_only_file(root / rel)
    }
    q_comp = _pytest_extra_quiet_compensation(root, env, non_ignored=non_ignored)
    ctx = {
        "resolved_exe": resolved_exe,
        "is_synth": is_synth,
        "q_comp": q_comp,
        "expected_inventory": expected_inventory,
        "allowed_cf": [str(cf.resolve()) for cf in conftest_map.values()],
        "expected_python_exe": "",
        "expected_sys_prefix": "",
        "expected_ext_imports": None,
        "expected_ext_import_dirs": None,
        "expected_ext_import_files": None,
    }
    if certifying and not is_synth and resolved_exe:
        state_cache_p = Path(wbconf.state_root()) / "test-receipts" / "tool-fp-cache.json"
        probed_rt = _probe_live_pytest_runtime(root, resolved_exe, read_object(state_cache_p), env)
        expected_python_exe = probed_rt.get("python_exe") or ""
        expected_sys_prefix = probed_rt.get("sys_prefix") or ""
        pypath_entries = [p for p in (env.get("PYTHONPATH") or "").split(os.pathsep) if p]
        cfg_pp_entries = []
        for cfg_p in cfg_map.values():
            cfg_d = cfg_p.resolve().parent
            for sec in pytest_config_sections(cfg_p):
                if "pythonpath" in sec:
                    for raw_pp in _split_cfg_values(sec["pythonpath"]):
                        cfg_pp_entries.append(str((Path(raw_pp) if os.path.isabs(raw_pp) else (cfg_d / raw_pp))))
        seed_imports = [*pypath_entries, *(probed_rt.get("active") or ()), *cfg_pp_entries]
        extra_ed = _discover_editable_and_pth_dirs(seed_imports)
        ext_imports = set()
        ext_dirs = set()
        ext_files = set()
        for exe_cand in (resolved_exe, expected_python_exe):
            if exe_cand:
                ext_files.add(Path(os.path.abspath(exe_cand)))
                try:
                    ext_files.add(Path(exe_cand).resolve())
                except OSError:
                    pass
        for sm_p in (probed_rt.get("startup_module_files") or {}):
            try:
                ext_files.add(Path(sm_p).resolve())
            except OSError:
                pass
        resolved_root_pre = root.resolve()
        for cand_imp in [*seed_imports, *extra_ed]:
            cand_abs = Path(os.path.abspath(cand_imp))
            ext_imports.add(str(cand_abs))
            if cand_abs != resolved_root_pre and cand_abs.is_dir():
                ext_dirs.add(cand_abs)
            try:
                c_res = Path(cand_imp).resolve()
                ext_imports.add(str(c_res))
                if c_res != resolved_root_pre:
                    if c_res.is_dir():
                        ext_dirs.add(c_res)
                    elif c_res.is_file():
                        ext_files.add(c_res)
            except OSError:
                pass
        ctx.update(
            expected_python_exe=expected_python_exe,
            expected_sys_prefix=expected_sys_prefix,
            expected_ext_imports=ext_imports,
            expected_ext_import_dirs=ext_dirs,
            expected_ext_import_files=ext_files,
        )
    return ctx


def run_command(
    root, command, as_json, parallel=False, check_deselected=False,
    allow_zero_count=False, pytest_cache_dir=None, certifying=False,
    cargo_target_dir=None, rust_pkg_counts=None, all_rust_members=None,
    required_feature_targets=None, pytest_ctx=None, python_executed_modules=None,
):
    """Stream diagnostics while checking summaries from runners that allow empty suites."""
    import tempfile

    env = normalized_repo_env(root)
    if (
        cargo_target_dir is not None
        and command[:2] in (["wb-run", "cargo-test"], ["cargo", "test"], ["cargo", "nextest"], ["cargo", "check"])
    ):
        env["CARGO_TARGET_DIR"] = str(cargo_target_dir)
        env["CARGO_BUILD_BUILD_DIR"] = str(Path(cargo_target_dir) / "build-dir")
        env.setdefault("CARGO_INCREMENTAL", "0")
    if command[:3] == ["python3", "-m", "wbtest"]:
        lib_parent = str(Path(__file__).resolve().parent)
        orig_pp_wb = env.get("PYTHONPATH") or ""
        env["PYTHONPATH"] = f"{lib_parent}{os.pathsep}{orig_pp_wb}" if orig_pp_wb else lib_parent
    if command[0] == "pytest" and env.get("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD") != "1":
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if command[0] == "lab":
        env["FACTORIO_AGENT_LAB_DIR"] = str(root)
    if command[0] in {"lab", "factorio-run"}:
        if binary := factorio_binary(root):
            env["FACTORIO_BIN"] = binary
    if command[:3] == ["git", "diff", "--check"]:
        check_untracked_docs(root)
    resolved_exe = (
        pytest_ctx["resolved_exe"]
        if (pytest_ctx is not None and command[0] == "pytest")
        else resolve_exec_in_repo(root, command[0], env=env)
    )
    extra_pytest_flags = []
    basetemp_tmpdir = None
    audit_tmpdir = None
    audit_json_path = None
    expected_python_exe = ""
    expected_sys_prefix = ""
    expected_ext_imports = None
    expected_ext_import_dirs = None
    expected_ext_import_files = None
    is_smoke_filter = command[:4] == ["pytest", "-q", "-k", "test_fast_"]
    is_gated_pytest = command[0] == "pytest" and certifying
    if command[0] == "pytest":
        if pytest_ctx is None:
            check_unsafe_pytest_options(root, extra_args=command[1:])
            is_synth_pytest = bool(resolved_exe and _is_authorized_synthetic_pytest(resolved_exe, env))
            q_comp = _pytest_extra_quiet_compensation(root, env) if ("-q" in command[1:] or "--quiet" in command[1:]) else 0
        else:
            if command[1:]:
                check_unsafe_pytest_options(root, extra_args=command[1:], non_ignored=set())
            is_synth_pytest = pytest_ctx["is_synth"]
            q_comp = pytest_ctx["q_comp"] if ("-q" in command[1:] or "--quiet" in command[1:]) else 0
        if not is_synth_pytest:
            basetemp_tmpdir = tempfile.TemporaryDirectory(prefix="wbtest-basetemp-")
            bt_root = Path(basetemp_tmpdir.name)
            owned_basetemp = str(bt_root / "run")
            owned_cachedir = pytest_cache_dir or str(bt_root / "cache")
            env["WBTEST_EXPECTED_BASETEMP"] = owned_basetemp
            env["WBTEST_EXPECTED_CACHEDIR"] = owned_cachedir
            extra_pytest_flags.extend(["--basetemp", owned_basetemp, "-o", f"cache_dir={owned_cachedir}"])
            if not is_gated_pytest:
                guard_dir = bt_root / "guard"
                guard_dir.mkdir(parents=True, exist_ok=True)
                (guard_dir / "_wbtest_basetemp_guard.py").write_text(
                    _PYTEST_BASETEMP_GUARD_PLUGIN_CODE, encoding="utf-8"
                )
                orig_pp_bt = env.get("PYTHONPATH") or ""
                env["PYTHONPATH"] = f"{guard_dir}{os.pathsep}{orig_pp_bt}" if orig_pp_bt else str(guard_dir)
                env["PYTHONPYCACHEPREFIX"] = str(bt_root / "pycache")
                extra_pytest_flags.extend(["-p", "_wbtest_basetemp_guard"])
        elif pytest_cache_dir:
            extra_pytest_flags.extend(["-o", f"cache_dir={pytest_cache_dir}"])
        if q_comp > 0:
            extra_pytest_flags.extend(["-v"] * q_comp)
        if is_gated_pytest:
            audit_tmpdir = tempfile.TemporaryDirectory(prefix="wbtest-audit-")
            audit_dir = Path(audit_tmpdir.name)
            fresh_pycache = audit_dir / "pycache"
            fresh_pycache.mkdir(parents=True, exist_ok=True)
            env["PYTHONPYCACHEPREFIX"] = str(fresh_pycache)
            if not is_synth_pytest:
                p_ctx = pytest_ctx if pytest_ctx is not None else _build_shared_pytest_context(root, True)
                expected_python_exe = p_ctx["expected_python_exe"]
                expected_sys_prefix = p_ctx["expected_sys_prefix"]
                expected_ext_imports = p_ctx["expected_ext_imports"]
                expected_ext_import_dirs = p_ctx["expected_ext_import_dirs"]
                expected_ext_import_files = p_ctx["expected_ext_import_files"]
                allowed_cf = p_ctx["allowed_cf"]
                (audit_dir / "_wbtest_pytest_audit.py").write_text(_PYTEST_AUDIT_PLUGIN_CODE, encoding="utf-8")
                audit_json_path = audit_dir / "audit.json"
                orig_pp = env.get("PYTHONPATH") or ""
                env["WBTEST_REPO_ROOT"] = str(root.resolve())
                env["WBTEST_EXPLICIT_IMPORTS"] = orig_pp
                env["PYTHONPATH"] = f"{audit_dir}{os.pathsep}{orig_pp}" if orig_pp else str(audit_dir)
                env["WBTEST_AUDIT_JSON"] = str(audit_json_path)
                env["WBTEST_ALLOWED_CONFTESTS"] = os.pathsep.join(allowed_cf)
                extra_pytest_flags.extend(["-p", "_wbtest_pytest_audit"])
    head_exe = resolved_exe if resolved_exe else (sys.executable if command[0] == "python3" else command[0])
    py_script_cache_tmpdir = None
    if command[0] in ("python3", sys.executable) and "PYTHONPYCACHEPREFIX" not in env:
        py_script_cache_tmpdir = tempfile.TemporaryDirectory(prefix="wbtest-pycache-")
        env["PYTHONPYCACHEPREFIX"] = py_script_cache_tmpdir.name
    exec_command = [head_exe, *extra_pytest_flags, *command[1:]]
    stream = sys.stderr if as_json else sys.stdout
    print("+", *command, file=stream, flush=True)
    is_py_unittest = command[:3] == ["python3", "-m", "unittest"]
    is_domain_gate = command[0] in {"wb-wesl-check", "wb-manifest-sync"}
    require_count = not allow_zero_count and (
        command[0] in {"pytest", "wb-run"}
        or is_py_unittest
        or command[:2] in (
            ["lab", "test"], ["cargo", "test"], ["cargo", "nextest"],
            ["factorio-run", "test-load"],
        )
    )
    is_lua_check = command[:2] == ["factorio-run", "lua-check"]
    is_mod_load = command[:2] == ["factorio-run", "test-load"]
    expected_mod_name = ""
    if is_mod_load:
        raw_mod = read_object(root / "info.json").get("name")
        expected_mod_name = raw_mod.strip() if isinstance(raw_mod, str) else ""
    has_lua_sources = False
    if is_lua_check:
        has_lua_sources = any(rel.endswith(".lua") for rel in list_non_ignored(root))
    saw_lua_check_ok = False
    lua_checked_files = 0
    saw_mod_record = False
    saw_factorio_result_ok = False
    factorio_full_log = ""
    wbrun_full_log = ""
    count = 0
    ut_ran_total = 0
    ut_saw_ok = False
    ut_skipped_total = 0
    wb_result_count = None
    wb_totals_count = 0
    deselected = 0
    last_nonempty_line = ""
    missing = set()
    if command[:2] == ["lab", "test"]:
        if "--all" in command:
            missing = lab_scenario_slugs(root)
        else:
            end = command.index("--no-bench") if "--no-bench" in command else len(command)
            missing = {arg for arg in command[2:end] if not arg.startswith("-")}
    try:
        with subprocess.Popen(
            exec_command, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace",
        ) as process:
            for line in process.stdout:
                print(line, end="", file=stream, flush=True)
                stripped_clean = strip_ansi(line).strip()
                if stripped_clean:
                    last_nonempty_line = stripped_clean
                if is_lua_check and (lua_m := re.match(r"^RESULT:\s+lua-check\s+files=(\d+)\s+errors=0\b", stripped_clean)):
                    saw_lua_check_ok = True
                    lua_checked_files = int(lua_m.group(1))
                if is_mod_load:
                    if _has_exact_factorio_mod_record(stripped_clean, expected_mod_name):
                        saw_mod_record = True
                    if re.match(r"^RESULT:\s+factorio\s+exit=0\b", stripped_clean):
                        saw_factorio_result_ok = True
                        log_m = re.search(r"\bfull_log=(\S+)", stripped_clean)
                        if log_m:
                            factorio_full_log = log_m[1]
                if is_py_unittest:
                    if ut_m := re.match(r"^Ran\s+(\d+)\s+tests?\s+in\s+\d+(?:\.\d+)?s\b", stripped_clean):
                        ut_ran_total = int(ut_m.group(1))
                    elif ut_ok_m := re.match(r"^OK(?:\s+\(([^)]+)\))?$", stripped_clean):
                        ut_saw_ok = True
                        if ut_ok_m.group(1) and (sk_m := re.search(r"\bskipped=(\d+)\b", ut_ok_m.group(1))):
                            ut_skipped_total = int(sk_m.group(1))
                if command[0] == "wb-run":
                    if wb_m := re.match(r"^RESULT:\s+cargo-test\s+exit=0\b.*\bpassed=(\d+)\b", stripped_clean):
                        wb_result_count = int(wb_m[1])
                        if wlog_m := re.search(r"\bfull_log=(\S+)", stripped_clean):
                            wbrun_full_log = wlog_m[1]
                    elif tot_m := re.match(r"^test totals: (\d+) passed", stripped_clean):
                        wb_totals_count += int(tot_m[1])
                elif command[0] != "pytest":
                    count += executed_tests(command, line)
                elif check_deselected and audit_json_path is None:
                    match = re.search(r"\b(\d+)\s+deselected\b", stripped_clean)
                    if match:
                        deselected += int(match[1])
                if missing and (match := re.match(r"^PASS\s+([^:\s]+)(?=:|\s|$)", stripped_clean)):
                    missing.discard(match[1])
            status = process.wait()
        audit_doc = None
        if audit_json_path is not None and not status:
            if not audit_json_path.is_file():
                raise ValueError("gated pytest audit plugin produced no execution report")
            audit_doc = read_object(audit_json_path)
    finally:
        if py_script_cache_tmpdir is not None:
            py_script_cache_tmpdir.cleanup()
        if audit_tmpdir is not None:
            audit_tmpdir.cleanup()
        if basetemp_tmpdir is not None:
            basetemp_tmpdir.cleanup()
    if is_py_unittest and not status and ut_saw_ok:
        count = max(0, ut_ran_total - ut_skipped_total)
    elif is_domain_gate and not status:
        count = 1
    if audit_doc is not None and not status:
        if int(audit_doc.get("optimize") or 0) > 0:
            raise ValueError("gated pytest runtime enabled -O optimization")
        audit_exit = audit_doc.get("exitstatus")
        audit_tests_failed = audit_doc.get("tests_failed")
        audit_failed_reports = audit_doc.get("failed_reports")
        if (
            not _is_strict_int(audit_exit) or audit_exit != 0
            or not _is_strict_int(audit_tests_failed) or audit_tests_failed != 0
            or not isinstance(audit_failed_reports, list) or len(audit_failed_reports) > 0
        ):
            failed_sample = ", ".join(str(x) for x in (audit_failed_reports or ())[:5])
            raise ValueError(
                f"gated pytest audit recorded failure despite zero wrapper exit "
                f"(exitstatus={audit_exit!r}, tests_failed={audit_tests_failed!r}"
                + (f", failed={failed_sample}" if failed_sample else "")
                + ")"
            )
        if check_deselected:
            deselected = int(audit_doc.get("deselected_count") or 0)
        expected_inv_args = [str(x) for x in [*extra_pytest_flags, *command[1:]]]
        actual_inv_args = audit_doc.get("invocation_args")
        if not isinstance(actual_inv_args, list) or [str(x) for x in actual_inv_args] != expected_inv_args:
            raise ValueError(
                f"gated pytest launcher modified CLI arguments ({actual_inv_args!r} != {expected_inv_args!r})"
            )
        eff_args = [str(x) for x in (audit_doc.get("effective_args") or ())]
        if any("::" in a for a in eff_args):
            raise ValueError("gated pytest collection restricted by node-ID selector: " + ", ".join(eff_args[:3]))
        kw_expr = str(audit_doc.get("keyword_expr") or "")
        mk_expr = str(audit_doc.get("mark_expr") or "")
        is_coll_only = bool(audit_doc.get("collectonly"))
        maxfail_val = int(audit_doc.get("maxfail") or 0)
        if is_coll_only or mk_expr or maxfail_val != 0:
            raise ValueError(
                f"gated pytest collection restricted (mark={mk_expr!r}, collectonly={is_coll_only!r}, maxfail={maxfail_val!r})"
            )
        act_disc = audit_doc.get("ini_discovery")
        if not (
            isinstance(act_disc, dict)
            and {"test_*.py", "*_test.py"} <= set(act_disc.get("python_files") or ())
            and bool({"Test", "Test*"} & set(act_disc.get("python_classes") or ()))
            and bool({"test", "test*"} & set(act_disc.get("python_functions") or ()))
        ):
            raise ValueError(f"gated pytest runtime altered discovery patterns: {act_disc!r}")
        if is_smoke_filter:
            if kw_expr != "test_fast_":
                raise ValueError(f"gated pytest smoke keyword mismatch: {kw_expr!r}")
        elif kw_expr:
            raise ValueError(f"gated pytest collection restricted by keyword filter: {kw_expr!r}")
        explicit_targets_pre = [arg for arg in command[2:] if not arg.startswith("-")]
        if not is_smoke_filter and explicit_targets_pre:
            exp_target_paths = {str((root / rel).resolve()) for rel in explicit_targets_pre}
            act_target_paths = {str((root / a).resolve()) for a in eff_args}
            if act_target_paths != exp_target_paths:
                raise ValueError(
                    f"gated pytest effective targets mismatch ({sorted(act_target_paths)!r} != {sorted(exp_target_paths)!r})"
                )
        if expected_python_exe:
            actual_py = str(audit_doc.get("python_exe") or "")
            actual_prefix = str(audit_doc.get("sys_prefix") or "")
            if (
                not actual_py
                or os.path.abspath(actual_py) != os.path.abspath(expected_python_exe)
                or (expected_sys_prefix and os.path.abspath(actual_prefix) != os.path.abspath(expected_sys_prefix))
            ):
                raise ValueError(
                    f"gated pytest interpreter mismatch ({actual_py!r}/{actual_prefix!r} != {expected_python_exe!r}/{expected_sys_prefix!r})"
                )
        if expected_ext_imports is not None:
            resolved_root = root.resolve()
            for imp in audit_doc.get("effective_imports") or ():
                imp_p = Path(imp)
                try:
                    imp_res = imp_p.resolve()
                except OSError:
                    imp_res = imp_p
                if _is_covered_by_workspace_tree(resolved_root, imp_res):
                    continue
                if os.path.abspath(imp) not in expected_ext_imports and str(imp_res) not in expected_ext_imports:
                    raise ValueError(f"gated pytest runtime imported unfingerprinted path: {imp}")
            stdlib_dirs_res = set()
            for raw_sd in audit_doc.get("stdlib_dirs") or ():
                try:
                    stdlib_dirs_res.add(Path(raw_sd).resolve())
                except OSError:
                    pass
            bt_str = str(audit_doc.get("session_basetemp") or "")
            bt_res = Path(bt_str).resolve() if bt_str else None
            for lmf_entry in audit_doc.get("loaded_module_files") or ():
                if isinstance(lmf_entry, list) and len(lmf_entry) == 2:
                    lmf_abs_s, lmf_res_s = str(lmf_entry[0]), str(lmf_entry[1])
                else:
                    lmf_abs_s = lmf_res_s = str(lmf_entry)
                lmf_abs_p = Path(os.path.abspath(lmf_abs_s))
                try:
                    lmf_res = Path(lmf_res_s).resolve()
                except OSError:
                    raise ValueError(f"gated pytest runtime loaded unreadable module path: {lmf_res_s}")
                if bt_res is not None and (lmf_res == bt_res or lmf_res.is_relative_to(bt_res)):
                    continue
                if (
                    "site-packages" not in lmf_res.parts
                    and "dist-packages" not in lmf_res.parts
                    and any(lmf_res == sd or lmf_res.is_relative_to(sd) for sd in stdlib_dirs_res)
                ):
                    continue
                in_repo_abs = lmf_abs_p == resolved_root or lmf_abs_p.is_relative_to(resolved_root)
                in_repo_res = lmf_res == resolved_root or lmf_res.is_relative_to(resolved_root)
                if in_repo_abs or in_repo_res:
                    if in_repo_res and _is_covered_by_workspace_tree(resolved_root, lmf_res):
                        continue
                    if (
                        expected_ext_import_dirs
                        and any(lmf_res == er or lmf_res.is_relative_to(er) for er in expected_ext_import_dirs)
                    ):
                        continue
                    raise ValueError(f"gated pytest runtime loaded module from unfingerprinted excluded directory: {lmf_res_s}")
                in_ext_dir = bool(
                    expected_ext_import_dirs
                    and any(
                        lmf_res == er or lmf_res.is_relative_to(er)
                        or lmf_abs_p == er or lmf_abs_p.is_relative_to(er)
                        for er in expected_ext_import_dirs
                    )
                )
                in_ext_file = bool(
                    expected_ext_import_files
                    and any(
                        lmf_res == ef or lmf_abs_p == ef
                        or str(lmf_res).startswith(str(ef) + os.sep)
                        or str(lmf_abs_p).startswith(str(ef) + os.sep)
                        for ef in expected_ext_import_files
                    )
                )
                if not (in_ext_dir or in_ext_file):
                    raise ValueError(f"gated pytest runtime loaded module from unfingerprinted external path: {lmf_res_s}")
        if audit_doc.get("interrupted") or audit_doc.get("unaccounted_nodes"):
            unacc = audit_doc.get("unaccounted_nodes") or audit_doc.get("interrupted") or []
            raise ValueError(
                "gated pytest session terminated before completing all collected items: "
                + ", ".join(str(x) for x in unacc[:5])
            )
        if audit_doc.get("unauthorized_plugins"):
            raise ValueError(
                "gated pytest run loaded unauthorized plugins: "
                + ", ".join(str(x) for x in audit_doc["unauthorized_plugins"][:5])
            )
        if audit_doc.get("unhandled_async"):
            raise ValueError(
                "gated pytest run skipped unawaited async test coroutines: "
                + ", ".join(str(x) for x in audit_doc["unhandled_async"][:3])
            )
        collected_set = set(audit_doc.get("collected_files") or ())
        executed_by_file = audit_doc.get("executed_by_file")
        if not isinstance(executed_by_file, dict):
            executed_by_file = {}
        total_audit_executed = sum(
            v for v in executed_by_file.values() if _is_strict_int(v) and v > 0
        )
        if not is_smoke_filter:
            explicit_targets = [arg for arg in command[2:] if not arg.startswith("-")]
            if explicit_targets:
                expected_files = {
                    str((root / rel).resolve())
                    for rel in explicit_targets
                    if not _is_helper_only_file(root / rel)
                }
            elif pytest_ctx is not None:
                expected_files = set(pytest_ctx["expected_inventory"])
            else:
                ni = list_non_ignored(root)
                expected_files = {
                    str((root / rel).resolve())
                    for rel in (_non_ignored_python_test_modules(root, ni) | _non_ignored_doctests(root, ni))
                    if not _is_helper_only_file(root / rel)
                }
            omitted = sorted(expected_files - collected_set)
            if omitted:
                raise ValueError("gated pytest collection omitted expected test modules: " + ", ".join(omitted))
            must_execute = expected_files | collected_set
            unexecuted = sorted(
                f for f in must_execute
                if not (_is_strict_int(executed_by_file.get(f)) and executed_by_file[f] >= 1)
            )
            if unexecuted:
                raise ValueError("gated pytest run executed 0 tests in modules: " + ", ".join(unexecuted))
        if total_audit_executed < 1:
            raise ValueError("gated pytest audit observed 0 genuinely executed tests")
        if isinstance(python_executed_modules, set):
            resolved_root_exec = root.resolve()
            for f_str, f_cnt in executed_by_file.items():
                if _is_strict_int(f_cnt) and f_cnt >= 1:
                    try:
                        fp_res = Path(f_str).resolve()
                        if fp_res.is_relative_to(resolved_root_exec):
                            python_executed_modules.add(fp_res.relative_to(resolved_root_exec).as_posix())
                    except OSError:
                        pass
        count = total_audit_executed
    if command[0] == "wb-run" and not status:
        count = wb_result_count if wb_result_count is not None else wb_totals_count
        if command[:2] == ["wb-run", "cargo-test"]:
            cmd_pkgs = [command[i + 1] for i, t in enumerate(command[:-1]) if t == "-p"]
            parsed_counts, parsed_target_counts, filter_stats = (
                _parse_wbrun_cargo_log_details(root, wbrun_full_log, env)
                if wbrun_full_log else (None, None, None)
            )
            is_synth_wbrun = bool(resolved_exe and _is_authorized_synthetic_pytest(resolved_exe, env))
            if certifying and not is_synth_wbrun and env.get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
                if parsed_counts is None:
                    raise ValueError("wb-run produced no readable execution log for certifying Cargo run")
            if certifying and not is_synth_wbrun and filter_stats:
                if filter_stats.get("failed_records", 0) > 0:
                    raise ValueError(
                        f"wb-run execution log recorded {filter_stats['failed_records']} failed Cargo test record(s)"
                    )
                if filter_stats.get("cargo_filtered_out", 0) > 0:
                    raise ValueError(
                        f"wb-run cargo test filtered out {filter_stats['cargo_filtered_out']} tests"
                    )
                if filter_stats.get("nextest_skipped", 0) > 0:
                    cargo_exe_nx = resolve_exec_in_repo(root, "cargo", env=env)
                    if cargo_exe_nx and not _is_authorized_synthetic_pytest(cargo_exe_nx, env):
                        nx_sel = [a for a in command[2:] if a != "--fast"]
                        nx_list = subprocess.run(
                            [cargo_exe_nx, "nextest", "list", "--message-format", "json", *nx_sel],
                            cwd=root, env=env, capture_output=True, text=True,
                        )
                        if nx_list.returncode != 0:
                            raise ValueError("wb-run failed to query cargo nextest inventory")
                        try:
                            nx_doc = json.loads(nx_list.stdout)
                        except ValueError as exc:
                            raise ValueError("wb-run received invalid JSON from cargo nextest list") from exc
                        if not isinstance(nx_doc, dict) or not isinstance(nx_doc.get("rust-suites"), dict):
                            raise ValueError("wb-run cargo nextest list omitted rust-suites inventory")
                        exp_non_ignored = sum(
                            1
                            for suite in nx_doc["rust-suites"].values()
                            if isinstance(suite, dict)
                            for tc in (suite.get("testcases") or {}).values()
                            if isinstance(tc, dict) and not tc.get("ignored")
                        )
                        if filter_stats.get("nextest_passed", 0) < exp_non_ignored:
                            raise ValueError(
                                "wb-run nextest filtered out "
                                f"{exp_non_ignored - filter_stats.get('nextest_passed', 0)} non-ignored tests"
                            )
            if certifying and "--features" in command and len(cmd_pkgs) == 1 and required_feature_targets:
                f_idx = command.index("--features") + 1
                feat_csv = command[f_idx] if f_idx < len(command) else ""
                req_targets = (required_feature_targets or {}).get((cmd_pkgs[0], feat_csv)) or []
                if req_targets:
                    if parsed_target_counts is None:
                        if not (resolved_exe and _is_authorized_synthetic_pytest(resolved_exe, env)):
                            raise ValueError(
                                f"wb-run produced no target execution log for {cmd_pkgs[0]} (--features {feat_csv})"
                            )
                    else:
                        unexecuted_req = [
                            f"{t_kind}:{t_name}"
                            for t_kind, t_name in req_targets
                            if parsed_target_counts.get((cmd_pkgs[0], t_kind, t_name), 0) < 1
                        ]
                        if unexecuted_req:
                            raise ValueError(
                                f"wb-run executed 0 tests in feature-gated targets for {cmd_pkgs[0]} "
                                f"(--features {feat_csv}): {', '.join(unexecuted_req)}"
                            )
            if certifying and len(cmd_pkgs) == 1 and not is_synth_wbrun and "--features" not in command:
                if parsed_counts is not None:
                    if parsed_counts.get(cmd_pkgs[0], 0) < 1:
                        raise ValueError(
                            f"wb-run log recorded 0 executed tests for requested package {cmd_pkgs[0]}"
                        )
                elif (bool(all_rust_members and len(all_rust_members) > 1)) or env.get("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
                    raise ValueError(f"wb-run produced no package execution log for {cmd_pkgs[0]}")
            if isinstance(rust_pkg_counts, dict):
                if parsed_counts is not None:
                    for k_pkg, v_cnt in parsed_counts.items():
                        rust_pkg_counts[k_pkg] = rust_pkg_counts.get(k_pkg, 0) + v_cnt
                elif len(cmd_pkgs) == 1 and (is_synth_wbrun or not bool(all_rust_members and len(all_rust_members) > 1)):
                    rust_pkg_counts[cmd_pkgs[0]] = rust_pkg_counts.get(cmd_pkgs[0], 0) + count
                elif "--workspace" in command and all_rust_members and len(all_rust_members) == 1:
                    only_m = next(iter(all_rust_members))
                    rust_pkg_counts[only_m] = rust_pkg_counts.get(only_m, 0) + count
    if is_mod_load and not status:
        if not saw_mod_record and expected_mod_name and factorio_full_log:
            log_p = Path(factorio_full_log)
            if log_p.is_file():
                try:
                    log_text = log_p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    log_text = ""
                if _has_exact_factorio_mod_record(log_text, expected_mod_name):
                    saw_mod_record = True
        if saw_factorio_result_ok and saw_mod_record:
            count = 1
    if command[0] == "pytest" and audit_doc is None and last_nonempty_line:
        count = executed_tests(command, last_nonempty_line)
    if not status and is_lua_check:
        if not saw_lua_check_ok:
            raise ValueError("factorio-run lua-check reported no clean RESULT record")
        if has_lua_sources and lua_checked_files == 0:
            raise ValueError("factorio-run lua-check reported files=0 despite Lua sources in repository")
    if not status and deselected:
        raise ValueError(f"gated pytest run deselected {deselected} tests")
    if not status and missing:
        raise ValueError("lab did not report PASS for " + ", ".join(sorted(missing)))
    if not status and require_count and not count:
        raise ValueError(f"{command[0]} reported no executed tests")
    return status, count


def parallel_pytest(root, commands, jobs, as_json, certifying=False, python_executed_modules=None):
    """Keep at most jobs files in flight. Stop scheduling at the first failure."""
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    import tempfile

    check_unsafe_pytest_options(root)
    shared_ctx = _build_shared_pytest_context(root, certifying)
    pending = iter(enumerate(commands))
    count = 0
    worker_mod_sets = []
    with tempfile.TemporaryDirectory(prefix="wbtest-pytest-cache-") as cache_base:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            running = set()
            while True:
                while len(running) < jobs:
                    item = next(pending, None)
                    if item is None:
                        break
                    w_idx, command = item
                    w_cache = str(Path(cache_base) / f"w{w_idx}")
                    w_mods = set() if isinstance(python_executed_modules, set) else None
                    if w_mods is not None:
                        worker_mod_sets.append(w_mods)
                    running.add(
                        pool.submit(
                            run_command, root, command, as_json, True,
                            check_deselected=certifying,
                            pytest_cache_dir=w_cache,
                            certifying=certifying,
                            pytest_ctx=shared_ctx,
                            python_executed_modules=w_mods,
                        )
                    )
                if not running:
                    if isinstance(python_executed_modules, set):
                        for wm in worker_mod_sets:
                            python_executed_modules.update(wm)
                    return 0, count
                completed, running = wait(running, return_when=FIRST_COMPLETED)
                for future in completed:
                    status, executed = future.result()
                    count += executed
                    if status:
                        return status, count


def _with_tree_receipt_lock(state, common, tree):
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        tree_dir = state / digest(os.fsencode(common)) / tree
        tree_dir.mkdir(parents=True, exist_ok=True)
        lock_file = tree_dir / ".receipt.lock"
        with lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    return _ctx()


def _watermark_path(state, common, tree):
    return state / digest(os.fsencode(common)) / tree / ".watermark"


def _is_helper_only_file(path):
    if Path(path).suffix == ".txt":
        return False
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return False
    return not bool(re.search(rb"^\s*(?:(?:async\s+)?def test|class Test)", raw, re.M))


def _is_strict_int(val):
    return isinstance(val, int) and not isinstance(val, bool)


def _active_seq_lock_path(wm_path, seq_num):
    return wm_path.parent / f".active-{seq_num}.lock"


def _is_active_seq_lock_held(wm_path, seq_num):
    lock_p = _active_seq_lock_path(wm_path, seq_num)
    if not lock_p.is_file():
        return False
    try:
        with lock_p.open("a+", encoding="utf-8") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _reconcile_watermark_locked(wm_path, self_seq=0):
    try:
        raw = json.loads(wm_path.read_bytes())
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    next_seq = raw.get("next_seq")
    failed_seq = raw.get("failed_seq")
    if not (_is_strict_int(next_seq) and _is_strict_int(failed_seq)):
        return None
    if not (0 <= failed_seq <= next_seq and next_seq >= 1):
        return None
    active_seqs = raw.get("active_seqs")
    live_active = {}
    mutated = False
    if active_seqs is not None:
        if not isinstance(active_seqs, dict):
            return None
        for seq_str, pid in active_seqs.items():
            try:
                seq_num = int(seq_str)
            except (TypeError, ValueError):
                return None
            if not (1 <= seq_num <= next_seq) or not _is_strict_int(pid) or pid <= 0:
                return None
            if seq_num == self_seq or _is_active_seq_lock_held(wm_path, seq_num):
                live_active[str(seq_num)] = pid
            else:
                failed_seq = max(failed_seq, seq_num)
                mutated = True
                _active_seq_lock_path(wm_path, seq_num).unlink(missing_ok=True)
    if mutated:
        wbconf.atomic_write_json(
            wm_path,
            {"next_seq": next_seq, "failed_seq": failed_seq, "active_seqs": live_active},
        )
    return next_seq, failed_seq


def _max_existing_receipt_seq(tree_dir):
    if not tree_dir.is_dir():
        return 0
    highest = 0
    for rec_file in tree_dir.glob("*.json"):
        seq = read_object(rec_file).get("run_seq")
        if _is_strict_int(seq) and seq > highest:
            highest = seq
    return highest


def _live_active_seqs_locked(wm_path, self_seq=0):
    raw = read_object(wm_path).get("active_seqs")
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        try:
            seq_num = int(k)
        except (TypeError, ValueError):
            continue
        if _is_strict_int(v) and v > 0 and (seq_num == self_seq or _is_active_seq_lock_held(wm_path, seq_num)):
            out[str(seq_num)] = v
    return out


def _allocate_run_seq(state, common, tree):
    if not tree:
        return 0, None
    with _with_tree_receipt_lock(state, common, tree):
        wm_path = _watermark_path(state, common, tree)
        max_rec = _max_existing_receipt_seq(wm_path.parent)
        wm_pair = _reconcile_watermark_locked(wm_path)
        live_active = _live_active_seqs_locked(wm_path)
        if wm_pair is not None and wm_pair[0] >= max_rec:
            seq = wm_pair[0] + 1
            failed = wm_pair[1]
        elif max_rec == 0 and not wm_path.exists():
            seq = 1
            failed = 0
        else:
            failed = max(max_rec, 1)
            seq = failed + 1
        lock_file = _active_seq_lock_path(wm_path, seq)
        lock_handle = lock_file.open("a+", encoding="utf-8")
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        live_active[str(seq)] = os.getpid()
        wbconf.atomic_write_json(
            wm_path,
            {"next_seq": seq, "failed_seq": failed, "active_seqs": live_active},
        )
        return seq, lock_handle


def _release_active_seq_lock(wm_path, seq, lock_handle):
    if lock_handle is not None:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            lock_handle.close()
        except OSError:
            pass
    if seq and wm_path is not None:
        _active_seq_lock_path(wm_path, seq).unlink(missing_ok=True)


def invalidate_stale_receipts(state, common, tree, fps, finished_seq=0, active_lock=None):
    if not tree or not fps:
        if active_lock is not None:
            _release_active_seq_lock(
                _watermark_path(state, common, tree) if tree else None, finished_seq, active_lock,
            )
        return
    valid_fps = {fp for fp in fps if fp}
    with _with_tree_receipt_lock(state, common, tree):
        wm_path = _watermark_path(state, common, tree)
        max_rec = _max_existing_receipt_seq(wm_path.parent)
        wm_pair = _reconcile_watermark_locked(wm_path, self_seq=finished_seq)
        live_active = _live_active_seqs_locked(wm_path, self_seq=finished_seq)
        if finished_seq:
            live_active.pop(str(finished_seq), None)
        _release_active_seq_lock(wm_path, finished_seq, active_lock)
        cur_next = max((wm_pair[0] if wm_pair is not None else 0), max_rec) + 1
        wbconf.atomic_write_json(
            wm_path,
            {"next_seq": cur_next, "failed_seq": cur_next, "active_seqs": live_active},
        )
        for target_tier in ("slice", "full"):
            for fp in valid_fps:
                path = receipt_path(state, common, tree, target_tier, fp)
                existing = read_object(path)
                seq = existing.get("run_seq")
                if existing and (not _is_strict_int(seq) or seq <= cur_next):
                    path.unlink(missing_ok=True)


def _local_cargo_package_closure(root, selected_pkgs, env):
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env)
    if not cargo_exe or _is_authorized_synthetic_pytest(cargo_exe, env):
        return set()
    meta_env = _cargo_metadata_env(root, env)
    meta = None
    for extra_mflags in (("--offline", "--locked", "--all-features"), ("--offline", "--locked")):
        resolved_res = subprocess.run(
            [cargo_exe, "metadata", "--format-version", "1", *extra_mflags],
            cwd=root, env=meta_env, capture_output=True, text=True,
        )
        if resolved_res.returncode == 0:
            meta = json.loads(resolved_res.stdout)
            break
    if meta is None:
        res = subprocess.run(
            [cargo_exe, "metadata", "--no-deps", "--format-version", "1"],
            cwd=root, env=meta_env, capture_output=True, text=True, check=True,
        )
        meta = json.loads(res.stdout)
    all_pkgs = meta.get("packages") or ()
    pkg_by_id = {p["id"]: p for p in all_pkgs if isinstance(p.get("id"), str)}
    members = set(meta.get("workspace_members") or ())
    ws_pkgs = [p for p in all_pkgs if p.get("id") in members]
    by_name = {p["name"]: p for p in ws_pkgs if isinstance(p.get("name"), str) and p["name"]}
    by_dir = {
        Path(p["manifest_path"]).resolve().parent: p
        for p in all_pkgs
        if isinstance(p.get("manifest_path"), str)
    }
    seed_pkgs = [by_name[n] for n in selected_pkgs if n in by_name] if selected_pkgs else ws_pkgs
    to_clean = set()
    resolve_obj = meta.get("resolve")
    if isinstance(resolve_obj, dict) and isinstance(resolve_obj.get("nodes"), list):
        node_deps = {
            n["id"]: [
                (d["pkg"] if isinstance(d, dict) and "pkg" in d else d)
                for d in (n.get("deps") or n.get("dependencies") or ())
            ]
            for n in resolve_obj["nodes"]
            if isinstance(n, dict) and isinstance(n.get("id"), str)
        }
        q_ids = [p["id"] for p in seed_pkgs if p.get("id") in node_deps]
        seen_ids = set(q_ids)
        while q_ids:
            cid = q_ids.pop()
            cpkg = pkg_by_id.get(cid)
            if cpkg and cpkg.get("source") is None and isinstance(cpkg.get("name"), str):
                to_clean.add(cpkg["name"])
            for nxt_id in node_deps.get(cid) or ():
                if isinstance(nxt_id, str) and nxt_id not in seen_ids:
                    seen_ids.add(nxt_id)
                    q_ids.append(nxt_id)
        if to_clean:
            return to_clean
    pending_ws_pkgs = list(seed_pkgs)
    seen_ws_ids = {p["id"] for p in seed_pkgs if "id" in p}
    pending_manifests = []
    seen_manifests = set()
    root_manifest = (root / "Cargo.toml").resolve()
    if root_manifest.is_file():
        root_parsed = parse_toml(root_manifest.read_text(encoding="utf-8"), str(root_manifest))
        patch_tbl = root_parsed.get("patch")
        if isinstance(patch_tbl, dict):
            for reg_tbl in patch_tbl.values():
                if isinstance(reg_tbl, dict):
                    for spec in reg_tbl.values():
                        if isinstance(spec, dict) and isinstance(spec.get("path"), str) and spec["path"].strip():
                            pm = (root_manifest.parent / spec["path"].strip() / "Cargo.toml").resolve()
                            if pm.is_file() and pm not in seen_manifests:
                                seen_manifests.add(pm)
                                pending_manifests.append(pm)
    cfg_map = {}
    for cname in ("config.toml", "config"):
        local_cf = root / ".cargo" / cname
        if local_cf.is_file():
            cfg_map[f"repo:.cargo/{cname}"] = local_cf
        cargo_home = Path(env.get("CARGO_HOME") or (Path.home() / ".cargo")).expanduser()
        ch_file = cargo_home / cname
        if ch_file.is_file():
            cfg_map[f"cargo_home:{ch_file}"] = ch_file
        for anc in root.resolve().parents:
            anc_file = anc / ".cargo" / cname
            if anc_file.is_file():
                cfg_map[f"ancestor:{anc_file}"] = anc_file
    for cfg_patch_dir in _extract_cargo_config_patch_dirs(cfg_map):
        pm = (cfg_patch_dir / "Cargo.toml").resolve()
        if pm.is_file() and pm not in seen_manifests:
            seen_manifests.add(pm)
            pending_manifests.append(pm)
    while pending_ws_pkgs or pending_manifests:
        while pending_ws_pkgs:
            spkg = pending_ws_pkgs.pop()
            to_clean.add(spkg["name"])
            mp = Path(spkg["manifest_path"]).resolve()
            if mp.is_file() and mp not in seen_manifests:
                seen_manifests.add(mp)
                pending_manifests.append(mp)
            for dep in spkg.get("dependencies") or ():
                dep_path = dep.get("path")
                if not dep_path:
                    continue
                dep_dir = Path(dep_path).resolve()
                if dep_dir in by_dir and by_dir[dep_dir].get("id") not in seen_ws_ids:
                    seen_ws_ids.add(by_dir[dep_dir]["id"])
                    pending_ws_pkgs.append(by_dir[dep_dir])
                else:
                    dep_m = (dep_dir / "Cargo.toml").resolve()
                    if dep_m.is_file() and dep_m not in seen_manifests:
                        seen_manifests.add(dep_m)
                        pending_manifests.append(dep_m)
        while pending_manifests:
            mpath = pending_manifests.pop()
            parsed = parse_toml(mpath.read_text(encoding="utf-8"), str(mpath))
            pkg_tbl = parsed.get("package")
            if isinstance(pkg_tbl, dict) and isinstance(pkg_tbl.get("name"), str) and pkg_tbl["name"].strip():
                to_clean.add(pkg_tbl["name"].strip())
            dep_dirs, _ = _extract_cargo_dep_dirs_and_target_files(parsed)
            for rel_dep in dep_dirs:
                dep_dir = (mpath.parent / rel_dep).resolve()
                if dep_dir in by_dir and by_dir[dep_dir].get("id") not in seen_ws_ids:
                    seen_ws_ids.add(by_dir[dep_dir]["id"])
                    pending_ws_pkgs.append(by_dir[dep_dir])
                else:
                    dep_m = (dep_dir / "Cargo.toml").resolve()
                    if dep_m.is_file() and dep_m not in seen_manifests:
                        seen_manifests.add(dep_m)
                        pending_manifests.append(dep_m)
    return to_clean


def _cargo_cert_meta_paths(cert_target_dir):
    parent = cert_target_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    return (
        parent / f"{cert_target_dir.name}.lock",
        parent / f"{cert_target_dir.name}.state.json",
    )


def _with_cargo_cert_lock(cert_target_dir):
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        if cert_target_dir is None:
            yield
            return
        lock_file, _ = _cargo_cert_meta_paths(cert_target_dir)
        with lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    return _ctx()


def _prepare_cert_cargo_target_dir(root, cert_target_dir, tree_oid, fp, selected_pkgs=None):
    env = normalized_repo_env(root)
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=env)
    if not cargo_exe or _is_authorized_synthetic_pytest(cargo_exe, env):
        return set()
    cert_env = dict(
        env,
        CARGO_TARGET_DIR=str(cert_target_dir),
        CARGO_BUILD_BUILD_DIR=str(Path(cert_target_dir) / "build-dir"),
    )
    local_closure = _local_cargo_package_closure(root, selected_pkgs=selected_pkgs, env=cert_env)
    if not local_closure:
        return set()
    full_ws_closure = (
        _local_cargo_package_closure(root, selected_pkgs=None, env=cert_env)
        if selected_pkgs else local_closure
    ) or local_closure
    cert_target_dir.mkdir(parents=True, exist_ok=True)
    _, state_file = _cargo_cert_meta_paths(cert_target_dir)
    raw_doc = read_object(state_file)
    raw_states = raw_doc.get("pkg_states")
    pkg_states = dict(raw_states) if isinstance(raw_states, dict) else {}
    in_prog = set(raw_doc.get("in_progress_closure") or ())
    cur_pair = [tree_oid, fp]
    stale_pkgs = sorted(
        {pkg for pkg in local_closure if pkg_states.get(pkg) != cur_pair}
        | (in_prog & full_ws_closure)
    )
    orphaned_pkgs = (set(pkg_states.keys()) | in_prog) - full_ws_closure
    has_artifacts = cert_target_dir.is_dir() and any(cert_target_dir.iterdir())
    if (stale_pkgs or orphaned_pkgs) and has_artifacts:
        if orphaned_pkgs or not pkg_states:
            pkg_states = {}
            wbconf.atomic_write_json(
                state_file, {"pkg_states": {}, "in_progress_closure": sorted(local_closure)},
            )
            subprocess.run(
                [cargo_exe, "clean"], cwd=root, env=cert_env, capture_output=True, text=True, check=True,
            )
        else:
            for pkg in stale_pkgs:
                pkg_states.pop(pkg, None)
            wbconf.atomic_write_json(
                state_file, {"pkg_states": pkg_states, "in_progress_closure": sorted(local_closure)},
            )
            clean_args = [cargo_exe, "clean"]
            for pkg in stale_pkgs:
                clean_args.extend(["-p", pkg])
            subprocess.run(
                clean_args, cwd=root, env=cert_env, capture_output=True, text=True, check=True,
            )
    else:
        wbconf.atomic_write_json(
            state_file, {"pkg_states": pkg_states, "in_progress_closure": sorted(local_closure)},
        )
    return local_closure


def _unescape_depinfo_env_key(raw_key):
    out = []
    esc = False
    for ch in raw_key:
        if esc:
            out.append({"n": "\n", "r": "\r", "t": "\t"}.get(ch, ch))
            esc = False
        elif ch == "\\":
            esc = True
        else:
            out.append(ch)
    return "".join(out)


def _parse_depinfo_paths_and_env(dep_file):
    try:
        raw = dep_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return (), ()
    paths = []
    env_keys = []
    for line in raw.splitlines():
        if line.startswith("# env-dep:"):
            body = line[len("# env-dep:"):]
            raw_k = []
            esc_k = False
            for ch in body:
                if esc_k:
                    raw_k.append("\\" + ch)
                    esc_k = False
                elif ch == "\\":
                    esc_k = True
                elif ch == "=":
                    break
                else:
                    raw_k.append(ch)
            k_name = _unescape_depinfo_env_key("".join(raw_k))
            if k_name:
                env_keys.append(k_name)
            continue
        if ":" not in line or line.startswith("#"):
            continue
        _, rhs = line.split(":", 1)
        cur = []
        esc = False
        for ch in rhs:
            if esc:
                cur.append(ch)
                esc = False
            elif ch == "\\":
                esc = True
            elif ch.isspace():
                if cur:
                    paths.append("".join(cur))
                    cur = []
            else:
                cur.append(ch)
        if cur:
            paths.append("".join(cur))
    return paths, env_keys


def _is_cargo_injected_env_dep(key):
    return (
        key in {
            "CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "CARGO_CRATE_NAME",
            "CARGO_PRIMARY_PACKAGE", "CARGO_BIN_NAME", "OUT_DIR",
        }
        or key.startswith(("CARGO_PKG_", "CARGO_MANIFEST_", "CARGO_BIN_EXE_"))
    )


def _extract_build_script_pkg(out_f):
    if out_f.name == "output" and len(out_f.parents) >= 2 and out_f.parents[1].name == "build":
        b_dir_name = out_f.parents[0].name
        m_bpkg = re.match(r"^(.+)-[0-9a-f]{8,}$", b_dir_name)
        return m_bpkg.group(1) if m_bpkg else b_dir_name
    if (
        out_f.name == "stdout"
        and len(out_f.parents) >= 4
        and out_f.parents[0].name == "run"
        and out_f.parents[3].name == "build"
    ):
        return out_f.parents[2].name
    return None


def _check_cert_cargo_depinfo_and_env(root, cert_target_dir):
    if not cert_target_dir or not cert_target_dir.is_dir():
        return {}
    resolved_root = root.resolve()
    resolved_cert_tgt = cert_target_dir.resolve()
    ni = list_non_ignored(root)
    cur_env = normalized_repo_env(root)
    cur_env.setdefault("CARGO_INCREMENTAL", "0")
    cert_meta_env = dict(
        cur_env,
        CARGO_TARGET_DIR=str(cert_target_dir),
        CARGO_BUILD_BUILD_DIR=str(Path(cert_target_dir) / "build-dir"),
    )
    resolved_build_dir = None
    cargo_exe = resolve_exec_in_repo(root, "cargo", env=cur_env)
    if cargo_exe and not _is_authorized_synthetic_pytest(cargo_exe, cur_env):
        try:
            m_res = subprocess.run(
                [cargo_exe, "metadata", "--no-deps", "--format-version", "1"],
                cwd=root, env=cert_meta_env, capture_output=True, text=True, timeout=10,
            )
            if m_res.returncode == 0 and m_res.stdout.strip():
                m_doc = json.loads(m_res.stdout)
                raw_bdir = m_doc.get("build_directory")
                if isinstance(raw_bdir, str) and raw_bdir.strip():
                    bdir_p = Path(raw_bdir.strip())
                    if bdir_p.is_dir():
                        resolved_build_dir = bdir_p.resolve()
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    raw_scan_cands = [cert_target_dir, Path(cert_target_dir) / "build-dir"]
    if resolved_build_dir is not None:
        raw_scan_cands.append(resolved_build_dir)
    resolved_cands = []
    for sc in raw_scan_cands:
        if sc is not None and Path(sc).is_dir():
            rsc = Path(sc).resolve()
            if rsc not in resolved_cands:
                resolved_cands.append(rsc)
    scan_roots = [
        d for d in resolved_cands
        if not any(d != other and d.is_relative_to(other) for other in resolved_cands)
    ]
    cargo_cfg_files = {}
    for rel_cfg in (".cargo/config.toml", ".cargo/config"):
        if (root / rel_cfg).is_file():
            cargo_cfg_files[rel_cfg] = root / rel_cfg
    ch_dir = Path(cur_env.get("CARGO_HOME") or (Path.home() / ".cargo")).resolve()
    rh_dir = Path(cur_env.get("RUSTUP_HOME") or (Path.home() / ".rustup")).resolve()
    sys_usr = Path("/usr").resolve()
    for cname in ("config.toml", "config"):
        if (ch_dir / cname).is_file():
            cargo_cfg_files[f"cargo_home:{ch_dir / cname}"] = ch_dir / cname
    for anc in resolved_root.parents:
        for cname in ("config.toml", "config"):
            if (anc / ".cargo" / cname).is_file():
                cargo_cfg_files[f"ancestor:{anc / '.cargo' / cname}"] = anc / ".cargo" / cname
    ext_deps = _collect_external_cargo_path_deps(root, {}, non_ignored=ni, cargo_cfg_files=cargo_cfg_files)
    ext_dirs = [Path(k[4:]).resolve() for k in ext_deps if k.startswith("dir:")]
    target_roots = [
        tr for _, tr in _discover_excluded_target_dirs(root, non_ignored=ni, extra_dep_dirs=ext_dirs)
    ]
    _, hashed_target_files = _collect_target_dir_source_signatures(
        root, {}, non_ignored=ni, extra_dep_dirs=ext_dirs, return_hashed_paths=True,
    )
    sys_roots = (
        resolved_cert_tgt, *resolved_cands, ch_dir / "registry", ch_dir / "git",
        rh_dir / "toolchains", sys_usr,
    )
    rust_env_deps = {}

    def _record_env_key(k_env):
        if not k_env or _is_cargo_injected_env_dep(k_env):
            return
        rust_env_deps[k_env] = (
            "unset"
            if k_env not in cur_env
            else f"set:{digest(cur_env[k_env].encode('utf-8', errors='surrogateescape'))}"
        )

    def _check_input_path(raw_p, base_dir):
        cand = Path(raw_p) if os.path.isabs(raw_p) else (base_dir / raw_p)
        try:
            res_p = cand.resolve()
        except OSError:
            return
        if any(res_p == sr or res_p.is_relative_to(sr) for sr in sys_roots):
            return
        if any(res_p == tr or res_p.is_relative_to(tr) for tr in target_roots):
            if res_p not in hashed_target_files:
                raise ValueError(
                    "certifying Cargo build consumed unhashed input under target directory: "
                    f"{res_p}"
                )
            return
        covered_ws = _is_covered_by_workspace_tree(resolved_root, res_p) or any(
            _is_covered_by_workspace_tree(ed, res_p) for ed in ext_dirs
        )
        if not covered_ws:
            raise ValueError(
                "certifying Cargo build consumed unhashed input outside fingerprinted workspace: "
                f"{res_p}"
            )

    seen_dep_files = set()
    for sroot in scan_roots:
        for d_file in sroot.rglob("*.d"):
            d_res = d_file.resolve()
            if d_res in seen_dep_files:
                continue
            seen_dep_files.add(d_res)
            dep_paths, env_keys = _parse_depinfo_paths_and_env(d_file)
            for k_env in env_keys:
                _record_env_key(k_env)
            for raw_p in dep_paths:
                _check_input_path(raw_p, root)

    pkg_dir_by_name = {}
    for mpath in (*_seed_workspace_cargo_manifests(root), *(ed / "Cargo.toml" for ed in ext_dirs)):
        if not mpath.is_file():
            continue
        try:
            doc_m = parse_toml(mpath.read_text(encoding="utf-8"), str(mpath))
            pname = ((doc_m.get("package") or {}).get("name") or "").strip()
            if pname:
                pkg_dir_by_name[pname] = mpath.parent.resolve()
        except (OSError, ValueError):
            continue
    seen_out_files = set()
    for sroot in scan_roots:
        for fname in ("output", "stdout"):
            for out_f in sroot.rglob(fname):
                out_res = out_f.resolve()
                if out_res in seen_out_files:
                    continue
                b_pkg_name = _extract_build_script_pkg(out_f)
                if b_pkg_name is None:
                    continue
                seen_out_files.add(out_res)
                base_b_dir = pkg_dir_by_name.get(b_pkg_name, resolved_root)
                try:
                    out_lines = out_f.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for ln in out_lines:
                    for env_pfx in ("cargo:rerun-if-env-changed=", "cargo::rerun-if-env-changed="):
                        if ln.startswith(env_pfx):
                            _record_env_key(ln[len(env_pfx):].strip())
                    for path_pfx in ("cargo:rerun-if-changed=", "cargo::rerun-if-changed="):
                        if ln.startswith(path_pfx):
                            raw_rp = ln[len(path_pfx):].strip()
                            if raw_rp:
                                _check_input_path(raw_rp, base_b_dir)
    return dict(sorted(rust_env_deps.items()))


def _record_cert_cargo_target_state(cert_target_dir, local_closure, tree_oid, fp):
    if not cert_target_dir or not local_closure:
        return
    _, state_file = _cargo_cert_meta_paths(cert_target_dir)
    raw_states = read_object(state_file).get("pkg_states")
    pkg_states = dict(raw_states) if isinstance(raw_states, dict) else {}
    for pkg in local_closure:
        pkg_states[pkg] = [tree_oid, fp]
    wbconf.atomic_write_json(state_file, {"pkg_states": pkg_states, "in_progress_closure": []})


def execute(root, state, report, args, rust_meta=None):
    start = time.monotonic()
    before = report["head_oid"], report["tree_oid"]
    gated = report["tier"] in ("slice", "full")
    sharded = report["pytest_sharded"]
    reason = ""
    alt_fp = None
    run_seq = 0
    active_lock = None
    if gated:
        if args.extra:
            reason = "runner options may restrict coverage"
        elif "python" in report["stacks"] and os.getenv("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD") == "1":
            reason = "unrestricted pytest plugin autoload enabled"
        elif not before[0] or not clean(root) or snapshot(root) != before:
            reason = "uncommitted changes or HEAD changed before testing"
        else:
            if "python" in report["stacks"]:
                check_pytest_selection(root)
            fp_main, alt_fp = fingerprint(
                root, report["stacks"], state, sharded, return_pair=True,
            )
            report["env_fingerprint"] = fp_main
            run_seq, active_lock = _allocate_run_seq(state, report["git_common_dir"], before[1])
    started_certifying = bool(gated and not reason)

    commands = report["commands_run"]
    runs_cargo_tests = any(
        cmd[:2] in (["wb-run", "cargo-test"], ["cargo", "test"], ["cargo", "nextest"], ["cargo", "check"])
        for cmd in commands
    )
    report["executed_count"] = 0
    report["total_runner_executions"] = 0
    rust_pkg_cmds = [
        cmd for cmd in commands
        if cmd[:2] == ["wb-run", "cargo-test"] and "-p" in cmd
    ]
    has_feature_rust_cmds = any(
        cmd[:2] == ["wb-run", "cargo-test"] and "--features" in cmd
        for cmd in commands
    )
    multi_rust_batch = len(rust_pkg_cmds) > 1
    testless_rust_set = set(report.get("testless_rust_packages") or ())
    expected_testable_rust = set((rust_meta or {}).get("expected_testable") or ())
    default_testable_rust = set((rust_meta or {}).get("default_testable") or ())
    all_rust_members = set((rust_meta or {}).get("all_members") or ())
    req_feature_targets = dict((rust_meta or {}).get("req_feature_targets") or {})
    rust_executed_by_pkg = {}
    python_executed_modules = set()
    rust_slice_executed = 0
    cert_target_dir = (
        state / "cargo-cert-targets" / digest(os.fsencode(report["git_common_dir"]))[:16]
        if (started_certifying and runs_cargo_tests) else None
    )
    cert_local_closure = set()
    invalidated_already = False

    def maybe_invalidate():
        nonlocal invalidated_already, active_lock
        if started_certifying and not invalidated_already:
            invalidated_already = True
            lh = active_lock
            active_lock = None
            invalidate_stale_receipts(
                state, report["git_common_dir"], before[1],
                (report.get("env_fingerprint"), alt_fp),
                finished_seq=run_seq,
                active_lock=lh,
            )

    try:
        with _with_cargo_cert_lock(cert_target_dir):
            if cert_target_dir is not None:
                has_ws_cargo = any(
                    "--workspace" in cmd
                    for cmd in commands
                    if cmd[:2] in (["wb-run", "cargo-test"], ["cargo", "test"], ["cargo", "nextest"], ["cargo", "check"])
                )
                scoped_rust_pkgs = None
                if not has_ws_cargo:
                    scoped_rust_pkgs = set()
                    for cmd in commands:
                        if cmd[:2] in (["wb-run", "cargo-test"], ["cargo", "check"]):
                            for i_tok, tok in enumerate(cmd[:-1]):
                                if tok == "-p":
                                    scoped_rust_pkgs.add(cmd[i_tok + 1])
                cert_local_closure = _prepare_cert_cargo_target_dir(
                    root, cert_target_dir, before[1], report["env_fingerprint"],
                    selected_pkgs=scoped_rust_pkgs,
                )
            for index, command in enumerate(commands):
                # The selector always puts the Python suite last, after other stacks.
                parallel = sharded and command[0] == "pytest"
                if parallel:
                    status, count = parallel_pytest(
                        root, commands[index:], args.jobs, args.json,
                        certifying=started_certifying,
                        python_executed_modules=python_executed_modules,
                    )
                else:
                    check_desel = (
                        started_certifying
                        and command[:4] != ["pytest", "-q", "-k", "test_fast_"]
                    )
                    is_rust_pkg_cmd = command in rust_pkg_cmds
                    is_wbrun_cargo = command[:2] == ["wb-run", "cargo-test"]
                    allow_zero = False
                    if (
                        is_wbrun_cargo
                        and "--workspace" in command
                        and "--features" not in command
                        and has_feature_rust_cmds
                        and not default_testable_rust
                    ):
                        allow_zero = True
                    elif is_rust_pkg_cmd and "--features" not in command:
                        if report["tier"] == "fast" and multi_rust_batch:
                            allow_zero = True
                        elif report["tier"] in {"slice", "full"}:
                            pkg_idx = command.index("-p") + 1
                            if pkg_idx < len(command) and command[pkg_idx] in testless_rust_set:
                                allow_zero = True
                    status, count = run_command(
                        root, command, args.json,
                        check_deselected=check_desel,
                        allow_zero_count=allow_zero,
                        certifying=started_certifying,
                        cargo_target_dir=cert_target_dir,
                        rust_pkg_counts=rust_executed_by_pkg,
                        all_rust_members=all_rust_members,
                        required_feature_targets=req_feature_targets,
                        python_executed_modules=python_executed_modules,
                    )
                    if is_rust_pkg_cmd:
                        rust_slice_executed += count
                report["total_runner_executions"] += count
                report["executed_count"] += count
                if status:
                    maybe_invalidate()
                    report["error"] = f"{command[0]} exited {status}"
                    return status, report
                if parallel:
                    workers = len(commands) - index
                    print(f"wb-test: {count} tests executed across {workers} pytest commands",
                          file=sys.stderr if args.json else sys.stdout)
                    break
            if rust_pkg_cmds and rust_slice_executed == 0 and "--workspace" not in [t for c in commands for t in c]:
                raise ValueError("wb-run reported no executed tests across affected Rust packages")
            rust_env_deps = {}
            if started_certifying and cert_target_dir is not None and cert_local_closure:
                rust_env_deps = _check_cert_cargo_depinfo_and_env(root, cert_target_dir)
            if started_certifying and expected_testable_rust:
                missing_rust_pkgs = sorted(
                    pkg for pkg in expected_testable_rust
                    if rust_executed_by_pkg.get(pkg, 0) < 1
                )
                if missing_rust_pkgs:
                    raise ValueError(
                        "wb-run reported no executed tests in testable Rust packages: "
                        + ", ".join(missing_rust_pkgs)
                    )
            if started_certifying and "python" in report["stacks"] and os.getenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
                missing_mapped_py = sorted(
                    _mapped_python_diff_modules(root, report.get("covered_diff_paths") or ())
                    - python_executed_modules
                )
                if missing_mapped_py:
                    raise ValueError(
                        "gated pytest run executed 0 tests in diff-mapped modules: "
                        + ", ".join(missing_mapped_py)
                    )
            if started_certifying and report["executed_count"] < 1:
                raise ValueError("gated test run executed 0 tests")
            report["duration_ms"] = round((time.monotonic() - start) * 1000)
            report["timestamp"] = time.time()
            if os.getenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") == "1":
                report["synthetic_runners"] = True
            if started_certifying and "rust" in report["stacks"] and os.getenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
                report["rust_env_deps"] = rust_env_deps
            if started_certifying and "python" in report["stacks"] and os.getenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS") != "1":
                report["python_executed_modules"] = sorted(python_executed_modules)
            integrity_lost = ""
            superseded = ""
            if started_certifying:
                fp = report["env_fingerprint"]
                path = receipt_path(state, report["git_common_dir"], before[1], report["tier"], fp)
                with _with_tree_receipt_lock(state, report["git_common_dir"], before[1]):
                    wm_path_pub = _watermark_path(state, report["git_common_dir"], before[1])
                    if not clean(root) or snapshot(root) != before:
                        integrity_lost = "worktree, HEAD or tree changed during testing"
                    else:
                        if "python" in report["stacks"]:
                            check_pytest_selection(root)
                        pub_ni = list_non_ignored(root)
                        pub_stacks, pub_lab = detect(root, report["base_oid"], non_ignored=pub_ni)
                        pub_paths = changed_paths(root, report["base_oid"], report["head_oid"])
                        pub_tier, pub_cmds = select(
                            root, pub_stacks, pub_lab, report["requested_tier"],
                            report["base_oid"], pub_paths,
                            args.jobs if sharded else 1, non_ignored=pub_ni,
                        )[:2]
                        if (
                            pub_stacks != report["stacks"]
                            or pub_tier != report["tier"]
                            or pub_cmds != report["commands_run"]
                        ):
                            integrity_lost = "selected test plan changed during testing"
                        elif fingerprint(root, report["stacks"], state, sharded, non_ignored=pub_ni) != fp:
                            integrity_lost = "test environment changed during testing"
                        elif not clean(root) or snapshot(root) != before:
                            integrity_lost = "worktree, HEAD or tree changed during testing"
                        else:
                            wm_pair = _reconcile_watermark_locked(wm_path_pub, self_seq=run_seq)
                            if wm_pair is None or not (0 <= wm_pair[1] < run_seq <= wm_pair[0]):
                                superseded = "superseded by concurrent failed test run"
                                live_act = _live_active_seqs_locked(wm_path_pub, self_seq=run_seq)
                                live_act.pop(str(run_seq), None)
                                if wm_pair is not None:
                                    wbconf.atomic_write_json(
                                        wm_path_pub,
                                        {"next_seq": wm_pair[0], "failed_seq": wm_pair[1], "active_seqs": live_act},
                                    )
                                lh = active_lock
                                active_lock = None
                                _release_active_seq_lock(wm_path_pub, run_seq, lh)
                            else:
                                _record_cert_cargo_target_state(cert_target_dir, cert_local_closure, before[1], fp)
                                report["run_seq"] = run_seq
                                report["timestamp"] = time.time()
                                wbconf.atomic_write_json(path, report)
                                report["receipt"] = str(path)
                                live_act = _live_active_seqs_locked(wm_path_pub, self_seq=run_seq)
                                live_act.pop(str(run_seq), None)
                                wbconf.atomic_write_json(
                                    wm_path_pub,
                                    {"next_seq": wm_pair[0], "failed_seq": wm_pair[1], "active_seqs": live_act},
                                )
                                lh = active_lock
                                active_lock = None
                                _release_active_seq_lock(wm_path_pub, run_seq, lh)
        if integrity_lost:
            maybe_invalidate()
            report["no_receipt"] = integrity_lost
            report["error"] = f"gated test run lost integrity: {integrity_lost}"
            return 1, report
        if superseded:
            report["no_receipt"] = superseded
            report["error"] = f"gated test run aborted: {superseded}"
            return 1, report
        if reason:
            report["no_receipt"] = reason
        return 0, report
    except BaseException:
        maybe_invalidate()
        raise
    finally:
        if active_lock is not None:
            _release_active_seq_lock(
                _watermark_path(state, report["git_common_dir"], before[1]) if before[1] else None,
                run_seq,
                active_lock,
            )


def dispatch(args):
    location = Path(args.repo).expanduser()
    combined = git(
        location, "rev-parse", "--show-toplevel", "--path-format=absolute",
        "--git-common-dir", "HEAD", "HEAD^{tree}", optional=True,
    ).splitlines()
    if len(combined) == 4:
        top, common, head, tree = combined
    else:
        top, common = git(
            location, "rev-parse", "--show-toplevel", "--path-format=absolute",
            "--git-common-dir",
        ).splitlines()
        head, tree = snapshot(Path(top))
    root = Path(top)
    hints = _load_validated_wb_hints(root)
    if args.jobs is None:
        args.jobs = hints.get("pytest_jobs", 1)
    base = integration_base(root, head, args.base)
    non_ignored = list_non_ignored(root)
    stacks, lab = detect(root, base, non_ignored=non_ignored)
    report = {
        "schema_version": SCHEMA, "git_common_dir": os.path.realpath(common),
        "head_oid": head, "tree_oid": tree, "base_oid": base,
        "stacks": stacks, "receipt": None,
    }
    wesl_status, wesl_notes = _wesl_report_status(root, non_ignored=non_ignored, hints=hints)
    if wesl_status is not None:
        report["wesl_check"] = wesl_status
    if wesl_notes:
        report["notes"] = wesl_notes
    state = Path(wbconf.state_root()) / "test-receipts"
    jobs = (
        1
        if (args.extra or os.getenv("PYTEST_ADDOPTS") or os.getenv("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD") == "1")
        else args.jobs
    )
    if args.verify_receipt:
        return 0, verify(root, state, report, args.min_tier, jobs, lab=lab, non_ignored=non_ignored)
    tier = args.tier
    if not tier:
        mode, _ = wbconf.resolve_wb_mode(root)
        tier = "full" if mode == "release" else "fast"
    paths = changed_paths(root, base, head)
    actual, commands, uncovered, testless_rust, rust_meta = select(
        root, stacks, lab, tier, base, paths, jobs, non_ignored=non_ignored,
        return_rust_meta=True,
    )
    report.update(
        tier=actual, requested_tier=tier, escalated_to_full=actual != tier,
        covered_diff_paths=paths, unmapped_or_shared=uncovered,
        testless_rust_packages=testless_rust,
        pytest_sharded=actual == "full" and sum(cmd[0] == "pytest" for cmd in commands) > 1,
        commands_run=[command + args.extra for command in commands],
    )
    if args.dry_run:
        return 0, report
    return execute(root, state, report, args, rust_meta=rust_meta)


def main(argv=None):
    parser = OptionParser(
        usage="%prog [options] [-- runner-args...]", description=__doc__,
    )
    tiers = {
        "static": "Check syntax or compilation",
        "fast": "Run targeted tests or smoke checks (prototype default)",
        "slice": "Test the affected slice, expanding to full when needed",
        "full": "Run all suites (release default)",
    }
    for tier, help_text in tiers.items():
        parser.add_option("--" + tier, dest="tiers", action="append_const",
                          const=tier, help=help_text)
    parser.add_option("--verify-receipt", action="store_true",
                      help="Check a clean-tree receipt without running tests")
    parser.add_option("--min-tier", type="choice", choices=("slice", "full"),
                      default="slice", metavar="{slice,full}")
    parser.add_option("--jobs", type="int",
                      help="Opt into pytest workers (WB_TEST_PYTEST_JOBS, default 1)")
    parser.add_option("--repo", default=".")
    parser.add_option("--base")
    parser.add_option("--dry-run", action="store_true")
    parser.add_option("--json", action="store_true")
    argv = list(sys.argv[1:] if argv is None else argv)
    split = argv.index("--") if "--" in argv else len(argv)
    args, unknown = parser.parse_args(argv[:split])
    if args.jobs is None and "WB_TEST_PYTEST_JOBS" in os.environ:
        try:
            args.jobs = int(os.getenv("WB_TEST_PYTEST_JOBS", "1"))
        except ValueError:
            parser.error("WB_TEST_PYTEST_JOBS must be a positive integer")
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be positive")
    if unknown:
        parser.error("use -- before runner arguments")
    if args.tiers and len(args.tiers) != 1:
        parser.error("select only one test tier")
    args.tier = args.tiers[0] if args.tiers else None
    args.extra = argv[split + 1:]
    if args.verify_receipt and (args.dry_run or args.tiers or args.extra):
        parser.error("--verify-receipt cannot be combined with tier flags, --dry-run, or runner arguments")
    try:
        status, report = dispatch(args)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        status = 2 if isinstance(error, InvalidBase) else 1
        report = {"error": str(error), "receipt": None}
    if args.json:
        print(json.dumps(dict(report, ok=status == 0), sort_keys=True))
    elif status:
        print(f"wb-test: {report['error']}", file=sys.stderr)
    elif args.dry_run:
        import shlex
        print(f"wb-test {report['tier']}")
        for command in report["commands_run"]:
            print(shlex.join(command))
    elif report["receipt"]:
        print(f"wb-test {report['tier']} receipt {report['receipt']}")
    elif report.get("no_receipt"):
        print(f"wb-test skipped receipt: {report['no_receipt']}", file=sys.stderr)
    return status


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-invariants"]:
        try:
            check_declarative_invariants(".")
        except ValueError as exc:
            print(f"wb-test invariants: {exc}", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    sys.exit(main())
