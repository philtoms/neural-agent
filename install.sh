#!/usr/bin/env bash
# Install your agent, or update the one you have. The same command does both:
#
#   curl -fsSL https://raw.githubusercontent.com/avbiswas/neural-agent/main/install.sh | bash
#
# First time: downloads it to ~/neural-agent and runs ./setup.
# After that: gets the latest code and restarts it. Your settings (.env), the
# agent's workspace (agent/) and its memory are never touched.
#
# Somewhere else:  ... | NEURAL_AGENT_DIR=~/my-agent bash
set -euo pipefail
REPO=https://github.com/avbiswas/neural-agent.git
DIR=${NEURAL_AGENT_DIR:-$HOME/neural-agent}

command -v git >/dev/null || { echo "Install git first (macOS: xcode-select --install; Linux: sudo apt install -y git)."; exit 1; }
command -v podman >/dev/null || { echo "Install podman first: https://podman.io/docs/installation (macOS: brew install podman; Debian/Ubuntu: sudo apt install -y podman podman-compose; Fedora: sudo dnf install -y podman podman-compose)"; exit 1; }
podman compose version >/dev/null 2>&1 || { echo "Podman has no compose provider: install podman-compose (brew install podman-compose / sudo apt install -y podman-compose / sudo dnf install -y podman-compose)."; exit 1; }

if [ ! -d "$DIR/.git" ]; then
  [ -e "$DIR" ] && { echo "$DIR exists but isn't the agent. Move it, or pick another folder with NEURAL_AGENT_DIR=..."; exit 1; }
  echo "Downloading your agent to $DIR..."
  git clone -q "$REPO" "$DIR"
  cd "$DIR"
  exec ./setup "$@" </dev/tty   # setup asks questions: read them from the keyboard, not from curl
fi

cd "$DIR"
if [ ! -f .env ]; then
  git pull -q --ff-only origin main || true
  echo "Not set up yet: running setup."
  exec ./setup "$@" </dev/tty
fi
if [ -x bin/update ]; then
  bin/update
else  # an install from before bin/update: get it, and restart onto the new code
  git checkout -q main && git pull -q --ff-only origin main && bin/restart
fi
[ -f updates/.installed ] || bin/install-updater          # so the agent can update itself too
