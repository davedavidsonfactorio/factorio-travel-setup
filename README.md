# factorio-travel-setup

Portable, Ubuntu-native personal agent workbench for **Factorio 2.1 mod & scenario development** using personal **Claude Code** + **Gemini CLI** subscriptions (zero API keys, zero macOS/work dependencies).

## What you get

- **Cross-family second-opinion reviews (`cross-review` + `review-gate.py`) — $0 API cost:**
  - From Claude Code -> runs headless `gemini -p` on your personal Gemini subscription.
  - From Gemini CLI -> runs headless `claude -p` on your personal Claude subscription.
  - Built-in secret scrubber + 45-minute gate before `gh pr create` / `gh issue create`.
- **SQLite FTS5 memory injection (`memory-inject.py` + `memory-stale`):**
  - Injects up to 3 matching memories (< 3 KB, once per session) on prompts and shell commands, cached on disk (< 10 ms).
- **Obsidian-compatible personal vault (`~/vault`):**
  - `vault-log` (lock-safe daily log appender), `vault-recall <topic>` (one-call < 8 KB recall), fast Stop/AfterAgent nudge hook, optional `systemd --user` 30-min git backup timer.
- **Tokenmaxxing & performance:**
  - Lean `AGENTS.md` (zero work/cloud bloat -> small startup context).
  - Subagent discipline (Sonnet/Haiku default, milestone `/clear` + `vault-log`).
  - `factorio-run` quiet wrapper for Factorio headless & Blender Cycles (keeps verbose logs in `/tmp`, prints only PASS/FAIL/timing/errors).
  - `wait-for` + `wait-guard.py` (blocks unbounded sleeps/poll loops) + `hook-timings`.
- **Workspaces (`orca` or `wt`):**
  - Uses Orca if installed on Ubuntu; otherwise includes `wt` (`git worktree` + `tmux` status cards).

## Quickstart on Ubuntu

```bash
git clone https://github.com/davedavidsonfactorio/factorio-travel-setup.git ~/code/factorio-travel-setup
cd ~/code/factorio-travel-setup
./bootstrap-ubuntu.sh --with-factorio --with-blender --systemd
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

- `vault-recall <topic>` — pull project status, start-here block, recent logs, open threads
- `vault-log "<Topic>" "<tags>"` — append milestone bullets (stdin, no em dashes)
- `cross-review --kind code --goal "..." --diff origin/main...HEAD` — run opposite-family review
- `factorio-run which` / `factorio-run factorio ...` / `factorio-run blender ...` — quiet Factorio/Blender runs
- `wt create ~/code/my-mod my-feature` / `wt list` / `wt attach my-feature` — worktree + tmux fallback
- `memory-stale` — check stale/undated memories and `MEMORY.md` bloat
- `hook-timings` — inspect hook p50/p95 latency
