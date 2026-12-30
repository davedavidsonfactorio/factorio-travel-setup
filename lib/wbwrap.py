"""Write small branch handoffs and check them against the live checkout."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import wbconf
import wbvault

LIMIT = 4096
HEADER = "<!-- wb-wrap "
PRIMARY = {"main", "master"}


def git(repo, *args, optional=False):
    result = subprocess.run(
        ["git", "--no-replace-objects", *args],
        cwd=repo,
        env=wbconf.scrub_git_context_env(),
        capture_output=True,
        timeout=5,
        check=False,
    )
    if result.returncode:
        if optional:
            return ""
        raise ValueError(os.fsdecode(result.stderr).strip())
    return os.fsdecode(result.stdout).removesuffix("\n")


def slug(name):
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip(".-")[:96]
    if safe == name and safe:
        return safe
    return (safe or "ref") + "-" + hashlib.sha256(os.fsencode(name)).hexdigest()[:10]


def inspect(repo):
    root, common, head, tree, branch = git(
        repo,
        "rev-parse",
        "--show-toplevel",
        "--path-format=absolute",
        "--git-common-dir",
        "HEAD",
        "HEAD^{tree}",
        "--abbrev-ref",
        "HEAD",
    ).splitlines()
    common = os.path.realpath(common)
    # All linked checkouts share a namespace, even with different directory names.
    name = Path(common).parent.name if Path(common).name == ".git" else Path(common).stem
    key = hashlib.sha256(os.fsencode(common)).hexdigest()
    changes = git(root, "status", "--porcelain", "--untracked-files=normal")
    return SimpleNamespace(
        root=root,
        realpath=os.path.realpath(root),
        common=common,
        name=name,
        slug=f"{slug(name)}-{key[:10]}",
        branch="detached" if branch == "HEAD" else branch,
        head=head,
        tree=tree,
        dirty=changes.splitlines(),
        receipts=Path(wbconf.state_root()) / "test-receipts" / key / tree,
    )


def verified_receipt(repo):
    """Use wb-test's strongest valid receipt, including its watermark and env checks."""
    if repo.dirty or not repo.receipts.is_dir():
        return [], None
    if not any(repo.receipts.glob("full-*.json")) and not any(repo.receipts.glob("slice-*.json")):
        return [], None
    try:
        import wbtest

        raw_jobs = os.getenv("WB_TEST_PYTEST_JOBS")
        args = SimpleNamespace(
            repo=repo.root,
            base=None,
            extra=[],
            verify_receipt=True,
            jobs=int(raw_jobs) if raw_jobs is not None else None,
            min_tier="slice",
        )
        code, result = wbtest.dispatch(args)
        if not code and (result["head_oid"], result["tree_oid"]) == (repo.head, repo.tree):
            return [result["tier"]], result["env_fingerprint"]
    except (ImportError, ValueError, OSError, subprocess.SubprocessError):
        pass
    return [], None


def review_status(repo):
    base = git(repo.root, "rev-parse", "--verify", "refs/remotes/origin/main", optional=True)
    if repo.branch in PRIMARY and (not base or base == repo.head):
        return "not required for local snapshot"
    marker = wbconf.load_authorizing_code_review(
        repo.common,
        repo.tree,
        base_oid=base or None,
        target_commit_oid=repo.head,
    )
    return "push authorized" if marker else "no current push authorization"


def merged_count(repo):
    records = git(repo.root, "worktree", "list", "--porcelain", "-z")
    main = git(repo.root, "rev-parse", "--verify", "refs/heads/main", optional=True)
    targets = {repo.head, main} - {""}
    merged = {}
    count = 0
    for record in records.split("\0\0")[1:]:
        fields = dict(line.partition(" ")[::2] for line in record.split("\0"))
        oid = fields.get("HEAD")
        if not oid or os.path.realpath(fields["worktree"]) == repo.realpath:
            continue
        if oid not in merged:
            merged[oid] = oid in targets or any(
                git(repo.root, "merge-base", oid, target, optional=True) == oid
                for target in targets
            )
        count += merged[oid]
    return count


def clip(text, budget):
    data = text.encode()
    if len(data) <= budget:
        return text
    return data[: budget - 3].decode(errors="ignore") + "..."


def one_line(text):
    return " ".join(text.splitlines()).strip()


def bullets(items):
    return "\n".join("- " + one_line(item) for item in items) or "- None recorded"


def _path_id(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]


def packet(repo, args, created):
    tiers, fingerprint = verified_receipt(repo)
    rev_state = review_status(repo)
    meta = {
        "repo_id": _path_id(repo.realpath),
        "common_id": _path_id(repo.common),
        "branch": repo.branch,
        "head_oid": repo.head,
        "tree_oid": repo.tree,
        "clean_at_wrap": not repo.dirty,
        "receipt_tiers": tiers,
        "env_fingerprint": fingerprint,
        "review_status": rev_state,
        "created_utc": created.isoformat().replace("+00:00", "Z"),
    }
    encoded = json.dumps(meta, separators=(",", ":")).replace(">", "\\u003e")
    state = f"WARNING: dirty ({len(repo.dirty)} entries)" if repo.dirty else "clean"
    header = (
        f"{HEADER}{encoded} -->\n"
        f"# Handoff: {repo.name} ({repo.branch} @ {repo.head[:12]})\n\n"
        f"## Verified State\n- Checkout: {state}\n- Tree: {repo.tree}\n"
        f"- wb-test: {', '.join(tiers) or 'no verified receipt'}\n"
        f"- cross-review: {rev_state}\n"
        f"- Linked worktrees merged into HEAD or main: {merged_count(repo)}\n"
    )
    recent = git(repo.root, "log", "-3", "--format=%h %s", repo.head).splitlines()
    sections = [
        ("## Accomplished", bullets([args.summary] + args.accomplished + recent)),
        ("## Locked Constraints", bullets(args.constraint)),
        ("## Rejected Approaches (Do Not Repeat)", bullets(args.rejected)),
        ("## Next Atomic Slice", bullets([args.next])),
    ]
    footer = f"- Target <= 5 files. Verify with `{args.verify_cmd}`\n"
    # Reserve headings, metadata and the exact command, then share remaining
    # bytes among verbose sections after satisfying the shortest ones first.
    budget = LIMIT - len((header + footer).encode())
    budget -= sum(len(title.encode()) + 3 for title, _ in sections)
    if budget < 32 * len(sections):
        raise ValueError("metadata or verification command too long for a 4096-byte packet")
    bodies = {}
    for title, body in sorted(sections, key=lambda pair: len(pair[1].encode())):
        bodies[title] = clip(body, budget // (len(sections) - len(bodies)))
        budget -= len(bodies[title].encode())
    middle = "".join(f"\n{title}\n{bodies[title]}\n" for title, _ in sections)
    return (header + middle + footer).encode(), meta


def directory(path, create=False):
    if path.resolve() != path:
        raise ValueError(f"refusing symlink in {path}")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def regular(path):
    if os.path.lexists(path) and not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"refusing non-regular file {path}")
    return path


def save_packet(folder, repo, created, data, publish):
    branch = slug(repo.branch)
    prefix = f"{branch}-{repo.head[:12]}-{created:%Y%m%dT%H%M%SZ}"
    pointers = [folder / f"{branch}-latest.md"]
    if publish or repo.branch in PRIMARY or repo.branch.endswith("-integration"):
        pointers.append(folder / "latest.md")
    for path in pointers:
        regular(path)
    seq = 0
    while True:
        path = folder / f"{prefix}-{seq}.md"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            seq += 1
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        path.unlink(missing_ok=True)
        raise
    # Serialize the pair so same-branch publishers cannot leave the two
    # latest copies pointing at different packets after both writers exit.
    lock = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for pointer in pointers:
            wbvault._write_fsync_replace(pointer, data, default_mode=0o644)
    finally:
        os.close(lock)
    return path


def update_project(path, heading, body):
    before = path.read_bytes() if regular(path).exists() else None
    original = before.decode() if before is not None else f"# {path.stem}\n"
    prefix, sections, unclosed = wbvault.split_h2_sections(original)
    if unclosed:
        raise ValueError(f"unclosed code fence in {path}")
    output = list(prefix)
    inserted = False
    for _, title, lines in sections:
        if not inserted and title.casefold().startswith("## next session (start here)"):
            output.extend([heading, body])
            inserted = True
        else:
            output.append(title)
        output.extend(lines)
    if not inserted:
        output.extend(["\n\n", heading, body])
    expected = hashlib.sha256(before).hexdigest() if before is not None else None
    wbvault._write_fsync_replace(
        path,
        "".join(output).encode(),
        expected_before_sha=expected,
    )


def vault_style(text):
    return re.sub(r"[ \t]*—[ \t]*", " - ", text)


def log_milestone(vault, args, repo, path):
    projects = directory(vault / "Projects", create=True)
    logs = directory(vault / "Log", create=True)
    now = dt.datetime.now()
    day = now.date().isoformat()
    title = f"## Next session (start here), dated {day}\n\n"
    summary = clip(one_line(args.summary), 300)
    milestone = f"- {summary} ({repo.branch} @ {repo.head[:12]})\n"
    link = f"../Handoffs/{repo.slug}/{path.name}"
    body = f"### {day} [Handoff]({link})\n{milestone}- {clip(one_line(args.next), 300)}\n\n"
    entry = f"## {now:%H:%M} {args.topic}  #handoff\n\n{milestone}"
    regular(projects / ".vault-compact.lock")
    with wbvault._hold_compact_lock(projects):
        project = wbvault._resolve_topic_file(projects, args.topic)
        project = project or projects / f"{args.topic}.md"
        # vault-log locks the open daily file, so keep its inode stable.
        daily = regular(logs / f"{day}.md")
        fd = os.open(daily, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "a+b") as stream:
            fcntl.flock(fd, fcntl.LOCK_EX)
            update_project(project, title, vault_style(body))
            size = os.fstat(fd).st_size
            stream.seek(max(0, size - 2))
            tail = stream.read()
            prefix = (
                ""
                if not tail or tail.endswith(b"\n\n")
                else ("\n" if tail.endswith(b"\n") else "\n\n")
            )
            stream.write((prefix + vault_style(entry)).encode())


def wrap(args, repo, vault):
    args.topic = args.topic.strip().removesuffix(".md")
    if (
        args.topic in {"", ".", ".."}
        or args.topic.endswith(" - History")
        or re.search(r"[/\\\x00-\x1f]", args.topic)
    ):
        raise ValueError("invalid project topic")
    if not args.summary.strip() or not args.verify_cmd.strip() or "\n" in args.verify_cmd:
        raise ValueError("provide a summary and a single-line verification command")
    created = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)  # noqa: UP017 (Python 3.9)
    data, meta = packet(repo, args, created)
    handoffs = directory(vault / "Handoffs", create=True)
    folder = directory(handoffs / repo.slug, create=True)
    path = save_packet(folder, repo, created, data, args.publish_latest)
    if not args.no_vault_log:
        log_milestone(vault, args, repo, path)
    command = shlex.join(["wb-resume", "--repo", repo.root, "--branch", repo.branch])
    if args.json:
        print(json.dumps(dict(meta, repo_realpath=repo.realpath, git_common_dir=repo.common, path=str(path), resume=command)))
    else:
        print(f"Saved {path}\n{command}")


def drift(repo, meta):
    warnings = []
    if "common_id" in meta:
        if meta["common_id"] != _path_id(repo.common):
            warnings.append("Git common directory changed")
    elif meta.get("git_common_dir", repo.common) != repo.common:
        warnings.append("Git common directory changed")
    if "repo_id" in meta:
        if meta["repo_id"] != _path_id(repo.realpath):
            warnings.append("checkout path changed")
    elif meta.get("repo_realpath") != repo.realpath:
        warnings.append("checkout path changed")
    if meta["branch"] != repo.branch:
        warnings.append(f"branch changed from {meta['branch']} to {repo.branch}")
    if meta["head_oid"] != repo.head:
        warnings.append(f"HEAD moved from {meta['head_oid']} to {repo.head}")
    if meta["tree_oid"] != repo.tree:
        warnings.append(f"tree changed from {meta['tree_oid']} to {repo.tree}")
    if repo.dirty:
        warnings.append("working tree is dirty/has untracked files")
    elif not meta["clean_at_wrap"]:
        warnings.append("checkout was dirty at wrap")
    if meta["receipt_tiers"]:
        tiers, fingerprint = verified_receipt(repo)
        if meta["receipt_tiers"] != tiers or meta.get("env_fingerprint") != fingerprint:
            warnings.append("recorded test receipt no longer valid for current tree/env")
    rec_rev = meta.get("review_status")
    if isinstance(rec_rev, str):
        live_rev = review_status(repo)
        if rec_rev != live_rev:
            warnings.append(f"cross-review status changed from {rec_rev} to {live_rev}")
    return ["DRIFT: " + warning for warning in warnings]


def resume(args, repo, vault):
    path = regular(args.file.expanduser()) if args.file else None
    if path is None or not path.exists():
        folder = directory(vault / "Handoffs" / repo.slug)
        branch = slug(args.branch or repo.branch)
        path = regular(folder / f"{branch}-latest.md")
        if not path.exists():
            path = regular(folder / "latest.md")
        if not path.exists():
            raise ValueError(f"no handoff found for {branch} in {folder}")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("oversized handoff")
    text = raw.decode()
    line = text.partition("\n")[0]
    if not line.startswith(HEADER) or not line.endswith(" -->"):
        raise ValueError("missing handoff metadata")
    meta = json.loads(line[len(HEADER) : -4])
    if not isinstance(meta, dict) or not isinstance(meta.get("receipt_tiers"), list):
        raise TypeError("invalid handoff metadata")
    warnings = drift(repo, meta)
    status = "DRIFT DETECTED" if warnings else "VERIFIED CLEAN"
    if args.json:
        print(
            json.dumps(
                {
                    "status": status,
                    "drift": warnings,
                    "path": str(path),
                    "packet": text,
                    "metadata": meta,
                }
            )
        )
    else:
        details = f" ({len(warnings)})" if warnings else ""
        print(f"STATUS: {status}{details}", *warnings, "", text, sep="\n", end="")


def main(action):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true")
    if action == "wrap":
        parser.add_argument("topic")
        parser.add_argument("--summary", required=True)
        for option in ("accomplished", "constraint", "rejected"):
            parser.add_argument("--" + option, action="append", default=[])
        parser.add_argument(
            "--next", default="Review the handoff and choose the next small change."
        )
        parser.add_argument("--verify-cmd", default="wb-test --fast")
        parser.add_argument("--publish-latest", action="store_true")
        parser.add_argument("--no-vault-log", action="store_true")
    else:
        parser.add_argument("--branch")
        parser.add_argument("--file", type=Path)
    args = parser.parse_args()
    try:
        repo = inspect(args.repo.expanduser())
        vault = Path(wbconf.load()["vault_dir"]).absolute()
        (wrap if action == "wrap" else resume)(args, repo, vault)
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
        wbvault._ConcurrentVaultEditError,
    ) as error:
        print(f"wb-{action}: {error}", file=sys.stderr)
        return 1
    return 0
