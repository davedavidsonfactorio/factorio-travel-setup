# factorio-travel-setup

Portable, Ubuntu-native personal multi-agent workbench for **Factorio 2.1 mod & scenario development** and **Rust / Bevy / Wesl / Blender 3D game engineering** using personal **Antigravity CLI (`agy`, Google AI Pro/Ultra — Gemini Carbon)** + **Codex CLI (ChatGPT Plus/Pro)** subscriptions (zero API keys, zero third-party pip packages).

## One-command full Ubuntu setup

Run this on your Ubuntu laptop and everything — **Orca**, **Antigravity CLI (`agy`)**, **Codex CLI**, **Node 22**, **Factorio 2.1 headless**, **Blender (NVIDIA OptiX/CUDA)**, **Lua 5.2**, **vault sync timer**, hooks, and skills — is installed and verified:

```bash
git clone https://github.com/davedavidsonfactorio/factorio-travel-setup.git ~/code/factorio-travel-setup
cd ~/code/factorio-travel-setup
./bootstrap-ubuntu.sh
```

Opt out of any piece with `--skip-orca`, `--skip-factorio`, `--skip-blender`, `--skip-systemd`, or `--skip-node`.

Already ran it? Run `git pull && ./bootstrap-ubuntu.sh` again: it updates in place. `agy` and Codex are updated, the
workbench files are reinstalled, existing Factorio/Blender installs are kept, and a config still on an older default
pairing (`claude,codex` or `claude,gemini`) moves to `antigravity,codex`. Once `gh auth login` is done, a re-run also
sets a missing git name/email from your GitHub account.

For unattended `vault-sync` pushes to a private vault repo, sign in to GitHub (`gh auth login && gh auth setup-git`, or add your SSH key) and clone your vault:

```bash
git clone git@github.com:davedavidsonfactorio/factorio-vault.git ~/vault
# or pass --vault-repo git@github.com:davedavidsonfactorio/factorio-vault.git to bootstrap-ubuntu.sh
```

Or if packages/CLIs are already installed and you only want the hooks, helpers, and skills:

```bash
./install.sh            # install (or update) for Antigravity CLI + Codex CLI
./install.sh check      # verify tools, post-install config (Orca skills, git identity, Codex hook trust), vault, Factorio, cross-review
./install.sh uninstall  # cleanly revert everything (keeps ~/vault & config)
```

## What you get

- **Cross-family parallel second-opinion reviews (`cross-review` + `review-gate`) — $0 API cost:**
  - From Antigravity CLI (main driver) or a plain shell -> runs headless **Codex** (`codex exec --sandbox read-only --ephemeral --skip-git-repo-check --ignore-user-config --ignore-rules -c features.shell_tool=false -c features.unified_exec=false` on ChatGPT Plus) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high` on Antigravity's separate `Claude and GPT models` quota pool; override via `"opus_review_model"` in `config.json`) **in parallel** in isolated empty temp sandboxes, automatically skipping either reviewer when it hits a subscription usage/quota limit while failing closed on secrets, bad sandbox flags, empty reviews, or auth errors.
  - From Codex CLI -> runs headless **Antigravity Gemini** (`agy`) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`) **in parallel** in isolated empty temp sandboxes (`permissions.deny` + `toolPermission: strict` so zero tools can run; run `cross-review` with escalated permissions outside Codex's default no-network sandbox).
  - Single-reviewer `--reviewer opus|codex|antigravity|claude|gemini` and optional `--author-family gemini|claude|gpt` overrides are supported, alongside optional Claude Code (`claude`) and legacy Gemini CLI (`gemini`) harnesses via `--harnesses`.
  - Built-in secret scrubber, Factorio/Blender binary excludes (`.blend`, `.zip`, `.ogg`, sprites), `--diff auto`, saved `last-review.md`, offline/quota diagnostics, and 45-minute gate before `gh pr create`.
- **Factorio 2.1 + Blender RTX powerhouse (`factorio-run` + `blender_gpu.py`):**
  - `factorio-run lua-check <mod-dir>`: ~50 ms Lua 5.2 compile check (`luac5.2 -p`) + Factorio 2.x `global` -> `storage` and sandbox (`os.*`, `io.*`, `math.randomseed`) checks.
  - `factorio-run test-load <mod-dir>` & `factorio-run bench <mod-dir> --save <file.zip>`: isolated sandbox `--create` and `--benchmark` (never touches real saves/mods; auto-disables DLC when `! space-age`).
  - `factorio-run factorio|blender`: quiet wrapper with opt-in `--timeout`, escalating SIGINT/SIGTERM/SIGKILL process-group forwarding (no orphaned GPU renders), pruned `/tmp` logs, and full Lua/Python stack traceback preservation.
  - `blender_gpu.py` + `blender-gpu-check`: auto-selects NVIDIA `OPTIX` -> `CUDA` -> `HIP` -> `METAL` -> `CPU`, with `persistent_data=True` and `sprite_bounces=True` (trims diffuse/glossy bounces while preserving glass transmission).
- **Disk hygiene, ENOSPC guard & slim Cargo builds (`wb-clean` + hourly `wb-clean.timer`):**
  - `install.sh` configures `~/.cargo/config.toml` with `[profile.dev] debug = "line-tables-only"` and `[profile.dev.package."*"] debug = 0` (plus `mold` on Linux x86_64 when `clang` + `mold` are installed), cutting Bevy/Rust dev binaries ~8x across parallel worktrees without touching existing user `[profile.dev]` sections.
  - `wb-clean` runs hourly via `wb-clean.timer` (`Nice=19`, `IOSchedulingClass=idle`), sweeping orphaned linker temp files, stale Cargo `build/`/`deps/`/`incremental/` hashes (supporting both classic and Cargo 1.100+ layouts while holding Cargo locks), old workbench logs in `/tmp`, and merged remote-integrated clean idle Orca worktrees (24h grace period normally, tightened to 4h at >= 85% / < 30 GB and 15m at >= 92% / < 15 GB).
  - `os-clean` handles user caches and CLI backups by default. For standalone cleanup, `wb-clean --prune-user-caches` runs `uv cache prune` and `--prune-cli-backups` removes stale `agy.<digits>.old` backups. `WB_CLEAN_SKIP_USER_CACHES=1` disables both options.
  - `wait-guard` includes a < 2 ms fast-path ENOSPC circuit breaker that refuses heavy `cargo`/`blender` builds when free disk drops below 10 GB (or >= 95% used) so agent sessions never crash or lose transcripts to `No space left on device`.
- **Workspaces (`orca` + `wt` fallback):**
  - `orca-install-ubuntu` installs/updates the official Orca `.deb` (`stablyai/orca`), links its CLI (`orca-ide` on Linux, so it doesn't clash with GNOME's screen reader `/usr/bin/orca`) to `~/.local/bin/orca`, and installs Orca's bundled `orca-cli` and `orchestration` skills (`install.sh` also keeps them installed/updated across active harnesses and `install.sh check` / `wb-status` verify coverage).
  - Built-in `wt` (`git worktree` + `tmux` + dirty-state status cards) works anywhere without a GUI.
- **SQLite FTS5 memory injection (`memory-inject.py` + `memory-stale`):**
  - Injects up to 3 matching memories (< 3 KB, once per session) on prompts, cached on disk (< 10 ms), with instant empty-dir bypass.
- **Offline-safe Obsidian personal vault (`~/vault`):**
  - `vault-log` (lock-safe daily log appender), `vault-recall <topic>` (one-call < 8 KB recall), `vault-sync` (offline-safe commit/rebase/push that catches up unpushed flight/train commits), a non-blocking Stop reminder after edits, and `systemd --user` 30-min backup timer.
- **Personal Voice Profile (`Projects/Voice Profile.md` + `voice-refresh` skill):**
  - Seeds `~/vault/Projects/Voice Profile.md` (never overwrites an existing profile) and skips it during unrelated `vault-recall` queries (`recall_skip_pages`).
  - Agents read it before drafting external text (GitHub comments, Discord, mod portal posts, email), present paste-ready fenced drafts, and append your edits to `## Corrections log`; `voice-refresh` folds repeated lessons offline and can refresh from pasted samples or hand-written GitHub comments via `gh`.
- **Tokenmaxxing & < 2 ms hook fast-paths:**
  - Lean `AGENTS.md` (zero work/cloud bloat -> small startup context).
  - POSIX shell fast-path wrappers (`wait-guard.sh`, `review-gate.sh`, `helper-hint.sh`) skip Python on ordinary calls. `helper-hint.sh` counts shell calls and checks the last 8 KiB of the transcript every tenth call. It suggests `wb-wrap` at 40 and 70 calls, at 120,000 active tokens, or at 25 MiB when active usage is unavailable.
  - `wait-for` + `wait-guard` (strips data-only heredocs while still blocking executed `bash <<EOF` / `tee >(bash) <<EOF` loops) + `hook-timings` + `wb-status` cockpit.

## Personal subscriptions

Works seamlessly with either direction ($0 API keys):
- **Google AI Pro / Ultra + ChatGPT Plus / Pro:** Antigravity CLI (`agy`) as your primary driver, Codex CLI as `$0`-API `cross-review` reviewer (or vice versa).
- **Antigravity sign-in:** `agy login` once (`agy login --status` to check). It reads the workbench rules from `~/.gemini/GEMINI.md`, skills from `~/.agents/skills/`, and hooks from `~/.gemini/config/hooks.json` (list them with `/hooks`).
- **Codex one-time hook trust:** After `./install.sh`, run `/hooks` once inside `codex` to review and trust `~/.codex/hooks.json` (Codex scans `~/.agents/skills` and `~/.codex/AGENTS.md` automatically).

After changing harnesses, use `./install.sh --prune-unselected-harnesses --dry-run` to preview cleanup of workbench rules, hooks and skills in inactive harnesses. Omit `--dry-run` to apply it. Plain upgrades retain ownership of matching systemd user units without activating them.

## Factorio Agent Lab

The bootstrap clones [factorio-agent-lab](https://github.com/davedavidsonfactorio/factorio-agent-lab) into
`~/code/factorio-agent-lab` (override with `FACTORIO_AGENT_LAB_DIR`), `install.sh` links its skills
(`factorio-2-1-api`, `headless-testing`, `blender-sprites`) next to the travel skills, and `lab` runs its CLI
from anywhere: `lab test --all`, `lab new-scenario <slug>`, `lab render ...`, `lab api ...`.
Re-run `./install.sh` after cloning the lab by hand.

## Everyday commands

- `wb-status [--deep]` — fast `<= 150 ms` warm target session-triage cockpit (`115 ms` internal warm probe budget + cleanup reserve / `580 ms` cold-bootstrap deadline; unpushed `main`, worktrees, review markers, cached manifest checks, quota pools; `--deep` hashes disk assets & scans `/tmp/*lab*`)
- `wb-wrap Topic --summary "What changed" --rejected "Dead end" --next "Next step" --verify-cmd "wb-test --slice"` saves a branch handoff of at most 4,096 bytes under the vault's `Handoffs/` directory. Add `--no-vault-log` to skip the project and daily log. Only `main`, `master`, `*-integration` and explicit `--publish-latest` update the shared latest copy.
- `wb-resume [--repo DIR] [--branch NAME] [--file PACKET]` checks the checkout and recorded test receipt before showing the packet. It defaults to the current branch, then the shared latest copy. Both commands support `--json`. A full receipt check can take longer on large tool installations.
- `wb-test [--static | --fast | --slice | --full]` selects Python, Cargo and Factorio checks from committed, staged, unstaged and untracked paths. Defaults to fast in prototype and full in release. Preview with `wb-test --dry-run --json`. Use `--repo DIR` and `--base REF` to override the checkout and integration target. A slice expands to full for shared or unmapped changes, an empty diff or a missing integration base.
- Full Python suites run standard single-process `pytest -q` by default; pass `--jobs N` (or `WB_TEST_PYTEST_JOBS=N`) to shard independent test modules across up to `N` parallel pytest processes (serial and sharded execution use distinct receipt fingerprints; all parallel `--jobs >= 2` worker counts share the sharded receipt class). Configured selection filters in pytest configs or `PYTEST_ADDOPTS` are rejected on gated runs; pass ad-hoc filters after `--` for non-certifying serial runs.
- Clean, unchanged slice and full runs store separate tree and environment receipts. After a fast-forward merge, run `wb-test --verify-receipt --min-tier slice --base <pre_merge_oid>` (or `full` at release). Omit `--base` if `origin/main` still points to the integration base. Slice reuse requires coverage of a nonempty diff from an equal or later base. Extra runner arguments after `--` disable receipt creation. Review and manifest gates still apply.
- `wb-run cargo-test|clippy|bevy-lavapipe|bevy-vulkan ...` — quiet Cargo runner + single-record verified CPU Lavapipe (`LP_NUM_THREADS=$(nproc)`) vs discrete Vulkan GPU runner (`/tmp/wb-logs/`)
- `cross-review --kind plan|code|doc|visual ...` — parallel opposite-family review (`--kind visual --ref <ref.png> --image <cand.png>` static PNG workflow via `codex exec -i`; reviewer-qualified `[codex:F1]`/`[opus:F1]` Round-1 IDs; pool-keyed `quota-cooldowns.json` with `--probe-quota`)
- `wb-verify [--repo <dir>] [--deep]` & `wb-git-pre-push` — `core.hooksPath`-aware Git `pre-push` gate enforcing fresh `--kind code` markers and committed regular-blob integrity across `SHA256SUMS*` & `*glb_manifest.json` (`./install.sh` activates global `core.hooksPath` by default while preserving discovered repos' `push-to-checkout`/`proc-receive`/`fsmonitor-watchman` hooks; pass `./install.sh --git-hooks repo [--repo <dir>]` for strictly repository-scoped hook installation across configured project roots & `~/vault` without touching unrelated `$HOME` directories or global `core.hooksPath`, or run `wb-git-pre-push install --repo <dir> --preserve-local-hooks` on post-install repos using special Git hooks)
- `wb-rm-worktree <selector> [--preserve-dist <dir>] [--delete-branch]` — safe worktree removal guarding unique `dist/` & `release/` files by SHA-256 before `orca worktree rm` / `wt rm`
- `wb-archive-lab <src-dir> <dest-vault-dir> [--dry-run] [--overwrite]` — `/tmp` lab archiver (secret-scrubbed, no symlinks/dotfiles, staged SHA-256 `ARCHIVE_MANIFEST.json`)
- `wb-memory add "<title>" --tags "..." [--global]` / `wb-memory import --preview|--apply` — private project-scoped FTS5 memory store (`~/.local/share/factorio-workbench/memory/`)
- `vault-compact <Topic> [--dry-run]` — lockfile-serialized, fence-aware `Projects/<Topic>.md` compactor archiving older dated blocks to `Projects/<Topic> - History.md`
- `wb-clean [--dry-run] [--prune-worktrees]` — sweep stale Cargo build artifacts, workbench logs, stale cards and optionally merged clean idle Orca worktrees
- `orca-install-ubuntu` — install or update Orca desktop + CLI `.deb` on Ubuntu
- `vault-recall <topic>` — pull project status, start-here block, recent logs, open threads
- `vault-log "<Topic>" "<tags>"` — append milestone bullets (stdin, no em dashes)
- `vault-sync` — offline-safe commit + pull --rebase + push for `~/vault`
- `factorio-run lua-check <dir>` / `test-load <mod>` / `bench <mod> --save <file.zip>` / `factorio ...` / `blender ...`
- `blender-gpu-check` — report Cycles backend and denoiser, fail on broken or missing probe output
- `wb-glb-check DIR_A --repeat DIR_B --trim` — check self-contained exports for Khronos errors, identical GLB sets and bytes, and per-primitive trim attributes. Requires Python 3.11+ and the optional [Khronos validator](https://github.com/KhronosGroup/glTF-Validator/releases).
- `wb-art-board --out NEW_DIR ref.png candidate.png` — labelled contact sheet, display luma statistics and aspect-preserving previews within 1920×1080 and 1280×800. Uses Ubuntu's `python3-pil`. See [blender-lookdev](skills/blender-lookdev/SKILL.md) for the Cycles to Bevy workflow and optional KTX tools.
- `wt create ~/code/my-mod my-feature` / `wt list` / `wt path my-feature` / `wt attach my-feature` / `wb-rm-worktree my-feature`
- `memory-stale` — check stale/undated memories and `MEMORY.md` bloat
- `hook-timings` — inspect hook p50/p95 latency (`pytest -q -k test_fast_` runs the `< 5s` inner-loop fast tests; target track slices via `pytest -q -k test_fast_w1`, `pytest -q -k test_fast_w3`, etc., and run full `pytest -q` once at the outer gate)
