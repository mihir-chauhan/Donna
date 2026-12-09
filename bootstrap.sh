#!/usr/bin/env bash
# Donna: one-command setup on a Mac. Idempotent: re-run it any time.
#
#   ./bootstrap.sh              check + install what's missing, make .venv,
#                               install packages, onboard, offer launch agents
#   ./bootstrap.sh --yes        same, no questions (installs with Homebrew,
#                               skips onboarding prompts unless --answers)
#   ./bootstrap.sh --check      dependency check only: a table; exit 1 if a
#                               required dependency is missing
#   ./bootstrap.sh --no-onboard     don't run `python -m donna onboard`
#   ./bootstrap.sh --no-launchd     don't offer to install launch agents
#   ./bootstrap.sh --answers FILE   onboard non-interactively from FILE
#   ./bootstrap.sh --dry-run    check dependencies and run the setup wizard
#                               in dry-run mode: installs nothing, writes
#                               nothing (try it before the real install)
#
# Works from wherever the repo is cloned (paths come from this script's
# location). Clone it OUTSIDE ~/Donna (that's where Donna keeps each
# person's workspace), e.g. ~/src/Donna.
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$REPO/.venv"
PY_MIN_MAJOR=3
PY_MIN_MINOR=11
YES=0; CHECK=0; DRY=0; ONBOARD=1; LAUNCHD=1; ANSWERS=""

while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y) YES=1 ;;
    --check) CHECK=1 ;;
    --dry-run) DRY=1 ;;
    --no-onboard) ONBOARD=0 ;;
    --no-launchd) LAUNCHD=0 ;;
    --answers) shift; ANSWERS="${1:-}"
      # relative to where you ran bootstrap.sh, not the repo
      case "$ANSWERS" in ""|/*) ;; *) ANSWERS="$PWD/$ANSWERS" ;; esac ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (try --help)"; exit 2 ;;
  esac
  shift
done

say()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
ask() {  # ask "question" -> 0 for yes
  [ "$YES" = 1 ] && return 0
  [ -t 0 ] || return 1
  local a; read -r -p "$1 [y/N] " a; [[ "$a" =~ ^[Yy] ]]
}

# ------------------------------------------------------------ checks
ROWS=()
REQUIRED_MISSING=0
row() {  # row name status(ok|MISSING|optional) detail [fix]
  ROWS+=("$1|$2|$3|${4:-}")
  [ "$2" = "MISSING" ] && REQUIRED_MISSING=$((REQUIRED_MISSING + 1))
  return 0
}

find_python() {  # newest python3 >= 3.11 on PATH or from Homebrew
  local c
  for c in python3.13 python3.12 python3.11 /opt/homebrew/bin/python3.12 \
           /usr/local/bin/python3.12 python3; do
    if command -v "$c" >/dev/null 2>&1; then
      if "$c" -c "import sys; sys.exit(0 if sys.version_info >= ($PY_MIN_MAJOR, $PY_MIN_MINOR) else 1)" 2>/dev/null; then
        command -v "$c"; return 0
      fi
    fi
  done
  return 1
}

find_claude() {
  local c
  for c in "$(command -v claude 2>/dev/null)" "$HOME/.local/bin/claude" \
           /opt/homebrew/bin/claude /usr/local/bin/claude; do
    [ -n "$c" ] && [ -x "$c" ] && { echo "$c"; return 0; }
  done
  return 1
}

run_checks() {
  ROWS=(); REQUIRED_MISSING=0
  if [ "$(uname -s)" = "Darwin" ]; then
    local v; v="$(sw_vers -productVersion 2>/dev/null)"
    if [ "${v%%.*}" -ge 13 ] 2>/dev/null; then row "macOS" ok "$v"
    else row "macOS" MISSING "$v" "macOS 13 or newer"; fi
  else
    row "macOS" optional "$(uname -s): iMessage, FaceTime, Find My and launchd need macOS" "see docs/MACOS.md"
  fi
  if command -v brew >/dev/null 2>&1; then row "Homebrew" ok "$(brew --prefix)"
  else row "Homebrew" MISSING "not found" "https://brew.sh"; fi
  local py; py="$(find_python)"
  if [ -n "$py" ]; then row "python >= $PY_MIN_MAJOR.$PY_MIN_MINOR" ok "$("$py" -V 2>&1) ($py)"
  else row "python >= $PY_MIN_MAJOR.$PY_MIN_MINOR" MISSING "not found" "brew install python@3.12"; fi
  if command -v git >/dev/null 2>&1; then row "git" ok "$(git --version)"
  else row "git" MISSING "not found" "xcode-select --install"; fi
  local cl; cl="$(find_claude)"
  if [ -n "$cl" ]; then
    row "claude CLI" ok "$("$cl" --version 2>/dev/null | head -1)"
    if "$cl" auth status --json 2>/dev/null | grep -q '"loggedIn": *true'; then
      row "claude login" ok "logged in"
    else
      row "claude login" MISSING "not logged in" "run \`claude\` once and sign in"
    fi
  else
    row "claude CLI" MISSING "not found" "curl -fsSL https://claude.ai/install.sh | bash"
    row "claude login" MISSING "no CLI" "install Claude Code first"
  fi
  if [ -x "$VENV/bin/python" ]; then row ".venv" ok "$("$VENV/bin/python" -V 2>&1)"
  else row ".venv" optional "not created yet" "./bootstrap.sh"; fi
  if ls "$HOME/Library/Caches/ms-playwright" 2>/dev/null | grep -q '^chromium'; then
    row "Chromium (Playwright)" ok "installed"
  elif [ -d "/Applications/Google Chrome.app" ]; then
    row "Chromium (Playwright)" ok "Google Chrome app"
  else
    row "Chromium (Playwright)" optional "not installed" ".venv/bin/python -m playwright install chromium"
  fi
  if command -v ffmpeg >/dev/null 2>&1; then row "ffmpeg" ok "found"
  else row "ffmpeg" optional "not found (voice notes, Instagram reels)" "brew install ffmpeg"; fi
  if command -v gh >/dev/null 2>&1; then row "gh" ok "found"
  else row "gh" optional "not found (deploy, GitHub issues)" "brew install gh"; fi
  if command -v node >/dev/null 2>&1; then row "node" ok "$(node --version)"
  else row "node" optional "not found (only for the brightspace-mcp-server engine)" "brew install node"; fi
  if [ -d /Library/Audio/Plug-Ins/HAL/BlackHole2ch.driver ]; then row "BlackHole 2ch" ok "installed"
  else row "BlackHole 2ch" optional "not installed (FaceTime calls)" "brew install blackhole-2ch blackhole-16ch"; fi
  if command -v whisper-server >/dev/null 2>&1; then row "whisper-cpp" ok "found"
  else row "whisper-cpp" optional "not found (calls, voice notes)" "brew install whisper-cpp"; fi
  if command -v SwitchAudioSource >/dev/null 2>&1; then row "switchaudio-osx" ok "found"
  else row "switchaudio-osx" optional "not found (calls)" "brew install switchaudio-osx"; fi
  if xcrun --find swiftc >/dev/null 2>&1; then row "swiftc" ok "Xcode command line tools"
  else row "swiftc" optional "not found (FaceTime ears helper)" "xcode-select --install"; fi
  case "$REPO/" in
    "$HOME/Donna/"*|"$HOME/donna/"*)
      row "repo location" MISSING "$REPO is inside ~/Donna (the workspace root)" "clone elsewhere, e.g. ~/src/Donna" ;;
    *) row "repo location" ok "$REPO" ;;
  esac
}

print_table() {
  local r name st detail fix
  printf '\n%-24s %-9s %s\n' "CHECK" "STATUS" "DETAIL"
  for r in "${ROWS[@]}"; do
    IFS='|' read -r name st detail fix <<<"$r"
    printf '%-24s %-9s %s\n' "$name" "$st" "$detail"
    if [ "$st" != "ok" ] && [ -n "$fix" ]; then printf '%-24s %-9s -> %s\n' "" "" "$fix"; fi
  done
  printf '\n'
}

run_checks
if [ "$CHECK" = 1 ]; then
  print_table
  if [ "$REQUIRED_MISSING" -gt 0 ]; then
    say "$REQUIRED_MISSING required dependency check(s) failed."
    exit 1
  fi
  say "All required dependencies are present."
  exit 0
fi

if [ "$DRY" = 1 ]; then
  print_table
  say "DRY RUN: nothing will be installed or written."
  DPY="$VENV/bin/python"; [ -x "$DPY" ] || DPY="$(find_python)"
  [ -n "$DPY" ] || die "no python $PY_MIN_MAJOR.$PY_MIN_MINOR+ to run the wizard with"
  if [ -n "$ANSWERS" ]; then
    (cd "$REPO" && "$DPY" -m donna onboard --dry-run --non-interactive --from "$ANSWERS") || die "onboarding dry run failed"
  elif [ -t 0 ]; then
    (cd "$REPO" && "$DPY" -m donna onboard --dry-run) || die "onboarding dry run failed"
  else
    say "no terminal and no --answers FILE: skipping the wizard"
  fi
  exit 0
fi

# ------------------------------------------------------------ install
say "Donna bootstrap in $REPO"
case "$REPO/" in
  "$HOME/Donna/"*|"$HOME/donna/"*)
    die "the repo is inside ~/Donna, which is Donna's workspace root. Clone it elsewhere (e.g. ~/src/Donna)." ;;
esac
[ "$(uname -s)" = "Darwin" ] || warn "not macOS: iMessage, FaceTime, Find My and launchd won't work (docs/MACOS.md)."

if ! command -v brew >/dev/null 2>&1 && [ "$(uname -s)" = "Darwin" ]; then
  if ask "Homebrew is missing. Install it now (from brew.sh)?"; then
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" \
      || die "Homebrew install failed"
    [ -x /opt/homebrew/bin/brew ] && eval "$(/opt/homebrew/bin/brew shellenv)"
  else
    warn "continuing without Homebrew; install missing tools yourself"
  fi
fi
brew_install() {  # brew_install formula "why"
  command -v brew >/dev/null 2>&1 || return 1
  ask "Install $1 with Homebrew ($2)?" && brew install "$1"
}

PY="$(find_python)"
if [ -z "$PY" ]; then
  brew_install python@3.12 "Donna needs python $PY_MIN_MAJOR.$PY_MIN_MINOR+" || die "python $PY_MIN_MAJOR.$PY_MIN_MINOR+ is required"
  PY="$(find_python)" || die "python $PY_MIN_MAJOR.$PY_MIN_MINOR+ still not found"
fi
command -v git >/dev/null 2>&1 || { xcode-select --install 2>/dev/null; die "git is required (installing the Xcode command line tools; re-run when done)"; }

CLAUDE="$(find_claude)"
if [ -z "$CLAUDE" ]; then
  if ask "Claude Code (the 'claude' CLI) is missing. Install it now?"; then
    curl -fsSL https://claude.ai/install.sh | bash || warn "Claude Code install failed"
    CLAUDE="$(find_claude)"
  fi
fi
if [ -n "$CLAUDE" ]; then
  if ! "$CLAUDE" auth status --json 2>/dev/null | grep -q '"loggedIn": *true'; then
    warn "Claude Code is not logged in. Run \`$CLAUDE\` once in a terminal and sign in (Donna uses that login)."
  fi
else
  warn "no Claude Code CLI: Donna's brain can't run until it's installed (https://claude.ai/install.sh)"
fi

# The venv: re-created only if missing or on an old python.
if [ ! -x "$VENV/bin/python" ] || ! "$VENV/bin/python" -c "import sys; sys.exit(0 if sys.version_info >= ($PY_MIN_MAJOR, $PY_MIN_MINOR) else 1)" 2>/dev/null; then
  say "creating $VENV with $PY"
  rm -rf "$VENV"
  "$PY" -m venv "$VENV" || die "could not create the venv"
fi
say "installing python packages (requirements.txt) ..."
"$VENV/bin/python" -m pip install -q --upgrade pip >/dev/null 2>&1
"$VENV/bin/python" -m pip install -q -r "$REPO/requirements.txt" || die "pip install failed"

if ! ls "$HOME/Library/Caches/ms-playwright" 2>/dev/null | grep -q '^chromium'; then
  if ask "Install Playwright's Chromium (headless browser for AJAP, Brightspace, Instagram)?"; then
    "$VENV/bin/python" -m playwright install chromium || warn "playwright install chromium failed"
  fi
fi

# Optional extras for FaceTime calls.
if [ "$(uname -s)" = "Darwin" ]; then
  [ -d /Library/Audio/Plug-Ins/HAL/BlackHole2ch.driver ] || \
    brew_install blackhole-2ch "optional: FaceTime calls (docs/CALLS.md)" || true
  [ -d /Library/Audio/Plug-Ins/HAL/BlackHole16ch.driver ] || \
    brew_install blackhole-16ch "optional: FaceTime calls (Donna's voice)" || true
  xcrun --find swiftc >/dev/null 2>&1 || say "note: no swiftc; the FaceTime ears helper needs \`xcode-select --install\` (optional)"
  command -v ffmpeg >/dev/null 2>&1 || brew_install ffmpeg "optional: voice notes, Instagram reels" || true
fi

# Data folders and .env (never overwritten).
DATA="${DONNA_DATA_DIR:-$REPO/data/donna}"
mkdir -p "$DATA/logs" "$DATA/secrets" "$REPO/data" "$HOME/Donna"
chmod 700 "$DATA/secrets"
if [ ! -f "$REPO/.env" ]; then
  cp "$REPO/.env.example" "$REPO/.env" && chmod 600 "$REPO/.env" && say "created .env from .env.example"
fi
chmod 600 "$REPO/.env"     # it holds API keys

# Onboarding.
if [ "$ONBOARD" = 1 ]; then
  if [ -n "$ANSWERS" ]; then
    (cd "$REPO" && "$VENV/bin/python" -m donna onboard --non-interactive --from "$ANSWERS") || die "onboarding failed"
  elif [ -t 0 ] && [ "$YES" = 0 ]; then
    (cd "$REPO" && "$VENV/bin/python" -m donna onboard) || warn "onboarding did not finish; re-run: .venv/bin/python -m donna onboard"
  else
    say "skipping interactive onboarding (no terminal or --yes): run .venv/bin/python -m donna onboard"
  fi
fi

# Donna's Claude Code workflow pieces (ship gate skill + its two judges).
if [ ! -e "$HOME/.claude/skills/ship-gate/SKILL.md" ] && \
   ask "Install Donna's Claude Code skill and agents (ship-gate, qa-tester, ship-reviewer) into ~/.claude?"; then
  mkdir -p "$HOME/.claude/skills" "$HOME/.claude/agents"
  cp -Rn "$REPO/claude/skills/ship-gate" "$HOME/.claude/skills/" 2>/dev/null || true
  cp -n "$REPO"/claude/agents/*.md "$HOME/.claude/agents/" 2>/dev/null || true
  say "installed ship-gate, qa-tester and ship-reviewer into ~/.claude"
fi

(cd "$REPO" && "$VENV/bin/python" -m donna doctor) || warn "doctor found problems (above)"

# Launch agents.
if [ "$LAUNCHD" = 1 ] && [ "$(uname -s)" = "Darwin" ]; then
  if [ -f "$DATA/people.json" ] && ask "Install Donna's launch agents now (start at login: daemon, proactive loop, task watcher)?"; then
    (cd "$REPO" && "$VENV/bin/python" -m donna agents install) || warn "agents install failed"
  else
    say "launch agents not installed; later: .venv/bin/python -m donna agents install"
  fi
fi
say "done."
