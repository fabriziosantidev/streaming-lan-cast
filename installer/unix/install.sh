#!/usr/bin/env bash
# Streaming LAN Cast: Linux + macOS installer (per-user, no sudo).
#
# Installs the local helper into an isolated Python venv and autostarts it:
#   - Linux: a systemd --user service
#   - macOS: a launchd LaunchAgent
# The helper is a loopback control server the browser extension talks to; pair
# them with the token printed at the end.
#
# Usage:  ./install.sh        (run as your normal user, never with sudo)

set -euo pipefail

APP_NAME="Streaming LAN Cast"
SERVICE="streaming-lan-cast"
LABEL="com.fabriziosantidev.streaming-lan-cast"   # launchd job label (macOS)
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/streaming-lan-cast"
TOKEN_FILE="$HOME/.streaming-lan-cast/token"
VENV="$DATA_DIR/venv"
HELPER_DST="$DATA_DIR/streaming-lan-cast-helper.py"

OS="$(uname -s)"   # Linux or Darwin
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"   # Linux
UNIT_FILE="$UNIT_DIR/${SERVICE}.service"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"          # macOS

# Resolve our own location when run from a file, so sibling dirs hold. `readlink -f`
# is GNU-only (missing on macOS), so use cd + `pwd -P` instead. When piped
# (curl ... | bash) BASH_SOURCE is empty, so leave the paths blank and let the
# download branches take over.
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  HELPER_SRC="$SCRIPT_DIR/../../helper/streaming-lan-cast-helper.py"
else
  SCRIPT_DIR=""
  HELPER_SRC=""   # piped install, forces the fetch (download) branches
fi

# Plain output, with color only on a real terminal.
if [ -t 1 ]; then BOLD=$'\e[1m'; DIM=$'\e[2m'; GRN=$'\e[32m'; YEL=$'\e[33m'; RED=$'\e[31m'; RST=$'\e[0m'
else BOLD=""; DIM=""; GRN=""; YEL=""; RED=""; RST=""; fi
say()  { printf '%s\n' "$*"; }
step() { printf '%s\n' "${BOLD}$*${RST}"; }
warn() { printf '%s\n' "${YEL}! $*${RST}" >&2; }
die()  { printf '%s\n' "${RED}error: $*${RST}" >&2; exit 1; }

# Yes/no prompt (default yes) that works even under `curl ... | bash`: stdin is the piped
# script there, so read the user's terminal via /dev/tty. The /dev/tty node can be
# "readable" yet fail to open (ENXIO) when there's no controlling terminal, so probe it
# quietly first and bail to "no" when non-interactive.
ask_yn() {
  local ans
  { : < /dev/tty; } 2>/dev/null || return 1
  printf '%s [Y/n] ' "$1" > /dev/tty 2>/dev/null
  read -r ans < /dev/tty 2>/dev/null || return 1
  case "$ans" in [nN]*) return 1 ;; *) return 0 ;; esac
}

# Where to fetch files when running WITHOUT a local checkout (i.e. `curl ... | bash`): the latest
# release named in the project's version file (see release_files below), or main when it names none.
# Override via SLC_REPO_RAW=... to install from a fork or from another ref.
REPO_RAW="${SLC_REPO_RAW:-https://raw.githubusercontent.com/fabriziosantidev/streaming-lan-cast/main}"
VERSION_URL="${SLC_VERSION_URL:-https://fabriziosantidev.github.io/streaming-lan-cast/version.json}"
HELPER_SHA=""
HELPER_URL="${SLC_HELPER_URL:-$REPO_RAW/helper/streaming-lan-cast-helper.py}"
UNINSTALL_URL="${SLC_UNINSTALL_URL:-$REPO_RAW/installer/unix/uninstall.sh}"

# Download URL $1 to file $2 over HTTPS (curl or wget). Atomic: writes a temp file and
# only moves it into place on success, so a failed transfer never leaves a partial/0-byte
# target (wget -O truncates up front). Nonzero if neither tool is present or it fails.
fetch() {
  local url="$1" dst="$2" tmp="$2.part.$$"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 --connect-timeout 30 "$url" -o "$tmp" || { rm -f "$tmp"; return 1; }
  elif command -v wget >/dev/null 2>&1; then
    wget -q --timeout=30 --tries=3 -O "$tmp" "$url" || { rm -f "$tmp"; return 1; }
  else
    return 1
  fi
  mv -f "$tmp" "$dst"
}

sha256_of() { "$PY" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1"; }

# Point HELPER_URL and UNINSTALL_URL at the latest release instead of main. The version file's
# "update" block gives the release version, the helper's url under that version's tag, and the
# helper's SHA-256; they are used only when that version equals the file's "helper" field. The
# downloaded helper must then match that SHA-256 (the installer does not check the block's
# signature). When the file can't be read or names no usable release, the urls stay on main and the
# download is not checked. Setting SLC_REPO_RAW or SLC_HELPER_URL skips this step. A fork points
# SLC_VERSION_URL at its own version file.
release_files() {
  [ -z "${SLC_REPO_RAW:-}" ] && [ -z "${SLC_HELPER_URL:-}" ] || return 0
  local vj="$DATA_DIR/version.json.$$" out
  if ! fetch "$VERSION_URL" "$vj"; then
    warn "  could not read the project's version file; installing the helper from main"
    return 0
  fi
  out="$("$PY" - "$vj" <<'PYEOF' 2>/dev/null
import json, re, sys
try:
    d = json.load(open(sys.argv[1]))
    u = d.get("update") or {}
    f = (u.get("files") or {}).get("python") or {}
    url, sha, ver = f.get("url", ""), f.get("sha256", ""), u.get("version", "")
except Exception:
    sys.exit(0)
m = re.fullmatch(r"(https://raw\.githubusercontent\.com/[\w.-]+/[\w.-]+/v%s/)helper/streaming-lan-cast-helper\.py" % re.escape(str(ver)), str(url))
if ver and ver == d.get("helper") and m and re.fullmatch(r"[0-9a-f]{64}", str(sha)):
    print(url, sha, m.group(1))
PYEOF
)" || out=""
  rm -f "$vj"
  if [ -z "$out" ]; then
    warn "  the version file names no release to install from; installing the helper from main"
    return 0
  fi
  set -- $out
  HELPER_URL="$1"; HELPER_SHA="$2"
  UNINSTALL_URL="${SLC_UNINSTALL_URL:-$3installer/unix/uninstall.sh}"
}

# Bootstrap pip into a venv created without it (systems lacking ensurepip, e.g.
# Debian/Ubuntu without python3-venv) using the official get-pip.py. Keeps it sudo-free.
bootstrap_pip() {
  local venv="$1" getpip="$DATA_DIR/get-pip.py"
  local hint="Or install your distro's python venv package and retry (Debian/Ubuntu: python3-venv; Fedora/Arch/macOS: ships with python)."
  fetch "https://bootstrap.pypa.io/get-pip.py" "$getpip" \
    || die "could not download get-pip.py (network/proxy/TLS, or no curl/wget?). $hint"
  "$venv/bin/python" "$getpip" --quiet \
    || { rm -f "$getpip"; die "get-pip.py failed to install pip. $hint"; }
  rm -f "$getpip"
}

if [ "$(id -u)" = "0" ]; then
  die "do not run as root: this is a per-user install. Run it as yourself."
fi

say "${BOLD}$APP_NAME installer${RST}"
say ""

# --- prerequisites -----------------------------------------------------------
case "$OS" in
  Linux|Darwin) ;;
  *) die "unsupported OS '$OS'. This installer is for Linux and macOS; on Windows use the Inno Setup installer." ;;
esac

# streamlink needs Python 3.10+, so pick the interpreter here and reuse it for every call below.
# Searching by name matters: macOS ships its own python3 that is too old and sits ahead of a newer
# one on PATH, so the plain name can keep resolving to the old one no matter what else is installed.
py_ok()  { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; }
py_ver() { "$1" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null; }

py_candidates="python3 python3.14 python3.13 python3.12 python3.11 python3.10"
if command -v brew >/dev/null 2>&1; then
  brew_prefix="$(brew --prefix 2>/dev/null || true)"
  [ -n "$brew_prefix" ] && py_candidates="$py_candidates $brew_prefix/bin/python3"
fi
py_candidates="$py_candidates /opt/homebrew/bin/python3 /usr/local/bin/python3"

PY=""
for cand in $py_candidates; do
  if py_ok "$cand"; then PY="$cand"; break; fi
done

if [ -z "$PY" ]; then
  # Name the version that is actually there: "install Python" reads as nonsense to someone who
  # just did, when the problem is which one the name resolves to.
  on_path="$(command -v python3 >/dev/null 2>&1 && py_ver python3 || true)"
  [ -n "$on_path" ] && warn "python3 on your PATH is $on_path, but 3.10 or newer is required."
  if [ "$OS" = "Darwin" ]; then
    if [ -n "$on_path" ] && command -v brew >/dev/null 2>&1; then
      say "  A newer Python is installed under Homebrew but is not what 'python3' runs."
      say "  Put it first for this shell, then re-run:"
      say "    ${BOLD}eval \"\$(brew shellenv)\"${RST}"
      die "no Python 3.10+ found (searched: $py_candidates)."
    fi
    if [ -z "$on_path" ] && ask_yn "python3 not found. Install Apple's Command Line Tools now (they include Python)?"; then
      xcode-select --install 2>/dev/null || true
      say ""
      warn "A Command Line Tools installer opened in a separate window."
      say "Finish it, then re-run this installer."
      say "(Its Python may be older than 3.10; if so, install a newer one with: brew install python.)"
      exit 1
    fi
    die "Python 3.10+ is required (streamlink needs it). Install it with 'brew install python', then re-run."
  fi
  die "Python 3.10+ is required (streamlink needs it). Install it (Debian/Ubuntu: python3 python3-venv; Fedora: python3; Arch: python), then re-run."
fi
say "  ${DIM}python $(py_ver "$PY") ($PY)${RST}"

# The venv module itself must be importable; pip is handled later (with a get-pip.py
# fallback when ensurepip is missing, so no sudo is required).
"$PY" -c "import venv" 2>/dev/null || \
  die "the 'venv' module is missing. Install your distro's python venv package (Debian/Ubuntu: python3-venv; Fedora/Arch/macOS: ships with python)."

if [ "$OS" = "Linux" ]; then
  command -v systemctl >/dev/null 2>&1 || die "systemctl not found: the Linux installer needs a systemd user session for autostart."
  systemctl --user show-environment >/dev/null 2>&1 || \
    die "no systemd user session. Log in to a normal graphical/SSH session (not a bare root shell) and retry."
else
  command -v launchctl >/dev/null 2>&1 || die "launchctl not found: this does not look like macOS."
fi

# ffmpeg and yt-dlp (for high-res VOD) are set up in the Python-environment step below,
# alongside the venv, where the helper looks for them.

# --- venv + streamlink -------------------------------------------------------
step "[1/4] Python environment"
mkdir -p "$DATA_DIR"
pyver() { "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true; }
sys_pyver="$(pyver "$PY")"
venv_pyver=""
[ -x "$VENV/bin/python" ] && venv_pyver="$(pyver "$VENV/bin/python")"
if [ -n "$venv_pyver" ] && [ "$venv_pyver" = "$sys_pyver" ]; then
  say "  reusing existing venv"
  "$VENV/bin/python" -m pip --version >/dev/null 2>&1 || bootstrap_pip "$VENV"
else
  # Absent, or stale after a Python minor-version upgrade (the old venv points at a
  # removed interpreter): rebuild from scratch and drop the orphaned tree.
  [ -e "$VENV" ] && rm -rf "$VENV"
  if "$PY" -c "import ensurepip" 2>/dev/null; then
    say "  creating venv at $VENV"
    "$PY" -m venv "$VENV"
  else
    say "  creating venv at $VENV (bootstrapping pip without ensurepip)"
    "$PY" -m venv --without-pip "$VENV"
    bootstrap_pip "$VENV"
  fi
fi
say "  installing streamlink + pychromecast (this downloads a few MB)"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
# streamlink resolves the stream; pychromecast drives Google Cast / Android TV targets.
# Canonical runtime list lives in requirements.txt; keep this in sync (installed inline so the
# curl | bash one-liner needs no checkout).
"$VENV/bin/python" -m pip install --quiet --upgrade streamlink pychromecast curl_cffi
# yt-dlp resolves high-res YouTube VODs (streamlink caps them at 360p). It is invoked as a tool, not
# imported, so it stays out of requirements.txt; its venv console script sits next to the venv python,
# where the helper looks for it. YouTube refuses the urls an out-of-date yt-dlp resolves, so the
# helper upgrades this copy itself once a week; this install is only the starting point.
"$VENV/bin/python" -m pip install --quiet --upgrade yt-dlp
say "  ${DIM}$("$VENV/bin/python" -m streamlink --version 2>/dev/null || echo streamlink)${RST}"

# ffmpeg remuxes a high-res YouTube VOD (separate audio + video) into a castable HLS. Bundle a build
# in the data dir (no sudo), where the helper finds it next to itself. A system ffmpeg already on PATH
# is used as-is; a bundled one older than FFMPEG_MIN is replaced. Each download has to run once before
# it is installed; if it doesn't start, the loop tries the next url. The first Linux build needs
# glibc 2.28; the second is fully static, an older ffmpeg, and the only one for a system without that
# glibc. With no ffmpeg installed at the end, the hint below says how to get one.
FFMPEG_DST="$DATA_DIR/ffmpeg"
FFMPEG_MIN=9
FFMPEG_MAC_SHA="9962f7b3c01af9ac89673c91df9ef998343a280ac0857c295e2d2a301820598a"
glibc_minor="$(getconf GNU_LIBC_VERSION 2>/dev/null | sed -n 's/^glibc 2\.\([0-9][0-9]*\).*/\1/p' || true)"
[ "$OS" = "Linux" ] && [ "${glibc_minor:-0}" -lt 28 ] && FFMPEG_MIN=7
ff_major() { "$1" -version 2>/dev/null | sed -n '1s/^ffmpeg version n\{0,1\}\([0-9][0-9]*\)\..*/\1/p'; }
ff_have=""
[ -x "$FFMPEG_DST" ] && ff_have="$(ff_major "$FFMPEG_DST" || true)"
if { [ -x "$FFMPEG_DST" ] && [ "${ff_have:-0}" -lt "$FFMPEG_MIN" ]; } \
   || { [ ! -x "$FFMPEG_DST" ] && ! command -v ffmpeg >/dev/null 2>&1; }; then
  ff_btbn="https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-n9.1-latest"
  ff_jvs="https://johnvansickle.com/ffmpeg/releases/ffmpeg-release"
  case "$OS/$(uname -m)" in
    Linux/x86_64|Linux/amd64)   ff_urls="$ff_btbn-linux64-lgpl-9.1.tar.xz $ff_jvs-amd64-static.tar.xz" ;;
    Linux/aarch64|Linux/arm64)  ff_urls="$ff_btbn-linuxarm64-lgpl-9.1.tar.xz $ff_jvs-arm64-static.tar.xz" ;;
    Darwin/*)                   ff_urls="https://evermeet.cx/ffmpeg/ffmpeg-9.1.zip" ;;
    *)                          ff_urls="" ;;
  esac
  [ "$FFMPEG_MIN" -lt 9 ] && ff_urls="${ff_urls#* }"
  [ -n "$ff_urls" ] && say "  downloading a bundled ffmpeg for high-res VOD (~30-60 MB)"
  for ff_url in $ff_urls; do
    ff_tmp="$(mktemp -d)"
    case "$ff_url" in
      *.tar.xz) fetch "$ff_url" "$ff_tmp/ff.tar.xz" && ( cd "$ff_tmp" && tar xf ff.tar.xz ) 2>/dev/null || true ;;
      *)        fetch "$ff_url" "$ff_tmp/ff.zip" && [ "$(sha256_of "$ff_tmp/ff.zip")" = "$FFMPEG_MAC_SHA" ] \
                  && ( cd "$ff_tmp" && unzip -q ff.zip ) 2>/dev/null || true ;;
    esac
    ff_bin="$(find "$ff_tmp" -type f -name ffmpeg 2>/dev/null | head -1)"
    ff_ok=""
    if [ -n "$ff_bin" ] && chmod 0755 "$ff_bin" && "$ff_bin" -version >/dev/null 2>&1; then
      install -m 0755 "$ff_bin" "$FFMPEG_DST.new" && mv -f "$FFMPEG_DST.new" "$FFMPEG_DST" && ff_ok=1
    fi
    rm -rf "$ff_tmp"
    [ -n "$ff_ok" ] && break
  done
  if [ -x "$FFMPEG_DST" ]; then
    say "  bundled ffmpeg -> $FFMPEG_DST"
  else
    warn "could not bundle ffmpeg; high-res VOD needs it. Install one and the helper will use it:"
    if [ "$OS" = "Darwin" ]; then warn "  brew install ffmpeg"
    else warn "  Debian/Ubuntu: sudo apt install ffmpeg | Fedora: sudo dnf install ffmpeg | Arch: sudo pacman -S ffmpeg"; fi
  fi
fi

# --- helper ------------------------------------------------------------------
step "[2/4] Helper"
if [ -f "$HELPER_SRC" ]; then
  install -m 0644 "$HELPER_SRC" "$HELPER_DST"           # local checkout
  say "  installed $HELPER_DST"
else
  say "  downloading helper"                              # curl|bash install (no checkout)
  release_files
  fetch "$HELPER_URL" "$HELPER_DST.new" || die "could not download the helper from $HELPER_URL"
  if [ -n "$HELPER_SHA" ]; then
    got="$(sha256_of "$HELPER_DST.new")" || got=""
    [ "$got" = "$HELPER_SHA" ] || { rm -f "$HELPER_DST.new"; die "the downloaded helper does not match the release's SHA-256 and was discarded; any helper already installed is unchanged. Try again later."; }
  fi
  mv -f "$HELPER_DST.new" "$HELPER_DST"
  chmod 0644 "$HELPER_DST"
  say "  installed $HELPER_DST"
fi
# Drop a self-contained uninstaller into the data dir so the install can be removed
# later WITHOUT the repo (e.g. after a curl|bash install). It detects the OS itself.
UNINSTALL_DST="$DATA_DIR/uninstall.sh"
if [ -f "$SCRIPT_DIR/uninstall.sh" ]; then
  install -m 0755 "$SCRIPT_DIR/uninstall.sh" "$UNINSTALL_DST"
elif fetch "$UNINSTALL_URL" "$UNINSTALL_DST"; then
  chmod 0755 "$UNINSTALL_DST"
else
  UNINSTALL_DST=""   # couldn't place one; fall back to documenting the manual steps
  warn "could not install the uninstaller; see the manual steps in the final message."
fi

# --- autostart ---------------------------------------------------------------
if [ "$OS" = "Darwin" ]; then
  step "[3/4] Autostart (launchd LaunchAgent)"
  mkdir -p "$(dirname "$PLIST")"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VENV/bin/python</string>
    <string>$HELPER_DST</string>
    <string>--serve</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key>
  <dict><key>SuccessfulExit</key><false/></dict>
</dict>
</plist>
EOF
  say "  wrote $PLIST"
  launchctl unload "$PLIST" 2>/dev/null || true          # idempotent: ignore "not loaded"
  if launchctl load -w "$PLIST" 2>/dev/null; then
    say "  LaunchAgent loaded and started"
  else
    warn "could not load the LaunchAgent automatically. Run: launchctl load -w \"$PLIST\""
  fi
else
  step "[3/4] Autostart (systemd user service)"
  mkdir -p "$UNIT_DIR"
  # Generated with absolute paths so it works regardless of where this repo lives.
  cat > "$UNIT_FILE" <<EOF
[Unit]
Description=$APP_NAME helper (local control server for the browser extension)

[Service]
Type=simple
ExecStart="$VENV/bin/python" "$HELPER_DST" --serve
# Signal only the main --serve process on stop/restart, leaving a detached cast
# proxy running so the documented "restart after update" doesn't cut the TV; the
# helper detects the survivor via its pidfile and recovers instead of relaunching.
KillMode=process
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
  say "  wrote $UNIT_FILE"
  systemctl --user daemon-reload || warn "daemon-reload returned nonzero; continuing"
  # Enable for autostart, then restart so re-running the installer picks up an updated helper (a plain
  # start is a no-op when the service is already running). KillMode=process leaves any in-flight cast
  # proxy alive, so restarting the control server here won't cut a cast that's playing.
  if systemctl --user enable "${SERVICE}.service" 2>/dev/null && systemctl --user restart "${SERVICE}.service"; then
    say "  service enabled and (re)started"
  else
    warn "could not start the service automatically (no active user session bus, or it failed to launch)."
    warn "  after logging into your desktop session, run: systemctl --user enable --now ${SERVICE}.service"
    warn "  for headless/SSH autostart, also run:          loginctl enable-linger \"$USER\""
  fi
fi

# --- token -------------------------------------------------------------------
step "[4/4] Pairing token"
token=""
for _ in $(seq 1 30); do
  if [ -s "$TOKEN_FILE" ]; then token="$(tr -d '[:space:]' < "$TOKEN_FILE")"; fi
  [ -n "$token" ] && break
  sleep 0.3
done

# Is the helper actually running? `launchctl list LABEL` exits 0 whenever the job is
# merely loaded (it always is, right after `load -w`), even if the helper crashed and
# launchd is throttling its respawn. The dict only has a "PID" key while the process is
# alive, so key off that to match the Linux is-active semantics. Poll briefly to settle.
running=1
if [ "$OS" = "Darwin" ]; then
  running=0
  for _ in 1 2 3 4 5; do
    if launchctl list "$LABEL" 2>/dev/null | grep -q '"PID"'; then running=1; break; fi
    sleep 0.3
  done
else
  systemctl --user is-active --quiet "${SERVICE}.service" || running=0
fi

say ""
if [ "$running" = 1 ]; then
  say "${GRN}${BOLD}Installation complete. The helper is running and starts automatically at login.${RST}"
elif [ "$OS" = "Darwin" ]; then
  warn "the helper did not stay running. Check it with:  launchctl list | grep ${SERVICE}"
else
  warn "the service did not stay active. Check it with:  systemctl --user status ${SERVICE}.service"
fi
say ""

if [ -n "$token" ]; then
  line="$(printf '%*s' 52 '' | tr ' ' '-')"
  say "  Paste this token into the extension (Options):"
  say "  +$line+"
  printf '  | %-50s |\n' "$token"
  say "  +$line+"
  # Deliberately NOT auto-copied to the clipboard: clipboard-history managers
  # persist entries to disk, which would leak this long-lived secret.
else
  warn "could not read the token yet. It will appear at: $TOKEN_FILE"
fi
say ""

say "${DIM}Manage it with:${RST}"
if [ "$OS" = "Darwin" ]; then
  say "  launchctl list | grep ${SERVICE}                         # is it running?"
  say "  launchctl unload \"$PLIST\" && launchctl load -w \"$PLIST\"   # restart after an update"
  say "  launchctl unload \"$PLIST\"                               # stop + remove autostart"
else
  say "  systemctl --user status  ${SERVICE}.service     # is it running?"
  say "  systemctl --user restart ${SERVICE}.service     # after an update"
  say "  systemctl --user disable --now ${SERVICE}.service   # stop + remove autostart"
fi
if [ -n "$UNINSTALL_DST" ]; then
  say "  ${UNINSTALL_DST}   # full uninstall (service + venv + token)"
fi
