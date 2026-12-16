# factorio-travel-setup

Portable, Ubuntu-native personal agent workbench for **Factorio 2.1 mod & scenario development** using personal **Claude Code** + **Gemini CLI** subscriptions (zero API keys, zero macOS/work dependencies).

## What you get

- **Cross-family second-opinion reviews (`cross-review` + `review-gate`) — $0 API cost:**
  - From Claude Code -> runs headless `gemini -p --approval-mode plan -o text` (with automatic fallback if a CLI version lacks `--approval-mode`) on your personal Gemini subscription.
  - From Gemini CLI -> runs headless `claude -p --tools "" --disable-slash-commands` on your personal Claude subscription.
  - Built-in secret scrubber, Factorio/Blender binary excludes (`.blend`, `.zip`, `.ogg`, sprites), `--diff auto`, saved `last-review.md`, offline/quota diagnostics, and 45-minute gate before `gh pr create` / `gh issue create`.
- **Factorio 2.1 + Blender RTX powerhouse (`factorio-run` + `blender_gpu.py`):**
  - `factorio-run lua-check <mod-dir>`: ~50 ms Lua 5.2 compile check (`luac5.2 -p`) + Factorio 2.x `global` -> `storage` and sandbox (`os.*`, `io.*`, `math.randomseed`) checks.
  - `factorio-run test-load <mod-dir>` & `factorio-run bench <mod-dir> --save <file.zip>`: isolated sandbox `--create` and `--benchmark` (never touches real saves/mods; auto-disables DLC when `! space-age`).
  - `factorio-run factorio|blender`: quiet wrapper with opt-in `--timeout`, clean SIGINT/SIGTERM process-group forwarding (no orphaned GPU renders), pruned `/tmp` logs, and full Lua/Python stack traceback preservation.
  - `blender_gpu.py` + `blender-gpu-check`: auto-selects NVIDIA `OPTIX` -> `CUDA` -> `HIP` -> `METAL` -> `CPU`, with `persistent_data=True` and `sprite_bounces=True` for 2x–3x faster sprite sheets.
- **SQLite FTS5 memory injection (`memory-inject.py` + `memory-stale`):**
  - Injects up to 3 matching memories (< 3 KB, once per session) on prompts and shell commands, cached on disk (< 10 ms), with instant empty-dir bypass.
- **Offline-safe Obsidian personal vault (`~/vault`):**
  - `vault-log` (lock-safe daily log appender), `vault-recall <topic>` (one-call < 8 KB recall), `vault-sync` (offline-safe commit/rebase/push that catches up unpushed flight/train commits), Stop/AfterAgent nudge hook, and `systemd --user` 30-min backup timer.
- **Tokenmaxxing & < 2 ms hook fast-paths:**
  - Lean `AGENTS.md` (zero work/cloud bloat -> small startup context).
  - POSIX shell fast-path wrappers (`wait-guard.sh`, `review-gate.sh`, `helper-hint.sh`) skip Python startup on 95%+ of Bash calls (< 2 ms on Ubuntu `dash` vs ~80 ms each).
  - `wait-for` + `wait-guard` (strips data-only heredocs while still blocking executed `bash <<EOF` loops) + `hook-timings` + `wb-status` cockpit.
- **Workspaces (`orca` or `wt`):**
  - Uses Orca if installed on Ubuntu; otherwise includes `wt` (`git worktree` + `tmux` + dirty-state status cards).

## Quickstart on Ubuntu

```bash
git clone https://github.com/davedavidsonfactorio/factorio-travel-setup.git ~/code/factorio-travel-setup
cd ~/code/factorio-travel-setup
./bootstrap-ubuntu.sh --with-factorio --with-blender --systemd
```

For unattended `vault-sync` pushes to a private vault repo, configure an SSH key (or run `gh auth login && gh auth setup-git`) and clone your vault:

```bash
git clone git@github.com:davedavidsonfactorio/factorio-vault.git ~/vault
# or pass --vault-repo git@github.com:davedavidsonfactorio/factorio-vault.git to bootstrap-ubuntu.sh
```

Or if packages/CLIs are already installed:

```bash
./install.sh            # install for Claude Code + Gemini CLI
./install.sh check      # verify tools, vault, Factorio binary, cross-review
./install.sh uninstall  # cleanly revert everything (keeps ~/vault & config)
```

## Personal subscriptions

Works seamlessly with either pairing ($0 API keys):
- **Google AI Ultra + Claude Pro:** Gemini CLI as your primary driver, Claude Code as `$0`-API `cross-review` reviewer.
- **Claude Max 5x + Google AI Pro:** Claude Code as your primary driver, Gemini CLI as `$0`-API `cross-review` reviewer.

## Factorio Agent Lab

The bootstrap clones [factorio-agent-lab](https://github.com/davedavidsonfactorio/factorio-agent-lab) into
`~/code/factorio-agent-lab` (override with `FACTORIO_AGENT_LAB_DIR`), `install.sh` links its skills
(`factorio-2-1-api`, `headless-testing`, `blender-sprites`) next to the travel skills, and `lab` runs its CLI
from anywhere: `lab test --all`, `lab new-scenario <slug>`, `lab render ...`, `lab api ...`.
Re-run `./install.sh` after cloning the lab by hand.

## Everyday commands

- `wb-status` — full workbench cockpit (Factorio, Blender/GPU, vault sync, worktrees, hooks, reviews)
- `vault-recall <topic>` — pull project status, start-here block, recent logs, open threads
- `vault-log "<Topic>" "<tags>"` — append milestone bullets (stdin, no em dashes)
- `vault-sync` — offline-safe commit + pull --rebase + push for `~/vault`
- `cross-review --kind code --goal "..." --diff auto` — run opposite-family review
- `factorio-run lua-check <dir>` / `test-load <mod>` / `bench <mod> --save <file.zip>` / `factorio ...` / `blender ...`
- `blender-gpu-check` — verify NVIDIA driver & Cycles OptiX/CUDA backend
- `wt create ~/code/my-mod my-feature` / `wt list` / `wt path my-feature` / `wt attach my-feature` / `wt prune`
- `memory-stale` — check stale/undated memories and `MEMORY.md` bloat
- `hook-timings` — inspect hook p50/p95 latency
