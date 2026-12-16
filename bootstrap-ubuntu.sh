#!/usr/bin/env bash
# One-shot Ubuntu bootstrap for Factorio 2.1 agentic mod development.
# Usage: ./bootstrap-ubuntu.sh [--with-factorio] [--with-blender] [--systemd] [--vault-repo <git-url>]
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_FACTORIO=0
WITH_BLENDER=0
WITH_SYSTEMD=0
VAULT_REPO=""

while [ $# -gt 0 ]; do
  case "$1" in
    --with-factorio) WITH_FACTORIO=1; shift ;;
    --with-blender) WITH_BLENDER=1; shift ;;
    --systemd) WITH_SYSTEMD=1; shift ;;
    --vault-repo)
      [ $# -ge 2 ] || { echo "--vault-repo requires a git URL" >&2; exit 2; }
      VAULT_REPO="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: ./bootstrap-ubuntu.sh [--with-factorio] [--with-blender] [--systemd] [--vault-repo <git-url>]"
      exit 0 ;;
    *)
      echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

echo "==> Installing Ubuntu base packages..."
sudo apt-get update -qq
sudo apt-get install -y -qq \
  git curl xz-utils jq tmux ripgrep fzf \
  python3 python3-pip python3-venv python3-pil python3-pytest \
  lua5.2

# Optional Lua static linter (not in every minimal apt mirror)
sudo apt-get install -y -qq luacheck 2>/dev/null || true

if [ "$WITH_BLENDER" = "1" ]; then
  echo "==> Installing Blender (official build for full NVIDIA OptiX/CUDA Cycles support)..."
  if command -v snap >/dev/null 2>&1; then
    sudo snap install blender --classic || sudo apt-get install -y -qq blender
  else
    echo "    Note: snap not found; installing apt blender (if OptiX/CUDA is missing, download official tarball from blender.org)."
    sudo apt-get install -y -qq blender
  fi
fi

if command -v nvidia-smi >/dev/null 2>&1; then
  echo "==> NVIDIA GPU detected:"
  nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader || true
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "==> Note: GitHub CLI (gh) not found. Install via: sudo apt-get install -y gh"
fi

if ! command -v node >/dev/null 2>&1; then
  echo "==> Note: Node.js not found (needed for Claude Code & Gemini CLI)."
  echo "    Install Node 22 LTS, then run:"
  echo "      npm install -g @anthropic-ai/claude-code @google/gemini-cli"
else
  if ! command -v claude >/dev/null 2>&1; then
    echo "==> Installing Claude Code CLI..."
    npm install -g @anthropic-ai/claude-code || true
  fi
  if ! command -v gemini >/dev/null 2>&1; then
    echo "==> Installing Gemini CLI..."
    npm install -g @google/gemini-cli || true
  fi
fi

# Clone personal vault if requested and ~/vault doesn't exist yet (non-fatal if private repo needs auth first)
if [ -n "$VAULT_REPO" ] && [ ! -d "$HOME/vault" ]; then
  echo "==> Cloning personal vault into $HOME/vault..."
  if ! GIT_TERMINAL_PROMPT=0 git clone "$VAULT_REPO" "$HOME/vault"; then
    echo "WARN: vault clone failed (private repo?). Authenticate first (SSH key or 'gh auth login && gh auth setup-git'), then run:" >&2
    echo "      git clone $VAULT_REPO $HOME/vault" >&2
  fi
fi

# Ensure ~/.local/bin is in PATH for bash/zsh
for rc in "$HOME/.bashrc" "$HOME/.zshrc"; do
  if [ -f "$rc" ] && ! grep -q '\.local/bin' "$rc"; then
    printf '
export PATH="$HOME/.local/bin:$PATH"
' >> "$rc"
  fi
done
export PATH="$HOME/.local/bin:$PATH"

LAB_DIR="${FACTORIO_AGENT_LAB_DIR:-$HOME/code/factorio-agent-lab}"
if [ ! -d "$LAB_DIR/.git" ]; then
  echo "==> Cloning factorio-agent-lab (workbench + scenario sandbox) into $LAB_DIR..."
  mkdir -p "$(dirname "$LAB_DIR")"
  git clone https://github.com/davedavidsonfactorio/factorio-agent-lab.git "$LAB_DIR" || echo "    clone failed; retry later"
else
  echo "==> Updating factorio-agent-lab..."
  git -C "$LAB_DIR" pull --ff-only || echo "    pull skipped (local changes?)"
fi

echo "==> Installing factorio-travel-setup..."
if [ "$WITH_SYSTEMD" = "1" ]; then
  "$DIR/install.sh" --systemd
else
  "$DIR/install.sh"
fi

if [ "$WITH_FACTORIO" = "1" ]; then
  echo "==> Downloading Factorio 2.1 Linux headless server..."
  "$HOME/.local/bin/factorio-fetch-headless" latest
fi

if [ "$WITH_BLENDER" = "1" ] && command -v blender >/dev/null 2>&1; then
  echo "==> Probing Blender Cycles GPU backend..."
  "$HOME/.local/bin/blender-gpu-check" || true
fi

echo "==> Running doctor check..."
"$DIR/install.sh" check || true

echo ""
echo "Next steps:"
echo "  1. Sign in to personal Claude Code:  claude"
echo "  2. Sign in to personal Gemini CLI:   gemini"
echo "  3. Sign in to GitHub for vault-sync: gh auth login && gh auth setup-git  (or configure SSH key)"
echo "  4. Check workbench status anytime:   wb-status"
echo "  5. Check the lab:                   lab test --all   (needs --with-factorio or Steam Factorio)"
echo "  5. If using Steam Factorio instead of headless, it is auto-detected from ~/.local/share/Steam/..."
