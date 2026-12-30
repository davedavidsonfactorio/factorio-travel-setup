#!/usr/bin/env bash
# One-shot Ubuntu bootstrap for Factorio 2.1 agentic mod development.
# Installs EVERYTHING by default: base tools, Antigravity CLI (agy) + Node 22 + Codex CLI, Orca (.deb),
# official Blender (NVIDIA OptiX/CUDA), Factorio 2.1 headless, factorio-agent-lab, workbench hooks/skills,
# and systemd vault timer.
#
# Usage:
#   ./bootstrap-ubuntu.sh [--vault-repo <git-url>]
#                         [--skip-orca] [--skip-factorio] [--skip-blender] [--skip-systemd] [--skip-node]
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_ORCA=1
WITH_FACTORIO=1
WITH_BLENDER=1
WITH_SYSTEMD=1
WITH_NODE=1
VAULT_REPO=""
FAILED_STEPS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --with-orca) WITH_ORCA=1; shift ;;
    --with-factorio) WITH_FACTORIO=1; shift ;;
    --with-blender) WITH_BLENDER=1; shift ;;
    --systemd|--with-systemd) WITH_SYSTEMD=1; shift ;;
    --skip-orca) WITH_ORCA=0; shift ;;
    --skip-factorio) WITH_FACTORIO=0; shift ;;
    --skip-blender) WITH_BLENDER=0; shift ;;
    --skip-systemd) WITH_SYSTEMD=0; shift ;;
    --skip-node) WITH_NODE=0; shift ;;
    --vault-repo)
      [ $# -ge 2 ] || { echo "--vault-repo requires a git URL" >&2; exit 2; }
      VAULT_REPO="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: ./bootstrap-ubuntu.sh [--vault-repo <git-url>] [--skip-orca] [--skip-factorio] [--skip-blender] [--skip-systemd] [--skip-node]"
      exit 0 ;;
    *)
      echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

# A fresh Ubuntu often has unattended-upgrades holding the dpkg lock for minutes: wait for it instead of failing.
export DEBIAN_FRONTEND=noninteractive
APT=(sudo -E apt-get -o DPkg::Lock::Timeout=600)

echo "==> [1/7] Installing Ubuntu base packages..."
"${APT[@]}" update -qq
BASE_PKGS=(
  git curl ca-certificates gnupg xz-utils jq tmux ripgrep fzf
  python3 python3-pip python3-venv python3-pil python3-pytest
)
if [ "$WITH_FACTORIO" = "1" ]; then
  BASE_PKGS+=(lua5.2 liblua5.2-dev luarocks)
fi
"${APT[@]}" install -y -qq "${BASE_PKGS[@]}"

# Optional packages (not present in every minimal apt mirror)
if [ "$WITH_FACTORIO" = "1" ]; then
  "${APT[@]}" install -y -qq luacheck 2>/dev/null || true
fi
"${APT[@]}" install -y -qq bubblewrap 2>/dev/null || true
if ! command -v gh >/dev/null 2>&1; then
  "${APT[@]}" install -y -qq gh 2>/dev/null || echo "    Note: install GitHub CLI (gh) manually if desired."
fi

# Ensure ~/.local/bin is in PATH now and for future shells (before /usr/bin so Orca IDE shadows GNOME's /usr/bin/orca)
mkdir -p "$HOME/.local/bin"
for rc in "$HOME/.bashrc" "$HOME/.zshrc"; do
  if [ -f "$rc" ] && [ ! -L "$rc" ] && ! grep -q '\.local/bin' "$rc"; then
    printf '\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$rc"
  fi
done
export PATH="$HOME/.local/bin:$PATH"

# Install SHA-256-verified static Rust build accelerators (sccache + cargo-nextest) on x86_64 Linux.
if [ "$(uname -s)" = "Linux" ] && [ "$(uname -m)" = "x86_64" ]; then
  SCCACHE_VER="v0.23.0"
  SCCACHE_VER_NUM="0.23.0"
  SCCACHE_TAR="sccache-${SCCACHE_VER}-x86_64-unknown-linux-musl.tar.gz"
  SCCACHE_SHA256="14a7dbbc66390341a5107c442d01e2c79b384d9730eaa5e480c7fbb75133fecb"
  CUR_SCCACHE_VER="$(sccache --version 2>/dev/null | awk '{print $2}' || true)"
  if [ "${WB_KEEP_SYSTEM_RUST_TOOLS:-0}" != "1" ] && [ "$CUR_SCCACHE_VER" != "$SCCACHE_VER_NUM" ]; then
    echo "    Installing pinned sccache (${SCCACHE_VER})..."
    TMP_SCC="$(mktemp -d)"
    if (
      curl -fsSL "https://github.com/mozilla/sccache/releases/download/${SCCACHE_VER}/${SCCACHE_TAR}" -o "$TMP_SCC/$SCCACHE_TAR" &&
      echo "${SCCACHE_SHA256}  $TMP_SCC/$SCCACHE_TAR" | sha256sum -c - >/dev/null &&
      tar -xzf "$TMP_SCC/$SCCACHE_TAR" -C "$TMP_SCC" &&
      install -m 0755 "$TMP_SCC/sccache-${SCCACHE_VER}-x86_64-unknown-linux-musl/sccache" "$HOME/.local/bin/sccache"
    ); then
      rm -rf "$TMP_SCC"
    else
      rm -rf "$TMP_SCC"
      echo "WARN: sccache install failed (offline or checksum mismatch)." >&2
      FAILED_STEPS+=("sccache")
    fi
  fi

  NEXTEST_VER="0.9.155"
  NEXTEST_TAR="cargo-nextest-${NEXTEST_VER}-x86_64-unknown-linux-musl.tar.gz"
  NEXTEST_SHA256="1fa5aff4abf87311a070010485aed1d71758181e6d520b9077558b0b2474ea64"
  CUR_NEXTEST_VER="$(cargo-nextest --version 2>/dev/null | head -n 1 | awk '{print $2}' || true)"
  if [ "${WB_KEEP_SYSTEM_RUST_TOOLS:-0}" != "1" ] && [ "$CUR_NEXTEST_VER" != "$NEXTEST_VER" ]; then
    echo "    Installing pinned cargo-nextest (${NEXTEST_VER})..."
    TMP_NXT="$(mktemp -d)"
    if (
      curl -fsSL "https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-${NEXTEST_VER}/${NEXTEST_TAR}" -o "$TMP_NXT/$NEXTEST_TAR" &&
      echo "${NEXTEST_SHA256}  $TMP_NXT/$NEXTEST_TAR" | sha256sum -c - >/dev/null &&
      tar -xzf "$TMP_NXT/$NEXTEST_TAR" -C "$TMP_NXT" &&
      install -m 0755 "$TMP_NXT/cargo-nextest" "$HOME/.local/bin/cargo-nextest"
    ); then
      rm -rf "$TMP_NXT"
    else
      rm -rf "$TMP_NXT"
      echo "WARN: cargo-nextest install failed (offline or checksum mismatch)." >&2
      FAILED_STEPS+=("cargo-nextest")
    fi
  fi
fi

echo "==> [2/7] Setting up Antigravity CLI (agy) + Node.js + Codex CLI..."
# Re-running the bootstrap updates what is already there instead of skipping it.
if command -v agy >/dev/null 2>&1; then
  echo "    Updating Antigravity CLI (agy)..."
  agy update || echo "    Note: 'agy update' failed (offline?); agy also self-updates in the background."
else
  echo "    Installing Antigravity CLI (agy)..."
  if ! curl -fsSL https://antigravity.google/cli/install.sh | bash; then
    echo "WARN: Antigravity CLI install failed; retry with 'curl -fsSL https://antigravity.google/cli/install.sh | bash'" >&2
    FAILED_STEPS+=("antigravity-cli")
  fi
fi
if [ "$WITH_NODE" = "1" ]; then
  NODE_MAJOR="$(node -v 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/' || echo 0)"
  if [ "${NODE_MAJOR:-0}" -lt 20 ]; then
    echo "    Installing Node.js 22 LTS (NodeSource)..."
    if ! (
      curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - >/dev/null &&
      "${APT[@]}" install -y -qq nodejs
    ); then
      echo "WARN: Node.js 22 install failed (network/proxy or conflicting distro npm/libnode-dev?)." >&2
      echo "      If apt reports a conflict, run: sudo apt-get remove -y npm libnode-dev && retry." >&2
      FAILED_STEPS+=("nodejs")
    fi
  fi
  if command -v npm >/dev/null 2>&1; then
    # Use ~/.local as user npm global prefix when system prefix isn't writable, avoiding sudo npm
    NPM_PREFIX="$(npm config get prefix 2>/dev/null || echo /usr)"
    if [ ! -w "$NPM_PREFIX" ] && [ ! -w "$NPM_PREFIX/lib/node_modules" ]; then
      npm config set prefix "$HOME/.local"
    fi
    if command -v codex >/dev/null 2>&1; then
      echo "    Updating Codex CLI..."
      npm install -g @openai/codex@latest || echo "    Note: Codex update failed (offline?); keeping $(codex --version 2>/dev/null || echo 'the installed version')."
    else
      echo "    Installing Codex CLI..."
      if ! npm install -g @openai/codex@latest; then
        echo "WARN: codex install failed; retry with 'npm install -g @openai/codex@latest'" >&2
        FAILED_STEPS+=("codex-cli")
      fi
    fi
  else
    FAILED_STEPS+=("npm")
  fi
fi

# vault-sync commits on a timer: without a git identity every commit fails on a fresh machine.
# If gh is already signed in (true on a re-run after `gh auth login`), take name and noreply email from GitHub.
if [ -z "$(git config --global user.email || true)" ] || [ -z "$(git config --global user.name || true)" ]; then
  if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    GH_LOGIN="$(gh api user --jq '.login // empty' 2>/dev/null || true)"
    GH_NAME="$(gh api user --jq '.name // .login // empty' 2>/dev/null || true)"
    GH_ID="$(gh api user --jq '.id // empty' 2>/dev/null || true)"
    GH_EMAIL="$(gh api user --jq '.email // empty' 2>/dev/null || true)"
    if [ -z "$GH_EMAIL" ] && [ -n "$GH_ID" ] && [ -n "$GH_LOGIN" ]; then
      GH_EMAIL="${GH_ID}+${GH_LOGIN}@users.noreply.github.com"
    fi
    [ -z "$(git config --global user.name || true)" ] && [ -n "$GH_NAME" ] && git config --global user.name "$GH_NAME"
    [ -z "$(git config --global user.email || true)" ] && [ -n "$GH_EMAIL" ] && git config --global user.email "$GH_EMAIL"
  fi
fi
if [ -z "$(git config --global user.email || true)" ] || [ -z "$(git config --global user.name || true)" ]; then
  echo "WARN: git has no global user.name/user.email; vault-sync commits will fail until you run:" >&2
  echo "      git config --global user.name \"Your Name\" && git config --global user.email you@example.com" >&2
  echo "      (or sign in with 'gh auth login' and re-run this bootstrap: it then sets both from your GitHub account)" >&2
  FAILED_STEPS+=("git-identity")
fi

# Clone personal vault if requested and ~/vault doesn't exist yet (non-fatal if private repo needs auth first)
if [ -n "$VAULT_REPO" ] && [ ! -d "$HOME/vault" ]; then
  echo "==> Cloning personal vault into $HOME/vault..."
  if ! GIT_TERMINAL_PROMPT=0 git clone "$VAULT_REPO" "$HOME/vault"; then
    echo "WARN: vault clone failed (private repo?). Authenticate first (SSH key or 'gh auth login && gh auth setup-git'), then run:" >&2
    echo "      git clone $VAULT_REPO $HOME/vault && ./install.sh" >&2
    FAILED_STEPS+=("vault-clone")
    # Leave ~/vault absent so that clone command works; install.sh seeds the template only into a real vault.
    export WB_SKIP_VAULT_SEED=1
  fi
fi

if [ "$WITH_FACTORIO" = "1" ]; then
  LAB_DIR="${FACTORIO_AGENT_LAB_DIR:-$HOME/code/factorio-agent-lab}"
  if [ ! -d "$LAB_DIR/.git" ]; then
    echo "==> Cloning factorio-agent-lab (workbench + scenario sandbox) into $LAB_DIR..."
    mkdir -p "$(dirname "$LAB_DIR")"
    if ! git clone https://github.com/davedavidsonfactorio/factorio-agent-lab.git "$LAB_DIR"; then
      echo "WARN: factorio-agent-lab clone failed; retry later" >&2
      FAILED_STEPS+=("factorio-agent-lab")
    fi
  else
    echo "==> Updating factorio-agent-lab..."
    git -C "$LAB_DIR" pull --ff-only || echo "    pull skipped (local changes?)"
  fi
fi

echo "==> [3/7] Installing agent-workbench..."
if [ "$WITH_SYSTEMD" = "1" ]; then
  "$DIR/install.sh" --systemd
else
  "$DIR/install.sh"
fi

if [ "$WITH_ORCA" = "1" ]; then
  echo "==> [4/7] Installing Orca desktop + CLI..."
  ORCA_RC=0
  "$HOME/.local/bin/orca-install-ubuntu" latest || ORCA_RC=$?
  if [ "$ORCA_RC" -eq 3 ]; then
    echo "WARN: Orca desktop installed, but 'orca' CLI needs one-time activation in Orca Settings." >&2
    FAILED_STEPS+=("orca-cli")
  elif [ "$ORCA_RC" -ne 0 ]; then
    echo "WARN: Orca install failed (offline?); falling back to built-in 'wt' worktree manager. Retry later with 'orca-install-ubuntu'." >&2
    FAILED_STEPS+=("orca")
  fi
else
  echo "==> [4/7] Skipping Orca (--skip-orca); built-in 'wt' worktree manager is ready."
fi

if [ "$WITH_BLENDER" = "1" ]; then
  echo "==> [5/7] Installing Blender (official build for NVIDIA OptiX/CUDA Cycles)..."
  if command -v blender >/dev/null 2>&1; then
    echo "    Blender already installed: $(blender --version | head -n 1)"
  elif command -v snap >/dev/null 2>&1; then
    if ! (sudo snap install blender --classic || "${APT[@]}" install -y -qq blender); then
      echo "WARN: Blender install failed" >&2
      FAILED_STEPS+=("blender")
    fi
  else
    echo "    Note: snap not found; installing apt blender (for OptiX/CUDA kernels, prefer blender.org tarball)."
    if ! "${APT[@]}" install -y -qq blender; then
      echo "WARN: Blender install failed" >&2
      FAILED_STEPS+=("blender")
    fi
  fi
  if command -v blender >/dev/null 2>&1; then
    "$HOME/.local/bin/blender-gpu-check" || true
  fi
else
  echo "==> [5/7] Skipping Blender (--skip-blender)."
fi

if [ "$WITH_FACTORIO" = "1" ]; then
  echo "==> [6/7] Installing Factorio 2.1 Linux headless server..."
  if "$HOME/.local/bin/factorio-run" which >/dev/null 2>&1; then
    echo "    Factorio already present: $("$HOME/.local/bin/factorio-run" which)"
  else
    if ! "$HOME/.local/bin/factorio-fetch-headless" latest; then
      echo "WARN: Factorio download failed; retry with 'factorio-fetch-headless'." >&2
      FAILED_STEPS+=("factorio")
    fi
  fi
else
  echo "==> [6/7] Skipping Factorio headless (--skip-factorio)."
fi

echo "==> [7/7] Running health check & cockpit..."
if ! "$DIR/install.sh" check; then
  FAILED_STEPS+=("install-check")
fi
echo ""
"$HOME/.local/bin/wb-status" || true

echo ""
if [ "${#FAILED_STEPS[@]}" -eq 0 ]; then
  echo "All installed! Only sign-ins left:"
else
  echo "Bootstrap finished with warnings; failed steps: ${FAILED_STEPS[*]}" >&2
  echo "Remaining sign-in steps:"
fi
echo "  1. Google AI Ultra (Antigravity): agy login   (check with 'agy login --status')"
echo "  2. ChatGPT Plus (Codex CLI):      codex       (sign in with ChatGPT, then run /hooks once to trust hooks)"
echo "  3. GitHub (+ vault-sync): gh auth login && gh auth setup-git   (or SSH key)"
echo "  4. Launch Orca desktop:   open Orca from your app launcher (or use 'orca' / 'wt' from terminal)"
echo "  5. Check the lab:         lab test --all"
echo "  6. Check status anytime:  wb-status"

if [ "${#FAILED_STEPS[@]}" -gt 0 ]; then
  exit 1
fi
