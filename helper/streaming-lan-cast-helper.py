#!/usr/bin/env python3
"""
streaming-lan-cast-helper.py

Grab a live stream that streamlink supports and play it on a renderer on the
local network (a smart TV, an AV receiver, a media player). Two delivery paths,
picked per device:

DLNA/UPnP push (--proxy): serve the stream as live MPEG-TS from OUR OWN HTTP
server and push it to a UPnP AVTransport renderer (SetAVTransportURI + Play), so
the TV sees a true LIVE, non-seekable stream:
  - no Content-Length, no Range/seek support  -> the TV won't show a recorded-video
    scrub bar that strands you behind live
  - contentFeatures.dlna.org: DLNA.ORG_OP=00   -> advertised live on the HTTP
    response itself (the renderer reads this; the DIDL flags are often ignored)
  - each TV (re)connect launches a FRESH streamlink at the live edge -> pause &
    reconnect resyncs to live automatically

Google Cast (--cast, Chromecast / Android TV): an authenticating HLS reverse-proxy
serves the source to a branded Cast receiver, whose native player handles playback,
driven over the Cast protocol via pychromecast.

The control server (--serve) is what the browser extension talks to: it discovers
both kinds of renderer and launches the matching path per cast.

Usage:
  python streaming-lan-cast-helper.py <stream-url> --proxy            # push to a DLNA renderer
  python streaming-lan-cast-helper.py <stream-url> --proxy --low-latency
  python streaming-lan-cast-helper.py <stream-url> --proxy --quality 720p60
  python streaming-lan-cast-helper.py <stream-url> --cast --tv <ip>   # send to a Google Cast device
  python streaming-lan-cast-helper.py --serve        # control server for the extension
  python streaming-lan-cast-helper.py --stop
"""

# Table of contents (top-level sections, in file order):
#   1. Process spawning and shared helpers
#   2. PID management and proxy liveness
#   3. Cast-state persistence
#   4. Per-install auth token
#   5. DLNA discovery and device description
#   6. Device cache, stream metadata and sanitising
#   7. UPnP AVTransport SOAP and DIDL control
#   8. Live MPEG-TS HTTP server (DLNA push)
#   9. Google Cast (Chromecast / Android TV)
#  10. Control server for the browser extension
#  11. Entry point and argument dispatch (main)

import argparse
import getpass
import gzip
import hashlib
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import atexit
import base64
import errno as errno_mod
import datetime
import shutil
import urllib.parse
import urllib.request
from collections import OrderedDict

HELPER_VERSION = "0.6.4"  # reported to the extension via /ping; for a release bump this and the .iss
                           # (the extension version is independent now; see version.json / checkHelperVersion)
# Canonical "latest published helper" manifest, checked in the background so /ping can tell the
# extension when a newer helper is out and the minimum extension that helper needs (docs/version.json).
VERSION_URL = "https://fabriziosantidev.github.io/streaming-lan-cast/version.json"
_UPDATE = {"latest": "", "min_ext": "",   # last successful check; stays empty until/unless one succeeds
           "block": None,                # the published update block, kept only when its signature verifies
           "updated": None,              # {"from", "to"} after this helper updated itself, for the popup
           "failed": ""}                 # a version this helper tried to install and could not
DEFAULT_URL = ""           # the extension passes the stream URL per cast
DEFAULT_TV = ""            # the extension passes the chosen renderer's IP per cast
DMR_PORT = 9197
AVT = "urn:schemas-upnp-org:service:AVTransport:1"
RCS = "urn:schemas-upnp-org:service:RenderingControl:1"
PIDFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy.pid")
STATEFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-state.json")  # survives --serve restarts
PROXY_LOG = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-cast.log")  # last cast proxy's output (debug)
PROXY_ERR_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-error.json")  # proxy->control: source expired (410/403)
PROXY_CTL_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-ctl.json")    # control->proxy: switch the cast between live and the recording
PROXY_NOLIVE_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-nolive")         # proxy->control: this cast has no live edge to return to
PROXY_SEEK_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-seekable")         # proxy->control: this cast carries its own timeline, so it can be moved through
PROXY_PLAINRX_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-plainrx")       # proxy->control: this cast plays on Google's default receiver
PROXY_ANS_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-ans.json")    # proxy->control: its answer to a quality request
PROXY_KEEP_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-keep")             # control->proxy: the pid of a proxy whose cast the next one carries on
PROXY_NOW_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-now.json")          # proxy->control: what the device is playing and where, for the popup's player controls
PROXY_DO_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-do")                 # control->proxy: the popup's player commands, one file for each kind
PROXY_LINK_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-link.json")      # proxy->control: the TV takes less than this quality needs
# The live stream this cast is replaying and where from. Held here because the playlist is served on
# one thread and re-anchored on another, and both have to agree on which moment the cast starts at.
_REPLAY = {"anchor": None, "t0": 0.0, "window": 43200.0,
           "live": 0, "at": 0.0, "text": "",
           # a growing recording served as one open window: its media playlist url, the open
           # listing last built from it, when, and the span it covered then
           "rec": "", "rec_text": "", "rec_at": 0.0, "rec_dur": 0.0,
           # the window stitched to the live edge: the recording up to its edge when the cast
           # started (base), then every live segment seen since, kept by sequence number (tail);
           # tail_seq is the last sequence the source has listed
           "stitch": False, "base": None, "tail": None, "tail_seq": -1}
# When this proxy last finished handing the receiver a segment. Segments leaving the proxy are the
# one account of a load making progress that does not depend on the receiver's own reading of it.
_SEG_SERVED = {"at": 0.0}
# What the link to the TV carried, segment by segment: (when, bytes, seconds taken, seconds of media).
# Only segments the proxy already held in full are counted, so the source's own pace is out of it.
_LINK = {"samples": [], "lock": threading.Lock()}


def _link_sample(nbytes, secs, dur):
    if nbytes < 131072 or secs <= 0 or not dur or dur <= 0:
        return
    with _LINK["lock"]:
        _LINK["samples"].append((time.monotonic(), nbytes, secs, dur))
        del _LINK["samples"][:-16]


def _sock_unsent(sock):
    """Bytes handed to the kernel that the other end has not yet taken, or None where the system
    cannot say."""
    try:
        if sys.platform.startswith("linux"):
            import fcntl, termios, struct
            buf = fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b"\0" * 4)
            return struct.unpack("i", buf)[0]
        if sys.platform == "darwin":
            return sock.getsockopt(socket.SOL_SOCKET, 0x1024)      # SO_NWRITE
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _await_drain(sock, timeout=20.0):
    """Wait until the other end has taken everything written to sock, so the time measured is the
    time the bytes took to arrive and not the time the kernel took to accept them."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        left = _sock_unsent(sock)
        if not left:
            return
        time.sleep(0.02)
# The last report of the page's player the popup sent along with a ping (see _ping).
_PAGE_NOTE = {"last": ""}
TOKEN_DIR = os.path.join(os.path.expanduser("~"), ".streaming-lan-cast")
YTDLP_STAMP = os.path.join(TOKEN_DIR, "ytdlp-refreshed")   # touched each time _refresh_ytdlp runs
TOKEN_FILE = os.path.join(TOKEN_DIR, "token")   # per-install secret shared with the extension
PUSH_FILE = os.path.join(TOKEN_DIR, "push.json")   # the DLNA push under way: its pid and the renderer's control url
LOGFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast.log")   # caster diagnostics (pythonw has no console)
LOG_MAX = 50 * 1024 * 1024   # at this size the log rotates to LOGFILE.old (fresh log, never mixed with
                             # the old one); disk use stays bounded to ~2x this (current + one .old)
# Advertised on the HTTP response so the renderer treats it as a LIVE, non-seekable
# broadcast (OP=00 = no seek; sender-paced / sliding-window live flags).
DLNA_LIVE_CF = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=8D500000000000000000000000000000"
# For a recording: the sender waits while the renderer stops reading, so it can offer a pause.
DLNA_RECORDED_CF = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
MIME = "video/mpeg"
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0   # CREATE_NO_WINDOW on Windows; 0 (no-op) on macOS/Linux
FROZEN = getattr(sys, "frozen", False)    # True inside the PyInstaller bundle (single-exe build)

# --- Process spawning and shared helpers -------------------------------------
# On Linux, ask the kernel to kill our long-running children (ffmpeg/streamlink) if THIS process
# dies by any means, even SIGKILL or a crash, which run no Python cleanup. Without this an ffmpeg
# that writes to files (not a pipe) never notices the helper died and leaks as an orphan.
try:
    import ctypes
    _LIBC = ctypes.CDLL("libc.so.6", use_errno=True) if sys.platform.startswith("linux") else None
except Exception:
    _LIBC = None

def _set_pdeathsig():
    """preexec_fn: PR_SET_PDEATHSIG=SIGKILL so the child can't outlive us. Linux-only; elsewhere the
    atexit/finally cleanups (which DO run on SIGTERM/normal exit) are the backstop."""
    if _LIBC is not None:
        _LIBC.prctl(1, signal.SIGKILL, 0, 0, 0)   # 1 = PR_SET_PDEATHSIG

_PDEATHSIG = _set_pdeathsig if _LIBC is not None else None


def _streamlink_cmd(*args):
    """Command to run streamlink: this same program with a shim flag that dispatches to the
    streamlink CLI (handled at the top of main()). The shim keeps each replayed Cookie to the site
    it was captured on. A frozen .exe needs it in any case, since it has no `python -m streamlink`."""
    if FROZEN:
        return [sys.executable, "--__sl", *args]
    return [sys.executable, os.path.abspath(__file__), "--__sl", *args]


def _child_python():
    """Interpreter to spawn child python processes with. On Windows prefer
    pythonw.exe (no console); on macOS/Linux just use the current interpreter."""
    exe = sys.executable or "python3"
    if IS_WIN and exe.lower().endswith("python.exe"):
        w = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(w):
            return w
    return exe


RESTART_EXIT = 75   # nonzero, so launchd (KeepAlive) and systemd (Restart=on-failure) start a fresh helper


def _python_gone():
    """True when the Python this process runs on is no longer on disk, which is what a package
    manager upgrade (Homebrew moving to a new patch release) leaves behind. Children started from
    it then fail to run, so the helper has to start over on the interpreter now installed."""
    if FROZEN:
        return False
    base = getattr(sys, "_base_executable", "") or sys.executable
    for p in (sys.executable, base):
        if p and not os.path.exists(os.path.realpath(p)):
            return True
    return not os.path.isdir(os.path.dirname(os.__file__))   # the stdlib this process loaded


def _restart_for_python(after=0.5):
    """Exit with RESTART_EXIT once `after` seconds pass, so the service manager runs the helper again."""
    log("helper: its Python was replaced on disk (a package manager update); restarting the helper")
    def _go():
        time.sleep(after)
        try:
            kill_previous_proxy()
            _safe_unlink(PIDFILE)
            clear_cast_state()
        except Exception:
            pass
        os._exit(RESTART_EXIT)
    threading.Thread(target=_go, daemon=True).start()


def log(msg):
    try:
        print(f"[cast] {msg}", flush=True)
    except Exception:
        pass  # no console (e.g. launched via pythonw)
    try:
        # At the cap, rotate the full log aside to LOGFILE.old (replacing any previous .old) so a fresh
        # log starts and old lines never mix with new ones. os.replace is atomic, so concurrent writers
        # at worst rotate a small fresh file twice.
        try:
            if os.path.getsize(LOGFILE) >= LOG_MAX:
                os.replace(LOGFILE, LOGFILE + ".old")
        except OSError:
            pass
        # create owner-only (0600): the log lives in the shared temp dir and can carry media
        # URLs, so don't leave it world-readable for other local users.
        fd = os.open(LOGFILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not IS_WIN:
            os.fchmod(fd, 0o600)   # an existing log may have been created readable by others
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} [{os.getpid()}] [{HELPER_VERSION}] {msg}\n")
    except Exception:
        pass


LOG_SHARE_MAX = 60000        # what fits in a GitHub issue

# Log lines that carry a title, a file name or part of the token: what follows the matched part is dropped.
_LOG_PRIVATE = re.compile(r"(cast: card: |qualities: names=|master: none for |master: (?=\S+ -> )|"
                          r"auth token loaded: |with url: ).*")
_LOG_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s'\"<>|]+", re.I)
_LOG_HOST = re.compile(r"(?<![\w.@/-])(?:[a-z0-9_-]+\.)+[a-z]{2,}(?::\d+)?(?:/[^\s'\"<>|),]*)?", re.I)
_LOG_IP = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])")
_LOG_IP6 = re.compile(r"(?<![\w:])(?:[0-9a-f]{1,4}:){3,7}[0-9a-f:]{1,}", re.I)
_LOG_FILE = re.compile(r"[^\s'\"<>|=(]*\.(m3u8|mpd|ts|m4s|mp4|m4a|m4v|webm|key|vtt|aac|jpe?g|png|webp)\b(?:\?[^\s'\")]*)?", re.I)
_LOG_OWN = re.compile(r"/(?:live|window|index|master)\.(?:m3u8|mpd|ts)", re.I)     # paths of the helper's own server


def _scrub_log(text, token=""):
    """Take out of the log whatever shows what was watched or gives access to it: titles, file names,
    the path and query of every address, the token and the user's name. The site an address belongs to
    and the name of the TV stay, since a problem often comes down to one of them."""
    ips = {}

    def private(host):
        try:
            a = ipaddress.ip_address(host)
            return a.is_private or a.is_loopback
        except ValueError:
            return host == "localhost"

    def url(m):
        raw = m.group(0)
        while raw.lower().startswith(("hls://", "dash://", "httpstream://")):
            raw = raw.split("://", 1)[1]
        try:
            parts = urllib.parse.urlsplit(raw)
            host = parts.hostname or ""
            port = f":{parts.port}" if parts.port else ""
        except ValueError:
            return "<url>"
        if _LOG_OWN.fullmatch(parts.path) and private(host):
            tail = parts.path
        else:
            ext = re.search(r"\.(m3u8|mpd|ts|m4s|mp4|webm)$", parts.path, re.I)
            tail = "/..." + (f"/*{ext.group(0)}" if ext else "")
        return f"<{parts.scheme}://{host}{port}{tail}>"

    def bare(m):
        raw = m.group(0)
        return re.sub(r"/.*", "/...", raw, flags=re.S)

    def ip(m):
        a = m.group(0)
        return a if private(a) else f"<ip{ips.setdefault(a, len(ips) + 1)}>"

    home = os.path.expanduser("~")
    user = os.path.basename(home)
    out = []
    for ln in text.splitlines():
        if token:
            ln = ln.replace(token, "<token>")
        ln = _LOG_PRIVATE.sub(r"\1<hidden>", ln)
        if len(home) > 3:
            ln = re.sub(re.escape(home), "~", ln, flags=re.I if IS_WIN else 0)
        ln = _LOG_URL.sub(url, ln)
        ln = "".join(p if p.startswith("<") and p.endswith(">") else
                     _LOG_FILE.sub(lambda m: m.group(0) if _LOG_OWN.fullmatch(m.group(0))
                                   else f"<file.{m.group(1)}>", p)
                     for p in re.split(r"(<[^<>]*>)", ln))
        # the <...> placeholders written so far are left as they are
        ln = "".join(p if p.startswith("<") and p.endswith(">") else
                     re.sub(r"\b[A-Za-z0-9_-]{32,}(?:[~.][\w.~-]*)?", "<id>",
                            _LOG_HOST.sub(bare, _LOG_IP6.sub("<ip6>", _LOG_IP.sub(ip, p))))
                     for p in re.split(r"(<[^<>]*>)", ln))
        if len(user) > 3:
            ln = re.sub(rf"(?<!\w){re.escape(user)}(?!\w)", "<user>", ln)
        out.append(ln)
    return "\n".join(out)


def _shareable_log(token=""):
    """The end of the helper's log, scrubbed, in a size that can be pasted into a report."""
    raw = b""
    for path in (LOGFILE, LOGFILE + ".old"):      # right after an update the log has just started over
        try:
            with open(path, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - LOG_SHARE_MAX * 2))
                part = f.read()
        except OSError:
            continue
        if size > LOG_SHARE_MAX * 2:
            part = part.split(b"\n", 1)[-1]       # the first line may be cut
        raw = part.rstrip(b"\n") + b"\n" + raw
        if len(raw) >= LOG_SHARE_MAX:
            break
    head = f"Streaming LAN Cast helper {HELPER_VERSION}, {sys.platform}, Python {sys.version.split()[0]}\n"
    body = _scrub_log(raw.decode("utf-8", "replace"), token)
    room = LOG_SHARE_MAX - len(head)
    if len(body) > room:
        body = body[-room:].split("\n", 1)[-1]
    return head + body


def _rotate_log_on_version_change():
    """When a new helper version starts, archive the previous version's log to LOGFILE.old (replacing
    any existing .old) so an update never mixes old and new logs. The change is read from the version
    tag the last line carries; a log with no tagged line (older format, or empty) is left as is."""
    try:
        size = os.path.getsize(LOGFILE)
    except OSError:
        return
    if size == 0:
        return
    try:
        with open(LOGFILE, "rb") as f:
            f.seek(max(0, size - 4096))                     # the last line is enough to read the version
            tail = f.read().decode("utf-8", "replace").splitlines()
        last = next((ln for ln in reversed(tail) if ln.strip()), "")
        m = re.search(r"\[\d+\]\s+\[([^\]]+)\]", last)      # HH:MM:SS [pid] [ver] msg
        if m and m.group(1) != HELPER_VERSION:
            os.replace(LOGFILE, LOGFILE + ".old")
    except Exception:
        pass


def _install_safe_url_opener():
    """Restrict urllib to HTTP(S) only. build_opener() can't do this: it only *replaces* the
    http/https defaults, leaving File/FTP/Data handlers registered, so a file:// or ftp:// URL
    we're handed (e.g. a spoofed SSDP LOCATION) would still read a local file. So build the
    OpenerDirector by hand with just the http(s) machinery + UnknownHandler -> any non-http(s)
    URL raises URLError instead, closing that SSRF / local-file-disclosure class process-wide."""
    opener = urllib.request.OpenerDirector()
    for h in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(),
              urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
              urllib.request.HTTPRedirectHandler(), urllib.request.HTTPErrorProcessor(),
              urllib.request.HTTPDefaultErrorHandler(),
              # carry cookies across fetches: a tokenized HLS playlist often sets a session cookie
              # that its segments need. Without this the segments 404/403 (the cast HLS proxy
              # fetches them itself, unlike the DLNA path where streamlink keeps the session).
              urllib.request.HTTPCookieProcessor(), _CookieScopeHandler()):
        opener.add_handler(h)
    urllib.request.install_opener(opener)


class _CookieScopeHandler(urllib.request.BaseHandler):
    """Keeps each captured Cookie pair to its own site on every urllib request, including the
    request that follows a redirect (urllib carries a request's headers over to the address it is
    redirected to). It runs before the cookie processor, which only adds the jar's cookies when no
    Cookie is left."""
    handler_order = 400

    def http_request(self, req):
        for hdrs in (req.headers, req.unredirected_hdrs):
            _scope_headers(req.full_url, hdrs)
        return req

    https_request = http_request


# --- PID management and proxy liveness ---------------------------------------
def _proxy_image_name():
    """Basename of the executable a detached proxy child runs as (for PID-identity checks)."""
    return os.path.basename(sys.executable or "python").lower()


# A cast proxy's argv always contains this token (the script / frozen-exe name) AND one of the
# serving-mode flags, so we can tell a real proxy from an unrelated process that reused a PID.
PROXY_IDENT = "streaming-lan-cast-helper"
PROXY_MODE_FLAGS = ("--proxy", "--cast")   # DLNA (MPEG-TS) and Google Cast (HLS) serving modes


def _read_pidfile():
    """The pid recorded in PIDFILE, or None if absent/garbage."""
    try:
        with open(PIDFILE, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_pidfile(pid):
    """Record the casting proxy's pid. The CONTROL SERVER writes this synchronously the instant
    it spawns the proxy (under its state lock), so proxy_alive() is true immediately, closing
    the window where state says 'casting' but the pidfile is still empty (a /status poll there
    would read 'stopped' and tear the fresh cast down)."""
    try:
        with open(PIDFILE, "w", encoding="utf-8") as f:
            f.write(str(pid))
    except OSError:
        pass


def _remove_pidfile():
    """Remove PIDFILE, but only if it still names THIS process, so a proxy exiting late can't
    delete the pidfile of a newer proxy the control server already started."""
    pid = _read_pidfile()
    if pid is not None and pid != os.getpid():
        return
    try:
        os.remove(PIDFILE)
    except OSError:
        pass


def _arm_pidfile_cleanup():
    """Write our pid to the pidfile and drop it on normal exit + on SIGTERM, so a crashed or
    signalled proxy doesn't leave a stale PID. (When the control server launched us it already
    wrote the same pid; rewriting it is idempotent.) SIGINT is left to KeyboardInterrupt so the
    existing Ctrl+C shutdown paths still run."""
    _write_pidfile(os.getpid())
    atexit.register(_remove_pidfile)

    def _term(_signum, _frame):
        _remove_pidfile()
        raise SystemExit(0)
    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError, AttributeError):
        pass   # not main thread / unsupported -> atexit still covers normal exit


def _pid_cmdline(pid):
    """Best-effort command line of a pid (Linux /proc, else `ps`); '' on failure."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=3)
        return out.stdout or ""
    except Exception:
        return ""


def _pid_is_proxy(pid):
    """True only if `pid` is alive AND is one of OUR cast proxies, not merely a process that
    reused the recorded PID. Without this an old crash-leaked pidfile + PID reuse would make us
    report a phantom cast and (in kill_previous_proxy) signal an unrelated process."""
    if pid is None:
        return False
    if IS_WIN:
        # Require the PID to be a python/our-exe image (CSV-parsed); tasklist doesn't expose the
        # command line without extra tooling, so image identity is the available check here.
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, creationflags=NO_WINDOW)
        line = (out.stdout or "").strip().lower()
        if not line or "no tasks" in line:
            return False
        image = line.split('","', 1)[0].lstrip('"')   # first CSV field = image name
        return ("python" in image) or (image == _proxy_image_name())
    try:
        os.kill(pid, 0)   # 0 = existence check; EPERM => alive but another user's => not ours
    except (ProcessLookupError, PermissionError, OSError, OverflowError):
        return False      # OverflowError: garbage/out-of-range pid in a corrupt pidfile
    cmd = _pid_cmdline(pid).lower()
    return bool(cmd) and PROXY_IDENT in cmd and any(f in cmd for f in PROXY_MODE_FLAGS)


def _stop_renderer(control_url, wait=2.5):
    """Stop a DLNA renderer and give it up to wait seconds to say it has. One whose source goes away
    while it plays takes that for a fault of its network."""
    try:
        soap(control_url, "Stop", "<InstanceID>0</InstanceID>", retries=1, timeout=3)
        until = time.monotonic() + wait
        while time.monotonic() < until:
            got = soap(control_url, "GetTransportInfo", "<InstanceID>0</InstanceID>", retries=1, timeout=2)
            if re.search(r"<CurrentTransportState>(STOPPED|NO_MEDIA)", got):
                break
            time.sleep(0.2)
    except Exception as e:
        log(f"dlna: the renderer did not take the stop ({type(e).__name__})")


def _release_renderer(pid):
    """Stop the renderer the DLNA push with this pid feeds, before the push ends. False when that
    process has no push under way, or its renderer was released already."""
    try:
        with open(PUSH_FILE, encoding="utf-8") as f:
            push = json.load(f)
        if pid is None or push.get("pid") != pid:
            return False
        _safe_unlink(PUSH_FILE)
        _stop_renderer(push["control"])
        return True
    except (OSError, ValueError, KeyError, AttributeError):
        return False


def kill_previous_proxy():
    """Stop a cast proxy from a prior run so re-running == resync to live edge. Identity-checked
    so a stale pidfile pointing at a reused PID can't make us signal an unrelated process."""
    pid = _read_pidfile()
    if pid is None or not _pid_is_proxy(pid):
        return
    _release_renderer(pid)
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=NO_WINDOW)  # no console flash
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    log(f"resync: stopped previous proxy (pid {pid})")


def proxy_alive():
    """True if a cast proxy from a prior run is still running (PID-identity checked, so a
    recycled PID after a crash can't masquerade as the proxy)."""
    return _pid_is_proxy(_read_pidfile())


# --- Cast-state persistence --------------------------------------------------
# Single source of truth for the cast-state shape: the fields a /status or /cast snapshot
# returns, and the empty/default record. Defined once so adding a field is a one-line edit.
_CAST_SNAP_FIELDS = ("url", "device", "name", "title", "quality", "auto", "kind")


def _empty_cast_state():
    return {"url": "", "device": "", "name": "", "title": "", "quality": "best",
            "media": "", "headers": [], "epoch": 0, "kind": "dlna", "cast": {},
            # auto: a quality step the control server took because the TV took less than the
            # quality needed (from/to/mbps/need); hold: the viewer picked a quality, so no step
            # is taken; ladder: the page's renditions by height; opts: the rest of what the
            # cast was asked with, so a re-cast carries it.
            "auto": {}, "hold": False, "ladder": {}, "opts": {}}


def save_cast_state(d, grace_until=0.0):
    """Persist the current cast target so a --serve restart (or crash/update) can
    recover what's playing instead of showing an empty 'casting' view."""
    try:
        tmp = STATEFILE + ".tmp"
        rec = {k: d.get(k, "") for k in _CAST_SNAP_FIELDS}
        rec["media"] = d.get("media", "")        # sniffed direct media URL (generic-site casts)
        # The replay headers are saved without the Cookie, since the file outlives the cast. A cast
        # recovered after a restart that needs the cookie has to be cast again from the popup.
        rec["headers"] = [x for x in (d.get("headers") or []) if x.split("=", 1)[0].strip().lower() != "cookie"]
        rec["kind"] = d.get("kind", "dlna")      # dlna (SOAP) vs cast (Chromecast) target
        rec["cast"] = d.get("cast") or {}        # cast device details (port/uuid/name/model)
        for k in ("hold", "ladder", "opts"):
            rec[k] = d.get(k) or _empty_cast_state()[k]
        rec["grace_until"] = grace_until   # survive a restart that lands mid quality-recast
        # Owner-only, and never through a link someone else left at that name in a shared temp dir.
        try:
            os.remove(tmp)   # a leftover would keep whatever mode it was created with
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        os.replace(tmp, STATEFILE)   # atomic
    except Exception as e:
        log(f"save_cast_state failed: {type(e).__name__}: {e}")


def _write_ipc(path, obj):
    """Write obj to path in one step, so a reader polling the file never sees part of it."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        _safe_unlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
        return True
    except OSError as e:
        log(f"could not write {os.path.basename(path)}: {e}")
        return False


# The popup's player commands and the kind each belongs to. A command replaces one of its own kind
# that is still waiting, so a dragged control ends where it was let go.
_PLAYER_CMDS = {"play": "run", "pause": "run", "seek": "move", "behind": "move", "volume": "volume",
                "mute": "mute", "unmute": "mute"}


def _take_player_cmds():
    """The player commands waiting for this cast, as (command, value) pairs. One left for more than
    ten seconds is dropped."""
    out = []
    for kind in dict.fromkeys(_PLAYER_CMDS.values()):
        path = f"{PROXY_DO_FILE}-{kind}.json"
        try:
            os.replace(path, path + ".now")
            with open(path + ".now", encoding="utf-8") as f:
                c = json.load(f)
            if c.get("do") in _PLAYER_CMDS and abs(time.time() - float(c.get("at") or 0)) < 10:
                out.append((c["do"], float(c.get("v") or 0)))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        _safe_unlink(path + ".now")
    return out


def _serve_player(seconds, do, now):
    """Wait that many seconds, carrying out player commands with do(command, value) as they arrive,
    and leave now(), what the device is playing, where the control server reads it."""
    end = time.monotonic() + seconds
    while True:
        for cmd, value in _take_player_cmds():
            log(f"cast: {cmd}" + (f" {value:g}" if cmd in ("seek", "behind", "volume") else "") + " from the popup")
            try:
                do(cmd, value)
            except Exception as e:
                log(f"cast: {cmd} failed: {type(e).__name__}: {str(e)[:60]}")
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.15, left))
    try:
        playing = now()
    except Exception:
        playing = None
    if playing:
        _write_ipc(PROXY_NOW_FILE, {**playing, "at": time.time()})


def _playing_now():
    """What the running cast last left about its playback, with the position brought up to now, or
    None when it left nothing in the last fifteen seconds."""
    try:
        with open(PROXY_NOW_FILE, encoding="utf-8") as f:
            p = json.load(f)
        age = time.time() - float(p.pop("at"))
        if not 0 <= age < 15:
            return None
        if p.get("state") == "playing" and p.get("t") is not None:
            p["t"] = round(p["t"] + age, 1)
            if p.get("end") and not p.get("live"):
                p["t"] = min(p["t"], p["end"])
        return p
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def load_cast_state():
    """Read the persisted cast target, or None if absent/invalid."""
    try:
        with open(STATEFILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def clear_cast_state():
    try:
        os.remove(STATEFILE)
    except OSError:
        pass
    _win_cache_clear()


# --- Per-install auth token --------------------------------------------------
def load_or_create_token():
    """Per-install secret the extension must present (X-LanCast-Token). Generated once,
    persisted to ~/.streaming-lan-cast/token so it survives restarts. Defends against any web page
    forging requests to the loopback control server (CSRF / drive-by casts)."""
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            tok = f.read().strip()
        if tok:
            return tok
    except OSError:
        pass
    tok = secrets.token_hex(16)
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        # create owner-only from the start (mode is honored on POSIX; ignored on Windows,
        # where secure_token_file() tightens the ACL instead)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok)
    except OSError as e:
        log(f"token persist failed: {type(e).__name__}: {e}")
    return tok


def secure_token_file():
    """Harden the token file to owner-only and report whether it is safe.
    Returns (ok, detail). POSIX: chmod 600 + verify no group/other bits (ok=False if it
    stays loose -> caller refuses to serve). Windows: restrict the ACL to the current user
    (best-effort; the user-profile ACL already scopes it, so Windows never hard-fails)."""
    if IS_WIN:
        try:
            user = getpass.getuser()
            r = subprocess.run(
                ["icacls", TOKEN_FILE, "/inheritance:r", "/grant:r", f"{user}:(F)"],
                capture_output=True, text=True, creationflags=NO_WINDOW)
            if r.returncode == 0:
                return True, f"ACL restricted to {user}"
            return True, f"icacls rc={r.returncode}; user-profile ACL still applies"
        except Exception as e:
            return True, f"icacls skipped ({type(e).__name__}); user-profile ACL still applies"
    # POSIX
    try:
        os.chmod(TOKEN_DIR, 0o700)
    except OSError:
        pass
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError as e:
        log(f"token chmod failed: {e}")
    try:
        mode = os.stat(TOKEN_FILE).st_mode & 0o777
    except OSError as e:
        return True, f"stat failed, skipping check ({e})"
    if mode & 0o077:
        return False, f"group/other-accessible (mode {oct(mode)})"
    return True, f"owner-only (mode {oct(mode)})"


# --- DLNA discovery and device description -----------------------------------
# DLNA device discovery: SSDP M-SEARCH for UPnP MediaRenderers,
# so the user picks a TV by name instead of hardcoding an IP. No new deps.
def _avtransport_control_url(desc_xml, base_url, service="AVTransport", tag="controlURL"):
    """Extract a service's <controlURL>, or another of its urls, from a UPnP device description and resolve it
    against base_url (handles relative paths and absolute-with-host correctly). Returns an
    absolute control URL or None. Shared by SSDP discovery and the direct --tv path."""
    for block in re.findall(r"<service>(.*?)</service>", desc_xml, re.S):
        if service in block:
            m = re.search(rf"<{tag}>(.*?)</{tag}>", block, re.S)
            if m:
                ctrl = urllib.parse.urljoin(base_url, m.group(1).strip())
                # pin to the device's own host: a spoofed/hostile description can't redirect our
                # SOAP POSTs at some other LAN service (request-forgery).
                if urllib.parse.urlparse(ctrl).hostname != urllib.parse.urlparse(base_url).hostname:
                    return None
                return ctrl
            break
    return None


# Device descriptions are read with no redirect handler. A description that answers with a
# redirect is not followed, and the device is not taken as a renderer.
_DESC_OPENER = urllib.request.OpenerDirector()
for _h in (urllib.request.ProxyHandler({}), urllib.request.UnknownHandler(), urllib.request.HTTPHandler(),
           urllib.request.HTTPSHandler(), urllib.request.HTTPErrorProcessor(),
           urllib.request.HTTPDefaultErrorHandler()):
    _DESC_OPENER.add_handler(_h)


def _local_device_location(location, sender):
    """Whether an SSDP answer's LOCATION may be read: an http(s) url whose host is the address the
    answer came from, and that address a private or link-local one (not loopback)."""
    try:
        u = urllib.parse.urlsplit(location)
        if u.scheme not in ("http", "https") or u.hostname != sender:
            return False
        ip = ipaddress.ip_address(sender)
        return (ip.is_private or ip.is_link_local) and not ip.is_loopback and not ip.is_unspecified
    except ValueError:
        return False


def _parse_dlna_device(location):
    """Fetch a UPnP device description and return a device dict if it's an
    AVTransport-capable MediaRenderer; else None."""
    try:
        with _DESC_OPENER.open(location, timeout=4) as r:
            xml = r.read(1 << 20).decode("utf-8", "replace")
    except Exception:
        return None
    ctrl = _avtransport_control_url(xml, location)
    if not ctrl:
        return None  # not a renderer we can drive
    name = re.search(r"<friendlyName>(.*?)</friendlyName>", xml, re.S)
    udn = re.search(r"<UDN>(.*?)</UDN>", xml, re.S)
    model = re.search(r"<modelName>(.*?)</modelName>", xml, re.S)
    host = urllib.parse.urlparse(location).hostname
    return {
        "id": (udn.group(1).strip() if udn else host),
        "name": html.unescape(name.group(1).strip()) if name else host,
        "host": host,
        "model": html.unescape(model.group(1).strip()) if model else "",
        "kind": "dlna",
        "control_url": ctrl,
        "render_url": _avtransport_control_url(xml, location, "RenderingControl") or "",
        "render_desc": _avtransport_control_url(xml, location, "RenderingControl", "SCPDURL") or "",
    }


# The last socket error a device scan hit, and where. When a scan comes back empty, the log can
# then say the sockets failed instead of implying there are no devices. Each scan resets it.
_DISC_ERR = {"errno": 0, "name": "", "where": "", "logged": 0.0, "last": ""}


def _disc_note(where, exc):
    err = getattr(exc, "errno", None)
    if not err:
        return
    _DISC_ERR.update(errno=err, name=errno_mod.errorcode.get(err, str(err)), where=where)


def _primary_multicast_ip():
    """The local IP the OS uses to reach the multicast group: the right NIC,
    found instantly without enumerating adapters."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("239.255.255.250", 1900))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


def _ssdp_search(src_ip, timeout, to="239.255.255.250"):
    """One SSDP M-SEARCH from src_ip ('' = default NIC), to every device or to the one at the address
    given; return a set of LOCATION URLs, each one naming the local address of the device that sent it."""
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {to}:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 1\r\n"
        "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n"
    ).encode("ascii")
    locs = set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        if src_ip:
            s.bind((src_ip, 0))
        s.settimeout(0.4)
        s.sendto(msg, (to, 1900))
        s.sendto(msg, (to, 1900))   # 2 probes; UDP can drop
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, _addr = s.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            m = re.search(r"LOCATION:\s*(\S+)", data.decode("utf-8", "replace"), re.I)
            if m:
                loc = m.group(1).strip()
                if _local_device_location(loc, _addr[0]):
                    locs.add(loc)
                else:
                    _disc_skip(loc, _addr[0])
    except OSError as e:
        _disc_note("ssdp", e)
    finally:
        s.close()
    return locs


_DISC_SKIPPED = set()


def _disc_skip(location, sender):
    """Log an SSDP answer whose LOCATION is not http(s), or names another host or a non-local one.
    Each sender and LOCATION is logged once, up to 64 of them."""
    key = (sender, location[:200])
    if key not in _DISC_SKIPPED and len(_DISC_SKIPPED) < 64:
        _DISC_SKIPPED.add(key)
        log(f"discover: skipped an answer from {sender}: its description is at {_redact_url(location)[:80]}")


def discover_dlna_renderers(timeout=1.8):
    """Fast SSDP discovery of DLNA MediaRenderers: probe ALL real LAN interfaces
    in PARALLEL (one timeout window total, not per-NIC), then fetch device
    descriptions in parallel. Tailscale/VPN/APIPA IPs are filtered out."""
    from concurrent.futures import ThreadPoolExecutor
    srcs = _candidate_source_ips()
    locs = set()
    with ThreadPoolExecutor(max_workers=max(2, len(srcs))) as ex:
        for found in ex.map(lambda ip: _ssdp_search(ip, timeout), srcs):
            locs |= found
    if not locs:                      # last resort: OS default interface
        locs = _ssdp_search("", timeout)
    devices, seen = [], set()
    if locs:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for dev in ex.map(_parse_dlna_device, list(locs)):
                if dev and dev["id"] not in seen:
                    seen.add(dev["id"])
                    devices.append(dev)
    devices.sort(key=lambda d: d["name"].lower())
    return devices


# --- Device cache, stream metadata and sanitising ----------------------------
# Device cache so /devices is instant after the first scan.
_dev_cache = []
_dev_lock = threading.Lock()
_dev_scanned = False


def _refresh_devices():
    global _dev_cache, _dev_scanned
    devs = discover_all_devices()
    with _dev_lock:
        _dev_cache = devs
        _dev_scanned = True


def cached_devices():
    with _dev_lock:
        if _dev_scanned:
            return list(_dev_cache)
    _refresh_devices()   # first ever call: scan synchronously (~1.6s)
    with _dev_lock:
        return list(_dev_cache)


def sound_devices(tv):
    """The equipment on the network, other than the TV at that address, whose volume the popup can move:
    [{id, name}]. The one already chosen is listed even when the last scan missed it. Never scans."""
    with _dev_lock:
        found = {d["id"]: d["name"] for d in _dev_cache if d.get("render_url") and d.get("host") != tv}
    pick = _sound_choice(tv)
    if pick:
        found.setdefault(pick["id"], pick.get("name") or pick.get("host", ""))
    return [{"id": i, "name": n} for i, n in sorted(found.items(), key=lambda x: x[1].lower())]


def peek_device_by_host(host, kind=""):
    """A discovered device by host WITHOUT triggering a scan (None if unknown). Lets /cast learn
    a target's kind (dlna vs cast) + cast details from the warm cache without blocking. A host
    reachable both ways has an entry per way; `kind` names the one wanted, else the preferred."""
    if not host:
        return None
    with _dev_lock:
        cache = list(_dev_cache) if _dev_scanned else []
    ways = [d for d in cache if d.get("host") == host]
    if kind:
        for d in ways:
            if d.get("kind") == kind:
                return d
    return next((d for d in ways if d.get("preferred")), ways[0] if ways else None)


_meta_cache = OrderedDict()
_META_CACHE_MAX = 64           # bound the cache in the long-lived --serve daemon
_meta_lock = threading.Lock()


def _quality_rank(q):
    m = re.match(r"(\d+)p(\d+)?", q)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else (-1, 0)


def _yt_codec_family(vc):
    vc = vc or ""
    if vc.startswith("av01"):
        return "AV1"
    if vc.startswith(("vp9", "vp09")):
        return "VP9"
    if vc.startswith("avc"):
        return "H.264"
    return (vc.split(".")[0] or "?")[:6]


def _youtube_meta(url):
    """{title, author, qualities, matrix} for a YouTube VOD via yt-dlp (streamlink only sees 360p there).
    'qualities' is the flat height ladder the classic dropdown consumes; 'matrix' is the full
    resolution -> fps -> [codec/range/itag/bitrate] tree the cascading quality menu consumes. Returns
    None for a live stream or on failure, so stream_meta falls back to streamlink (live's own ladder)."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        info = json.loads(out.stdout or "")
    except Exception:
        return None
    if not info or info.get("is_live"):
        return None
    tree = {}
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
            continue
        if not (f.get("url") and f.get("protocol") == "https" and f.get("height")):
            continue
        rng = "HDR" if "HDR" in (f.get("dynamic_range") or "").upper() else "SDR"
        tree.setdefault(f["height"], {}).setdefault(int(f.get("fps") or 0), []).append(
            {"codec": _yt_codec_family(f.get("vcodec")), "range": rng,
             "itag": f["format_id"], "tbr": round((f.get("tbr") or 0) / 1000, 1)})
    cr = {"AV1": 2, "H.264": 1, "VP9": 0}
    matrix = []
    for h in sorted(tree, reverse=True):
        fpss = [{"fps": fp, "opts": sorted(tree[h][fp], key=lambda o: (-cr.get(o["codec"], 0), o["range"] != "SDR", -o["tbr"]))}
                for fp in sorted(tree[h], reverse=True)]
        matrix.append({"res": h, "fps": fpss})
    return {"title": (info.get("title") or "").strip(),
            "author": (info.get("uploader") or "").strip(),
            "qualities": [f"{r['res']}p" for r in matrix],
            "matrix": matrix}


def stream_meta(url):
    """One `streamlink --json` call: returns {title, author, qualities[]}.
    Cached per-url (~90s) so /qualities and the /cast title worker reuse it.
    Qualities are real renditions (best/worst aliases dropped), highest first.
    YouTube VODs are resolved with yt-dlp instead (streamlink caps them at 360p)."""
    now = time.time()
    with _meta_lock:
        c = _meta_cache.get(url)
        if c and now - c[0] < 90:
            return c[1]
    if "youtube.com" in url or "youtu.be" in url:
        ym = _youtube_meta(url)
        if ym is not None:
            with _meta_lock:
                _meta_cache[url] = (now, ym)
                _meta_cache.move_to_end(url)
                while len(_meta_cache) > _META_CACHE_MAX:
                    _meta_cache.popitem(last=False)
            return ym
    meta = {"title": "", "author": "", "qualities": []}
    try:
        out = subprocess.run(
            _streamlink_cmd("--json", "--", url),
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
        data = json.loads(out.stdout or "{}")
        md = data.get("metadata") or {}
        meta["title"] = (md.get("title") or "").strip()
        meta["author"] = (md.get("author") or "").strip()
        streams = data.get("streams") or {}
        qs = [q for q in streams
              if q not in ("best", "worst", "best-unfiltered", "worst-unfiltered")]
        qs.sort(key=_quality_rank, reverse=True)
        meta["qualities"] = qs
    except Exception:
        pass
    with _meta_lock:
        _meta_cache[url] = (now, meta)
        _meta_cache.move_to_end(url)
        while len(_meta_cache) > _META_CACHE_MAX:
            _meta_cache.popitem(last=False)   # evict oldest
    return meta


def fetch_stream_title(url):
    """Display string for the current stream (title, author), or ''."""
    m = stream_meta(url)
    title, author = m["title"], m["author"]
    if title and author and author.lower() not in title.lower():
        return f"{title} - {author}"
    return title or author


def _proto_target(url):
    """Prefix the streamlink protocol plugin so it's selected regardless of the URL's
    extension/query (.m3u8 -> hls://, .mpd -> dash://; otherwise passed as-is)."""
    low = url.lower()
    if ".m3u8" in low:
        return "hls://" + url
    if ".mpd" in low:
        return "dash://" + url
    return url


def probe_stream(target, header_cfg=""):
    """Pre-flight a sniffed media target with `streamlink --json` so a doomed cast
    (DRM-protected, offline, unsupported) fails fast with a clear reason instead of
    silently leaving the TV black. Returns (ok, reason, detail):
      ok=True             -> streamlink resolved playable streams
      reason='drm'        -> DRM-protected (uncasteable by design)
      reason='unplayable' -> no plugin / offline / geo-blocked / other resolve failure
    Never raises: if the probe itself can't run, it soft-passes so a transient hiccup
    doesn't block a stream that might actually play. header_cfg is a private streamlink
    --config file with the replay headers (keeps Cookie out of argv)."""
    opts = ["--json"]
    if header_cfg:
        opts += ["--config", header_cfg]
    try:
        out = subprocess.run(_streamlink_cmd(*opts, "--", target),
                             capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return True, "", ""          # couldn't probe -> don't block the cast
    if data.get("streams"):
        return True, "", ""
    err = (data.get("error") or "").strip()
    low = err.lower()
    if "drm" in low or "protected" in low:
        return False, "drm", err
    return False, "unplayable", (err or "streamlink could not resolve the stream")


def _source_reachable(url, headers):
    """True if a small authenticated GET of url succeeds, i.e. the cast's own reverse-proxy could serve
    it. Used to override a streamlink 'unplayable' verdict for an already-resolved CDN playlist or DASH
    manifest that streamlink's resolver rejects but the proxy serves fine (streamlink has no handler for
    a bare manifest; some hosts only hand their fragmented-MP4 media playlist to a plain GET). headers is
    the replay list ('Name=Value'); a manifest needs only Referer/Origin/User-Agent, so the Cookie is not
    sent. A source that declares its own key delivery (SAMPLE-AES, ContentProtection) is reported
    unreachable so the DRM rejection stands."""
    try:
        h = {}
        for x in (headers or []):
            name, sep, value = x.partition("=")
            if sep and name.lower() in ("referer", "origin", "user-agent"):
                h[name] = value
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-65535"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            body = r.read(200_000)
    except Exception:
        return False
    if body[:64].lstrip().startswith(b"#EXTM3U"):
        return b"SAMPLE-AES" not in body          # plain/AES-128 HLS is castable; SAMPLE-AES is DRM
    if "dash+xml" in ct or (body.lstrip()[:1] == b"<" and b"<MPD" in body[:4096]):
        return b"ContentProtection" not in body   # a protected presentation stands rejected, like SAMPLE-AES
    return "mpegurl" in ct or ct.startswith("video/")


def _declares_drm(url, headers):
    """True when a playlist or manifest declares key delivery of its own: SAMPLE-AES in an HLS
    playlist, or ContentProtection in a DASH manifest. Such a stream needs the page's license
    exchange to play, which a cast receiver does not have. headers as for _source_reachable."""
    try:
        h = {}
        for x in (headers or []):
            name, sep, value = x.partition("=")
            if sep and name.lower() in ("referer", "origin", "user-agent"):
                h[name] = value
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-65535"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            body = r.read(200_000)
    except Exception:
        return False
    if body[:64].lstrip().startswith(b"#EXTM3U"):
        return b"SAMPLE-AES" in body
    if "dash+xml" in ct or (body.lstrip()[:1] == b"<" and b"<MPD" in body[:4096]):
        return b"ContentProtection" in body
    return False


# headers the extension is allowed to replay to streamlink (the ones a player needs to
# fetch a protected stream). Anything else is dropped: no arbitrary header injection.
# This set is the SECURITY BOUNDARY; keep it in sync with the extension's WANT list in
# extension/background.js (that list must be a subset of this one).
_REPLAY_HEADERS = {"referer", "origin", "user-agent", "cookie"}


def parse_replay_headers(raw):
    """Parse the extension's headers payload (JSON object {Name: Value}) into streamlink
    'Name=Value' strings. Sanitised: allow-listed names only, no CR/LF, bounded length/count."""
    if not raw:
        return []
    try:
        obj = json.loads(raw)
    except Exception:
        return []
    if not isinstance(obj, dict):
        return []
    out = []
    for k, v in obj.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        if k.lower() not in _REPLAY_HEADERS:
            continue
        if any(c in k or c in v for c in ("\r", "\n")):
            continue
        out.append(f"{k}={v[:4096]}")
        if len(out) >= 6:
            break
    return out


# A replayed Cookie was captured on one request, to one site, and a browser sends it to that site
# alone. _COOKIE_SITES maps each captured name=value pair to the sites it may go to, and every HTTP
# client the helper uses (requests, urllib, curl_cffi, and streamlink through the shim) leaves those
# pairs out of a request to any other site, redirects included. A pair the helper was never handed
# (one a response set, for instance) is left alone. The control server sets the map for each cast
# from the url the extension captured the headers on, and the processes it starts for that cast
# take it from the environment as it stands, so a source the cast moves to later does not widen it.
_COOKIE_SITES = {}
_GENERIC_SLD = {"ac", "biz", "co", "com", "edu", "go", "gob", "gov", "info", "int", "ltd", "me", "mil",
                "ne", "net", "nic", "nom", "or", "org", "plc", "sch"}
# Domains under which unrelated parties each get their own host name (CDNs, object storage, static
# hosting). Under these the site is the full host name, the way the browser's public suffix list
# treats shared domains.
_SHARED_DOMAINS = ("akamai.net", "akamaihd.net", "akamaized.net", "amazonaws.com", "appspot.com",
                   "azureedge.net", "azurefd.net", "b-cdn.net", "backblazeb2.com", "blogspot.com",
                   "cdn77.org", "cloudflarestorage.com", "cloudfront.net", "digitaloceanspaces.com",
                   "edgekey.net", "edgesuite.net", "fastly.net", "fastlylb.net", "firebaseapp.com",
                   "fly.dev", "github.io", "githubusercontent.com", "gitlab.io", "googleapis.com",
                   "googleusercontent.com", "googlevideo.com", "herokuapp.com", "llnwd.net",
                   "myshopify.com", "netlify.app", "ngrok-free.app", "ngrok.io", "onrender.com",
                   "pages.dev", "r2.dev", "trycloudflare.com", "vercel.app", "wasabisys.com",
                   "web.app", "windows.net", "workers.dev")


def _site_of(url):
    """The site a url belongs to, as near to the browser's rule as a short list allows: the last two
    labels of its host name, or the last three under a two-letter country code whose second level
    is a generic one (example.co.uk, example.com.ar). Under a shared domain (see _SHARED_DOMAINS),
    and for a host written as an IP address, the site is the host itself. popup.js groups addresses
    the same way; keep the two in step."""
    try:
        h = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    if not h or ":" in h or re.fullmatch(r"[0-9.]+", h):
        return h
    if any(h == d or h.endswith("." + d) for d in _SHARED_DOMAINS):
        return h
    p = h.split(".")
    n = 3 if len(p) >= 3 and len(p[-1]) == 2 and p[-2] in _GENERIC_SLD else 2
    return ".".join(p[-n:])


def _cookie_pairs(headers):
    """The name=value pairs of the Cookie among headers (a mapping, or 'Name=Value' strings)."""
    items = headers.items() if isinstance(headers, dict) else (h.split("=", 1) for h in (headers or []) if "=" in h)
    out = []
    for k, v in items:
        if k.strip().lower() == "cookie":
            out += [x.strip() for x in v.split(";") if x.strip()]
    return out


def _set_cookie_scope(url, headers):
    """Scope the Cookie among headers, captured on a request to url, to url's site, for this process
    and the processes it starts (through SLC_COOKIE_SITES). Replaces any scope set before."""
    site = _site_of(url)
    _COOKIE_SITES.clear()
    for pair in _cookie_pairs(headers) if site else []:
        _COOKIE_SITES[pair] = {site}
    if _COOKIE_SITES:
        os.environ["SLC_COOKIE_SITES"] = json.dumps({k: sorted(v) for k, v in _COOKIE_SITES.items()})
    else:
        os.environ.pop("SLC_COOKIE_SITES", None)


def _load_cookie_sites():
    """Take the map of captured Cookie pairs a parent process handed down in the environment."""
    try:
        for k, v in json.loads(os.environ.get("SLC_COOKIE_SITES") or "{}").items():
            _COOKIE_SITES.setdefault(k, set()).update(v)
    except Exception:
        pass


def _scoped_cookie(url, value):
    """The Cookie header value to send to url: value without the captured pairs that belong to
    another site ('' when nothing is left)."""
    if not value or not _COOKIE_SITES:
        return value
    site = _site_of(url)
    kept = [p for p in (x.strip() for x in value.split(";"))
            if p and (p not in _COOKIE_SITES or site in _COOKIE_SITES[p])]
    return "; ".join(kept)


def _scope_headers(url, headers):
    """Apply _scoped_cookie to a headers mapping in place (any capitalisation of Cookie), dropping
    the header when nothing is left. Returns the mapping."""
    if not headers or not _COOKIE_SITES:
        return headers
    for k in [k for k in headers if str(k).lower() == "cookie"]:
        v = _scoped_cookie(url, headers[k])
        if v:
            headers[k] = v
        else:
            del headers[k]
    return headers


def _install_cookie_scope():
    """Have every request the requests library sends, streamlink's included, pass through
    _scope_headers on its way out, so a redirect to another site is covered as well."""
    try:
        import requests.adapters as _ra
    except Exception:
        return
    if getattr(_ra.HTTPAdapter.send, "_slc_scoped", False):
        return
    _send = _ra.HTTPAdapter.send

    def send(self, request, *a, **kw):
        _scope_headers(request.url, request.headers)
        return _send(self, request, *a, **kw)
    send._slc_scoped = True
    _ra.HTTPAdapter.send = send


_QUALITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")   # must start alphanumeric (no leading '-')
_ITAG_RE = re.compile(r"^itag:[A-Za-z0-9]+$")               # the quality menu picks an exact yt-dlp format id


def _safe_quality(value):
    """Quality selector, validated. streamlink takes it as a trailing POSITIONAL, so an
    unvalidated value like '--http-proxy=...' could masquerade as a streamlink option; restrict
    it to a conservative charset and fall back to 'best'. 'itag:<id>' is also allowed (the quality menu
    picks one); run_cast intercepts it before streamlink, so it never reaches streamlink as an arg."""
    value = (value or "").strip()
    return value if (value and (_QUALITY_RE.match(value) or _ITAG_RE.match(value))) else "best"


def _safe_unlink(path):
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _report_cast_error(code, reason):
    """Record for the control server's /status that the cast failed and why: expired (the
    source's signed address ran out), unavailable (nothing castable behind the page), tv_unreachable
    (the TV did not answer) or no_play (the TV never started playing)."""
    try:
        with open(PROXY_ERR_FILE, "w", encoding="utf-8") as _ef:
            json.dump({"code": code, "reason": reason, "ts": time.time()}, _ef)
    except OSError:
        pass


def _write_header_config(headers):
    """Write replay headers to a PRIVATE (0600) streamlink --config file and return its path
    ('' if none). Credentials (Cookie) then reach streamlink via the config file instead of argv:
    argv is world-readable via /proc/<pid>/cmdline, a config file is owner-only."""
    if not headers:
        return ""
    try:
        fd, path = tempfile.mkstemp(prefix="slc-hdr-", suffix=".conf")   # mkstemp creates 0600
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for h in headers:
                f.write(f"http-header={h}\n")
        return path
    except OSError:
        return ""


def _redact_url(url):
    """A URL with its query string stripped, for logging. Signed/tokenised query params don't
    belong in the (shared-temp-dir) log even though it's now created owner-only."""
    return (url or "").split("?", 1)[0]


def _local_ipv4s():
    """The IPv4 addresses of this host's interfaces. Windows resolves the host name to every
    adapter; Linux is asked interface by interface over ioctl, since its host
    name resolves to loopback alone; macOS is read from ifconfig. Loopback and link-local are
    left out."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    if sys.platform.startswith("linux"):
        try:
            import fcntl, struct
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for _idx, name in socket.if_nameindex():
                    try:
                        req = struct.pack("256s", name[:15].encode())
                        ips.add(socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24]))   # SIOCGIFADDR
                    except OSError:
                        pass                                   # an interface with no IPv4 address
            finally:
                s.close()
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3).stdout
            ips.update(re.findall(r"^\s*inet (\d+\.\d+\.\d+\.\d+)", out, re.M))
        except Exception:
            pass
    return {ip for ip in ips if not ip.startswith(("127.", "169.254."))}


def _candidate_source_ips():
    """The local IPv4 source addresses a LAN probe goes out from: every interface address that
    is not loopback, link-local or Tailscale CGNAT (100.64.0.0/10), the routing table's pick for
    multicast first when it survives the filter. With a VPN exit node, the routing table sends
    multicast out the tunnel, where no TV answers; the interface list still has the LAN address.
    Returns [''] (the default NIC) if none survive."""
    primary = _primary_multicast_ip()
    out = []
    for ip in [primary] + sorted(_local_ipv4s() - {primary}):
        if not ip or ip.startswith(("127.", "169.254.")):
            continue
        if ip.startswith("100."):                      # Tailscale CGNAT 100.64.0.0/10
            try:
                if 64 <= int(ip.split(".")[1]) <= 127:
                    continue
            except (IndexError, ValueError):
                pass
        out.append(ip)
    return out or [""]


def lan_ip(target):
    """Host IP to advertise to the TV for the local proxy URL. It MUST be on the TV's
    subnet, never a Tailscale/VPN address (the TV can't reach 100.64.0.0/10). The OS
    routing table can pick a VPN source IP when Tailscale hijacks the LAN subnet, so we
    prefer a same-subnet host address and only fall back to the routing choice."""
    route_ip = ""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 9))
        route_ip = s.getsockname()[0]
    except OSError:
        pass
    finally:
        s.close()

    t = target.split(".")

    def shared(ip):                                # count of matching leading octets with the TV
        n = 0
        for x, y in zip(t, (ip or "").split(".")):
            if x != y:
                break
            n += 1
        return n

    if shared(route_ip) >= 3:
        return route_ip                            # routing already chose a same-/24 NIC -> trust it
    # routing went out a VPN/other NIC (e.g. Tailscale hijacking the subnet). _candidate_source_ips()
    # already drops Tailscale/APIPA/loopback, so pick the real host IP closest to the TV's subnet.
    cands = _candidate_source_ips()
    best = max(cands, key=shared) if cands else ""
    if best and shared(best) >= 1:
        if best != route_ip:
            log(f"lan_ip: routing chose {route_ip or '?'} (off-subnet); using {best} for the TV")
        return best
    return route_ip or "127.0.0.1"


# --- UPnP AVTransport SOAP and DIDL control ----------------------------------
def _dlna_control_for(tv, given=""):
    """The AVTransport control url of the renderer at tv: the one discovery read off its description
    when the device was listed, else the one an SSDP search turns up for that host now, else the
    description at the port and path Samsung's Tizen sets serve it on. '' when nothing answers. A
    url handed in is taken only when it names that same host."""
    if given and urllib.parse.urlparse(given).hostname == tv:
        return given
    try:
        for d in discover_dlna_renderers(timeout=2.5):
            if d.get("host") == tv and d.get("control_url"):
                return d["control_url"]
    except Exception as e:
        log(f"dlna: discovery failed ({type(e).__name__})")
    try:
        return discover_control_url(tv, DMR_PORT)
    except (Exception, SystemExit) as e:
        log(f"dlna: no device description at {tv}:{DMR_PORT}/dmr ({type(e).__name__})")
    return ""


def discover_control_url(tv, port):
    base = f"http://{tv}:{port}/dmr"
    with urllib.request.urlopen(base, timeout=5) as r:
        desc = r.read().decode("utf-8", "replace")
    ctrl = _avtransport_control_url(desc, base)
    if not ctrl:
        raise SystemExit("Could not find AVTransport controlURL in the TV's description")
    return ctrl


def soap(control_url, action, inner, retries=3, service=AVT, timeout=10):
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{service}">{inner}</u:{action}>'
        "</s:Body></s:Envelope>"
    ).encode("utf-8")
    last = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(control_url, data=body, method="POST")
            req.add_header("Content-Type", 'text/xml; charset="utf-8"')
            req.add_header("SOAPAction", f'"{service}#{action}"')
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(0.7)
    raise last


def _didl(url, title, upnp_class, protocol_info):
    """Shared DIDL-Lite metadata envelope for SetAVTransportURI (namespaces, item wrapper,
    title + res). Only upnp:class and protocolInfo differ between the live-TS and HLS paths."""
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:sec="http://www.sec.co.kr/dlna">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{html.escape(title)}</dc:title>"
        f"<upnp:class>{upnp_class}</upnp:class>"
        f'<res protocolInfo="{protocol_info}">{html.escape(url)}</res>'
        "</item></DIDL-Lite>"
    )


def didl(stream_url, title, features=DLNA_LIVE_CF):
    cls = "object.item.videoItem.videoBroadcast"
    proto = f"http-get:*:{MIME}:{features}"
    return _didl(stream_url, title, cls, proto)


def set_and_play(control_url, url, title, features=DLNA_LIVE_CF):
    log("SetAVTransportURI ...")
    soap(control_url, "SetAVTransportURI",
         f"<InstanceID>0</InstanceID><CurrentURI>{html.escape(url)}</CurrentURI>"
         f"<CurrentURIMetaData>{html.escape(didl(url, title, features))}</CurrentURIMetaData>")
    time.sleep(0.8)
    log("Play ...")
    try:
        soap(control_url, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    except Exception as e:
        log(f"Play got no response ({type(e).__name__}); TV likely auto-plays from SetURI")


def transport_state(control_url):
    try:
        resp = soap(control_url, "GetTransportInfo", "<InstanceID>0</InstanceID>")
        m = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", resp)
        return m.group(1) if m else "?"
    except Exception as e:
        return f"err:{e}"


def _hms_seconds(text):
    """Seconds of a UPnP H:MM:SS time, or None for one the renderer does not give."""
    m = re.match(r"\s*(\d+):(\d+):(\d+)", text or "")
    return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) if m else None


class _RenderVolume:
    """A renderer's volume, through its RenderingControl service. It is None until the renderer has
    said it, and stays None without the service's url. A TV whose sound comes out of other equipment
    can accept a change and stay where it was: that leaves it None too."""
    def __init__(self, render_url="", render_desc=""):
        self.url, self.desc = render_url, render_desc
        self.top = 0           # the renderer's highest volume, read with the first volume
        self.volume, self.muted, self.failed = None, False, 0
        self.said = None       # the level the renderer last reported
        self.asked = None      # (level, when) of the last change, until a reading confirms it
        self.lock = threading.Lock()      # a reading never lands on top of a change made during it
        self.finder = None
        self.over = False      # nothing more to ask it: it ignores changes, or nobody listens any more
        self.lost = False      # looked for and not found, or it stopped answering

    def _send(self, action, inner=""):
        return soap(self.url, action, "<InstanceID>0</InstanceID><Channel>Master</Channel>" + inner,
                    retries=1, service=RCS, timeout=4)

    def do(self, cmd, value):
        if self.volume is None:
            return
        with self.lock:
            if cmd == "volume":
                level = max(0, min(100, int(round(value))))
                self._send("SetVolume", f"<DesiredVolume>{round(level * self.top / 100)}</DesiredVolume>")
                self.volume, self.asked = level, (round(level * self.top / 100), time.monotonic())
            else:
                self._send("SetMute", f"<DesiredMute>{int(cmd == 'mute')}</DesiredMute>")
                self.muted = cmd == "mute"

    def _highest(self):
        """The volume range's maximum in the service's own description, 100 when it gives none."""
        try:
            with _DESC_OPENER.open(self.desc, timeout=3) as r:
                text = r.read(1 << 20).decode("utf-8", "replace")
            var = re.search(r"<name>\s*Volume\s*</name>(.*?)</stateVariable>", text, re.S)
            m = re.search(r"<maximum>\s*(\d+)", var[1]) if var else None
            return int(m[1]) if m and int(m[1]) else 100
        except Exception:
            return 100

    def read(self):
        """Ask the renderer for its volume, until it has failed to answer three times in a row."""
        if not self.url or self.failed >= 3 or self.over:
            return
        try:
            with self.lock:
                m = re.search(r"<CurrentVolume>\s*(\d+)", self._send("GetVolume"))
                self.top = self.top or self._highest()
                level = int(m[1]) if m else None
                if self.asked and time.monotonic() - self.asked[1] > 1.5:
                    if level == self.said and level != self.asked[0]:
                        log(f"cast: the device took a volume of {self.asked[0]} and stayed at {level}, "
                            "so its volume is no longer offered")
                        self.over, self.volume = True, None
                        return
                    self.asked = None
                if self.asked:
                    return               # just changed: the next reading tells
                self.said = level
                self.volume = max(0, min(100, round(level * 100 / self.top))) if m else None
                m = re.search(r"<CurrentMute>\s*(\w+)", self._send("GetMute"))
                self.muted = bool(m) and m[1].lower() in ("1", "true")
            self.failed = 0
        except Exception:
            self.failed += 1
            if self.failed >= 3:
                self.volume = None

    def _find(self, host, ident):
        """The renderer with that id, or the one at that host when no id is given, or None."""
        fits = lambda d: d["render_url"] and (d["id"] == ident if ident else d["host"] == host)
        near = [d for d in map(_parse_dlna_device, _ssdp_search("", 1.5, to=host)) if d and fits(d)]
        return next(iter(near), None) or next(filter(fits, discover_dlna_renderers(timeout=2.5)), None)

    def follow(self, host, ident="", known=None):
        """Find a renderer and keep reading its volume, on a thread of its own. known is where it was
        last, as (url, description), tried first. Calls after the first do nothing."""
        if self.finder:
            return
        def run():
            tries, last = 0, known
            while tries < 3 and not self.over:
                if last:
                    self.url, self.desc = last
                else:
                    dev = self._find(host, ident)
                    self.url, self.desc = (dev["render_url"], dev["render_desc"]) if dev else ("", "")
                last, self.failed = None, 0
                self.read()
                if self.volume is not None:
                    tries, self.lost = 0, False
                    log(f"cast: volume through the DLNA renderer at {urllib.parse.urlparse(self.url).hostname} ({self.volume})")
                    while self.failed < 3 and not self.over:
                        time.sleep(4)
                        self.read()
                    continue
                if known and self.url == known[0] and not tries:
                    tries = 1
                    continue               # not there any more: look for it right away
                tries += 1
                self.lost = True
                time.sleep(20 * tries)
            if not self.over:
                log("cast: no volume control found for this device")
        self.finder = threading.Thread(target=run, daemon=True)
        self.finder.start()


def _sound_choice(tv):
    """The equipment chosen to take the volume while casting to the TV at that address, as {id, name,
    host, render_url, render_desc}, or {} when the bar moves the TV's own volume."""
    d = (_read_json(SETTINGS_FILE).get("sound") or {}).get(tv or "")
    if not isinstance(d, dict) or not d.get("id"):
        return {}
    same = all(urllib.parse.urlparse(d.get(k) or "").hostname == d.get("host") for k in ("render_url", "render_desc"))
    return d if same else {**d, "render_url": "", "render_desc": ""}


class _ChosenSound:
    """The equipment chosen to take the volume of a cast, followed as the choice changes."""
    def __init__(self, tv):
        self.tv, self.at, self.id, self.sound = tv, None, "", None

    def now(self):
        """Its _RenderVolume, or None when the TV's own volume is the one to move."""
        try:
            at = os.stat(SETTINGS_FILE).st_mtime_ns
        except OSError:
            at = 0
        if at != self.at:
            self.at, pick = at, _sound_choice(self.tv)
            if pick.get("id", "") != self.id:
                if self.sound:
                    self.sound.over = True
                self.id, self.sound = pick.get("id", ""), None
                if self.id:
                    self.sound = _RenderVolume()
                    self.sound.follow(pick.get("host", ""), self.id,
                                      (pick["render_url"], pick["render_desc"]) if pick.get("render_url") else None)
        return self.sound

    def report(self, own):
        """What the popup shows of the volume. own is the TV's _RenderVolume or a (volume, muted) pair."""
        s = self.now() or own
        vol, muted, lost = (s.volume, s.muted, s.lost) if isinstance(s, _RenderVolume) else (*s, False)
        return {"vol": vol, "muted": muted, "sound": self.id, **({"soundLost": True} if self.id and lost else {})}


class _DlnaPlayer:
    """The popup's player controls over a DLNA renderer. The push is one continuous stream, so its
    position is only shown, and a pause holds for a recording alone."""
    def __init__(self, control_url, render_url, render_desc, recording):
        self.control_url, self.recording = control_url, recording
        host = urllib.parse.urlparse(control_url).hostname
        self.sound = _RenderVolume(*(u if urllib.parse.urlparse(u).hostname == host else ""
                                     for u in (render_url, render_desc)))
        self.chosen = _ChosenSound(host)
        self.state, self.ticks = "", 0
        self.pausable = False

    def _can_pause(self):
        """Whether the renderer takes a pause of this push. One that does not list what it takes is
        assumed to."""
        try:
            got = soap(self.control_url, "GetCurrentTransportActions", "<InstanceID>0</InstanceID>", retries=1)
        except Exception:
            return True
        m = re.search(r"<Actions>(.*?)</Actions>", got, re.S)
        return not (m and m[1].strip()) or "Pause" in m[1]

    def do(self, cmd, value):
        if cmd == "pause" and self.recording.value:
            soap(self.control_url, "Pause", "<InstanceID>0</InstanceID>", retries=1)
            self.state = "PAUSED_PLAYBACK"
        elif cmd == "play":
            soap(self.control_url, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>", retries=1)
            self.state = "PLAYING"
        elif cmd in ("volume", "mute", "unmute"):
            (self.chosen.now() or self.sound).do(cmd, value)

    def now(self):
        state = {"PLAYING": "playing", "TRANSITIONING": "buffering",
                 "PAUSED_PLAYBACK": "paused"}.get(self.state)
        if not state:
            return None
        self.ticks += 1
        if self.ticks % 3 == 1:
            self.sound.read()
        length, t = self.recording.value or 0, None
        if length > 0:
            m = re.search(r"<RelTime>(.*?)</RelTime>",
                          soap(self.control_url, "GetPositionInfo", "<InstanceID>0</InstanceID>", retries=1))
            t = _hms_seconds(m[1]) if m else None
        if length and self.ticks % 3 == 1:
            self.pausable = state == "paused" or self._can_pause()
        return {"state": state, "t": t, "start": 0, "end": length if t is not None else None, "live": not length,
                "seek": False, "pause": bool(length) and self.pausable, **self.chosen.report(self.sound)}


class _TsPace:
    """Media seconds an MPEG-TS stream has delivered, read off the presentation timestamps of its
    elementary streams, so delivery can be held against the wall clock: a source that delivers
    less media than the time that passes is starving the player. Each PID is clocked by the
    highest timestamp seen on it, which rides out the reordering of video frames; a timestamp that
    jumps back or leaps ahead is a discontinuity and restarts that count without adding to it. The
    stream's media is the most any one PID has delivered."""
    def __init__(self):
        self.buf = b""
        self.clocks = {}        # pid -> [highest timestamp seen, media counted]

    @property
    def media(self):
        return max((c[1] for c in self.clocks.values()), default=0.0)

    def feed(self, chunk):
        b = self.buf + chunk
        i = 0
        n = len(b)
        while i + 188 <= n:
            if b[i] != 0x47 or (i + 188 < n and b[i + 188] != 0x47):
                i += 1
                continue
            if b[i + 1] & 0x40:                              # a payload unit starts here
                afc = (b[i + 3] >> 4) & 0x3
                p = i + 4 + (1 + b[i + 4] if afc & 0x2 else 0)
                if afc & 0x1 and p + 14 <= i + 188 and b[p] == 0 and b[p + 1] == 0 and b[p + 2] == 1 \
                        and (b[p + 7] & 0x80) and b[p + 8] >= 5:
                    pts = (((b[p + 9] & 0x0E) << 29) | (b[p + 10] << 22) | ((b[p + 11] & 0xFE) << 14)
                           | (b[p + 12] << 7) | (b[p + 13] >> 1)) / 90000.0
                    pid = ((b[i + 1] & 0x1F) << 8) | b[i + 2]
                    c = self.clocks.get(pid)
                    if c is None:
                        self.clocks[pid] = [pts, 0.0]
                    elif pts > c[0]:
                        if pts - c[0] < 30:
                            c[1] += pts - c[0]
                        c[0] = pts
                    elif c[0] - pts > 2:
                        c[0] = pts                           # jumped back: a new timeline
            i += 188
        self.buf = b[i:]


# the push's last state, for the stop log; finished: a recording was handed to the TV to its end
_PUSH = {"sent": 0, "media": 0.0, "queued": 0, "since": 0.0, "finished": False}


class _Recording:
    """Whether the source of a push is a recording, looked up once and remembered. length() is its
    running time in seconds, -1 for a recording of unknown length, or 0 for a live stream or one
    that can't be told. known_live and known_vod say what is known before the push."""
    def __init__(self, target, quality, hdr_map, known_live=False, known_vod=False):
        self.target, self.quality, self.hdr_map = target, quality, dict(hdr_map or {})
        self.known_vod = known_vod
        self.lock = threading.Lock()
        self.live = known_live        # known for a fact, unlike a source that can't be told
        self.value = 0 if known_live else None
        self.features = DLNA_LIVE_CF  # what the push is announced as, the same for as long as it lasts

    def length(self):
        with self.lock:
            if self.value is None:
                try:
                    self.value = self._look()
                except Exception as e:
                    log(f"proxy: could not tell whether the source is a recording ({type(e).__name__})")
                    self.value = 0
                if not self.value and self.known_vod:
                    self.value = -1
                if self.value:
                    log("proxy: the source is a recording"
                        + (f" of {self.value:.0f}s" if self.value > 0 else ""))
            return self.value

    def outran(self, lead):
        """Take the source for a recording when it is lead seconds of media ahead of the clock, and
        say whether it was. A live stream opens with its last few segments at once, so one known to
        be live has to be much further ahead."""
        self.length()
        with self.lock:
            if lead <= (90 if self.live else 20):
                return False
            if self.value == 0:
                self.value = -1
                log("proxy: the source outruns the clock, so it is a recording")
            return True

    def _peek(self, url):
        """(headers, text) of url. The text is '' for anything that is not a manifest."""
        h = dict(self.hdr_map)
        h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=8) as resp:
            head = resp.read(1024)
            start = head.lstrip(b"\xef\xbb\xbf \r\n\t")
            if start.startswith(b"#EXTM3U") or b"<MPD" in head:
                head += resp.read(8_000_000)
                return resp.headers, head.decode("utf-8", "replace")
            return resp.headers, ""

    def _look(self):
        url = self.target
        if url.startswith(("hls://", "dash://")):
            url = url.split("://", 1)[1]
        hdrs, text = self._peek(url)
        if not text and "html" in (hdrs.get("Content-Type") or "").lower():
            url = _resolve_hls(url, self.quality, self.hdr_map)[0]    # a page: ask for its stream
            if not url:
                return 0
            hdrs, text = self._peek(url)
        if "<MPD" in text:
            self.live = bool(re.search(r"<MPD\b[^>]*\btype=[\"']dynamic", text))
            return 0 if self.live else -1
        if text and "#EXT-X-STREAM-INF" in text:
            first = next((ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")), "")
            hdrs, text = self._peek(urllib.parse.urljoin(url, first))
        if text:
            if "#EXT-X-ENDLIST" not in text:
                self.live = True
                return 0
            return sum(float(x) for x in re.findall(r"#EXTINF:\s*([\d.]+)", text)) or -1
        return -1 if hdrs.get("Content-Length") else 0                 # a file has a length


# --- Live MPEG-TS HTTP server (DLNA push) ------------------------------------
# Live HTTP server: serves the stream as non-seekable live, fresh per connect.
def make_handler(target, quality, sl_flags, extra_sl=(), tv="", hold=0.0, hold_ref=None, remux="",
                 recording=None):
    # recording: the source's _Recording, which makes the push end where the recording does.
    # remux: path to ffmpeg, when the source's transport stream is to be rewritten on the way
    # through (a stream carrying no PCR clock, which a television's demuxer may not play for long).
    # hold_ref, if given, is a 1-element list whose value the adaptive monitor mutates at runtime;
    # the writer reads it each iteration so the hold-delay depth can grow/shrink live. Falls back
    # to the fixed `hold` when absent (e.g. the DLNA path).
    def _hold():
        return hold_ref[0] if hold_ref is not None else hold
    class LiveHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # no Content-Length needed; close = EOF

        def log_message(self, *a):
            pass

        def _send_live_headers(self):
            self.send_response(200)
            self.send_header("Content-Type", MIME)
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", recording.features if recording else DLNA_LIVE_CF)
            self.send_header("Accept-Ranges", "none")
            # the TS-mode Cast receiver pulls this with fetch() from its https origin, which
            # enforces CORS (DLNA players don't care; the header is inert for them)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()

        def _foreign(self):
            # fail CLOSED: only the cast target (and loopback) may pull the stream. tv is always
            # set on a real cast, so an empty tv refusing everyone is the safe default.
            return self.client_address[0] not in (tv, "127.0.0.1")

        def do_HEAD(self):
            if self._foreign():
                self.send_error(403)
                return
            self._send_live_headers()

        def do_GET(self):
            if self._foreign():
                log(f"proxy: refused {self.client_address[0]} (not the cast target {tv})")
                self.send_error(403)
                return
            log(f"TV connected ({self.client_address[0]}) -> streamlink target: {_redact_url(target)} "
                f"(continuous live, hold={_hold():.0f}s)")
            self._send_live_headers()
            # DLNA-faithful robustness, in two parts:
            #  (1) ONE HTTP response kept open indefinitely; a READER thread RESPAWNS streamlink
            #      across its restarts instead of ending the response when the source hiccups.
            #      (Ending it made the player rebuild from scratch on every blip:
            #      currentTime reset to 0 and stuck on "loading".)
            #  (2) a server-side HOLD buffer (the set-top box's reservoir): the WRITER releases
            #      only bytes that arrived >= `hold` seconds ago, so during a source outage it
            #      keeps feeding the client from the reserve and the receiver never underruns.
            #      hold=0 -> release immediately.
            import collections
            Q = collections.deque()          # (arrival_monotonic, chunk)
            qlock = threading.Lock()
            done = threading.Event()          # set when the source is dead OR the client left
            MAXQ = 64 * 1024 * 1024
            state = {"grand": 0, "gen": 0, "reader_bytes": 0, "pos": 0.0, "resumes": 0}
            cmd = _streamlink_cmd(*sl_flags, *extra_sl, "--stdout", "--", target, quality)

            def reader():
                duds = 0
                while not done.is_set():
                    state["gen"] += 1
                    errf = tempfile.TemporaryFile()
                    ff = None
                    run_cmd = cmd
                    if state["pos"] > 0:      # a recording that broke off carries on from there
                        run_cmd = _streamlink_cmd(*sl_flags, *extra_sl, "--hls-start-offset",
                                                  f"{state['pos']:.1f}", "--stdout", "--", target, quality)
                    try:
                        sl = subprocess.Popen(run_cmd, stdout=subprocess.PIPE, stderr=errf,
                                              creationflags=NO_WINDOW)
                        if remux:
                            # The stream is rewritten on the way through: same codecs, a fresh
                            # transport layer with a PCR clock and regular tables.
                            ff = subprocess.Popen([remux, "-v", "error", "-nostdin",
                                                   "-probesize", "1000000", "-analyzeduration", "1000000",
                                                   "-i", "pipe:0", "-c", "copy", "-f", "mpegts",
                                                   "-muxdelay", "0", "-muxpreload", "0",
                                                   "-flush_packets", "1", "pipe:1"],
                                                  stdin=sl.stdout, stdout=subprocess.PIPE, stderr=errf,
                                                  creationflags=NO_WINDOW)
                            sl.stdout.close()         # leaves ffmpeg as the only reader of streamlink
                    except Exception as e:
                        log(f"proxy: streamlink spawn failed: {type(e).__name__}: {str(e)[:80]}")
                        break
                    out = ff.stdout if ff else sl.stdout
                    seg = 0
                    _run_t0 = time.monotonic()
                    pace, _checked, _warned = _TsPace(), 0.0, 0.0
                    try:
                        while not done.is_set():
                            chunk = out.read(188 * 350)
                            if not chunk:
                                break                     # streamlink ended -> respawn at live edge
                            # A recording arrives faster than it plays, so past the cap its
                            # source waits for the client instead.
                            if recording and state["reader_bytes"] > MAXQ - len(chunk) and recording.length():
                                while state["reader_bytes"] > MAXQ // 2 and not done.is_set():
                                    time.sleep(0.05)
                            with qlock:
                                Q.append((time.monotonic(), chunk))
                                state["reader_bytes"] += len(chunk)
                                # The queue holds what the client has not taken yet; past the cap
                                # the oldest of it goes, so a client that stopped reading cannot
                                # grow it without bound.
                                while Q and state["reader_bytes"] > MAXQ:
                                    state["reader_bytes"] -= len(Q.popleft()[1])
                            seg += len(chunk)
                            pace.feed(chunk)
                            _PUSH["media"] = pace.media
                            _PUSH["queued"] = state["reader_bytes"]
                            # Media delivered against time passed. Once a minute the run's pace
                            # is logged, and a source more than 6s behind the clock is named as
                            # starving the player: nothing here can make it deliver faster, and a
                            # restart would only leave the player without data for longer.
                            _now = time.monotonic()
                            _ran = _now - _run_t0
                            if recording and not state.get("ahead") and pace.media > _ran + 20:
                                state["ahead"] = recording.outran(pace.media - _ran)
                            if _ran >= 15 and _now - _checked >= 5:
                                _checked = _now
                                _lag = _ran - pace.media
                                if _now - state.get("paced", 0.0) >= 60:
                                    state["paced"] = _now
                                    log(f"proxy: run {state['gen']} delivered {pace.media:.0f}s of media in "
                                        f"{_ran:.0f}s ({seg * 8 / _ran / 1e6:.1f} Mbit/s)")
                                if _lag > 6 and pace.media > 0 and state["reader_bytes"] < 4 * 1024 * 1024 and _now - _warned >= 30:
                                    _warned = _now
                                    log(f"proxy: the source is starving the player: {pace.media:.0f}s of "
                                        f"media in {_ran:.0f}s ({seg * 8 / _ran / 1e6:.1f} Mbit/s)")
                    finally:
                        for proc in (sl, ff):
                            if proc is None:
                                continue
                            try:
                                proc.terminate()
                                try:
                                    proc.wait(timeout=2)
                                except subprocess.TimeoutExpired:
                                    proc.kill(); proc.wait()
                            except Exception:
                                pass
                        try:
                            out.close()
                        except Exception:
                            pass
                        if seg < 100000 or not done.is_set():
                            # A run that ends on its own, however much it delivered, says why on its
                            # stderr: that and its pace tell a starved source from a dropped one.
                            try:
                                errf.seek(0)
                                err = errf.read().decode("utf-8", "replace").strip()
                                _tail = " | ".join(ln.strip() for ln in err.splitlines()[-3:])[-240:]
                                _secs = max(0.1, time.monotonic() - _run_t0)
                                log(f"proxy: streamlink run {state['gen']} ended on its own after {_secs:.0f}s, "
                                    f"{seg // 1024}KB ({seg * 8 / _secs / 1e6:.1f} Mbit/s) {_tail}")
                            except Exception:
                                pass
                        try:
                            errf.close()
                        except Exception:
                            pass
                    if done.is_set():
                        break
                    length = recording.length() if recording else 0
                    state["total"] = state.get("total", 0) + seg
                    if length and state["total"]:
                        # The push ends with the recording. One that stops well short of its
                        # running time broke off, and carries on from where it got to.
                        state["pos"] += pace.media
                        if length > 0 and 0 < state["pos"] < length - 10 and state["resumes"] < 5:
                            state["resumes"] += 1
                            log(f"proxy: the recording broke off at {state['pos']:.0f}s of {length:.0f}s; carrying on")
                            time.sleep(1)
                            continue
                        state["finished"] = True
                        break
                    duds = duds + 1 if seg < 100000 else 0
                    if duds >= 40:            # source dead for a long stretch -> stop
                        log("proxy: source not delivering; ending stream")
                        break
                    time.sleep(0.25 if duds else 0.05)    # brief pause, then respawn at live edge
                done.set()

            rt = threading.Thread(target=reader, daemon=True)
            rt.start()
            # HOLD-DELAY (DVR-style time-shift): release only bytes that arrived >= `hold` seconds
            # ago. In steady state this just delivers the stream `hold` seconds late (so the
            # receiver sits ~hold behind the true live edge, reading already-settled content like a
            # PC player does). The payoff is during a SOURCE STALL: no new bytes arrive, but the
            # "arrived >= hold ago" cutoff keeps advancing through the reserve already in Q, so the
            # server KEEPS FEEDING the receiver and it never underruns for stalls shorter than hold.
            # No receiver-side seeking needed (that fought mpegts and caused reload storms).
            _PUSH.update(sent=0, media=0.0, queued=0, since=time.monotonic(), finished=False)
            _told = time.monotonic()
            try:
                while True:
                    cutoff = time.monotonic() - _hold()
                    out = []
                    with qlock:
                        while Q and (Q[0][0] <= cutoff or done.is_set()):
                            c = Q.popleft()[1]
                            state["reader_bytes"] -= len(c)
                            out.append(c)
                            if len(out) >= 64:
                                break
                    if out:
                        for c in out:
                            self.wfile.write(c)
                            state["grand"] += len(c)
                        _PUSH["sent"] = state["grand"]
                    if time.monotonic() - _told >= 60:
                        # What the television has taken against what the source delivered: a
                        # queue that grows is a television that is not keeping up.
                        _told = time.monotonic()
                        _el = _told - _PUSH["since"]
                        log(f"proxy: television took {state['grand'] // 1024}KB in {_el:.0f}s "
                            f"({state['grand'] * 8 / max(1.0, _el) / 1e6:.1f} Mbit/s); source delivered "
                            f"{_PUSH['media']:.0f}s of media; {state['reader_bytes'] // 1024}KB waiting")
                    elif done.is_set() and not out:
                        _PUSH["finished"] = bool(state.get("finished"))
                        break                 # source over or dead, and reserve drained
                    elif not out:
                        time.sleep(0.03)      # nothing aged past the hold window yet
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass                          # the receiver/TV closed the connection
            finally:
                done.set()                    # stop the reader
            log(f"proxy: stream ended (sent {state['grand']} bytes over {state['gen']} streamlink runs)")

    return LiveHandler


def _proxy_playlist_note(text):
    """Secret-free one-line description of a playlist the proxy served, to diagnose why a receiver
    rejects a load (media vs master, low-latency parts, fragmented-MP4, codecs, encryption). No URIs are
    included, so no signed query strings reach the log."""
    bits = ["master" if "#EXT-X-STREAM-INF" in text else "media"]
    if bits[0] == "master":
        codecs = re.findall(r'CODECS="([^"]+)"', text)
        if codecs:
            bits.append("codecs=" + ",".join(sorted({c.strip() for cs in codecs for c in cs.split(",")}))[:48])
    else:
        bits.append(f"segs={text.count('#EXTINF')}")
    if "#EXT-X-PART" in text or "#EXT-X-PRELOAD-HINT" in text:
        bits.append("LL")
    if "#EXT-X-MAP" in text:
        bits.append("fMP4")
    km = re.search(r"#EXT-X-KEY:[^\n]*METHOD=([A-Z0-9-]+)", text)
    if km:
        bits.append("enc=" + km.group(1))
    if "#EXT-X-ENDLIST" in text:
        bits.append("VOD")
    return " ".join(bits)


def _ll_fetch_url(source, req_path):
    """Build the origin URL for a low-latency playlist request: keep the source's own query (token) but
    drop any stale _HLS_msn/_HLS_part/_HLS_skip baked into it, and append only the receiver's current ones
    (from req_path). Duplicate _HLS_msn makes the origin replay the sniffed sequence and the stream stalls."""
    base, _, sq = source.partition("?")
    keep = "&".join(kv for kv in sq.split("&") if kv and not kv.split("=", 1)[0].startswith("_HLS_"))
    fwd = ""
    if "?" in req_path:
        fwd = "&".join(kv for kv in req_path.split("?", 1)[1].split("&") if kv.split("=", 1)[0].startswith("_HLS_"))
    q = "&".join(x for x in (keep, fwd) if x)
    return base + ("?" + q if q else "")


def _absolutize_mpd(text, manifest_url):
    """A DASH manifest served from the proxy must keep resolving its media against the source, not the
    proxy: a player resolves relative URLs from wherever it fetched the manifest. Top-level relative
    BaseURLs (direct under <MPD>, i.e. before the first Period) are joined onto the manifest URL; a
    manifest with no top-level base gets the manifest URL injected as one, which restores the original
    resolution root for everything deeper (a root-relative path keeps the source host, a
    directory-relative one the manifest's directory, and an absolute URL is never affected)."""
    from xml.sax.saxutils import escape, unescape
    m = re.search(r"<MPD\b[^>]*>", text)
    if not m:
        return text
    top_end = text.find("<Period")
    if top_end < 0:
        top_end = len(text)
    top = text[m.end():top_end]
    base_re = re.compile(r"(<BaseURL[^>]*>)([^<]*)(</BaseURL>)")
    tops = [t.strip() for _o, t, _c in base_re.findall(top)]
    if any(t and "://" not in unescape(t) for t in tops):
        def _fix(mo):
            t = unescape(mo.group(2).strip())
            if not t or "://" in t:
                return mo.group(0)
            return mo.group(1) + escape(urllib.parse.urljoin(manifest_url, t)) + mo.group(3)
        return text[:m.end()] + base_re.sub(_fix, top) + text[top_end:]
    if any(tops):
        return text                      # top-level bases are absolute; nothing resolves off the proxy
    return text[:m.end()] + "<BaseURL>" + escape(manifest_url) + "</BaseURL>" + text[m.end():]


def _mpd_video_heights(text):
    """Distinct video heights a DASH manifest offers, tallest first. Representations carry height=;
    audio ones carry none, and AdaptationSet-level maxHeight is a different (capitalised) attribute."""
    return sorted({int(h) for h in re.findall(r'\bheight="(\d+)"', text)}, reverse=True)


def _mpd_filter_height(text, height):
    """The manifest reduced to the video Representations at the chosen height (every codec at that
    height stays, so the player still picks one it can decode); audio is untouched. When no
    Representation matches, the full manifest comes back: a stale pick must not black out the cast."""
    blocks = re.compile(r"<Representation\b[^>]*?/>|<Representation\b.*?</Representation>", re.S)
    hexp = re.compile(r'\bheight="(\d+)"')
    if not any(m and int(m.group(1)) == height
               for m in (hexp.search(b) for b in blocks.findall(text))):
        return text
    def _keep(mo):
        m = hexp.search(mo.group(0))
        return mo.group(0) if (not m or int(m.group(1)) == height) else ""
    return blocks.sub(_keep, text)


def make_hls_proxy(source_url, hdr_map, tv="", media_kind="hls", quality="", fallbacks=None,
                   dvr_urls=None, dvr_anchor=None, relink=None, ladder=None):
    """Authenticating reverse-proxy for the receiver. Injects the sniffed headers/token the CDN
    requires and adds Access-Control-Allow-Origin so the https receiver can fetch this http LAN
    endpoint. media_kind 'hls' rewrites every playlist URL to route back through here (so segments and
    nested playlists inherit those headers + CORS); 'file' streams a direct media file at /live.<ext>
    and forwards byte-range requests so the receiver can seek; 'dash' serves the manifest at /live.mpd
    with its media addresses pointed back here (see _relay_mpd), so segments come through as well.
    relink() resolves the page again and returns the new source URL. The proxy calls it when the
    source refuses the URL being served, since a signed URL can stop being accepted mid-cast.
    ladder is the source's renditions (see _hls_ladder). A receiver that asks for /live.m3u8 with
    all=1 gets a master that lists them, and each one is served at /v/<name>.m3u8. relink() also
    updates their urls."""
    rungs = {f["name"]: f for f in (ladder or {}).get("rungs", [])}
    HDRS = dict(hdr_map or {})
    HDRS.setdefault("User-Agent", "Mozilla/5.0")
    # Mimic a browser's in-player fetch. Some CDNs hotlink-protect their segments by requiring the
    # Sec-Fetch-* headers a real player request carries (they 403/decoy anything that looks like a
    # non-browser fetch), even with no token or cookie. Sec-Fetch-Site must MATCH what a browser sends:
    # same-origin when the player and the media share a host, else cross-site (a mismatched value can trip
    # the check). Derive it from the sniffed Referer vs the media host; default same-origin when there's no
    # Referer (an in-player same-origin fetch, e.g. the player embedded on its own CDN). setdefault -> a
    # sniffed value still wins.
    HDRS.setdefault("Accept", "*/*")
    _ref = next((v for k, v in HDRS.items() if k.lower() == "referer"), "")
    _mh = urllib.parse.urlsplit(source_url).netloc
    HDRS.setdefault("Sec-Fetch-Site",
                    "cross-site" if (_ref and urllib.parse.urlsplit(_ref).netloc != _mh) else "same-origin")
    HDRS.setdefault("Sec-Fetch-Mode", "cors")
    HDRS.setdefault("Sec-Fetch-Dest", "empty")

    # Keep-alive session: reuse CDN connections so each segment doesn't pay a fresh TLS handshake
    # (per-segment handshakes add latency that can stall playback). Falls back to urllib if the
    # requests library is unavailable.
    class _UpstreamError(Exception):
        def __init__(self, code): self.code = code
    try:
        import requests
        _sess = requests.Session()
        # curl_cffi fetches with a real browser's TLS/HTTP2 fingerprint, which a CDN bot-check that
        # refuses a plain HTTP client accepts. Hosts signal that refusal as 403 or 410. Optional
        # dependency: when it's absent the refusal stands (no retry).
        try:
            from curl_cffi import requests as _cffi_requests
        except Exception:
            _cffi_requests = None
        _cffi_local = threading.local()

        def _cffi_sess():
            """This thread's browser-like TLS session (one per thread: segments fetched ahead run in
            threads of their own), or None when curl_cffi is not installed."""
            if _cffi_requests is None:
                return None
            s = getattr(_cffi_local, "sess", None)
            if s is None:
                s = _cffi_local.sess = _cffi_requests.Session()
            return s

        class _Resp:
            # .read() over iter_content (curl_cffi exposes the streamed body only there, not via .content):
            # read(-1) drains the whole body, read(n>=0) yields the next chunk.
            def __init__(self, r):
                self.headers = r.headers; self.url = getattr(r, "url", None)
                self._it = r.iter_content(chunk_size=65536)
            def read(self, n=-1):
                if n is None or n < 0:
                    return b"".join(self._it)
                try:
                    return next(self._it)
                except StopIteration:
                    return b""

        # Headers the browser impersonation sets itself to match its fingerprint - our sniffed values would
        # desync it, so on the retry keep only the request-specific ones (Referer/Origin/Cookie/...).
        _IMPERSONATE_OWNS = ("user-agent", "accept", "accept-encoding", "accept-language",
                             "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest")

        def _fetch(url, timeout=10):
            r = _sess.get(url, headers=HDRS, stream=True, timeout=timeout)
            if r.status_code in (403, 410) and _cffi_sess() is not None:
                r.close()
                hdrs = _scope_headers(url, {k: v for k, v in HDRS.items() if k.lower() not in _IMPERSONATE_OWNS})
                r = _cffi_sess().get(url, headers=hdrs, stream=True, timeout=timeout, impersonate="chrome")
            if r.status_code >= 400:
                code = r.status_code; r.close(); raise _UpstreamError(code)
            return _Resp(r)

        def _fetch_ranged(url, range_hdr, timeout=15):
            h = dict(HDRS)
            if range_hdr:
                h["Range"] = range_hdr
            r = _sess.get(url, headers=h, stream=True, timeout=timeout)
            if r.status_code in (403, 410) and _cffi_sess() is not None:
                r.close()
                ch = _scope_headers(url, {k: v for k, v in h.items() if k.lower() not in _IMPERSONATE_OWNS})
                r = _cffi_sess().get(url, headers=ch, stream=True, timeout=timeout, impersonate="chrome")
            return r.status_code, r.headers, r.iter_content(65536), r
    except ImportError:
        def _fetch(url, timeout=10):
            try:
                return urllib.request.urlopen(urllib.request.Request(url, headers=HDRS), timeout=timeout)
            except urllib.error.HTTPError as e:
                raise _UpstreamError(e.code)

        def _fetch_ranged(url, range_hdr, timeout=15):
            h = dict(HDRS)
            if range_hdr:
                h["Range"] = range_hdr
            try:
                r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)
                status = r.getcode() or 200
            except urllib.error.HTTPError as e:
                status, r = e.code, e
            def _it():
                while True:
                    c = r.read(65536)
                    if not c:
                        break
                    yield c
            return status, r.headers, _it(), r

    # Relays a DASH manifest's media through this proxy. Each absolute http(s) BaseURL becomes
    # /d/<key>/, where the key is the directory that BaseURL names, base64url-encoded, and
    # /d/<key>/<rest> fetches <rest> from that directory. The media then reaches the receiver over
    # the same route as the manifest. The manifest's Location and PatchLocation elements are dropped,
    # so the receiver keeps refreshing it here. A manifest whose segments or nested BaseURLs climb
    # out of their directory (a root-relative path, a ../ step, an absolute address) is served
    # unchanged, and the receiver fetches its media directly.
    def _relay_mpd(text):
        from xml.sax.saxutils import escape, unescape
        if (re.search(r"""\b(?:media|initialization|sourceURL)=["'](?:/|[a-zA-Z][\w+.-]*://|[^"']*\.\./)""", text)
                or re.search(r"<BaseURL[^>]*>\s*(?:/|[^<]*\.\./)", text)):
            if not dbg.get("dash_direct"):
                dbg["dash_direct"] = True
                log("proxy: the DASH manifest names its segments outside their directory, so the receiver fetches them directly")
            return text
        def _base(mo):
            u = unescape(mo.group(2).strip())
            if not re.match(r"https?://", u):
                return mo.group(0)
            key = base64.urlsafe_b64encode(urllib.parse.urljoin(u, ".").encode()).decode().rstrip("=")
            return mo.group(1) + escape(f"/d/{key}/") + mo.group(3)
        text = re.sub(r"<(Patch)?Location\b[^>]*>[^<]*</(Patch)?Location>", "", text)
        return re.sub(r"(<BaseURL[^>]*>)([^<]*)(</BaseURL>)", _base, text)

    def _relayed_url(path, query):
        """The source address of a /d/<key>/<rest> request, or '' when the key names no http(s)
        directory."""
        key, _, rest = path[3:].partition("/")
        try:
            base = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)).decode()
        except (ValueError, UnicodeDecodeError):
            return ""
        if not re.match(r"https?://[^/]+/", base) or not rest or ".." in urllib.parse.unquote(rest).split("/"):
            return ""
        return base + rest + (("?" + query) if query else "")

    def _rewrite(text, base):
        # point every URL (segment, variant, key, map) at /p?u=<absolute> so it stays proxied
        out, segs, durs, dur = [], [], [], 0.0
        for ln in text.splitlines():
            s = ln.rstrip("\r")
            if not s.strip():
                out.append(s); continue
            if s.startswith("#"):
                m = re.search(r'URI="([^"]+)"', s)
                if m:
                    au = urllib.parse.urljoin(base, m.group(1))
                    s = s[:m.start(1)] + "/p?u=" + urllib.parse.quote(au, safe="") + s[m.end(1):]
                elif s.startswith("#EXTINF:"):
                    try:
                        dur = float(s[8:].split(",", 1)[0])
                    except ValueError:
                        dur = 0.0
                out.append(s); continue
            au = urllib.parse.urljoin(base, s.strip())
            segs.append(au)
            durs.append(dur)
            dur = 0.0
            out.append("/p?u=" + urllib.parse.quote(au, safe=""))
        if "#EXTINF" in text:
            _ahead_listed(segs, durs)  # a media playlist: its order is what gets fetched ahead
        return "\n".join(out) + "\n"

    # --- Segments fetched ahead of the one being served --------------------------------------------
    # The receiver asks for one segment at a time and waits for it, so a source that takes seconds
    # to answer each request, however small the segment, starves playback that its throughput would
    # carry. While one segment is served, the next few the listing names are fetched into memory
    # and handed over from there when asked for. Only segments a listing served here names are
    # fetched, so a live listing is never asked for one it has not announced.
    AHEAD_N = 4                      # segments in flight beyond the one being served
    AHEAD_KEEP = 64 * 1024 * 1024    # bytes held for segments fetched and not yet asked for
    _ahead = {"order": [], "index": {}, "dur": {}, "held": OrderedDict(), "busy": set(), "bytes": 0,
              "lock": threading.Lock()}

    class _Held:
        """A segment already in memory, read like a response."""
        def __init__(self, data, headers):
            self.headers, self._data, self._at = headers, data, 0

        def read(self, n=-1):
            if n is None or n < 0:
                out, self._at = self._data[self._at:], len(self._data)
            else:
                out = self._data[self._at:self._at + n]
                self._at += len(out)
            return out

    def _ahead_listed(urls, durs):
        """Remember the order the listing served last names its segments in, and their lengths."""
        with _ahead["lock"]:
            _ahead["order"] = urls
            _ahead["index"] = {u: i for i, u in enumerate(urls)}
            _ahead["dur"] = {u: d for u, d in zip(urls, durs)}

    def _ahead_fetch(u):
        try:
            r = _fetch(u, timeout=20)
            data = r.read(-1)
            hdrs = {"Content-Type": r.headers.get("Content-Type", "") or ""}
        except Exception:
            data = None                # the request made when it is asked for reports the failure
        with _ahead["lock"]:
            _ahead["busy"].discard(u)
            if data is None or u not in _ahead["index"]:
                return
            _ahead["held"][u] = (data, hdrs)
            _ahead["bytes"] += len(data)
            while _ahead["bytes"] > AHEAD_KEEP and len(_ahead["held"]) > 1:
                _old, (_d, _h) = _ahead["held"].popitem(last=False)
                _ahead["bytes"] -= len(_d)

    def _ahead_take(u):
        """The segment u from memory when it was fetched ahead, else None. Either way the segments
        listed after it start fetching, and the ones held from before it are let go."""
        with _ahead["lock"]:
            held = _ahead["held"].pop(u, None)
            if held:
                _ahead["bytes"] -= len(held[0])
            i = _ahead["index"].get(u)
            todo = []
            if i is not None:
                for nxt in _ahead["order"][i + 1:i + 1 + AHEAD_N]:
                    if nxt not in _ahead["held"] and nxt not in _ahead["busy"]:
                        _ahead["busy"].add(nxt)
                        todo.append(nxt)
                for past in [k for k in _ahead["held"] if _ahead["index"].get(k, i) < i]:
                    _ahead["bytes"] -= len(_ahead["held"].pop(past)[0])
        for nxt in todo:
            threading.Thread(target=_ahead_fetch, args=(nxt,), daemon=True).start()
        return _Held(*held) if held else None

    def _qparam(path, key):
        """Every value for a query key, unquoted without parse_qs's +->space rule - a proxied segment url
        can carry a literal '+' in a base64 signature that '+'->space would corrupt into a 404."""
        qs = path.split("?", 1)[1] if "?" in path else ""
        return [urllib.parse.unquote(kv[len(key) + 1:]) for kv in qs.split("&") if kv.startswith(key + "=")]

    dbg = {"m3u8": False, "seg": False, "segn": 0, "refused": False, "err": 0, "dewrap": False, "frange": 0, "paths": set(), "rungs": set(),
           "ahead": False}   # log the first of each event only once
    cur = {"src": source_url}      # the playlist being served; recovery below may move it to a fallback
    _spawned = time.monotonic()
    _fallbacks = [f for f in (fallbacks or []) if isinstance(f, str) and f.startswith(("http://", "https://"))]
    _relink_lock = threading.Lock()
    _relink_at = [0.0]

    def _relink_src(stale, name=""):
        """The source url to serve once `stale` is refused: newly resolved from the page, or '' when
        there is none. name is the rendition it belongs to, or '' for the source itself. Requests
        refused together share one resolve, and a new one runs at most every 20s."""
        now_at = lambda: rungs[name]["url"] if name else cur["src"]
        with _relink_lock:
            if now_at() != stale:
                return now_at()            # a request refused at the same time already resolved it
            if not relink or time.monotonic() - _relink_at[0] < 20:
                return ""
            _relink_at[0] = time.monotonic()
            src = relink() or ""
            if src:
                cur["src"] = src
            src = src and now_at()
            if src and src != stale:
                log(f"proxy: source url refused; resolved the page again -> "
                    f"{_redact_url(src).rsplit('/', 1)[-1][:40]}")
                return src
            log("proxy: source url refused; resolving the page again gave no new url")
            return ""

    # --- The live tail of a window stitched to the live edge -------------------------------------
    # The source serves a live segment for only a few minutes after it leaves its listing, while
    # the window has to offer every one of them until the cast ends. So the listing is read here
    # every second, each new segment is fetched the moment it is known and written under the tail
    # cache, and /t/<seq> serves it from there. The segment the source announces ahead of listing
    # it is fetched as well: it arrives as it is produced, which puts its last byte in the cache
    # the moment the segment ends.
    def _tail_source_text():
        """The live listing, from a url re-resolved from the page once this one is refused."""
        try:
            return _fetch(cur["src"], timeout=6).read().decode("utf-8", "replace")
        except _UpstreamError:
            _fresh = _relink_src(cur["src"])
            if not _fresh:
                raise
            return _fetch(_fresh, timeout=6).read().decode("utf-8", "replace")

    def _tail_fetch(seq, out=None, begin=None):
        """Fetch tail segment `seq` into the cache, handing each piece to `out` as it arrives when a
        receiver is waiting on it; begin() is called ahead of the first piece, so the response's
        status can wait for the fetch to produce something. The entry is already marked busy by
        the caller. True once the file is complete."""
        _ent = (_REPLAY["tail"] or {}).get(seq)
        _path = os.path.join(_win_cache_dir(), f"{seq}.ts")
        _n = 0
        try:
            if not _ent:
                raise _UpstreamError(404)
            with _WIN["cv"]:
                _WIN["tried"][seq] = _ent[0]
            os.makedirs(os.path.dirname(_path), exist_ok=True)
            with open(_path, "wb") as f:
                r = _fetch(_ent[0], timeout=12)
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    f.flush()
                    _n += len(chunk)
                    if out is not None:
                        # A receiver that stops reading (it moved elsewhere) does not stop the
                        # fetch: the segment is kept for whenever it is asked for again.
                        try:
                            if begin is not None:
                                begin()
                                begin = None
                            out.write(chunk)
                            if time.monotonic() - _SEG_SERVED["at"] > 0.5:
                                _SEG_SERVED["at"] = time.monotonic()
                        except OSError:
                            out = None
                    with _WIN["cv"]:
                        _WIN["size"][seq] = _n
                        _WIN["cv"].notify_all()
            if _n == 0:
                raise _UpstreamError(204)
            with _WIN["cv"]:
                _WIN["state"][seq] = "done"
                _WIN["bytes"] += _n
                _WIN["cv"].notify_all()
            return True
        except Exception as e:
            with _WIN["cv"]:
                _WIN["tries"][seq] = _WIN["tries"].get(seq, 0) + 1
                _WIN["state"][seq] = "wait" if _WIN["tries"][seq] < 3 else "fail"
                _WIN["size"].pop(seq, None)
                _WIN["failed"] += 1
                _nf = _WIN["failed"]
                _WIN["cv"].notify_all()
            try:
                os.remove(_path)
            except OSError:
                pass
            if _nf <= 5 or _nf % 50 == 0:
                _why = e.code if isinstance(e, _UpstreamError) else type(e).__name__
                log(f"proxy: tail segment {seq} could not be fetched ({_why}); {_nf} so far")
            return False

    def _tail_worker():
        """Fetches the tail segments nothing has reached for yet, newest first: the edge is what is
        being played, and the rest has minutes before the source stops serving it."""
        while True:
            with _WIN["cv"]:
                while True:
                    _pend = [k for k, v in _WIN["state"].items() if v == "wait"]
                    if _pend or _WIN["stop"]:
                        break
                    _WIN["cv"].wait(1.0)
                if _WIN["stop"]:
                    return
                _seq = max(_pend)
                _WIN["state"][_seq] = "busy"
                _WIN["size"][_seq] = 0
            _tail_fetch(_seq)

    def _tail_serve(seq, h):
        """Answer a receiver's request for tail segment `seq` from the cache, following the file as
        a worker fills it, or fetching the segment here when nobody has yet. An error status goes
        out while nothing has been sent; once the body has begun, a failure ends the connection
        and the receiver's retry gets it again."""
        _path = os.path.join(_win_cache_dir(), f"{seq}.ts")
        with _WIN["cv"]:
            _st = _WIN["state"].get(seq)
            if _st in (None, "wait", "fail"):
                _WIN["state"][seq] = "busy"
                _WIN["size"][seq] = 0
                _st = "mine"

        def _head(length=None):
            h.send_response(200)
            h.send_header("Content-Type", "video/mp2t")
            h._cors(([("Content-Length", str(length))] if length is not None else []) + [("Connection", "close")])
            h.end_headers()

        # The time the receiver's end took the bytes, kept apart from the time spent waiting on
        # the source: the link's own pace, whichever way the segment was served.
        _wr = {"t": 0.0, "n": 0}

        def _put(chunk):
            _t = time.monotonic()
            h.wfile.write(chunk)
            _wr["t"] += time.monotonic() - _t
            _wr["n"] += len(chunk)

        def _sample():
            _ent = (_REPLAY["tail"] or {}).get(seq)
            _link_sample(_wr["n"], _wr["t"], _ent[1] if _ent else 0)

        if _st == "done":
            _n = os.path.getsize(_path)
            _head(_n)
            try:
                with open(_path, "rb") as f:
                    while True:
                        chunk = f.read(262144)
                        if not chunk:
                            break
                        _put(chunk)
                _t = time.monotonic()
                _await_drain(h.connection)
                _wr["t"] += time.monotonic() - _t
            finally:
                _sample()
            _SEG_SERVED["at"] = time.monotonic()
            return
        if _st == "mine":
            _begun = []
            if not _tail_fetch(seq, h.wfile, lambda: (_head(), _begun.append(1))) and not _begun:
                h.send_error(502)
            _SEG_SERVED["at"] = time.monotonic()
            return
        # Being fetched by a worker: hand over what has landed, then each piece as it does. The
        # worker creates the file right after marking the entry busy; wait for that.
        _until = time.monotonic() + 15.0
        while not os.path.exists(_path) and time.monotonic() < _until:
            with _WIN["cv"]:
                if _WIN["state"].get(seq) != "busy":
                    break
                _WIN["cv"].wait(0.1)
        with _WIN["cv"]:
            _st = _WIN["state"].get(seq)
        if _st == "done" and os.path.exists(_path):
            _tail_serve(seq, h)             # it completed while this waited
            return
        if _st != "busy" or not os.path.exists(_path):
            h.send_error(502)              # the fetch failed; the receiver's retry fetches it here
            return
        _head()
        _sent = 0
        try:
            with open(_path, "rb") as f:
                while True:
                    with _WIN["cv"]:
                        while _WIN["state"].get(seq) == "busy" and _WIN["size"].get(seq, 0) <= _sent:
                            _WIN["cv"].wait(0.2)
                        _st, _have = _WIN["state"].get(seq), _WIN["size"].get(seq, 0)
                    if _st not in ("busy", "done"):
                        return
                    chunk = f.read(262144)
                    if chunk:
                        _put(chunk)
                        _sent += len(chunk)
                        _SEG_SERVED["at"] = time.monotonic()
                    elif _st == "done" and _sent >= _have:
                        _t = time.monotonic()
                        _await_drain(h.connection)
                        _wr["t"] += time.monotonic() - _t
                        return
        finally:
            _sample()

    def _tail_keeper():
        """Builds the window and keeps it growing: the recording as it stands when the cast starts,
        read once, as the base; then the live listing read every second, each segment it adds
        fetched as it appears."""
        _rt = ""
        for _ in range(3):
            try:
                _rt = _fetch(_REPLAY["rec"], timeout=8).read().decode("utf-8", "replace")
            except Exception:
                _rt = ""
            if _rt.lstrip().startswith("#EXTM3U"):
                break
            time.sleep(1.0)
        _b = (_stitch_base(_rt, _REPLAY["rec"]) if _rt.lstrip().startswith("#EXTM3U")
              else {"lines": [], "dur": 0.0, "end": None, "n": 0})
        with _WIN["cv"]:
            _REPLAY["base"] = _b
            _REPLAY["tail"] = OrderedDict()
        if _b["n"]:
            log(f"proxy: window base is {_b['n']} recording segments, {_b['dur'] / 3600:.2f}h, "
                f"ending {_b['end'].strftime('%H:%M:%S') if _b['end'] else '?'} UTC")
        else:
            log("proxy: the recording could not be read; the window starts at the live edge")
        for _ in range(2):
            threading.Thread(target=_tail_worker, daemon=True).start()
        _err_at, _rep_at, _ended = 0.0, time.monotonic(), False
        while not _WIN["stop"]:
            _t0 = time.monotonic()
            try:
                _text = _tail_source_text()
            except Exception as e:
                _text = ""
                if time.monotonic() - _err_at > 60:
                    _err_at = time.monotonic()
                    _why = e.code if isinstance(e, _UpstreamError) else type(e).__name__
                    log(f"proxy: the live listing could not be read ({_why}); the tail waits")
            if _text.lstrip().startswith("#EXTM3U"):
                with _WIN["cv"]:
                    _tail = _REPLAY["tail"]
                    _was, _n0 = _REPLAY["tail_seq"], len(_tail)
                    _REPLAY["tail_seq"] = _stitch_tail(_text, cur["src"], _b["end"], _tail, _was)
                    _tail_announce(_text, cur["src"], _tail, _REPLAY["tail_seq"])
                    for _sq, _e in _tail.items():
                        _st = _WIN["state"].get(_sq)
                        if _st is None or (_st == "fail" and _WIN["tried"].get(_sq) != _e[0]):
                            _WIN["state"][_sq] = "wait"
                    if _was < 0 and _REPLAY["tail_seq"] >= 0:
                        _t0s = next(iter(_tail.values()))[2]
                        log(f"proxy: live tail starts at sequence {next(iter(_tail))}"
                            + (f", {_t0s.strftime('%H:%M:%S')} UTC" if _t0s else ""))
                    if len(_tail) != _n0 or _REPLAY["tail_seq"] != _was or not _REPLAY["rec_text"]:
                        _REPLAY["rec_text"] = _stitched_text(_b, _tail)
                        _REPLAY["rec_dur"] = _b["dur"] + sum(e[1] for e in _tail.values())
                    _WIN["cv"].notify_all()
                if "#EXT-X-ENDLIST" in _text and not _ended:
                    _ended = True
                    log("proxy: the broadcast ended; the window stays as it is")
                    _WIN["ended_at"] = time.monotonic()
            if time.monotonic() - _rep_at > 600:
                _rep_at = time.monotonic()
                with _WIN["cv"]:
                    _kept = sum(1 for v in _WIN["state"].values() if v == "done")
                    _gb, _nf = _WIN["bytes"] / 1e9, _WIN["failed"]
                log(f"proxy: the tail holds {_kept} live segments, {_gb:.2f} GB on disk"
                    + (f"; {_nf} could not be fetched" if _nf else ""))
            time.sleep(max(0.2, (5.0 if _ended else 1.0) - (time.monotonic() - _t0)))

    if _REPLAY["rec"] and _REPLAY["stitch"]:
        threading.Thread(target=_tail_keeper, daemon=True).start()
    # A replayed window names its segments by number, and each rendition builds their urls from one of
    # its own: the anchor's for the source, and for the others the last segment of their live listing.
    _gen = {}          # rendition -> media generation that last answered, as a signed offset from its template's
    _tpls = {}

    def _other_generations(path, url):
        """(offset, url) of the segment served at path in the media generations around the one url
        names. A day of broadcast spans several of them, and each refuses the numbers that are not its
        own. Refusal is all a wrong one returns, so its neighbours can be asked in turn: earlier for the
        stretch before the anchor, later for the stretch after it. The one that answers is remembered in
        _gen, since the next segment asked for is usually beside it."""
        was = _gen.get(path[3:].rpartition("/")[0], 0)
        base = _lmt_in(url) - was
        for i in range(1, 7):
            for d in (-i, i):
                yield was + d, _lmt_url(url, base + was + d)

    def _seg_template(name):
        if not name:
            return _REPLAY["anchor"]["tpl"]
        if name in rungs and name not in _tpls:
            text = _fetch(rungs[name]["url"], timeout=8).read().decode("utf-8", "replace")
            segs = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
            if segs and _seq_in(segs[-1]):
                _tpls[name] = urllib.parse.urljoin(rungs[name]["url"], segs[-1])
        return _tpls.get(name, "")

    _dvrs = [f for f in (dvr_urls or []) if isinstance(f, str) and f.startswith(("http://", "https://"))]
    _dvr = {"src": None, "text": None, "at": 0.0}   # resolved recording playlist, briefly cached
    if dvr_anchor:
        _REPLAY.update(anchor=dvr_anchor, t0=time.monotonic())

    # In-flight direct-file responses. Seeking makes the receiver stop reading the response it has and
    # open a new range request, so the old one is left blocked writing to a socket nobody drains while
    # still holding its upstream connection. Hosts that serve a limited number of connections at a time
    # then keep the new request waiting, which shows up as a seek that hangs. Each new file request
    # therefore supersedes the ones the receiver left behind.
    _files, _files_lock, _files_seq = {}, threading.Lock(), [0]

    def _claim_file_stream(sock):
        """Register this response and drop the ones the receiver stopped reading. A stream still
        delivering bytes is left alone, so a player that fetches over several connections keeps them."""
        now = time.monotonic()
        with _files_lock:
            _files_seq[0] += 1
            for st in _files.values():
                if st["sock"] is sock or now - st["wrote"] < 1:
                    continue
                st["live"] = False
                if st["up"] is not None:
                    try:
                        st["up"].close()           # hand the upstream connection back
                    except Exception:
                        pass
                try:
                    st["sock"].shutdown(socket.SHUT_RDWR)   # release a write that nobody is reading
                except OSError:
                    pass
            _files[_files_seq[0]] = {"sock": sock, "up": None, "live": True, "wrote": now}
            return _files_seq[0]

    def _track_file_stream(fid, up):
        """Attach the upstream response to a claimed stream; False once it has been superseded."""
        with _files_lock:
            st = _files.get(fid)
            if st is None:
                return False
            st["up"] = up
            return st["live"]

    def _file_stream_tick(fid):
        """Mark progress on a stream and report whether it is still wanted."""
        with _files_lock:
            st = _files.get(fid)
            if st is None:
                return False
            st["wrote"] = time.monotonic()
            return st["live"]

    def _drop_file_stream(fid, up):
        with _files_lock:
            _files.pop(fid, None)
        if up is not None:
            try:
                up.close()
            except Exception:
                pass

    def _align_to_request(req_range, status, uh):
        """Ranging headers to answer with, plus how many leading bytes to drop, when the host starts a
        range response earlier than asked (some ignore Range and send the file from the top). Keeping
        the receiver's own offsets is what lets it seek: bytes delivered under the wrong offset decode
        at the wrong timestamp, leaving the playhead in a hole. Returns (status, range, length, skip)."""
        crange, clen = uh.get("Content-Range"), uh.get("Content-Length")
        m = re.match(r"bytes=(\d+)-", req_range or "")
        if not m:
            return status, crange, clen, 0
        want = int(m.group(1))
        got = re.match(r"bytes\s+(\d+)-\d*/(\d+|\*)", crange or "")
        if got:
            start, total = int(got.group(1)), (None if got.group(2) == "*" else int(got.group(2)))
        elif status == 200:
            start = 0
            total = int(clen) if (clen or "").isdigit() else None
        else:
            return status, crange, clen, 0
        if start >= want:
            return status, crange, clen, 0
        skip = want - start
        if total is None:
            return status, crange, clen, skip
        return 206, f"bytes {want}-{total - 1}/{total}", str(total - want), skip

    class HlsProxy(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")
        def _cors(self, extra=()):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
        def do_OPTIONS(self):
            self.send_response(204); self._cors(); self.send_header("Content-Length", "0"); self.end_headers()
        def _source_url(self, p):
            """(url, 0) of the source's file behind the path p served here, or ("", status) when it
            names none."""
            if p.startswith("/s/"):
                # A replay's playlist names its segments by number alone, so the url is built
                # back here from the one the anchor was taken from, under whichever of the
                # source's generations last answered: a listing spanning a day crosses several,
                # in both directions from where it was anchored.
                if not _REPLAY["anchor"]:
                    return "", 404
                # /s/<name>/<number> is the segment of one of the source's renditions.
                _of, _, _num = p[3:].rpartition("/")
                _tpl = _seg_template(_of)
                if not _tpl:
                    return "", 404
                try:
                    u = _seq_url(_tpl, int(_num))
                except ValueError:
                    return "", 400
                if _gen.get(_of):
                    u = _lmt_url(u, _lmt_in(u) + _gen[_of])
                return u, 0
            if p.startswith("/d/"):
                # A DASH segment under one of the manifest's relayed BaseURLs.
                u = _relayed_url(p, self.path.split("?", 1)[1] if "?" in self.path else "")
            elif p.startswith("/r/"):
                # A segment of the window, named by its file under the recording's playlist.
                if not _REPLAY["rec"] or "/" in p[3:] or ".." in p:
                    return "", 404
                u = urllib.parse.urljoin(_REPLAY["rec"], p[3:])
            else:
                u = (_qparam(self.path, "u") or [""])[0] if p == "/p" else ""
            return (u, 0) if u else ("", 400)

        def do_HEAD(self):
            # The player sends HEAD to learn a segment's type when the url has no media extension,
            # as with the /p?u= and /s/ urls served here. The type comes from the source through a
            # request for its first bytes, since not every host answers HEAD, and from those bytes
            # when the source names no media type.
            if self._foreign():
                self.send_error(403); return
            u, _bad = self._source_url(self.path.split("?", 1)[0])
            name = (u or self.path).split("?")[0].lower()
            ct, head = "", b""
            if u and not name.endswith(".m3u8"):
                _p = self.path.split("?", 1)[0]
                _asked = [u]
                if _p.startswith("/s/") and _lmt_in(u):
                    _asked += [alt for _, alt in _other_generations(_p, u)]
                for _src in _asked:
                    try:
                        status, uh, body_it, up = _fetch_ranged(_src, "bytes=0-65535", timeout=8)
                        try:
                            if status < 400:
                                ct = uh.get("Content-Type") or ""
                                for chunk in body_it:
                                    head += chunk
                                    if len(head) >= 65536:
                                        break
                        finally:
                            up.close()
                    except _UpstreamError as e:
                        status = e.code
                    except Exception:
                        break
                    if status != 404:
                        break
            if (not ct) or "text/html" in ct or "octet-stream" in ct or ct.startswith("image/"):
                ct = ("application/vnd.apple.mpegurl" if name.endswith(".m3u8")
                      else "video/mp2t" if name.endswith(".ts") or _media_signature(head)[0] == "ts"
                      else "audio/aac" if name.endswith(".aac") else "video/mp4")
            self.send_response(200); self.send_header("Content-Type", ct)
            self._cors([("Connection", "close")]); self.end_headers()
        def _serve_m3u8(self, text, base, own=False):
            """Answer with a playlist, its urls pointed back here. In one written here (own) the
            variants already are, and only its audio renditions are pointed."""
            if own:
                body = re.sub(r'URI="([^"]+)"', lambda m: 'URI="/p?u=' + urllib.parse.quote(m.group(1), safe="")
                              + '"', text).encode()
            else:
                body = _rewrite(text, base).encode()
            self.send_response(200); self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self._cors([("Content-Length", str(len(body))), ("Connection", "close")]); self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if self._foreign():
                if not dbg["refused"]:
                    dbg["refused"] = True
                    log(f"proxy: REFUSED {self.client_address[0]} (cast target is {tv}): client can't reach the stream")
                self.send_error(403); return
            p = self.path.split("?", 1)[0]
            res_tail = p                      # what we're serving, for an upstream-error log
            if _dvrs and len(dbg["paths"]) < 6 and p not in dbg["paths"]:
                dbg["paths"].add(p)
                log(f"proxy: target requested {p}")
            try:
                if media_kind == "file":
                    # Direct media file: forward the receiver's Range so it can seek; relay the ranging
                    # headers (status 206 + Content-Range) the player needs.
                    req_range = self.headers.get("Range")
                    fid, up = _claim_file_stream(self.connection), None
                    try:
                        status, uh, body_it, up = _fetch_ranged(source_url, req_range)
                        if not _track_file_stream(fid, up):
                            return
                        ct = uh.get("Content-Type") or ""
                        if not ct.startswith("video/"):   # many direct-download hosts serve the file as
                            ct = "video/webm" if p.endswith(".webm") else "video/mp4"   # octet-stream; the receiver needs a video type
                        status, crange, clen, skip = _align_to_request(req_range, status, uh)
                        extra = [("Accept-Ranges", "bytes")]
                        if crange:
                            extra.append(("Content-Range", crange))
                        if clen is not None:
                            extra.append(("Content-Length", clen))
                        else:
                            extra.append(("Connection", "close"))
                        if dbg["frange"] < 60:
                            dbg["frange"] += 1
                            log(f"proxy: file {req_range or 'from the top'} -> upstream {status} "
                                f"{uh.get('Content-Range') or 'unranged'}"
                                + (f", trimming {skip}B to line up" if skip else ""))
                        self.send_response(status)
                        self.send_header("Content-Type", ct)
                        self._cors(extra); self.end_headers()
                        for chunk in body_it:
                            if not _file_stream_tick(fid):
                                self.close_connection = True
                                break
                            if not chunk:
                                continue
                            if skip:
                                if len(chunk) <= skip:
                                    skip -= len(chunk); continue
                                chunk, skip = chunk[skip:], 0
                            self.wfile.write(chunk)
                    finally:
                        _drop_file_stream(fid, up)
                    return
                if p == "/dvr.m3u8" and _dvrs:
                    # The recording of the broadcast being cast live. Resolved lazily (first candidate
                    # whose fetch is an HLS playlist) and cached briefly: a rewound player refetches
                    # nothing, and a growing snapshot stays reasonably fresh across seeks.
                    now = time.time()
                    if _dvr["text"] is None or now - _dvr["at"] > 8:
                        def _txt(u):
                            try:
                                return _fetch(u).read().decode("utf-8", "replace")
                            except Exception:
                                return None
                        if _dvr["src"] is None:
                            _dvr["src"] = _recording_among(_dvrs, _txt, quality) or None
                        if _dvr["src"]:
                            t = _txt(_dvr["src"])
                            if t:
                                _dvr.update(text=t, at=now)
                    if _dvr["text"] is None:
                        self.send_error(404)
                        return
                    if not dbg.get("dvr"):
                        dbg["dvr"] = True
                        log(f"proxy: receiver fetched /dvr.m3u8 [{_proxy_playlist_note(_dvr['text'])}]")
                    self._serve_m3u8(_dvr["text"], _dvr["src"])
                    return
                if media_kind == "dash" and p == "/live.mpd":
                    # Fetched from the source per request, so a dynamic manifest refreshes through the
                    # proxy. Its relative addresses resolve against the address the manifest came from
                    # after any redirect, and _relay_mpd points its BaseURLs back at the proxy, so the
                    # receiver fetches the segments over the same route as the manifest.
                    r = _fetch(source_url)
                    final = getattr(r, "url", None) or (r.geturl() if hasattr(r, "geturl") else "") or source_url
                    text = r.read().decode("utf-8", "replace")
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.mpd [{len(text)}B manifest] (client {self.client_address[0]})"
                            + (f", resolved to {_redact_url(final)[:80]}" if final != source_url else ""))
                    text = _relay_mpd(_absolutize_mpd(text, final))
                    _qm = re.match(r"(\d+)", quality or "")
                    if _qm:
                        text = _mpd_filter_height(text, int(_qm.group(1)))
                    body = text.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/dash+xml")
                    self._cors([("Content-Length", str(len(body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if p == "/window.m3u8" and _REPLAY["rec"]:
                    # The window's master: one variant, the listing below, with its codecs named.
                    _body = _window_master(_REPLAY["rec"]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/win.m3u8" and _REPLAY["rec"] and _REPLAY["stitch"]:
                    # The window stitched to the live edge: the recording as it stood when the cast
                    # started, then every live segment since, kept up by _tail_keeper. The listing
                    # only ever grows at its end: a segment once listed keeps its place, its duration
                    # and its content, which is what lets the player carry on across each refresh.
                    if not dbg.get("win"):
                        dbg["win"] = True
                        log(f"proxy: receiver fetched /win.m3u8 (client {self.client_address[0]})")
                    with _WIN["cv"]:
                        _until = time.monotonic() + 4.0
                        while not _REPLAY["rec_text"] and time.monotonic() < _until:
                            _WIN["cv"].wait(0.25)
                        _body = (_REPLAY["rec_text"] or "").encode("utf-8")
                    if not _body:
                        self.send_error(503); return
                    _hd = [("Connection", "close")]
                    if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                        # Hours of two-second segments make a long listing, read every couple of
                        # seconds; compressed it is a few percent of that.
                        _body = gzip.compress(_body, 6)
                        _hd.append(("Content-Encoding", "gzip"))
                    _hd.append(("Content-Length", str(len(_body))))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors(_hd)
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/win.m3u8" and _REPLAY["rec"]:
                    # A growing recording served as one open window. The source regenerates it
                    # every half minute or so; it is read again at most every 5s and served open.
                    if not dbg.get("win"):
                        dbg["win"] = True
                        log(f"proxy: receiver fetched /win.m3u8 (client {self.client_address[0]})")
                    if time.monotonic() - _REPLAY["rec_at"] > 5.0 or not _REPLAY["rec_text"]:
                        try:
                            _rt = _fetch(_REPLAY["rec"]).read().decode("utf-8", "replace")
                        except Exception:
                            _rt = ""
                        if _rt.lstrip().startswith("#EXTM3U"):
                            _REPLAY["rec_text"], _REPLAY["rec_dur"] = _window_playlist(_rt, _REPLAY["rec"])
                            _REPLAY["rec_at"] = time.monotonic()
                            if not dbg.get("winspan") or time.monotonic() - dbg["winspan"] > 600:
                                dbg["winspan"] = time.monotonic()
                                log(f"proxy: window spans {_REPLAY['rec_dur'] / 3600:.2f}h of the recording")
                    if not _REPLAY["rec_text"]:
                        self.send_error(503); return
                    _body = _REPLAY["rec_text"].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/live.m3u8" and rungs and re.search(r"[?&]all=1\b", self.path):
                    # The receiver stays on the rendition it is told to play, so it gets them all.
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.m3u8 [{len(rungs)} renditions] "
                            f"(client {self.client_address[0]})")
                    self._serve_m3u8(_ladder_master(ladder), cur["src"], own=True)
                    return
                rung = (re.match(r"/v/([\w-]+)\.m3u8$", p) or [None, ""])[1]
                if p.startswith("/v/") and rung not in rungs:
                    self.send_error(404); return
                if (p == "/live.m3u8" or rung) and _REPLAY["anchor"]:
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.m3u8 [replay from {_REPLAY['anchor']['seq']}] "
                            f"(client {self.client_address[0]})")
                    # The edge moves while the cast runs, so it is read again, briefly cached: the
                    # player refetches this every few seconds and the source's own window is 30s.
                    if time.monotonic() - _REPLAY["at"] > 2.0 or not _REPLAY["text"]:
                        _up = None
                        try:
                            _up = _fetch(cur["src"]).read().decode("utf-8", "replace")
                        except Exception:
                            _up = None
                        if _up:
                            _tail = [l.strip() for l in _up.splitlines()
                                     if l.strip() and not l.startswith("#")]
                            _n = _seq_in(_tail[-1]) if _tail else 0
                            if _n:
                                _REPLAY["live"] = _n
                        if _REPLAY["live"]:
                            _REPLAY["text"] = _dvr_playlist(_REPLAY["anchor"], _REPLAY["live"],
                                                            _REPLAY["window"])
                            _REPLAY["at"] = time.monotonic()
                    # Every rendition has the same listing, with its own name on each segment.
                    _body = (_REPLAY["text"] or "").replace("\n/s/", f"\n/s/{rung}/" if rung else "\n/s/")
                    _body = (_rung_listing(_body) if rung else _body).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/live.m3u8" or rung:
                    # Forward only the receiver's blocking-reload params, dropping the source's stale ones
                    # (see _ll_fetch_url). The rewrite base stays the playlist being served.
                    _src = rungs[rung]["url"] if rung else cur["src"]
                    try:
                        r = _fetch(_ll_fetch_url(_src, self.path))
                    except _UpstreamError as e:
                        # A host that mints per-request signatures can kill the chosen url between the
                        # classify fetch and this one. Name the timing (it separates a spent/expired
                        # signature from a dead source). A source resolved from its page gets a newly
                        # signed url from the page right away. Otherwise, or when that yields none, give
                        # the same url one more chance for a flaky edge, then move to a sniffed sibling:
                        # the stream the page itself is playing provably serves.
                        log(f"proxy: source playlist {e.code} {time.monotonic() - _spawned:.0f}s after "
                            f"spawn; " + ("resolving the page again" if relink else "retrying once"))
                        r = None
                        _fresh = _relink_src(_src, rung) if relink else ""
                        _src = _fresh or _src
                        if _fresh:
                            try:
                                r = _fetch(_ll_fetch_url(_fresh, self.path))
                            except _UpstreamError as e4:
                                log(f"proxy: re-resolved url -> {e4.code}")
                        if r is None:
                            time.sleep(1.0)
                            try:
                                r = _fetch(_ll_fetch_url(_src, self.path))
                            except _UpstreamError as e2:
                                log(f"proxy: retry -> {e2.code}")
                                for fb in _fallbacks:
                                    if fb == _src:
                                        continue
                                    try:
                                        r = _fetch(fb)
                                    except _UpstreamError as e3:
                                        log(f"proxy: fallback {_redact_url(fb).rsplit('/', 1)[-1][:40]} -> {e3.code}")
                                        continue
                                    _src = fb
                                    if rung:
                                        rungs[rung]["url"] = fb
                                    else:
                                        cur["src"] = fb
                                    log("proxy: source url stayed dead; casting the stream the page is playing instead")
                                    break
                        if r is None:
                            raise e
                    text = _one_variant_master(r.read().decode("utf-8", "replace"), _src, quality)
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.m3u8 [{_proxy_playlist_note(text)}] (client {self.client_address[0]})")
                    if rung and rung not in dbg["rungs"]:
                        dbg["rungs"].add(rung)
                        log(f"proxy: receiver fetched rendition {rung} [{_proxy_playlist_note(text)}]")
                    self._serve_m3u8(_rung_listing(text) if rung else text, _src)
                    return
                if p.startswith("/t/"):
                    # A segment of the window's live tail, by its sequence in the listing. Served
                    # from the cache once fetched; followed as it lands while the keeper is fetching
                    # it; fetched here, and kept, when nothing has reached for it yet.
                    try:
                        _seq = int(p[3:])
                    except ValueError:
                        self.send_error(400); return
                    if not (_REPLAY["tail"] or {}).get(_seq):
                        self.send_error(404); return
                    _SEG_SERVED["at"] = time.monotonic()
                    if not dbg["seg"]:
                        dbg["seg"] = True
                        log("proxy: receiver fetched first segment/sub-playlist")
                    _tail_serve(_seq, self)
                    return
                if p == "/p" or p.startswith("/s/") or p.startswith("/r/") or p.startswith("/d/"):
                    _seg_t0 = time.monotonic()
                    _SEG_SERVED["at"] = _seg_t0    # a segment in flight is progress too, not only a finished one
                    if not dbg["seg"]:
                        dbg["seg"] = True
                        log("proxy: receiver fetched first segment/sub-playlist")
                    u, _bad = self._source_url(p)
                    if _bad:
                        self.send_error(_bad); return
                    if not u:
                        self.send_error(400); return
                    res_tail = _redact_url(u).rsplit("/", 1)[-1] or p
                    is_pl = u.split("?")[0].endswith(".m3u8")
                    req_range = None if is_pl else self.headers.get("Range")
                    if req_range:
                        # A playlist can name its segments as byte ranges of one file. The receiver
                        # then asks for each range, which goes to the host with the same Range, so
                        # the reply starts at the byte asked for.
                        status, uh, body_it, up = _fetch_ranged(u, req_range)
                        try:
                            if status >= 400:
                                raise _UpstreamError(status)
                            status, crange, clen, skip = _align_to_request(req_range, status, uh)
                            ct = uh.get("Content-Type") or ""
                            if (not ct) or "text/html" in ct or "octet-stream" in ct or ct.startswith("image/"):
                                ct = "video/mp2t" if u.split("?")[0].endswith(".ts") else "video/mp4"
                            extra = [("Accept-Ranges", "bytes"),
                                     ("Access-Control-Expose-Headers", "Content-Range, Content-Length")]
                            if crange:
                                extra.append(("Content-Range", crange))
                            extra.append(("Content-Length", clen) if clen is not None else ("Connection", "close"))
                            self.send_response(status)
                            self.send_header("Content-Type", ct)
                            self._cors(extra); self.end_headers()
                            _sent = 0
                            for chunk in body_it:
                                if not chunk:
                                    continue
                                if skip:
                                    if len(chunk) <= skip:
                                        skip -= len(chunk); continue
                                    chunk, skip = chunk[skip:], 0
                                self.wfile.write(chunk)
                                _sent += len(chunk)
                                _SEG_SERVED["at"] = time.monotonic()
                        finally:
                            try:
                                up.close()
                            except Exception:
                                pass
                        if dbg["segn"] < 3:
                            dbg["segn"] += 1
                            log(f"proxy: segment {dbg['segn']} served {_sent / 1048576:.1f}MB in "
                                f"{time.monotonic() - _seg_t0:.1f}s ({req_range})")
                        return
                    try:
                        r = None if is_pl else _ahead_take(u)
                        if r is None:
                            r = _fetch(_ll_fetch_url(u, self.path) if is_pl else u)   # forward blocking-reload for a nested LL chunklist
                    except _UpstreamError as e:
                        # A replay playing forward crosses out of the generation it was anchored in,
                        # and the next one refuses the numbers that are not its own. Refusal is the
                        # only thing a wrong generation returns, so the next one up is safe to ask.
                        r = None
                        if e.code == 404 and p.startswith("/s/") and _lmt_in(u):
                            for _try, _alt in _other_generations(p, u):
                                try:
                                    r = _fetch(_alt)
                                    _gen[p[3:].rpartition("/")[0]] = _try
                                    break
                                except _UpstreamError:
                                    continue
                        if r is None:
                            raise
                        if not dbg.get("gen"):
                            dbg["gen"] = True
                            log("proxy: the replay crossed into a later media generation")
                    ctype = r.headers.get("Content-Type", "")
                    if is_pl or "mpegurl" in ctype:
                        self._serve_m3u8(r.read().decode("utf-8", "replace"), u)
                        return
                    first = r.read(65536)
                    ct = ctype
                    # A segment can carry a header ahead of the real media: some hosts prepend a tiny
                    # valid image (e.g. a 1x1 PNG, then MPEG-TS) so an image-only CDN accepts the upload.
                    # Strip to where the media starts so the decoder gets a clean stream.
                    if first[:1] == b"\x89" or first[:3] == b"\xff\xd8\xff" or first[:3] == b"GIF" or ct.startswith("image/"):
                        _k, _at = _media_signature(first)
                        if _at > 0:
                            first = first[_at:]
                            ct = "video/mp2t" if _k == "ts" else "video/mp4"
                            if not dbg["dewrap"]:
                                dbg["dewrap"] = True
                                log(f"proxy: stripped a {_at}-byte image header off segments ({_k})")
                    # A segment served under a non-media Content-Type (some sites label fMP4/TS as
                    # text/html or an image type): label it from its own bytes so the receiver's player
                    # accepts it (fMP4 starts with an MP4 box; TS with a 0x47 sync byte).
                    if (not ct) or "text/html" in ct or "octet-stream" in ct or ct.startswith("image/"):
                        if first[4:8] in (b"ftyp", b"styp", b"moof", b"moov", b"sidx", b"mdat"):
                            ct = "video/mp4"
                        elif first[:1] == b"\x47":
                            ct = "video/mp2t"
                        else:
                            ct = ct or "video/mp2t"
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self._cors([("Connection", "close")]); self.end_headers()
                    _sent, _held, _w0 = 0, isinstance(r, _Held), time.monotonic()
                    try:
                        if first:
                            self.wfile.write(first)
                            _sent = len(first)
                        while True:
                            chunk = r.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            _sent += len(chunk)
                            if time.monotonic() - _SEG_SERVED["at"] > 0.5:
                                _SEG_SERVED["at"] = time.monotonic()   # bytes still moving = still progressing
                    except OSError:
                        # The receiver gave the segment up; what reached it before that still says
                        # what the link carried in the meantime.
                        if _held:
                            _link_sample(_sent, time.monotonic() - _w0, _ahead["dur"].get(u))
                        raise
                    if _held:
                        _await_drain(self.connection)
                        _link_sample(_sent, time.monotonic() - _w0, _ahead["dur"].get(u))
                    # What one segment costs, for the first few of a cast. Playback cannot begin until
                    # the receiver has identified the media, and it identifies it by reading a whole
                    # segment, so this is the size and the wait the first frame is behind.
                    _SEG_SERVED["at"] = time.monotonic()
                    if isinstance(r, _Held) and not dbg["ahead"]:
                        dbg["ahead"] = True
                        log("proxy: serving segments fetched ahead of the receiver")
                    if dbg["segn"] < 3:
                        dbg["segn"] += 1
                        log(f"proxy: segment {dbg['segn']} served {_sent / 1048576:.1f}MB in "
                            f"{time.monotonic() - _seg_t0:.1f}s"
                            + (" from memory" if isinstance(r, _Held) else ""))
                    return
                self.send_error(404)
            except _UpstreamError as e:
                if dbg["err"] < 4:               # the CDN rejected a segment/playlist -> the receiver can't play it
                    dbg["err"] += 1
                    log(f"proxy: upstream {e.code} for {res_tail}")
                if (p in ("/live.m3u8", "/live.mpd") or (p.startswith("/v/") and p[3:-5] in dbg["rungs"])) and e.code in (403, 404, 410):
                    # the MAIN source is gone (a signed url that expired) - flag it so the control server's
                    # /status can tell the popup the stream expired and to reload the page. A per-segment
                    # error (the /p path) isn't fatal, so only flag the manifest paths.
                    _report_cast_error(e.code, "expired")
                try: self.send_error(e.code)     # propagate the CDN's 404/etc so the player retries correctly
                except Exception: pass
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            except Exception as e:
                try:
                    log(f"proxy: HLS fetch failed ({p}): {type(e).__name__}: {str(e)[:80]}")
                    self.send_error(502)
                except Exception:
                    pass
    return HlsProxy


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    BIND_WAIT = 10   # seconds

    def server_bind(self):
        # A re-cast starts while the process it replaces is still closing its session with the TV,
        # and that one holds the port until it exits.
        deadline = time.monotonic() + self.BIND_WAIT
        waited = False
        while True:
            try:
                return super().server_bind()
            except OSError as e:
                if e.errno != errno_mod.EADDRINUSE or time.monotonic() >= deadline:
                    raise
            if not waited:
                waited = True
                log(f"port {self.server_address[1]} is still in use; waiting for it")
            time.sleep(0.1)

    def handle_error(self, request, client_address):
        # TVs/Chromecasts reset connections constantly (closing keep-alives, seeking); those are
        # benign, so don't spew a traceback for them. Real handler errors are logged via log().
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


# --- Google Cast (Chromecast / Android TV) -----------------------------------
# Cast speaks a TLS+protobuf protocol (not DLNA/SOAP) and its receiver plays HLS, not raw
# MPEG-TS, so cast targets get the HLS proxy below instead of the live.ts server. pychromecast
# (+ zeroconf) is imported lazily so a DLNA-only install never needs it.
def discover_cast_devices(timeout=2.0):
    """mDNS browse for _googlecast._tcp devices. Returns device dicts (kind='cast'); [] if
    zeroconf isn't installed (cast support is optional)."""
    try:
        from zeroconf import Zeroconf, ServiceBrowser
    except Exception:
        return []
    found = {}

    def _txt(props, key):
        v = props.get(key.encode()) if isinstance(props, dict) else None
        if v is None and isinstance(props, dict):
            v = props.get(key)
        return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else (v or "")

    class _Listener:
        def add_service(self, zc, type_, name):
            try:
                info = zc.get_service_info(type_, name, timeout=1500)
            except Exception:
                info = None
            if not info:
                return
            try:
                addrs = info.parsed_addresses()
            except Exception:
                addrs = []
            host = next((a for a in addrs if ":" not in a), addrs[0] if addrs else None)
            if not host:
                return
            props = info.properties or {}
            uid = _txt(props, "id") or name
            found[uid] = {
                "id": "cast:" + uid,
                "name": _txt(props, "fn") or host,
                "host": host,
                "model": _txt(props, "md") or "",
                "kind": "cast",
                "port": info.port or 8009,
                "uuid": _txt(props, "id"),
            }

        def update_service(self, *a):
            pass

        def remove_service(self, *a):
            pass

    try:
        zc = Zeroconf()
    except Exception as e:
        zc = None                      # no multicast socket on this network
        _disc_note("mdns", e)
    if zc is not None:
        browser = None
        try:
            browser = ServiceBrowser(zc, "_googlecast._tcp.local.", _Listener())
            time.sleep(timeout)
        except Exception:
            pass
        finally:
            # The browser runs a thread of its own, which closing the socket does not end.
            for _end in ((browser.cancel,) if browser is not None else ()) + (zc.close,):
                try:
                    _end()
                except Exception:
                    pass
    return list(found.values())


CAST_HOSTS_FILE = os.path.join(TOKEN_DIR, "cast-hosts.json")   # hosts confirmed as Cast devices (persisted)
_known_cast_hosts = None


def _cast_hosts():
    """Hosts known to be Cast devices. A TV's Cast port sleeps in standby, so once a host is seen answering
    Cast it's remembered (persisted across restarts) and kept on the Cast path rather than demoted to the
    DLNA player, which can't run the branded receiver."""
    global _known_cast_hosts
    if _known_cast_hosts is None:
        try:
            with open(CAST_HOSTS_FILE, encoding="utf-8") as f:
                _known_cast_hosts = set(json.load(f))
        except Exception:
            _known_cast_hosts = set()
    return _known_cast_hosts


def _remember_cast_host(host):
    hosts = _cast_hosts()
    if host and host not in hosts:
        hosts.add(host)
        try:
            os.makedirs(TOKEN_DIR, exist_ok=True)
            with open(CAST_HOSTS_FILE, "w", encoding="utf-8") as f:
                json.dump(sorted(hosts), f)
        except Exception:
            pass


def discover_all_devices():
    """DLNA (SSDP) + Cast (mDNS) renderers, discovered in parallel and merged. One physical device
    can answer on both (an Android TV, a modern TV with Chromecast built-in): each way of reaching
    it is listed as its own entry, the entries of one host share a group, and one of them is marked
    preferred. Cast is preferred: it drives the branded receiver (own title, tolerant playback,
    remote exit) over a plain HLS proxy; SLC_PREFER_DLNA=1 prefers the DLNA (MPEG-TS/SOAP) entry."""
    from concurrent.futures import ThreadPoolExecutor
    devs = []
    _DISC_ERR.update(errno=0, name="", where="")
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(discover_dlna_renderers), ex.submit(discover_cast_devices)]
        for f in futs:
            try:
                devs += f.result()
            except Exception:
                pass
    prefer_dlna = os.environ.get("SLC_PREFER_DLNA") == "1"
    by_host = {}
    for d in devs:
        if d.get("host"):
            by_host.setdefault(d["host"], {})
            by_host[d["host"]].setdefault(d.get("kind") or "dlna", d)   # one entry per way of reaching it
    # A TV with Chromecast built-in advertises Cast (mDNS) unreliably and its Cast port sleeps in
    # standby, so a Cast device can show up over DLNA only. A host known to be one, or whose Cast
    # port answers, gets a Cast entry beside its DLNA one; pychromecast connects by host:port
    # and fetches the uuid/model itself. Its DLNA entry is kept, as the other way of reaching it.
    for h, ways in by_host.items():
        if "cast" in ways:
            _remember_cast_host(h)
    known = _cast_hosts()
    for h, ways in by_host.items():
        if "cast" not in ways and "dlna" in ways and (h in known or _tcp_open(h, 8009, timeout=1.5)):
            d = ways["dlna"]
            log(f"discover: {d.get('name', h)} is a Cast device too")
            ways["cast"] = {"id": "cast:" + h, "name": d["name"], "host": h, "model": d.get("model", ""),
                            "kind": "cast", "port": 8009}
            _remember_cast_host(h)
    out = [d for d in devs if not d.get("host")]
    for h, ways in by_host.items():
        for kind, d in ways.items():
            d["group"] = h
            d["preferred"] = (kind == ("dlna" if prefer_dlna else "cast")) if len(ways) > 1 else True
            out.append(d)
    out.sort(key=lambda d: (d["name"].lower(), d.get("kind") != ("dlna" if prefer_dlna else "cast")))
    if not out and _DISC_ERR["errno"]:
        # An empty scan while the LAN sockets are failing points at this computer, so the log says so.
        # Logged once per cause and again after 10 minutes, since scans repeat every few seconds.
        _what = f"{_DISC_ERR['name']} ({_DISC_ERR['where']})"
        if _what != _DISC_ERR["last"] or time.monotonic() - _DISC_ERR["logged"] > 600:
            _DISC_ERR.update(last=_what, logged=time.monotonic())
            _hint = (" On macOS this is the Local Network permission: allow the helper's Python under "
                     "System Settings > Privacy & Security > Local Network (a Homebrew Python upgrade "
                     "installs a new binary, which loses it)." if sys.platform == "darwin" else
                     " A firewall or a VPN that owns the LAN route can cause it.")
            log(f"discover: nothing answered, and the LAN sockets failed with {_what}.{_hint}")
    return out


def _tcp_open(host, port, timeout=4):
    """True if a TCP connect to host:port succeeds. The Cast service (:8009) stops listening when
    the TV is in standby/off (it still answers ping), so we check this before connecting. Otherwise
    pychromecast retries the connection forever and the cast hangs showing 'casting' with a blank TV."""
    try:
        with socket.create_connection((host, int(port or 8009)), timeout=timeout):
            return True
    except OSError as e:
        _disc_note("tcp", e)
        return False


# --- Keeping the computer awake while a cast runs ---------------------------------------------
# A computer left alone suspends after a while, and a suspended computer stops serving the TV. For as
# long as a cast process runs it holds the operating system's request to stay awake, which every
# platform drops by itself when the process ends, however it ends. The screen still turns off and
# locks wherever the system can be asked for the one without the other: Windows, macOS, GNOME and
# KDE. A desktop that only takes the screensaver's request (COSMIC among them) keeps the screen on
# and unlocked until the cast ends, or until the user locks it.
_AWAKE = {"held": [], "conn": None}


def _holding(argv):
    """Start a process that holds a stay-awake request while this one lives; True if it is still
    running a moment later, which is when the request was granted (a refused one exits at once)."""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except OSError:
        return False
    time.sleep(0.4)
    return p.poll() is None


def _keep_awake(why):
    """Ask the system to stay awake for as long as this process runs. Returns what was held, for the
    log, or '' when nothing could be."""
    held = []
    if IS_WIN:
        try:
            import ctypes
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            # Held by the calling thread, which is the cast's main thread for the whole cast.
            if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
                held.append("system-required")
        except Exception as e:
            log(f"awake: Windows request failed: {type(e).__name__}")
    elif sys.platform == "darwin":
        exe = shutil.which("caffeinate")
        if exe and _holding([exe, "-i", "-w", str(os.getpid())]):
            held.append("caffeinate")
    else:
        # logind's lock covers a suspend asked by anyone but this same user; tail exits with this
        # process, and the lock with it.
        inh, tail = shutil.which("systemd-inhibit"), shutil.which("tail")
        if inh and tail and _holding([inh, "--what=sleep", "--who=Streaming LAN Cast", f"--why={why}",
                                      "--mode=block", tail, f"--pid={os.getpid()}", "-f", "/dev/null"]):
            held.append("logind")
        # The desktop decides its own idle suspend, so it is asked too, through whichever interface
        # it serves: GNOME's and KDE's hold off the suspend alone, the screensaver's holds off the
        # screen's timers as well. The request lives as long as this connection to the session bus.
        try:
            from jeepney import DBusAddress, new_method_call
            from jeepney.io.blocking import open_dbus_connection
            from jeepney.wrappers import unwrap_msg
            conn = open_dbus_connection(bus="SESSION")
            bus = DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                              interface="org.freedesktop.DBus")

            def owned(name):
                return bool(unwrap_msg(conn.send_and_get_reply(
                    new_method_call(bus, "NameHasOwner", "s", (name,)), timeout=3))[0])
            if owned("org.gnome.SessionManager"):
                a = DBusAddress("/org/gnome/SessionManager", bus_name="org.gnome.SessionManager",
                                interface="org.gnome.SessionManager")
                unwrap_msg(conn.send_and_get_reply(new_method_call(
                    a, "Inhibit", "susu", ("streaming-lan-cast", 0, why, 4)), timeout=3))   # 4: suspend
                held.append("gnome-session")
            elif owned("org.freedesktop.PowerManagement"):
                a = DBusAddress("/org/freedesktop/PowerManagement/Inhibit",
                                bus_name="org.freedesktop.PowerManagement",
                                interface="org.freedesktop.PowerManagement.Inhibit")
                unwrap_msg(conn.send_and_get_reply(new_method_call(
                    a, "Inhibit", "ss", ("Streaming LAN Cast", why)), timeout=3))
                held.append("power-management")
            elif owned("org.freedesktop.ScreenSaver"):
                a = DBusAddress("/org/freedesktop/ScreenSaver", bus_name="org.freedesktop.ScreenSaver",
                                interface="org.freedesktop.ScreenSaver")
                unwrap_msg(conn.send_and_get_reply(new_method_call(
                    a, "Inhibit", "ss", ("Streaming LAN Cast", why)), timeout=3))
                held.append("screensaver")
            if held and held[-1] != "logind":
                _AWAKE["conn"] = conn      # the desktop's request lasts while this connection is open
            else:
                conn.close()
        except Exception as e:
            log(f"awake: session bus request failed: {type(e).__name__}: {str(e)[:60]}")
    _AWAKE["held"] = held
    return " + ".join(held)


def _cast_connect(host, port, uuid, model, name, timeout=15):
    """Connect to a Cast device by host (no rediscovery needed) and wait for it to be ready."""
    import pychromecast
    from uuid import UUID
    u = None
    if uuid:
        try:
            u = UUID(uuid)
        except (ValueError, AttributeError, TypeError):
            u = None
    cc = pychromecast.get_chromecast_from_host(
        (host, int(port or 8009), u, model or None, name or None), timeout=timeout)
    cc.wait(timeout=timeout)
    return cc


# The Cast receiver app id: our branded receiver by default, overridable via SLC_CAST_APP_ID (e.g.
# CC1AD845 for Google's Default Media Receiver). Quitting it returns the device to its home screen,
# BUT calling quit on a device that's already idle spuriously RELAUNCHES it (showing the receiver
# splash), so every quit below is guarded by checking this is still the running app.
_CAST_RECEIVER_APP = os.environ.get("SLC_CAST_APP_ID", "C4B6F8FF")
# Google's Default Media Receiver, which every Cast device carries. A cast plays on it when the
# device does not bring up the app under the id above: plain playback, without the branded
# receiver's seeking, live window and command guard.
_CAST_DEFAULT_APP = "CC1AD845"


def cast_quit(host, port, uuid, model, name):
    """Stop playback on a cast device (back to home). Only quits if OUR media receiver is still
    the running app: the branded receiver, or the default one when the running cast said it
    plays there. Quitting an already-idle device just relaunches its splash screen."""
    try:
        cc = _cast_connect(host, port, uuid, model, name, timeout=8)
        app = getattr(cc, "app_id", None)
        if app == _CAST_RECEIVER_APP or (app == _CAST_DEFAULT_APP and os.path.exists(PROXY_PLAINRX_FILE)):
            cc.quit_app()
            time.sleep(0.5)
        cc.disconnect()
    except Exception as e:
        log(f"cast quit failed: {type(e).__name__}: {str(e)[:80]}")


def _check_latest_version():
    """Best-effort background check of the published version manifest, so /ping can tell the extension
    whether a newer helper exists and the minimum extension that helper needs, and so the self-update
    knows what a release offers. Never raises; a failed or missing check leaves the cache as it was and
    the extension falls back to its own version compare."""
    try:
        url = os.environ.get("SLC_UPDATE_URL") or VERSION_URL
        req = urllib.request.Request(url, headers={"User-Agent": f"streaming-lan-cast/{HELPER_VERSION}"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read(65536).decode("utf-8", "replace"))
        latest = str(data.get("helper", "")).strip()
        if re.match(r"^\d+\.\d+", latest):
            _UPDATE["latest"] = latest
            _UPDATE["min_ext"] = str(data.get("min_extension", "") or "").strip()
        block = data.get("update")
        if isinstance(block, dict) and _update_block_ok(block):
            _UPDATE["block"] = block
        elif block:
            _UPDATE["block"] = None
            log("update: the published update block does not carry a valid signature; ignoring it")
    except Exception:
        pass


def _update_check_loop(is_idle=None):
    """Checks the manifest every few hours. Between checks, a verified update newer than this helper
    is installed as soon as is_idle() says nothing is casting and the extension has gone quiet."""
    every = float(os.environ.get("SLC_UPDATE_EVERY") or 6 * 3600)
    while True:
        _check_latest_version()
        deadline = time.monotonic() + every
        while True:
            if is_idle is not None:
                _maybe_self_update(is_idle)
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(300.0, left))


def _refresh_ytdlp():
    """Upgrade the pip-managed yt-dlp, at most once a week. YouTube stops honouring the urls an
    out-of-date yt-dlp resolves: its CDN serves the first stretch of a VOD and then refuses every
    further range, so a cast dies part-way in. A helper installed months ago needs a newer yt-dlp
    than it shipped with. The frozen Windows build has no pip, and its bundled yt-dlp.exe is
    replaced by the installer on each release, so it sits this out. SLC_AUTO_UPDATE=0 turns it
    off, as it does the helper's own updates."""
    if getattr(sys, "frozen", False) or not _ytdlp_cmd():
        return
    if os.environ.get("SLC_AUTO_UPDATE", "").strip() == "0":
        return
    try:
        if time.time() - os.path.getmtime(YTDLP_STAMP) < 7 * 86400:
            return
    except OSError:
        pass
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        open(YTDLP_STAMP, "w").close()   # stamped before the attempt, so a failure waits its turn too
        def _ver():
            return subprocess.run(_ytdlp_cmd() + ["--version"], capture_output=True, text=True,
                                  timeout=30).stdout.strip()
        was = _ver()
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "yt-dlp"],
                       capture_output=True, text=True, timeout=300)
        now = _ver()
        log(f"yt-dlp {was} is current" if was == now else f"yt-dlp {was} -> {now}")
    except Exception as e:
        log(f"yt-dlp refresh skipped: {type(e).__name__}: {str(e)[:60]}")


def _refresh_ytdlp_loop():
    while True:
        _refresh_ytdlp()
        time.sleep(24 * 3600)


# --- Self-update ------------------------------------------------------------------------------
# A release lists in version.json an "update" block: the new version and, for each platform, the
# url, size and SHA-256 of what to install, signed with the release key whose public half is
# UPDATE_PUBKEY. The helper installs an update only when that signature verifies and the download
# matches, only while nothing is casting and the extension has been quiet for UPDATE_IDLE_SECS, and
# only while the setting is on. The setting starts off: the extension asks about it when the token
# is set up. The Python helper swaps its own file and restarts in place; the
# Windows build runs the new installer silently, which replaces the files and starts the helper.
UPDATE_PUBKEY = "a18d82c98a4aebea3948a5bba222a43869998a168f27b626647a11d71c440029"
UPDATE_DOMAIN = b"slc-update-v1\n"       # prefixed to the signed content, so the key signs nothing else
SETTINGS_FILE = os.path.join(TOKEN_DIR, "settings.json")
_settings_lock = threading.Lock()        # held from reading the settings to writing them back
UPDATE_DIR = os.path.join(TOKEN_DIR, "update")
UPDATE_MARK = os.path.join(UPDATE_DIR, "pending.json")   # written before an install, read by the next start
UPDATE_LAST = os.path.join(UPDATE_DIR, "last.json")      # the last update that took, for the popup's notice
UPDATE_STATE = os.path.join(UPDATE_DIR, "state.json")    # install attempts per version
UPDATE_IDLE_SECS = float(os.environ.get("SLC_UPDATE_IDLE") or 600)
UPDATE_MAX_BYTES = 300 * 1024 * 1024
UPDATE_TRIES = 2                         # attempts per version before it is left alone
_ACTIVITY = {"at": time.monotonic()}     # the last request from the extension other than a ping
_UPDATE_LOCK = threading.Lock()          # one install at a time, from the loop or from /update


def _ed25519_verify(pub, msg, sig):
    """RFC 8032 Ed25519 verification ([S]B == R + [k]A) in plain integer arithmetic."""
    p = 2 ** 255 - 19
    q = 2 ** 252 + 27742317777372353535851937790883648493
    d = -121665 * pow(121666, p - 2, p) % p
    sqrt_m1 = pow(2, (p - 1) // 4, p)

    def recover_x(y, sign):
        if y >= p:
            return None
        x2 = (y * y - 1) * pow(d * y * y + 1, p - 2, p) % p
        if x2 == 0:
            return None if sign else 0
        x = pow(x2, (p + 3) // 8, p)
        if (x * x - x2) % p:
            x = x * sqrt_m1 % p
        if (x * x - x2) % p:
            return None
        return p - x if (x & 1) != sign else x

    def add(a, b):
        A = (a[1] - a[0]) * (b[1] - b[0]) % p
        B = (a[1] + a[0]) * (b[1] + b[0]) % p
        C = 2 * a[3] * b[3] * d % p
        D = 2 * a[2] * b[2] % p
        E, F, G, H = B - A, D - C, D + C, B + A
        return (E * F % p, G * H % p, F * G % p, E * H % p)

    def mul(n, pt):
        acc = (0, 1, 1, 0)
        while n:
            if n & 1:
                acc = add(acc, pt)
            pt = add(pt, pt)
            n >>= 1
        return acc

    def point(b):
        y = int.from_bytes(b, "little")
        sign, y = y >> 255, y & ((1 << 255) - 1)
        x = recover_x(y, sign)
        return None if x is None else (x, y, 1, x * y % p)

    if len(pub) != 32 or len(sig) != 64:
        return False
    by = 4 * pow(5, p - 2, p) % p
    bx = recover_x(by, 0)
    base = (bx, by, 1, bx * by % p)
    A, R = point(pub), point(sig[:32])
    s_ = int.from_bytes(sig[32:], "little")
    if A is None or R is None or s_ >= q:
        return False
    k = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % q
    lhs, rhs = mul(s_, base), add(R, mul(k, A))
    return (lhs[0] * rhs[2] - rhs[0] * lhs[2]) % p == 0 and (lhs[1] * rhs[2] - rhs[1] * lhs[2]) % p == 0


def _update_block_ok(block):
    """True when the update block carries the release key's signature over the rest of itself."""
    try:
        body = {k: v for k, v in block.items() if k != "sig"}
        msg = UPDATE_DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        key = os.environ.get("SLC_UPDATE_KEY") or UPDATE_PUBKEY
        return _ed25519_verify(bytes.fromhex(key), msg, bytes.fromhex(str(block.get("sig") or "")))
    except (ValueError, TypeError, AttributeError):
        return False


def _ver_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:3]) or (0,)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, data):
    """Owner-only, replaced in one step so a reader never sees half a file."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _auto_update_setting():
    return _read_json(SETTINGS_FILE).get("auto_update") is True   # off until turned on


def _self_update_blocker():
    """Why this helper does not update itself ('' when it does): turned off in the settings or by
    SLC_AUTO_UPDATE=0, a source checkout (which updates through git), a file it cannot replace, or
    a frozen build other than the Windows one."""
    if os.environ.get("SLC_AUTO_UPDATE", "").strip() == "0":
        return "env"
    if not _auto_update_setting():
        return "setting"
    if FROZEN:
        return "" if IS_WIN else "platform"
    here = os.path.abspath(__file__)
    d = os.path.dirname(here)
    if os.path.exists(os.path.join(d, ".git")) or os.path.exists(os.path.join(os.path.dirname(d), ".git")):
        return "source"
    if not (os.access(here, os.W_OK) and os.access(d, os.W_OK)):
        return "readonly"
    return ""


def _pending_update():
    """(version, file entry) of a verified update newer than this helper for this platform, else
    ('', None). Outside a test run (SLC_UPDATE_URL) the file has to come over https."""
    b = _UPDATE.get("block") or {}
    ver = str(b.get("version") or "")
    if not ver or _ver_tuple(ver) <= _ver_tuple(HELPER_VERSION):
        return "", None
    entry = (b.get("files") or {}).get("windows" if FROZEN else "python")
    if not isinstance(entry, dict):
        return "", None
    url = str(entry.get("url") or "")
    if not (url.startswith("https://") or (os.environ.get("SLC_UPDATE_URL") and url.startswith("http://"))):
        return "", None
    return ver, entry


def _fetch_update(entry, dest):
    """Download entry's url to dest, checking its size and SHA-256 against the signed entry."""
    want, size = str(entry.get("sha256") or "").lower(), int(entry.get("size") or 0)
    if not re.fullmatch(r"[0-9a-f]{64}", want) or not 0 < size <= UPDATE_MAX_BYTES:
        raise ValueError("the entry has no usable hash or size")
    part, h, got = dest + ".part", hashlib.sha256(), 0
    req = urllib.request.Request(entry["url"], headers={"User-Agent": f"streaming-lan-cast/{HELPER_VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                got += len(chunk)
                if got > size:
                    raise ValueError("the download is larger than the signed size")
                h.update(chunk)
                f.write(chunk)
        if got != size or h.hexdigest() != want:
            raise ValueError("the download does not match the signed hash")
        os.replace(part, dest)
    finally:
        _safe_unlink(part)


def _apply_python_update(entry, ver):
    """Replace this file with the new helper and restart in place. The new file has to compile,
    find its dependencies (missing ones are installed into this venv) and report the announced
    version before it replaces this one; the previous file is kept beside it."""
    here = os.path.abspath(__file__)
    new = here + ".new"
    py = sys.executable
    try:
        _fetch_update(entry, new)
        r = subprocess.run([py, "-m", "py_compile", new], capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError("the new helper does not compile")
        pip = [x for x in (entry.get("pip") or []) if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(x))]
        if pip:
            r = subprocess.run([py, "-m", "pip", "install", "--quiet", *pip],
                               capture_output=True, text=True, timeout=900)
            if r.returncode:
                raise RuntimeError(f"pip could not install its dependencies: {(r.stderr or '').strip()[-120:]}")
        r = subprocess.run([py, new, "--self-check"], capture_output=True, text=True, timeout=120)
        said = (r.stdout or "").strip()
        if r.returncode or said != ver:
            raise RuntimeError(f"the new helper's self-check reported {said[:40]!r} ({(r.stderr or '').strip()[-120:]})")
        shutil.copy2(here, here + ".prev")
        _write_json(UPDATE_MARK, {"from": HELPER_VERSION, "to": ver, "at": time.time(), "boots": 0})
        os.replace(new, here)
    finally:
        _safe_unlink(new)
    log(f"update: {ver} installed over {HELPER_VERSION}; restarting")
    os.execv(py, [py, here] + sys.argv[1:])


def _apply_windows_update(entry, ver):
    """Run the new installer silently and exit, so its files are free to replace. The installer
    starts the new helper once it is done."""
    exe = os.path.join(UPDATE_DIR, f"Streaming-LAN-Cast-Setup-{ver}.exe")
    os.makedirs(UPDATE_DIR, mode=0o700, exist_ok=True)
    _fetch_update(entry, exe)
    _write_json(UPDATE_MARK, {"from": HELPER_VERSION, "to": ver, "at": time.time(), "boots": 0})
    setup_log = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-update.log")
    argv = [exe, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", f"/LOG={setup_log}"]
    detached = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(argv, creationflags=detached | 0x01000000, close_fds=True)   # + CREATE_BREAKAWAY_FROM_JOB
    except OSError:
        subprocess.Popen(argv, creationflags=detached, close_fds=True)
    log(f"update: the {ver} installer is running (setup log {setup_log}); this helper exits for it")
    time.sleep(0.5)
    os._exit(0)


def _update_ready():
    """(version, entry) of a verified update this helper could install now if asked, setting aside
    whether automatic updates are on; ('', None) when there is none or it cannot replace itself."""
    ver, entry = _pending_update()
    if not entry or _self_update_blocker() not in ("", "setting"):
        return "", None
    return ver, entry


def _install_update(ver, entry, asked=False):
    """Install ver. The automatic loop gives a version UPDATE_TRIES attempts and leaves alone one
    that kept a helper from starting; an install the user asks for from the popup always runs."""
    if not _UPDATE_LOCK.acquire(blocking=False):
        return
    try:
        st = _read_json(UPDATE_STATE)
        tried = st.setdefault("tried", {})
        if not asked and (ver in st.get("gave_up", []) or int(tried.get(ver, 0)) >= UPDATE_TRIES):
            _UPDATE["failed"] = ver             # left alone: the popup offers the update again
            return
        tried[ver] = int(tried.get(ver, 0)) + 1
        _write_json(UPDATE_STATE, st)
        how = "asked from the popup" if asked else f"attempt {tried[ver]} of {UPDATE_TRIES}"
        log(f"update: installing {ver} over {HELPER_VERSION} ({how})")
        (_apply_windows_update if FROZEN else _apply_python_update)(entry, ver)
    except Exception as e:
        _UPDATE["failed"] = ver
        log(f"update: {ver} not installed: {type(e).__name__}: {str(e)[:160]}")
    finally:
        _UPDATE_LOCK.release()


def _maybe_self_update(is_idle):
    ver, entry = _pending_update()
    if not entry or _self_update_blocker() or not is_idle():
        return
    _install_update(ver, entry)


def _note_update_outcome():
    """At start, settle an update the previous process began. A Python helper that keeps dying
    right after an update goes back to the file it replaced, and that version is left alone."""
    m = _read_json(UPDATE_MARK)
    if not m:
        last = _read_json(UPDATE_LAST)
        if last.get("to") == HELPER_VERSION and time.time() - float(last.get("at") or 0) < 3 * 86400:
            _UPDATE["updated"] = {"from": last.get("from"), "to": last.get("to")}
        return
    to, frm = str(m.get("to") or ""), str(m.get("from") or "")
    if to != HELPER_VERSION:
        _UPDATE["failed"] = to
        _safe_unlink(UPDATE_MARK)
        log(f"update: {to} did not take; still running {HELPER_VERSION}")
        return
    here = os.path.abspath(__file__)
    boots = int(m.get("boots") or 0) + 1
    if not FROZEN and boots > 3 and os.path.exists(here + ".prev"):
        st = _read_json(UPDATE_STATE)
        st.setdefault("gave_up", []).append(to)
        _write_json(UPDATE_STATE, st)
        _safe_unlink(UPDATE_MARK)
        log(f"update: {to} stopped {boots - 1} times right after starting; going back to {frm}")
        os.replace(here + ".prev", here)
        os.execv(sys.executable, [sys.executable, here] + sys.argv[1:])
    m["boots"] = boots
    _write_json(UPDATE_MARK, m)
    if boots == 1:
        log(f"update: now running {to} (was {frm})")
    _UPDATE["updated"] = {"from": frm, "to": to}

    def _settle():
        time.sleep(120)                         # up for two minutes: the update has taken
        _write_json(UPDATE_LAST, {"from": frm, "to": to, "at": m.get("at") or time.time()})
        _safe_unlink(UPDATE_MARK)
    threading.Thread(target=_settle, daemon=True).start()


def _lower_quality(snap):
    """The quality one step below the cast's, as (label, media url), from the page's ladder
    when the cast has one, else from the renditions the resolver lists for the page; ('', '')
    when there is none below. The label a 'best' cast plays is the top of that list."""
    cur = snap["quality"] or "best"
    lad = snap.get("ladder") or {}
    if lad:
        hs = sorted((int(k) for k in lad if str(k).isdigit()), reverse=True)
        m = re.match(r"(\d+)", cur)
        curh = int(m.group(1)) if m else (hs[0] if hs else 0)
        lower = [h for h in hs if h < curh]
        return (f"{lower[0]}p", lad[str(lower[0])], f"{curh}p") if lower else ("", "", f"{curh}p")
    rungs = ((snap.get("opts") or {}).get("src_ladder") or {}).get("rungs") or []    # highest first
    if rungs:
        at = next((i for i, f in enumerate(rungs) if f["name"] == cur), 0)
        low = rungs[at + 1] if at + 1 < len(rungs) else None
        return (low["name"], low["url"], rungs[at]["name"]) if low else ("", "", rungs[at]["name"])
    if snap.get("media"):
        return "", "", cur          # one fixed rendition, nothing below it to pick
    quals = [str(x) for x in (stream_meta(snap["url"]).get("qualities") or [])]   # highest first
    if not quals:
        return "", "", cur
    at = quals.index(cur) if cur in quals else 0
    now = quals[at]
    return (quals[at + 1], "", now) if at + 1 < len(quals) else ("", "", now)


def serve_control(port):
    self_script = os.path.abspath(__file__)
    _rotate_log_on_version_change()   # a helper update starts a fresh log (old one -> LOGFILE.old)
    _note_update_outcome()
    TOKEN = load_or_create_token()
    _tok_ok, _tok_detail = secure_token_file()
    log(f"token file: {TOKEN_FILE} ({_tok_detail})")
    if not _tok_ok:
        log(f"ABORT: token file is not owner-only ({_tok_detail}); fix its permissions "
            f"(chmod 600 {TOKEN_FILE}) and restart.")
        raise SystemExit(1)
    log(f"auth token loaded: {TOKEN[:4]}... (len {len(TOKEN)})")   # never log the full secret

    state = _empty_cast_state()  # current cast (for /status + relaunch)
    grace = {"until": 0.0}  # during a quality re-cast the proxy briefly looks dead; don't drop state then
    stopping = {"until": 0.0}  # during a clean Stop, report idle while --stop tears the proxy down (SOAP-then-kill)
    epoch = {"n": 0}           # bumped each (re)cast so a stale title worker can detect it's outdated
    _rec_cache = {}            # candidate set -> (recording url, when), so a repeat ask is free
    _rec_by_page = {}          # page url -> recording url, so a re-cast keeps offering the jump
    dvr_state = {"urls": [], "told": False}   # the current cast's recording, once the extension names one
    _state_lock = threading.Lock()  # serialize all state read-modify-write (ThreadingHTTPServer = parallel handlers)

    # recover an in-flight cast after a --serve restart (crash / code update / reboot of just the server)
    _saved = load_cast_state()
    _saved_grace = 0.0
    if _saved:
        try:
            _saved_grace = float(_saved.get("grace_until", 0) or 0)
        except (TypeError, ValueError):
            _saved_grace = 0.0
    if _saved and _saved.get("url") and (proxy_alive() or time.time() < _saved_grace):
        for k in state:
            if k in _saved:                       # round-trip explicit values, incl. device=""
                state[k] = _saved[k]
        grace["until"] = max(grace["until"], time.time() + 10)   # re-arm so first /status won't clear it
        log(f"recovered cast state: {state['name'] or state['device']} <- {state['url']}")
    else:
        clear_cast_state()   # stale state from a proxy that already exited

    def build_cast_args(u, d, qy, media, kind="dlna", cast=None, title="",
                        src_kind="", src_vod=False, src_ll=False, fallbacks=None, dvr=None,
                        dvr_start=-1.0, start_at=-1.0, dvr_back=0.0, dvr_window=0.0,
                        meta=False, thumb="", others=False, awake=True, hold=False, src_ladder=None):
        """(url, device, quality, media, kind) -> proxy CLI argv. kind 'cast' targets a Chromecast
        (HLS + pychromecast); 'dlna' targets a UPnP renderer (MPEG-TS + SOAP). Replay headers are
        NOT here. They ride in the env (see launch). --managed = control server owns kill+pidfile."""
        extra = [u, ("--cast" if kind == "cast" else "--proxy"), "--low-latency", "--managed"]
        if d:
            extra += ["--tv", d]
        if qy and qy != "best":
            extra += ["--quality", qy]
        if media:
            extra += ["--media-url", media]
        if fallbacks:
            extra += ["--fallback-media", json.dumps(fallbacks[:4])]
        if ((dvr_back and dvr_back > 0) or (dvr_window and dvr_window > 0)) and not dvr:
            # Only where there is no recording to rewind into: that path is proven, this one replays
            # a live stream by asking its own numbering for earlier segments. A window with no
            # distance behind the edge is cast as that window, opening at its edge.
            if dvr_back and dvr_back > 0:
                extra += ["--dvr-back", str(dvr_back)]
            if dvr_window and dvr_window > 0:
                extra += ["--dvr-window", str(dvr_window)]
        if dvr:
            extra += ["--dvr-media", json.dumps(dvr[:4])]
            if dvr_start is not None and dvr_start >= 0:
                extra += ["--dvr-start", str(dvr_start)]
        elif start_at is not None and start_at >= 0:
            extra += ["--start-at", str(start_at)]
        if src_kind:                          # classifier's verdict -> proxy skips its own source probe
            extra += ["--src-kind", src_kind]
            if src_vod:
                extra += ["--src-vod"]
            if src_ll:
                extra += ["--src-ll"]
            if src_ladder and kind == "cast":
                extra += ["--src-ladder", json.dumps(src_ladder)]
        if title:
            extra += ["--title", title]      # shown on the renderer instead of the raw URL
        if meta:
            extra += ["--meta"]
            if thumb.startswith(("http://", "https://")):
                extra += ["--thumb", thumb]
        if others:
            extra += ["--others"]
        if not awake:
            extra += ["--no-awake"]
        if hold:
            extra += ["--hold-quality"]
        if kind == "cast" and cast:
            if cast.get("port"):
                extra += ["--cast-port", str(cast["port"])]
            if cast.get("uuid"):
                extra += ["--cast-uuid", cast["uuid"]]
            if cast.get("name"):
                extra += ["--cast-name", cast["name"]]
            if cast.get("model"):
                extra += ["--cast-model", cast["model"]]
        if kind == "dlna" and cast and cast.get("control_url"):
            extra += ["--dlna-control", cast["control_url"]]
            for key in ("render_url", "render_desc"):
                if cast.get(key):
                    extra += ["--dlna-" + key.replace("_url", "").replace("_", "-"), cast[key]]
        return extra

    def stop_args(device, kind, cast):
        """The argv that stops playback on a device."""
        argv = ["--stop"]
        if device:
            argv += ["--tv", device]
        if kind == "cast":
            argv += ["--cast"]
            for key in ("port", "uuid", "name", "model"):
                if cast.get(key):
                    argv += [f"--cast-{key}", str(cast[key])]
        if kind == "dlna" and cast.get("control_url"):
            argv += ["--dlna-control", cast["control_url"]]
        return argv

    def launch(extra, headers=None):
        # frozen build: re-invoke the exe itself (no separate python + script); script build:
        # run the current interpreter on this file. Replay headers ride in the environment
        # (SLC_HEADERS), not argv, so credentials stay out of /proc/<pid>/cmdline.
        cmd = ([sys.executable] + extra) if FROZEN else [_child_python(), self_script] + extra
        try:
            # capture the proxy's [cast] logs (retries, restarts, stop reason); owner-only, never
            # through a symlink left at that name
            out = os.fdopen(os.open(PROXY_LOG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                                    | getattr(os, "O_NOFOLLOW", 0), 0o600), "w")
            if not IS_WIN:
                os.fchmod(out.fileno(), 0o600)
        except OSError:
            out = subprocess.DEVNULL
        kw = dict(stdin=subprocess.DEVNULL, stdout=out,
                  stderr=subprocess.STDOUT, close_fds=True)
        if headers:
            env = os.environ.copy()
            env["SLC_HEADERS"] = "\n".join(headers)
            kw["env"] = env
        if IS_WIN:
            kw["creationflags"] = 0x00000008 | NO_WINDOW   # DETACHED_PROCESS | CREATE_NO_WINDOW
        else:
            kw["start_new_session"] = True                 # detach on macOS/Linux
        try:
            proc = subprocess.Popen(cmd, **kw)
        finally:
            if out is not subprocess.DEVNULL:
                out.close()              # child keeps its own dup; we don't need ours
        return proc

    def _spawn_proxy(extra, headers):
        """Stop the current proxy and start a new one, recording its pid SYNCHRONOUSLY so
        proxy_alive() is true the instant the cast is registered (no startup teardown race)."""
        kill_previous_proxy()
        proc = launch(extra, headers)
        _write_pidfile(proc.pid)
        return proc.pid

    def relaunch_current(u, d, qy, media, headers, kind="dlna", cast=None, title="", opts=None, hold=False):
        """Re-cast the given stream at quality qy (snapshot args, not live state reads). opts is the
        rest of what the cast was first asked with, so the re-cast shows and allows the same. On a
        cast device the receiver stays open in between, and is closed if the re-cast does not start."""
        o = opts or {}
        old = _read_pidfile()
        carry = kind == "cast" and old is not None and proxy_alive()
        if carry:
            try:
                with open(PROXY_KEEP_FILE, "w", encoding="utf-8") as f:
                    f.write(str(old))
            except OSError:
                carry = False
        pid = _spawn_proxy((["--carry-on"] if carry else []) + build_cast_args(u, d, qy, media, kind, cast, title,
                                            src_kind=o.get("src_kind", ""), src_vod=bool(o.get("src_vod")),
                                            src_ll=bool(o.get("src_ll")), fallbacks=o.get("fallbacks"),
                                            dvr=dvr_state["urls"], meta=bool(o.get("meta")),
                                            thumb=o.get("thumb", "") or "", others=bool(o.get("others")),
                                            awake=o.get("awake", True) is not False, hold=hold,
                                            start_at=o.get("start_at", -1.0),
                                            src_ladder=o.get("src_ladder")), headers)
        if carry:
            threading.Thread(target=_close_unless_casting, args=(pid, stop_args(d, kind, cast or {})), daemon=True).start()
        return pid

    def _close_unless_casting(pid, argv):
        """Close the receiver a re-cast was to carry on with when its process ends within a minute
        and no other cast has taken its place."""
        end = time.monotonic() + 60
        while time.monotonic() < end:
            time.sleep(1)
            if _read_pidfile() not in (None, pid):
                return
            if not _pid_is_proxy(pid):
                if state.get("url") and not proxy_alive():
                    launch(argv)
                return

    ask_lock = threading.Lock()

    def ask_proxy(value="", hold=False, wait=6.0):
        """Ask the running cast to change to a quality without reloading, or, with no value, only
        where it is. Returns (changed, position in seconds or -1). Call it without _state_lock: the
        answer takes up to a few seconds."""
        if state.get("kind") != "cast" or not proxy_alive():
            return False, -1.0
        with ask_lock:
            n = secrets.token_hex(4)
            _safe_unlink(PROXY_ANS_FILE)
            if not _write_ipc(PROXY_CTL_FILE, {"go": "quality", "value": value, "hold": hold, "n": n}):
                return False, -1.0
            end = time.monotonic() + wait
            while time.monotonic() < end:
                time.sleep(0.1)
                try:
                    with open(PROXY_ANS_FILE, encoding="utf-8") as f:
                        ans = json.load(f)
                except (OSError, ValueError):
                    continue
                if ans.get("n") == n:
                    return bool(ans.get("ok")), float(ans.get("t", -1))
            return False, -1.0

    def keep_position(t):
        """Have the next re-cast open at t seconds; with t < 0 it opens where the last one did."""
        if t >= 0:
            state["opts"] = {**(state.get("opts") or {}), "start_at": t}

    def relaunch_locked(**changes):
        """Apply state changes and re-cast the current stream (the caller holds _state_lock).
        Returns the response dict."""
        if not state["url"]:
            state.update(changes)
            return {"ok": True, "casting": False}
        state.update(changes)
        u2, d2 = state["url"], state["device"]
        m2, h2 = state["media"], state["headers"]
        k2, c2 = state.get("kind", "dlna"), state.get("cast") or {}
        t2 = state.get("title", "")
        epoch["n"] += 1
        state["epoch"] = epoch["n"]
        grace["until"] = time.time() + 10        # tolerate the brief proxy gap during relaunch
        save_cast_state(state, grace["until"])
        relaunch_current(u2, d2, state["quality"], m2, h2, k2, c2, t2,
                         opts=state.get("opts") or {}, hold=bool(state.get("hold")))
        return {"ok": True, "casting": True}

    class CtrlHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # no keep-alive: each request closes cleanly

        def log_message(self, *a):
            pass

        def _allow_origin(self):
            # echo ONLY a browser-extension origin (never "*"): lets the extension read
            # responses while blocking arbitrary web pages from reading them.
            o = self.headers.get("Origin", "")
            return o if (o.startswith("moz-extension://") or o.startswith("chrome-extension://")) else ""

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            ao = self._allow_origin()
            if ao:
                self.send_header("Access-Control-Allow-Origin", ao)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def do_OPTIONS(self):
            # CORS preflight: only extension origins are allowed; a web page's preflight
            # gets no CORS headers, so it can't send the X-LanCast-Token header at all.
            ao = self._allow_origin()
            self.send_response(204)
            if ao:
                self.send_header("Access-Control-Allow-Origin", ao)
                self.send_header("Access-Control-Allow-Headers", "X-LanCast-Token, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _authed(self):
            if not secrets.compare_digest(self.headers.get("X-LanCast-Token", ""), TOKEN):
                self._json({"ok": False, "error": "unauthorized"}, 401)
                return False
            return True

        def _host_ok(self):
            # Defense-in-depth vs DNS rebinding: a rebound page becomes same-origin with this
            # loopback server, so only accept a loopback Host. The token is still the primary
            # gate; this rejects the rebinding class before dispatch. Port is ignored.
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self._json({"ok": False, "error": "forbidden"}, 403)
                return False
            return True

        def do_GET(self):
            if not self._host_ok() or not self._authed():
                return
            u = urllib.parse.urlparse(self.path)
            if u.path != "/ping":
                _ACTIVITY["at"] = time.monotonic()
            q = urllib.parse.parse_qs(u.query)
            handler = {
                "/devices": self._devices,
                "/qualities": self._qualities,
                "/quality": self._quality,
                "/stop": self._stop,
                "/rewind": self._rewind,
                "/control": self._control,
                "/sound": self._sound,
                "/status": self._status,
                "/ping": self._ping,
                "/log": self._log,
            }.get(u.path)
            if handler:
                handler(q)
            else:
                self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            # /cast carries the captured request headers (incl. Cookie) in the POST body, not the
            # URL/query string, so credentials never land in a URL or access log (and the helper
            # forwards them to streamlink via env + a 0600 config file, never argv).
            if not self._host_ok() or not self._authed():
                return
            u = urllib.parse.urlparse(self.path)
            _ACTIVITY["at"] = time.monotonic()
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                length = 0
            if length > 262144:   # legit /cast bodies are a few KB; cap to bound memory
                self._json({"ok": False, "error": "request too large"}, 413)
                return
            body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
            q = urllib.parse.parse_qs(body)
            if u.path == "/cast":
                self._cast(q)
            elif u.path == "/qualities":       # POST so the page's Cookie (for reading its ladder) stays out of the URL
                self._qualities(q)
            elif u.path == "/recording":       # POST for the same reason: the candidates carry page headers
                self._recording(q)
            elif u.path == "/quit":
                self._quit(q)
            elif u.path == "/settings":
                self._settings(q)
            elif u.path == "/update":
                self._update_now(q)
            else:
                self._json({"ok": False, "error": "not found"}, 404)

        def _cast(self, q):
            if _python_gone():
                self._json({"ok": False, "reason": "restarting",
                            "error": "the helper's Python was updated; the helper is restarting"}, 503)
                _restart_for_python()
                return
            url = (q.get("url", [""])[0]).strip()
            device = (q.get("device", [""])[0]).strip()   # chosen TV host/IP
            name = (q.get("name", [""])[0]).strip()        # friendly name (for status)
            title = (q.get("title", [""])[0]).strip()      # stream title (for status)
            quality = _safe_quality(q.get("quality", [""])[0])
            media = (q.get("media", [""])[0]).strip()      # a single sniffed media URL (fallback)
            medias_raw = (q.get("medias", [""])[0]).strip()  # all sniffed HLS URLs (JSON): understand + cast the master
            headers = parse_replay_headers(q.get("headers", [""])[0])
            _set_cookie_scope(media or url, headers)   # the headers were captured on the sniffed media; with none, scope them to url
            media_probed = False
            medias = []                                    # sniffed sibling playlists (fallbacks for the proxy)
            src_kind, src_vod, src_ll = "", False, False   # the classifier's verdict -> the proxy skips re-probing
            src_ladder = None                              # and the renditions of the master it read
            if media and not (media.startswith("http://") or media.startswith("https://")):
                media = ""    # ignore a bogus media URL -> fall back to resolving the page
            # A player living on a browser-internal page (an extension-hosted viewer) has no fetchable
            # page url, but its sniffed media is castable all the same; the page url is then only
            # display context, and everything downstream that touches it already falls back.
            if not (url.startswith("http://") or url.startswith("https://") or media):
                self._json({"ok": False, "error": "invalid URL: " + url[:60]})
                return
            # Cast a rendition by its OWN url from the page's ladder (the extension reads it - inline, or
            # resolved in-page - so it's freshly minted). A numeric pick -> that height; "best"/no pick ->
            # the highest. This also avoids casting the sniffed VARIANT playlist, whose signed url some hosts
            # make single-use (a classify probe plus the proxy fetch would then 410) - see probe_media=False.
            # Empty (no ladder, e.g. a live cam) -> the sniffed path below still runs.
            picked_url = ""
            try:
                _lad = {int(k): v for k, v in (json.loads(q.get("ladder", ["{}"])[0] or "{}")).items()}
            except Exception:
                _lad = {}
            if _lad:
                _qh = re.match(r"(\d+)", quality or "")
                _k = int(_qh.group(1)) if _qh else max(_lad)
                _cand = _lad.get(_k, "")
                if isinstance(_cand, str) and _cand.startswith(("http://", "https://")):
                    picked_url = _cand
            if medias_raw or picked_url:
                # General path: understand the sniffed HLS stream from its content and cast a media
                # (variant) playlist. When a quality was picked, try that quality's own url first, and fall
                # back to the sniffed (playing) quality if it can't be cast - so a stale/unavailable pick
                # never breaks casting.
                try:
                    medias = json.loads(medias_raw) if medias_raw else []
                except Exception:
                    medias = []
                medias = [m for m in medias if isinstance(m, str)] if isinstance(medias, list) else []
                hmap = _headers_list_to_map(headers)
                model = None
                if picked_url:
                    cand = _classify_stream([picked_url], hmap, probe_media=False)   # picked quality's own stream
                    if cand["source"] and cand["castable"]:
                        model = cand
                        log(f"control: quality {quality} -> its own stream")
                if model is None and medias:
                    model = _classify_stream(medias, hmap)          # fallback: the sniffed (playing) quality
                if model is not None:
                    if not model["source"] or not model["castable"]:
                        reason = model["reason"] or "unplayable"
                        log(f"control: cast rejected ({reason}) {_redact_url(model['source'])[:70]}")
                        _emsg = {"obfuscated": "this server hides the video inside images - try another server",
                                 "drm": "this stream is DRM-protected"}
                        self._json({"ok": False, "reason": reason,
                                    "error": _emsg.get(reason, f"stream not castable ({reason})")})
                        return
                    # Cast the MEDIA (variant) playlist, not the master. The receiver plays a bare media
                    # playlist reliably but fails to load a proxied master, even a single-variant one. The
                    # signed URLs are TTL-based (re-fetchable within the window), so casting the variant
                    # directly is safe. Pick the requested quality (or the highest); a live stream keeps its
                    # fresh chunklist below.
                    vs = model["variants"]
                    pick = next((v for v in vs if v["quality"] == quality), None) or (vs[0] if vs else None)
                    media = pick["url"] if pick else model["source"]
                    # A rendition taller than the TV's H.264 decoder cap (_H264_MAXH, ~1088) won't decode -
                    # a portrait / very-tall video hits this. Drop to the tallest rendition that fits. The
                    # page ladder is keyed by height, so pick the highest entry <= the cap and cast it.
                    if pick and pick.get("height", 0) > _H264_MAXH and pick.get("vcodec", "") in ("h264", ""):
                        try:
                            _lad = {int(k): u for k, u in (json.loads(q.get("ladder", ["{}"])[0] or "{}")).items()}
                        except Exception:
                            _lad = {}
                        _fit = max((k for k in _lad if k <= _H264_MAXH and isinstance(_lad[k], str)
                                    and _lad[k].startswith(("http://", "https://"))), default=None)
                        if _fit is not None:
                            _alt = _classify_stream([_lad[_fit]], hmap, probe_media=False)
                            if _alt.get("source") and _alt.get("castable") and _alt.get("variants"):
                                model, pick = _alt, _alt["variants"][0]
                                media = pick["url"]
                                log(f"control: rendition too tall for the decoder -> {pick.get('height', 0)}p")
                    media_probed = True
                    # a LIVE stream: cast the fresh media the classifier chose, not a stale/wrong/AV1 variant
                    if model["live"] and model["source"]:
                        media = model["source"]
                    elif model["separate_av"] and model["role"] == "master":
                        # The variant's own playlist has video only, so the proxy serves the master
                        # cut down to this variant and its audio.
                        media = model["source"]
                    # The classifier already fetched + understood the source (HLS, live/VOD, low-latency),
                    # so hand the verdict to the proxy: it can skip re-fetching to re-probe (a slow, and on
                    # single-use hosts wasteful, second look at the same URL before the TV even loads).
                    src_kind = "hls"
                    src_vod = not model["live"]
                    src_ll = model["low_latency"]
                    src_ladder = model["ladder"]
            # replace=1: the viewer asked for this in place of what is casting (another video, or the
            # same one at another quality), so a running cast is stopped instead of reported back
            replace = (q.get("replace", [""])[0]) == "1"
            # ignore an in-flight proxy during a Stop window: it's being torn down, so a re-cast
            # should start a fresh one rather than be told it's "already" casting (empty target).
            if not replace and proxy_alive() and time.time() >= stopping["until"]:
                with _state_lock:
                    snap = {k: state[k] for k in _CAST_SNAP_FIELDS}
                self._json({"ok": True, "already": True, **snap})
                return
            if media and not media_probed:
                # single sniffed URL (older extension / a direct file): pre-flight it so a DRM/offline
                # stream fails fast with a clear message instead of leaving the TV black. Headers (Cookie)
                # reach the probe via a private 0600 --config file, not argv.
                cfg = _write_header_config(headers)
                try:
                    ok, reason, detail = probe_stream(_proto_target(media), cfg)
                finally:
                    _safe_unlink(cfg)
                if _declares_drm(media, headers):
                    # streamlink's verdict aside (a probe that could not run passes): a stream that
                    # declares its own key delivery cannot play on the receiver.
                    ok, reason, detail = False, "drm", "the stream declares its own key delivery"
                if not ok and reason == "unplayable" and _source_reachable(media, headers):
                    # streamlink's resolver can't open some CDN media playlists (fragmented-MP4, a
                    # .mp4/ path) that the cast's own reverse-proxy serves fine -> trust the proxy.
                    ok, reason, detail = True, "", ""
                if not ok:
                    log(f"control: probe rejected ({reason}) {_redact_url(media)[:80]} -> {detail[:120]}")
                    self._json({"ok": False, "reason": reason, "error": detail})
                    return
            # pick the cast protocol: the way the popup chose, when the device is known to answer
            # that way; else the discovered device's own kind; default DLNA. For cast, carry the
            # device's connect details.
            kind = (q.get("kind", [""])[0]).strip().lower()
            dev = peek_device_by_host(device, kind)
            if dev and dev.get("kind"):
                kind = dev["kind"]
            if kind not in ("cast", "dlna"):
                kind = "dlna"
            cinfo = {}
            if kind == "cast":
                cinfo = {"port": (dev or {}).get("port", 8009), "uuid": (dev or {}).get("uuid", ""),
                         "name": (dev or {}).get("name", name), "model": (dev or {}).get("model", "")}
            elif kind == "dlna":
                # the control url discovery read off the renderer's own description. Sets serve that
                # description at different paths, so the proxy gets the url passed in directly
                cinfo = {"control_url": (dev or {}).get("control_url", ""),
                         "render_url": (dev or {}).get("render_url", ""),
                         "render_desc": (dev or {}).get("render_desc", ""), "name": (dev or {}).get("name", name)}
            # Sniffed sibling playlists ride along as fallbacks: a host that mints per-request
            # signatures can kill the chosen url between the classify fetch and the proxy's own,
            # while the stream the page itself is playing provably serves.
            _fb = [m for m in medias if m != media]
            # The recording of the ongoing broadcast, when the page has one. The extension resolves it
            # while the page plays and sends the answer here; the proxy then serves it at /dvr.m3u8, so
            # the cast can rewind across the whole stream while watching live stays on the edge.
            dvr_state["urls"], dvr_state["told"] = [], False
            _dvr_done = (q.get("dvrrec", [""])[0]).strip()
            if not _dvr_done.startswith(("http://", "https://")):
                _dvr_done = _rec_by_page.get(url, "")     # resolved on an earlier cast of this page
            if not _dvr_done.startswith(("http://", "https://")) and "kick.com" in url and kind == "cast":
                _dvr_done = _kick_recording(url, quality)  # the site names it, sniffed or not
            if _dvr_done.startswith(("http://", "https://")):
                dvr_state["urls"] = [_dvr_done]
                _rec_by_page[url] = _dvr_done
                while len(_rec_by_page) > 24:
                    _rec_by_page.pop(next(iter(_rec_by_page)))
            try:
                _dvr_start = float((q.get("dvrstart", [""])[0]) or -1)
            except ValueError:
                _dvr_start = -1.0
            # Where the page's own player sits, for a source with no separate recording: a VOD casts
            # from there instead of from its beginning.
            try:
                _start_at = float((q.get("start", [""])[0]) or -1)
            except ValueError:
                _start_at = -1.0
            try:
                _dvr_back = max(0.0, float((q.get("behind", [""])[0]) or 0))   # how far behind its edge the page sits
            except ValueError:
                _dvr_back = 0.0
            try:
                _dvr_win = max(0.0, float((q.get("window", [""])[0]) or 0))    # and how much of it the source offers
            except ValueError:
                _dvr_win = 0.0
            _pg = (q.get("pg", [""])[0]).strip()
            if _pg:
                log(f"control: page reports live/behind/window {_pg[:40]}")
            # What the cast shows to the other devices on the network, and whether they can control it:
            # both off unless the extension's settings say otherwise.
            _meta = (q.get("meta", [""])[0]).strip() == "1"
            _thumb = (q.get("thumb", [""])[0]).strip()[:500]
            _others = (q.get("others", [""])[0]).strip() == "1"
            _awake = (q.get("awake", [""])[0]).strip() != "0"     # on unless the settings turn it off
            _hold = (q.get("hold", [""])[0]).strip() == "1"       # the viewer picked this quality: never step it down
            # The page's renditions by height, kept so a step down can pick the next one by its own url.
            _ladder = {str(k): v for k, v in _lad.items()
                       if isinstance(v, str) and v.startswith(("http://", "https://"))}
            if _dvr_back > 0 or _dvr_win > 0:
                log(f"control: page sits {int(_dvr_back)}s behind its edge, window {_dvr_win / 3600:.1f}h")
            # The same page cast again in place of itself (another quality) goes on from where it was.
            if replace and _start_at < 0 and url == state.get("url"):
                _start_at = ask_proxy()[1]
            extra = build_cast_args(url, device, quality, media, kind, cinfo, title,
                                    src_kind, src_vod, src_ll, fallbacks=_fb,
                                    dvr=dvr_state["urls"], dvr_start=_dvr_start,
                                    start_at=_start_at, dvr_back=_dvr_back, dvr_window=_dvr_win,
                                    meta=_meta, thumb=_thumb, others=_others, awake=_awake, hold=_hold,
                                    src_ladder=src_ladder)
            _own_time = not (dvr_state["urls"] or _dvr_back or _dvr_win)   # a start counted on the video's own timeline
            _opts = {"start_at": _start_at if _own_time else -1.0, "src_kind": src_kind, "src_vod": src_vod, "src_ll": src_ll, "src_ladder": src_ladder, "fallbacks": _fb,
                     "meta": _meta, "thumb": _thumb, "others": _others, "awake": _awake}
            already, this_epoch, spawn_err = None, 0, None
            with _state_lock:
                if not replace and proxy_alive() and time.time() >= stopping["until"]:   # re-check atomically
                    already = {k: state[k] for k in _CAST_SNAP_FIELDS}
                else:
                    stopping["until"] = 0  # a fresh cast cancels any pending stop-suppression
                    _safe_unlink(PROXY_ERR_FILE)         # clear a stale expired-source flag from a prior cast
                    _safe_unlink(PROXY_NOLIVE_FILE)      # and a stale "no live edge" marker
                    _safe_unlink(PROXY_NOW_FILE)
                    _safe_unlink(PROXY_SEEK_FILE)        # and a stale "this one can be moved through"
                    _safe_unlink(PROXY_LINK_FILE)        # and a stale word on the TV's link
                    _safe_unlink(PROXY_PLAINRX_FILE)     # and a stale "playing on the default receiver"
                    try:
                        _spawn_proxy(extra, headers)    # kill old (if any) + launch + record pid
                    except OSError as e:
                        spawn_err = e
                if spawn_err is None and already is None:
                    epoch["n"] += 1
                    this_epoch = epoch["n"]
                    grace["until"] = time.time() + 10   # cover the child's startup window
                    state.update(url=url, device=device, name=name, title=title, quality=quality,
                                 media=media, headers=headers, epoch=this_epoch, kind=kind, cast=cinfo,
                                 auto={}, hold=_hold, ladder=_ladder, opts=_opts)
                    save_cast_state(state, grace["until"])
            if spawn_err is not None:
                log(f"control: could not start the cast process: {spawn_err}")
                self._json({"ok": False, "error": f"could not start the cast process: {spawn_err}"}, 500)
                return
            if already is not None:
                self._json({"ok": True, "already": True, **already})
                return

            def _title_worker(u2, ep):
                t = fetch_stream_title(u2)
                with _state_lock:
                    if t and state.get("url") == u2 and state.get("epoch") == ep:  # still this cast
                        state["title"] = t
                        save_cast_state(state, grace["until"])
            threading.Thread(target=_title_worker, args=(url, this_epoch), daemon=True).start()

            log(f"control: cast {_redact_url(url)} -> {name or device or 'default'}")
            self._json({"ok": True, "url": url, "device": device, "name": name,
                        "title": title, "quality": quality})

        def _devices(self, q):
            if q.get("fresh", [""])[0] == "1":
                _refresh_devices()          # live scan -> drops powered-off devices
            self._json({"ok": True, "devices": cached_devices()})

        def _qualities(self, q):
            qurl = (q.get("url", [""])[0]).strip()
            raw_h = (q.get("h", [""])[0]).strip()          # sniffed source: list the master playlist's variants
            raw_urls = (q.get("urls", [""])[0]).strip()    # all HLS URLs the tab sniffed (the master is often one)
            if raw_h or raw_urls:
                try:
                    hmap = json.loads(raw_h) if raw_h else {}
                except Exception:
                    hmap = {}
                if not isinstance(hmap, dict):
                    hmap = {}
                try:
                    urls = json.loads(raw_urls) if raw_urls else []
                except Exception:
                    urls = []
                urls = [u for u in urls if isinstance(u, str)] if isinstance(urls, list) else []
                if not urls and qurl:
                    urls = [qurl]
                log("qualities: names=" + ", ".join(u.split("?")[0].rsplit("/", 1)[-1][:44] for u in urls[:24]))
                # A watch page can inline its whole rendition ladder ({height:url}); only the playing quality
                # is ever sniffed, so when the page supplied that ladder it is the authoritative list. Prefer
                # it and skip probing for a master: guessing/fetching master URLs the host doesn't serve is
                # wasted, slow work once the page has already told us every quality. A live cam room inlines
                # no ladder, so it still resolves the sniffed master for its variants.
                raw_lad = (q.get("ladder", [""])[0]).strip()
                try:
                    ladder = {int(k): v for k, v in (json.loads(raw_lad) or {}).items()} if raw_lad else {}
                except Exception:
                    ladder = {}
                by_h, vs = {}, []                          # height -> label, richest label kept
                if not ladder:
                    # A DASH manifest lists its heights itself, and guessing master-playlist siblings
                    # against one burns seconds of 404s. When the first url doesn't even claim to be an
                    # HLS playlist, one content probe decides the family before any guessing starts.
                    probed = {}
                    _first = urls[0] if urls else ""
                    if _first and not _first.split("?")[0].lower().endswith((".m3u8", ".m3u")):
                        probed[_first] = _fetch_playlist(_first, hmap)
                    if probed.get(_first) and "<MPD" in probed[_first]:
                        for hgt in _mpd_video_heights(probed[_first]):
                            by_h[hgt] = f"{hgt}p"
                    else:
                        _mu, vs, _t = _resolve_sniffed_master(urls, hmap)
                        for v in vs:
                            mm = re.match(r"(\d+)", v["quality"])
                            if mm:
                                by_h[int(mm.group(1))] = v["quality"]
                        if not by_h:
                            # no HLS among the urls; a DASH manifest later in the list still counts
                            for _u in urls:
                                _t2 = probed[_u] if _u in probed else _fetch_playlist(_u, hmap)
                                if _t2 and "<MPD" in _t2:
                                    for hgt in _mpd_video_heights(_t2):
                                        by_h[hgt] = f"{hgt}p"
                                    break
                for hgt in ladder:
                    by_h.setdefault(hgt, f"{hgt}p")
                quals = [by_h[hgt] for hgt in sorted(by_h, reverse=True)] or [v["quality"] for v in vs]
                log(f"qualities: sniffed n={len(urls)} hdrs={list(hmap)} -> {len(vs)}"
                    + (f" +page{sorted(ladder, reverse=True)}" if ladder else "")
                    + f" [ldiag={(q.get('ldiag', [''])[0])[:130]}]")
                self._json({"ok": True, "qualities": quals, "matrix": []})
                return
            m = stream_meta(qurl) if qurl else {"qualities": []}
            self._json({"ok": True, "qualities": m.get("qualities", []), "matrix": m.get("matrix", [])})

        def _recording(self, q):
            """Which of a tab's sniffed playlists is the recording of the broadcast it is playing, if
            any. Answered here rather than at cast time so the sniffer can ask while the page plays and
            the popup opens already knowing; the answer is cached per candidate set, since resolving it
            costs one fetch per candidate."""
            try:
                urls = json.loads((q.get("urls", [""])[0]).strip() or "[]")
            except Exception:
                urls = []
            urls = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))][:6]
            page = (q.get("page", [""])[0]).strip()
            if not urls:
                # Nothing sniffed yet; a Kick page still names its recording through the site's api.
                rec = _kick_recording(page, _safe_quality(q.get("quality", [""])[0])) if "kick.com" in page else ""
                self._json({"ok": True, "rec": rec, "live": _kick_live(page)})
                return
            try:
                hmap = json.loads((q.get("h", [""])[0]).strip() or "{}")
            except Exception:
                hmap = {}
            if not isinstance(hmap, dict):
                hmap = {}
            key = _safe_quality(q.get("quality", [""])[0]) + "\n" + "\n".join(sorted(urls))
            hit = _rec_cache.get(key)
            if hit and time.time() - hit[1] < 300:
                self._json({"ok": True, "rec": hit[0], "live": _kick_live(page)})
                return
            rec = _recording_among(urls, lambda u: _fetch_playlist(u, hmap),
                                   _safe_quality(q.get("quality", [""])[0]))
            if not rec and "kick.com" in page:
                rec = _kick_recording(page, _safe_quality(q.get("quality", [""])[0]))
            _rec_cache[key] = (rec, time.time())
            while len(_rec_cache) > 24:
                _rec_cache.pop(next(iter(_rec_cache)))
            log(f"recording: {'resolved' if rec else 'none'} among {len(urls)} sniffed playlist(s)")
            # Whether the broadcast is still running travels with the answer, so a page that is
            # showing its recording still gets its live edge offered.
            self._json({"ok": True, "rec": rec, "live": _kick_live(page)})

        def _rewind(self, q):
            # Switch the running cast between the live edge and the recording. Written for the proxy
            # to pick up on its next tick: the swap is one player load inside the cast that is already
            # running, so neither a relaunch nor a fresh page resolve has to happen first.
            with _state_lock:
                active = proxy_alive() and state.get("url") and state.get("kind") == "cast"
                has_dvr = bool(dvr_state["urls"])
            if not active:
                self._json({"ok": False, "error": "not casting"})
                return
            if (q.get("live", [""])[0]).strip():
                req = {"go": "live"}
            elif (q.get("behind", [""])[0]).strip() and os.path.exists(PROXY_SEEK_FILE):
                try:
                    b = max(0.0, float((q.get("behind", ["0"])[0]) or 0))
                except ValueError:
                    b = 0.0
                req = {"go": "behind", "behind": b}
            elif (q.get("seek", [""])[0]).strip() and os.path.exists(PROXY_SEEK_FILE):
                # Move within what this cast is already playing. A recording is a source to switch to;
                # this is the same source at another moment, which is all a cast carrying its own
                # timeline needs to be asked for.
                try:
                    t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                except ValueError:
                    t = 0.0
                req = {"go": "seek", "t": t}
            elif has_dvr:
                try:
                    t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                except ValueError:
                    t = 0.0
                req = {"go": "dvr", "t": t}
            else:
                self._json({"ok": False, "error": "no recording for this cast"})
                return
            try:
                with open(PROXY_CTL_FILE, "w", encoding="utf-8") as f:
                    json.dump(req, f)
            except OSError as e:
                self._json({"ok": False, "error": f"ctl write failed: {e}"})
                return
            log(f"control: rewind -> {req}")
            self._json({"ok": True, **req})

        def _control(self, q):
            """A command from the popup's player controls, left for the running cast to carry out."""
            do = q.get("do", [""])[0]
            try:
                v = float(q.get("v", ["0"])[0])
            except ValueError:
                v = -1.0
            if do not in _PLAYER_CMDS or not 0 <= v < 1e7:      # nan fails this too
                self._json({"ok": False, "error": "bad command"}, 400)
                return
            with _state_lock:
                active = bool(proxy_alive() and state.get("url"))
            self._json({"ok": active and _write_ipc(f"{PROXY_DO_FILE}-{_PLAYER_CMDS[do]}.json",
                                                    {"do": do, "v": v, "at": time.time()})})

        def _sound(self, q):
            """Choose the equipment whose volume the popup moves while casting to the current TV, by its
            id; an empty id goes back to the TV's own. The choice is kept for that TV."""
            ident = q.get("id", [""])[0]
            with _state_lock:
                tv = state.get("device") or ""
            with _dev_lock:
                dev = next((d for d in _dev_cache if d["id"] == ident and d.get("render_url")), None)
            if not tv or (ident and not dev and _sound_choice(tv).get("id") != ident):
                self._json({"ok": False, "error": "unknown device"}, 400)
                return
            if dev or not ident:
                with _settings_lock:
                    st = _read_json(SETTINGS_FILE)
                    kept = st["sound"] if isinstance(st.get("sound"), dict) else {}
                    kept.pop(tv, None)
                    if dev:
                        kept[tv] = {k: dev.get(k, "") for k in ("id", "name", "host", "render_url", "render_desc")}
                    st["sound"] = kept
                    _write_json(SETTINGS_FILE, st)
                log(f"control: the popup's volume moves {dev['name'] if dev else 'the TV'}")
            self._json({"ok": True})

        def _quality(self, q):
            # A quality the viewer picks holds for the cast: no step down is taken from it, and a
            # step already taken is no longer reported.
            # only=1 asks for the change just where it needs no new cast, and inplace in the answer
            # says whether it was made: the popup recasts a page's own source itself.
            val = _safe_quality(q.get("value", [""])[0])
            only = (q.get("only", [""])[0]) == "1"
            _safe_unlink(PROXY_LINK_FILE)
            with _state_lock:
                same = bool(state["url"]) and val == state["quality"]
                ep = state.get("epoch")
            changed, at = (False, -1.0) if same else ask_proxy(val, hold=True)
            with _state_lock:
                if same or (changed and state.get("epoch") == ep):
                    state.update(quality=val, hold=True, auto={})
                    save_cast_state(state, grace["until"])
                    resp = {"ok": True, "quality": val, "casting": True, "unchanged" if same else "inplace": True}
                elif only:
                    resp = {"ok": True, "casting": bool(state["url"]), "inplace": False}
                elif state.get("epoch") != ep:       # another cast took its place meanwhile
                    resp = {"ok": True, "casting": bool(state["url"])}
                else:
                    keep_position(at)
                    resp = relaunch_locked(quality=val, hold=True, auto={})
                resp["quality"] = val
            self._json(resp)

        def _stop(self, q):
            _safe_unlink(PROXY_ERR_FILE)   # the cast is over: clear any expired-source flag so /status stops reporting it
            _safe_unlink(PROXY_LINK_FILE)
            with _state_lock:
                dev = state.get("device") or ""               # the casting TV, capture before clearing
                kind = state.get("kind", "dlna")
                cinfo = state.get("cast") or {}
                pid = _read_pidfile()                          # the EXACT proxy to stop
                state.update(_empty_cast_state())
                grace["until"] = 0                            # cancel any in-flight recast grace
                clear_cast_state()
                # Report idle right away (so /status can't flip the popup back to "casting"),
                # but let --stop tear the proxy down CLEANLY: tell the TV to stop first (SOAP for
                # DLNA, quit-app for cast), then kill the proxy. --kill-pid so a slow stop can't
                # later kill a DIFFERENT proxy that a quick re-cast started.
                stopping["until"] = time.time() + 6
                argv = stop_args(dev, kind, cinfo)
                if pid is not None:
                    argv += ["--kill-pid", str(pid)]
                launch(argv)
            self._json({"ok": True, "stopped": True})

        def _status(self, q):
            with _state_lock:
                now = time.time()
                if now < stopping["until"]:
                    # a clean Stop is in progress: report idle and leave the proxy alone so
                    # --stop can do SOAP-then-kill without the TV erroring on a cut stream.
                    alive = False
                    snap = {k: _empty_cast_state()[k] for k in _CAST_SNAP_FIELDS}
                else:
                    alive = proxy_alive() or now < grace["until"]   # grace: re-cast in flight
                    # orphan reconcile: a live proxy we have no target for (state lost across a
                    # --serve restart/crash) can't be represented -> stop it and report idle,
                    # instead of a phantom "casting to nowhere". The grace check keeps a legit
                    # quality re-cast (url still set) from tripping this.
                    if alive and not state.get("url") and now >= grace["until"]:
                        kill_previous_proxy()
                        try:
                            os.remove(PIDFILE)
                        except OSError:
                            pass
                        alive = False
                    if not alive:
                        state.update(_empty_cast_state())
                        clear_cast_state()
                    snap = {k: state[k] for k in _CAST_SNAP_FIELDS}
            # a fatal proxy error (the source url expired: 410/403) written by the running proxy: surface it
            # so the popup can tell the user the stream expired and to reload the page.
            perror, preason = None, ""
            try:
                with open(PROXY_ERR_FILE, encoding="utf-8") as _ef:
                    _pe = json.load(_ef)
                if time.time() - _pe.get("ts", 0) < 90:
                    perror = _pe.get("code", 410)
                    preason = _pe.get("reason") or ""
            except Exception:
                pass
            _nolive = os.path.exists(PROXY_NOLIVE_FILE)
            _plainrx = os.path.exists(PROXY_PLAINRX_FILE)
            _seekable = ""
            try:
                with open(PROXY_SEEK_FILE, encoding="utf-8") as _sf:
                    _seekable = (_sf.read(16) or "vod").strip()
            except OSError:
                _seekable = ""
            _player = _playing_now() if alive else None
            if _player and "sound" in _player:
                _player["sounds"] = sound_devices(snap.get("device") or "")
            _dvr_on = bool(alive and dvr_state["urls"])
            if _dvr_on and not dvr_state.get("told"):
                dvr_state["told"] = True
                log("control: offering rewind to the popup (recording resolved)")
            self._json({"ok": True, "casting": alive, **snap,
                        **({"perror": perror} if perror else {}),
                        **({"preason": preason} if preason else {}),
                        **({"player": _player} if _player else {}),
                        **({"dvr": True} if _dvr_on else {}),
                        **({"nolive": True} if (alive and _nolive) else {}),
                        **({"plainrx": True} if (alive and _plainrx) else {}),
                        **({"seekable": _seekable} if (alive and _seekable) else {})})

        def _ping(self, q):
            # The popup reports what the page's own player says each time it reads it, so the
            # point it offers can be followed in the log; only a changed report is written.
            _pg = (q.get("pg", [""])[0]).strip()
            if _pg and _pg != _PAGE_NOTE["last"]:
                _PAGE_NOTE["last"] = _pg
                log(f"control: page reports live/behind/window {_pg[:90]}")
            resp = {"ok": True, "pong": True, "version": HELPER_VERSION}
            if _UPDATE["latest"]:
                resp["latest"] = _UPDATE["latest"]
                if _UPDATE["min_ext"]:
                    resp["min_ext"] = _UPDATE["min_ext"]
            resp["auto_update"] = _auto_update_setting()
            _off = _self_update_blocker()
            if _off and _off != "setting":
                resp["auto_update_off"] = _off       # env, source, readonly or platform
            if _UPDATE["updated"]:
                resp["updated"] = _UPDATE["updated"]
            if _UPDATE["failed"]:
                resp["update_failed"] = _UPDATE["failed"]
            _ready, _entry = _update_ready()
            if _entry:
                resp["update_ready"] = _ready        # the popup's notice can install it on a click
            self._json(resp)

        def _update_now(self, q):
            # The popup's update notice asks for the verified update to be installed now, whether or
            # not automatic updates are on, unless a cast is running.
            ver, entry = _update_ready()
            if not entry:
                _check_latest_version()
                ver, entry = _update_ready()
            if not entry:
                self._json({"ok": False, "error": _self_update_blocker() or "none"})
                return
            with _state_lock:
                casting = bool(state.get("url"))
            if casting or proxy_alive():
                self._json({"ok": False, "error": "casting"})
                return
            self._json({"ok": True, "version": ver})
            threading.Thread(target=lambda: (time.sleep(0.3), _install_update(ver, entry, asked=True)),
                             daemon=True).start()

        def _log(self, q):
            self._json({"ok": True, "log": _shareable_log(TOKEN)})

        def _settings(self, q):
            v = (q.get("auto_update", [""])[0]).strip()
            if v in ("0", "1"):
                with _settings_lock:
                    st = _read_json(SETTINGS_FILE)
                    st["auto_update"] = v == "1"
                    _write_json(SETTINGS_FILE, st)
                log(f"settings: automatic helper updates {'on' if v == '1' else 'off'}")
            self._json({"ok": True, "auto_update": _auto_update_setting()})

        def _quit(self, q):
            # Graceful self-shutdown so an installer can replace our exe without killing us from
            # outside. A running exe stays locked, and a per-user installer's taskkill can't reach
            # a helper that happens to run elevated. A process can always end itself, though, so a
            # token-gated loopback call frees the file even when an external kill would be denied.
            self._json({"ok": True, "quitting": True})
            def _shutdown():
                time.sleep(0.3)   # let the response flush before the process dies
                try:
                    with _state_lock:
                        kind = state.get("kind", "dlna")
                        cinfo = state.get("cast") or {}
                        dev = state.get("device") or ""
                        state.update(_empty_cast_state())
                        clear_cast_state()
                    if kind == "cast" and dev:
                        cast_quit(dev, cinfo.get("port"), cinfo.get("uuid"),
                                  cinfo.get("model"), cinfo.get("name"))
                    kill_previous_proxy()   # stop the detached cast child so it frees the exe too
                    _safe_unlink(PIDFILE)
                except Exception:
                    pass
                os._exit(0)
            threading.Thread(target=_shutdown, daemon=True).start()

    def _dev_loop():
        while True:
            try:
                _refresh_devices()
            except Exception:
                pass
            if _python_gone():
                with _state_lock:
                    casting = bool(state.get("url"))
                if not casting and not proxy_alive():
                    _restart_for_python(0)
                    return
            time.sleep(25)
    threading.Thread(target=_dev_loop, daemon=True).start()

    def _idle_for_update():
        with _state_lock:
            casting = bool(state.get("url"))
        return (not casting and not proxy_alive()
                and time.monotonic() - _ACTIVITY["at"] >= UPDATE_IDLE_SECS)
    # keeps /ping's latest/min_ext fresh, and installs a verified update while idle
    threading.Thread(target=_update_check_loop, args=(_idle_for_update,), daemon=True).start()
    threading.Thread(target=_refresh_ytdlp_loop, daemon=True).start()  # keeps YouTube resolves working
    def _link_watch_loop():
        """Steps the cast's quality down once the proxy reports that the TV takes less than it
        needs, and records the step for the popup; a quality the viewer picked is left alone."""
        while True:
            time.sleep(2)
            try:
                with open(PROXY_LINK_FILE, encoding="utf-8") as f:
                    info = json.load(f)
            except (OSError, ValueError):
                continue
            _safe_unlink(PROXY_LINK_FILE)
            try:
                if info.get("pid") != _read_pidfile() or time.time() - float(info.get("ts", 0)) > 120:
                    continue
                with _state_lock:
                    if not state["url"] or state.get("hold") or state.get("kind") != "cast":
                        continue
                    snap = {k: state.get(k) for k in ("url", "quality", "media", "ladder", "opts", "epoch")}
                to, to_media, now = _lower_quality(snap)     # may resolve the page: outside the lock
                changed, at = ask_proxy(to) if to else (False, -1.0)
                with _state_lock:
                    if state.get("epoch") != snap["epoch"] or state.get("hold"):
                        continue
                    note = {"from": now, "to": to, "mbps": info.get("mbps"), "need": info.get("need")}
                    if to:
                        log(f"control: the TV takes {info.get('mbps')} Mb/s and {now} needs {info.get('need')}: "
                            f"stepping down to {to}")
                        changes = {"quality": to, "auto": note}
                        if to_media:
                            changes["media"] = to_media
                        if changed:
                            state.update(changes)
                            save_cast_state(state, grace["until"])
                        else:
                            keep_position(at)
                            relaunch_locked(**changes)
                    else:
                        log(f"control: the TV takes {info.get('mbps')} Mb/s and {now} needs {info.get('need')}; "
                            f"nothing below it to step down to")
                        state["auto"] = note
                        save_cast_state(state, grace["until"])
            except Exception as e:
                log(f"control: quality step failed: {type(e).__name__}: {str(e)[:80]}")

    threading.Thread(target=_link_watch_loop, daemon=True).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), CtrlHandler)
    log(f"control server on http://127.0.0.1:{port}  (/cast?url=  /stop  /ping  /devices)")
    httpd.serve_forever()


# --- Entry points: per-mode runners (stop/cast/proxy) and main() dispatch ---
def run_stop(args):
    target = int(args.kill_pid) if args.kill_pid.isdigit() else 0
    managed = bool(args.kill_pid)
    # DLNA: tell the TV to Stop (clean) BEFORE killing the proxy. Cast targets are NOT
    # pre-quit here. The proxy's own (guarded) atexit quits the receiver when we kill it;
    # a second quit on an already-idle device would spuriously relaunch its splash. Only act
    # if our proxy is still the live one (a quick re-cast may have replaced it).
    if (not args.cast) and ((not managed) or (target and _pid_is_proxy(target))):
        if not _release_renderer(target if managed else _read_pidfile()):
            _stop_renderer(_dlna_control_for(args.tv, getattr(args, "dlna_control", "")))
    if managed:
        # kill EXACTLY the proxy the control server named (its guarded atexit quits the cast),
        # and touch the pidfile only if it still refers to it. STATEFILE was already cleared
        # by the control server under its lock, so don't clear it here.
        if target and _pid_is_proxy(target):
            if IS_WIN:
                # taskkill /F is a hard TerminateProcess, so the proxy's atexit (which quits the Cast
                # receiver) never runs; a buffered VOD then keeps playing off its buffer and errors out
                # when it can't reach the killed proxy. Quit the receiver directly first. Linux reaches
                # the same _quit through the SIGTERM handler below, so it only needs the kill.
                if args.cast:
                    cast_quit(args.tv, args.cast_port, args.cast_uuid, args.cast_model, args.cast_name)
                subprocess.run(["taskkill", "/PID", str(target), "/T", "/F"],
                               capture_output=True, creationflags=NO_WINDOW)
            else:
                try:
                    os.kill(target, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        if _read_pidfile() == target:
            _safe_unlink(PIDFILE)
    else:
        kill_previous_proxy()
        if args.cast:
            # standalone fallback: if no live proxy quit it, stop the receiver directly (guarded)
            cast_quit(args.tv, args.cast_port, args.cast_uuid, args.cast_model, args.cast_name)
        _safe_unlink(PIDFILE)
        clear_cast_state()   # standalone `--stop` also clears the persisted cast
    return


def _resolve_hls(page_url, quality, hdr_map):
    """Resolve a page URL to the source's own HLS with streamlink, so the native Shaka player (which
    needs HLS, not a TS pipe) can play sites that aren't a fetchable .m3u8 (Twitch, Kick, YouTube,
    etc.). Twitch resolves to its low-latency HLS. Returns (playlist URL at the quality asked for,
    master playlist URL). The first is '' if streamlink can't resolve the stream, the second when the
    source has no master. Only asks for the URLs (--json); it does not stream or transcode."""
    opts = ["--json"]
    if "twitch.tv" in page_url:
        opts += ["--twitch-low-latency"]          # Twitch's native LL-HLS = the low latency we want
    cfg = _write_header_config([f"{k}={v}" for k, v in (hdr_map or {}).items()])
    if cfg:
        opts += ["--config", cfg]
    try:
        out = subprocess.run(_streamlink_cmd(*opts, "--", page_url),
                             capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
        found = json.loads(out.stdout or "{}")
        streams = found.get("streams") or {}
        pick = streams.get(quality or "best")
        if not pick and streams:
            # the site names its qualities one way and the popup another (480p, 480p30)
            want = re.match(r"\d+p", quality or "")
            pick = next((v for k, v in streams.items() if want and re.match(r"\d+p", k)
                         and re.match(r"\d+p", k).group(0) == want.group(0)), None) or streams.get("best")
        url = str((pick or {}).get("url") or "")
        if not url.startswith("http"):
            why = str(found.get("error") or (out.stderr or "").strip())
            log(f"cast: streamlink could not resolve a stream ({why[-120:]})")
            return "", ""
        return url, str(pick.get("master") or "")
    except Exception as e:
        log(f"cast: streamlink resolve error: {type(e).__name__}: {str(e)[:80]}")
        return "", ""
    finally:
        if cfg:
            _safe_unlink(cfg)


def _master_ladder(master, hdr_map):
    """The ladder (see _hls_ladder) of the master playlist at this url, or None."""
    if not master.startswith("http"):
        return None
    text = _fetch_playlist(master, hdr_map, timeout=6) or _cf_get(master, hdr_map, timeout=6)[1]
    return _hls_ladder(text, master) if (text or "").lstrip().startswith("#EXTM3U") else None


def _hls_is_vod(url, hdr_map):
    """True if the HLS at url is a finite VOD (it carries #EXT-X-ENDLIST or #EXT-X-PLAYLIST-TYPE:VOD),
    so it can be cast as a seekable BUFFERED stream instead of LIVE. Follows one master -> variant hop
    to reach the media playlist. Returns False on any error or when it can't tell, so a live stream is
    never wrongly marked seekable."""
    def _peek(u):
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=6) as r:
            return r.read(3_000_000).decode("utf-8", "replace")   # keep original case: signed URLs are case-sensitive
    def _has_endlist(text):
        t = text.lower()
        return "#ext-x-endlist" in t or "#ext-x-playlist-type:vod" in t
    try:
        text = _peek(url)
        if _has_endlist(text):
            return True
        if "#ext-x-stream-inf" in text.lower():        # master playlist: the ENDLIST is in the variant
            for ln in text.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    return _has_endlist(_peek(urllib.parse.urljoin(url, ln)))   # ln keeps its original case
        return False
    except Exception:
        return False


def _seq_in(url):
    """The sequence number a segment url carries, or 0 when it is not numbered that way."""
    m = re.search(r"/sq/(\d+)", url)
    return int(m.group(1)) if m else 0


def _seq_url(tpl, n):
    """The same segment url with its sequence number replaced."""
    return re.sub(r"/sq/\d+", "/sq/%d" % n, tpl, count=1)


def _lmt_url(tpl, n):
    """The same segment url attributed to another of the source's media generations."""
    return re.sub(r"lmt%3D\d+", "lmt%%3D%d" % n, tpl)


def _reach(tpl, seq, answers, gens=6):
    """The url for this segment number, attributed to whichever generation actually holds it, or ''.
    A source's generations carry successive stretches of the numbering and do not overlap, so a
    number offered to the wrong one is refused rather than answered with another moment: what comes
    back for one that answers is the segment asked for."""
    base = _seq_url(tpl, seq)
    cur = _lmt_in(base)
    for n in ([cur - i for i in range(gens)] if cur else [0]):
        cand = _lmt_url(base, n) if cur else base
        if answers(cand):
            return cand
    return ""


def _lmt_in(url):
    m = re.search(r"lmt%3D(\d+)", url)
    return int(m.group(1)) if m else 0


def _dvr_anchor(text, base_url, back_s, answers, probes=9, keep=17280):
    """Where a replay of a live stream should start, this many seconds behind its edge, for a source
    that numbers its segments. Such a url can be asked for an earlier number, but the number only
    counts inside the media generation the url belongs to: read into another one it returns a
    different moment rather than an earlier one, which plays as content from the wrong time. So the
    deepest point that still answers is closed in on, and the replay starts there instead.

    text/base_url are the live playlist and where it came from; answers(url) reports whether a
    segment url returns media. Returns the anchor, or None when this source is not numbered that way,
    which is every source that is not a YouTube live stream.
    """
    segs = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if not segs:
        return None
    tpl = urllib.parse.urljoin(base_url, segs[-1])
    m = re.search(r"/sq/(\d+)", tpl)
    if not m:
        return None
    live = int(m.group(1))
    durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text)]
    dur = durs[-1] if durs else 0.0
    if dur <= 0:
        md = re.search(r"#EXT-X-TARGETDURATION:(\d+)", text)
        dur = float(md.group(1)) if md else 0.0
    if dur <= 0:
        return None
    want = max(1, live - int(round(max(0.0, back_s) / dur)))
    at = _reach(tpl, want, answers)
    seq = want
    if not at:
        # Further back than the source keeps. Close in on the oldest number it still answers for,
        # rather than refusing outright: the deepest it reaches is the most of the ask that exists.
        lo, hi = want, live          # lo is out of reach, hi is within it
        for _ in range(probes):
            if hi - lo <= 1:
                break
            mid = (lo + hi) // 2
            if _reach(tpl, mid, answers):
                hi = mid
            else:
                lo = mid
        seq = hi
        at = _reach(tpl, seq, answers)
    if not at or seq >= live:
        return None
    # Where the listing starts, which is not where playback does. A viewer who rewound an hour wants
    # to move around from there in both directions, so the replay carries everything the source still
    # holds and simply opens at the hour they asked for. The oldest kept is tried outright, since a
    # broadcast usually reaches past the span worth listing; closing in on it is for when it does not.
    floor = max(1, live - keep)
    if floor < seq:
        if not _reach(tpl, floor, answers):
            lo, hi = floor, seq      # lo is out of reach, hi is within it
            for _ in range(probes):
                if hi - lo <= 1:
                    break
                mid = (lo + hi) // 2
                if _reach(tpl, mid, answers):
                    hi = mid
                else:
                    lo = mid
            floor = hi
    else:
        floor = seq
    # The anchor carries the generation that holds it, so the playlist built from it asks the right
    # one for every segment it lists.
    return {"tpl": at, "seq": seq, "floor": floor, "dur": dur, "live": live, "want": want}


def _seg_answers(url, hdr_map):
    """Whether a segment url returns media, which is how a number is found to be within reach."""
    try:
        req = urllib.request.Request(url, headers=dict(hdr_map or {}))
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read(1)
        return True
    except Exception:
        return False


def _ver_at_least(ver, want):
    """True when a dotted version string such as '1.36' (a trailing letter allowed) is at least the
    tuple `want`."""
    return tuple(int(x) for x in re.findall(r"\d+", str(ver or ""))[:len(want)]) >= want


def _dvr_playlist(anchor, live, window_s):
    """The window of the broadcast on offer, ending at the edge it has reached now: a plain live
    playlist the player refetches, so the edge keeps growing and the oldest end moves forward with
    the broadcast, the same window the source publishes. It is cast as a live stream, which gets it
    the cast framework's own live bar over the whole window.

    Each entry names only its number. The url they are all built from is the proxy's, and writing it
    out in full on every line is what would make half a day weigh tens of megabytes."""
    dur = anchor["dur"]
    span = max(1, int(round(max(60.0, window_s) / dur)))
    first = max(1, live - span + 1)
    out = ["#EXTM3U", "#EXT-X-VERSION:3",
           f"#EXT-X-TARGETDURATION:{int(dur) + 1}", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for n in range(first, live + 1):
        out += [f"#EXTINF:{dur:.3f},", f"/s/{n}"]
    return "\n".join(out) + "\n"


def _cf_get(url, headers=None, timeout=12):
    """GET url and return (status, text). Uses curl_cffi with a browser TLS fingerprint when it is
    installed, since some hosts answer a plain client with a bot check; falls back to urllib."""
    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*"}
    h.update(headers or {})
    _scope_headers(url, h)
    try:
        from curl_cffi import requests as _cr
        r = _cr.get(url, headers=h, timeout=timeout, impersonate="chrome")
        return r.status_code, r.text
    except ImportError:
        pass
    except Exception as e:
        log(f"recording: fetch {_redact_url(url)} -> {type(e).__name__}")
        return 0, ""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.getcode() or 200, r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        log(f"recording: fetch {_redact_url(url)} -> {type(e).__name__}")
        return 0, ""


_KICK_REC = {}      # channel slug -> (media playlist url, resolved at)


# The #EXT-X-STREAM-INF attributes a recording's master gave its media playlist, by that playlist's
# url: a window is handed to the player behind a master built from them (see _window_master).
_REC_INF = {}
# Whether a Kick channel is live as of its last recording lookup, by channel slug.
_KICK_LIVE = {}


def _kick_live(page_url):
    """True when the Kick channel a page shows is live as of its last recording lookup."""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)", page_url or "")
    return bool(m and _KICK_LIVE.get(m.group(1)))


def _window_master(rec):
    """A master playlist with one variant, the window's media playlist, carrying the codecs. Told the
    codecs up front, the player loads straight from the listing. Left to find them out, it reads a
    whole segment from the middle of the listing first, and on a window hours deep that is one of the
    recording's long segments: the read takes seconds, the player anchors its live edge to a listing
    that old, and a read that runs long has the load given up as unsupported."""
    inf = _REC_INF.get(rec, "")
    attrs = []
    for key in ("BANDWIDTH", "RESOLUTION", "FRAME-RATE"):
        m = re.search(key + r"=([^,\s]+)", inf)
        if m:
            attrs.append(f"{key}={m.group(1)}")
    m = re.search(r'CODECS="([^"]+)"', inf)
    attrs.append(f'CODECS="{m.group(1) if m else "avc1.4D402A,mp4a.40.2"}"')
    if not any(a.startswith("BANDWIDTH=") for a in attrs):
        attrs.insert(0, "BANDWIDTH=7000000")
    attrs.append("CLOSED-CAPTIONS=NONE")
    return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n#EXT-X-STREAM-INF:" + ",".join(attrs) + "\n/win.m3u8\n"


def _cast_card(page_url, title, thumb=""):
    """The title, subtitle and image a cast shows on the receiver and on the cast controls of the
    other devices on the network: for a Kick channel its broadcast title, the channel and its
    category, and the channel's picture; for a YouTube video its title and author with the
    video's own thumbnail; for any other page the title the cast already has, the site, and
    the image the page names for itself, when it names one."""
    sub, img = "", thumb if thumb.startswith(("http://", "https://")) else ""
    try:
        host = urllib.parse.urlsplit(page_url or "").netloc.lower()
    except ValueError:
        host = ""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)/?$", page_url or "")
    if m:
        try:
            st, body = _cf_get(f"https://kick.com/api/v2/channels/{m.group(1)}")
            j = json.loads(body) if st == 200 else {}
            ls, user = j.get("livestream") or {}, j.get("user") or {}
            title = ls.get("session_title") or title
            cat = ((ls.get("categories") or [{}])[0] or {}).get("name") or ""
            sub = " · ".join(x for x in (user.get("username") or m.group(1), cat) if x)
            img = user.get("profile_pic") or img
        except Exception:
            pass
    elif "youtube.com" in host or "youtu.be" in host:
        vid = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([A-Za-z0-9_-]{11})", page_url or "")
        if vid:
            img = f"https://i.ytimg.com/vi/{vid.group(1)}/hqdefault.jpg"
        try:
            meta = stream_meta(page_url)
            title, sub = meta.get("title") or title, meta.get("author") or ""
        except Exception:
            pass
    else:
        sub = host.replace("www.", "")
    card = {"metadataType": 0, "title": (title or "")[:120]}
    if sub:
        card["subtitle"] = sub[:120]
    if img:
        card["images"] = [{"url": img}]
    return card


def _kick_recording(page_url, quality=""):
    """The media playlist of the recording Kick keeps of a channel's running broadcast, or ''. The
    channel's current livestream names a video, and that video's source is the master playlist of
    a recording that grows for as long as the broadcast runs. The rendition is picked as the cast
    asked (a height, else the highest). Answers are kept for a minute per channel."""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)", page_url or "")
    if not m:
        return ""
    slug = m.group(1)
    hit = _KICK_REC.get(slug)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    rec = ""
    try:
        st, body = _cf_get(f"https://kick.com/api/v2/channels/{slug}")
        live_id = (json.loads(body).get("livestream") or {}).get("id") if st == 200 else None
        if st == 200:
            _KICK_LIVE[slug] = bool(live_id)
        uuid = ""
        if live_id:
            st, body = _cf_get(f"https://kick.com/api/v1/channels/{slug}")
            for ls in (json.loads(body).get("previous_livestreams") or []) if st == 200 else []:
                if ls.get("id") == live_id:
                    uuid = (ls.get("video") or {}).get("uuid") or ""
                    break
        if uuid:
            st, body = _cf_get(f"https://kick.com/api/v1/video/{uuid}")
            master = json.loads(body).get("source") if st == 200 else ""
            if master:
                st, text = _cf_get(master)
                variants = _parse_master_variants(master, text) if st == 200 else []
                if variants:
                    want = re.match(r"(\d+)", quality or "")
                    pick = next((v for v in variants if want and int(v.get("height") or 0) == int(want.group(1))), None)
                    pick = pick or variants[0]
                    rec = pick["url"]
                    _REC_INF[rec] = pick.get("inf", "")
                    log(f"recording: kick keeps one of this broadcast ({pick['quality']} of {len(variants)} offered)")
        if not rec:
            log("recording: kick keeps none of this broadcast" + ("" if live_id else " (not live)"))
    except Exception as e:
        log(f"recording: kick lookup failed: {type(e).__name__}: {str(e)[:60]}")
    _KICK_REC[slug] = (rec, time.time())
    return rec


def _window_playlist(text, base):
    """A growing recording's media playlist as an open live listing: the end marker and the playlist
    type go, so the player keeps refetching it and the edge keeps moving, and each segment is named
    by its own file under /r/ so the listing stays small over hours. Returns (listing, span in s)."""
    out, dur = [], 0.0
    for ln in text.splitlines():
        t = ln.strip()
        if not t:
            continue
        if t.startswith("#"):
            if t.startswith(("#EXT-X-ENDLIST", "#EXT-X-PLAYLIST-TYPE")):
                continue
            m = re.match(r"#EXTINF:([\d.]+)", t)
            if m:
                dur += float(m.group(1))
            out.append(t)
            continue
        if re.match(r"https?://", t):
            out.append("/p?u=" + urllib.parse.quote(urllib.parse.urljoin(base, t), safe=""))
        else:
            out.append("/r/" + t)
    return "\n".join(out) + "\n", dur


def _hls_entries(text):
    """(start datetime or None, duration, uri, discontinuity) per segment of a media playlist, plus
    the media sequence of its first entry. Dates come from the PROGRAM-DATE-TIME tags, carried
    forward by the durations where a segment has none of its own; discontinuity is True for a
    segment a DISCONTINUITY tag precedes."""
    out, pdt, dur, seq, disc = [], None, None, 0, False
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(ln.split(":", 1)[1])
            except ValueError:
                pass
        elif ln == "#EXT-X-DISCONTINUITY":
            disc = True
        elif ln.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            try:
                pdt = datetime.datetime.fromisoformat(ln.split(":", 1)[1].strip().replace("Z", "+00:00"))
            except ValueError:
                pdt = None
        elif ln.startswith("#EXTINF:"):
            try:
                dur = float(ln[8:].split(",")[0])
            except ValueError:
                dur = None
        elif ln and not ln.startswith("#"):
            out.append((pdt, dur or 0.0, ln, disc))
            pdt = (pdt + datetime.timedelta(seconds=dur or 0.0)) if pdt else None
            disc = False
    return out, seq


def _stitch_base(rec_text, rec_base):
    """The recording as the opening stretch of a stitched window: its segments as /r/ names, the
    span they cover, and the instant the last of them ends, which is where the live tail begins."""
    entries, _ = _hls_entries(rec_text)
    lines, dur, end = [], 0.0, None
    for pdt, d, uri, disc in entries:
        if disc and lines:
            lines.append("#EXT-X-DISCONTINUITY")
        if pdt and (not lines or disc):
            lines.append("#EXT-X-PROGRAM-DATE-TIME:" + pdt.isoformat().replace("+00:00", "Z"))
        lines.append(f"#EXTINF:{d:.3f},")
        lines.append("/p?u=" + urllib.parse.quote(urllib.parse.urljoin(rec_base, uri), safe="")
                     if re.match(r"https?://", uri) else "/r/" + uri)
        dur += d
        if pdt:
            end = pdt + datetime.timedelta(seconds=d)
    return {"lines": lines, "dur": dur, "end": end, "n": len(entries)}


def _stitch_tail(live_text, live_base, base_end, tail, last_seq):
    """Append to the tail the live segments not listed before: those with a sequence past the last
    one listed, leaving out any that begins before the recording's edge, which the recording covers.
    A segment announced earlier (see _tail_announce) is replaced by its listed self. Returns the
    last sequence listed. tail maps sequence -> (url, duration, start datetime, discontinuity)."""
    entries, seq0 = _hls_entries(live_text)
    for i, (pdt, d, uri, disc) in enumerate(entries):
        seq = seq0 + i
        if seq <= last_seq:
            continue
        last_seq = seq
        if base_end and pdt and pdt < base_end - datetime.timedelta(seconds=0.5):
            continue                          # covered by the recording
        tail[seq] = (urllib.parse.urljoin(live_base, uri), d, pdt, disc)
    return last_seq


def _tail_announce(live_text, live_base, tail, last_seq):
    """Add to the tail the segment the source announces ahead of listing it: the first PREFETCH
    line names the one being produced, which goes under the sequence after the last listed, with
    that one's duration and the instant it ends at. Its listing then replaces both. Returns the
    sequence added, or -1 when nothing is announced or it is in already."""
    pf = re.findall(r"^#EXT-X-PREFETCH:(\S+)", live_text, re.M)
    if not pf or last_seq < 0 or last_seq not in tail or (last_seq + 1) in tail:
        return -1
    url, d, pdt, _ = tail[last_seq]
    tail[last_seq + 1] = (urllib.parse.urljoin(live_base, pf[0]), d,
                          (pdt + datetime.timedelta(seconds=d)) if pdt else None, False)
    return last_seq + 1


def _stitched_text(base, tail):
    """The whole window as one open live playlist: the recording's segments, a discontinuity,
    then the live tail by sequence number. Only ever grows at its end. The target duration is the
    tail's, since that is the cadence the player reads the listing at and the distance it keeps
    from the edge; the recording's longer segments sit behind the edge, where neither matters."""
    _td = max((e[1] for e in tail.values()), default=2.0)
    out = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{max(1, int(_td + 0.5))}",
           "#EXT-X-MEDIA-SEQUENCE:0"]
    out += base["lines"]
    first = True
    for seq, (url, d, pdt, disc) in tail.items():
        if first or disc:
            out.append("#EXT-X-DISCONTINUITY")
            if pdt:
                out.append("#EXT-X-PROGRAM-DATE-TIME:" + pdt.isoformat().replace("+00:00", "Z"))
            first = False
        out.append(f"#EXTINF:{d:.3f},")
        out.append(f"/t/{seq}")
    return "\n".join(out) + "\n"


# The window's live tail on disk, under the temp directory, for as long as the cast runs. state maps
# a sequence to "wait" (listed, nobody fetching it yet), "busy" (being fetched; size is how much of
# it is on disk so far), "done" or "fail"; tried is the url the last fetch of it used, tries how
# many fetches of it have failed. A fetch is given three attempts before the segment is let go.
_WIN = {"dir": "", "state": {}, "size": {}, "tried": {}, "tries": {}, "cv": threading.Condition(),
        "bytes": 0, "failed": 0, "stop": False, "ended_at": 0.0}


def _win_cache_dir():
    """This cast's tail cache, created on first use and dropped when the cast ends."""
    with _WIN["cv"]:
        if not _WIN["dir"]:
            d = os.path.join(tempfile.gettempdir(), f"streaming-lan-cast-win-{os.getpid()}")
            os.makedirs(d, exist_ok=True)
            atexit.register(_win_cache_clear)
            _WIN["dir"] = d
        return _WIN["dir"]


def _win_cache_clear():
    """Drop this cast's tail cache, and any left behind by a cast proxy that has exited."""
    _WIN["stop"] = True
    if _WIN["dir"]:
        shutil.rmtree(_WIN["dir"], ignore_errors=True)
        _WIN["dir"] = ""
    try:
        names = os.listdir(tempfile.gettempdir())
    except OSError:
        return
    for name in names:
        m = re.fullmatch(r"streaming-lan-cast-win-(\d+)", name)
        if m and int(m.group(1)) != os.getpid() and not _pid_is_proxy(int(m.group(1))):
            shutil.rmtree(os.path.join(tempfile.gettempdir(), name), ignore_errors=True)


def _recording_among(candidates, fetch_text, quality=""):
    """The recording of a broadcast among sniffed playlists, told apart by content: a media playlist
    that ends in #EXT-X-ENDLIST (the window of a live stream never carries one), or a master whose
    first variant does. What gets cast is a media playlist either way: it names its segments directly,
    while a master adds a level of indirection whose own url can be session-scoped and outlive its
    usefulness.

    Which media playlist, though, is a question the sniffed ones cannot answer. They are whichever
    renditions the page's own player reached for, and a player that adapts reaches for several, so
    taking the first that ends leaves the cast on whatever the page happened to be watching. A master
    names the ladder, so when one is among the candidates the rendition is picked from there: the
    requested height, or the highest offered. Only with no master to read does a sniffed media
    playlist stand on its own.

    fetch_text(url) returns the playlist text or None. Returns the chosen url, or ''."""
    media, master, master_text = "", "", ""
    for u in candidates:
        t = fetch_text(u)
        if not t or not t.lstrip().startswith("#EXTM3U"):
            continue
        if "#EXT-X-STREAM-INF" in t:
            if master:
                continue
            v = next((ln.strip() for ln in t.splitlines() if ln.strip() and not ln.startswith("#")), "")
            vt = fetch_text(urllib.parse.urljoin(u, v)) if v else None
            if vt and "#EXT-X-ENDLIST" in vt:
                master, master_text = u, t
        elif "#EXT-X-ENDLIST" in t and not media:
            media = u
    if master:
        variants = _parse_master_variants(master, master_text)
        if variants:
            want = re.match(r"(\d+)", quality or "")
            pick = None
            if want:
                pick = next((v for v in variants if int(v.get("height") or 0) == int(want.group(1))), None)
            pick = pick or variants[0]          # highest, which is what "best" and no pick both mean
            log(f"recording: {pick['quality']} of {len(variants)} offered"
                + (f" (asked for {quality})" if quality else ""))
            return pick["url"]
    return media or master


_PLAYLIST_REFUSED = {}      # (url, headers) -> monotonic time a 4xx for it stops counting
_PLAYLIST_REFUSED_FOR = 120


def _fetch_playlist(url, hdr_map, timeout=8):
    """GET an .m3u8 with the sniffed headers; return its body text, or None on any error (logging the
    HTTP status so a wrong guessed name (404) reads differently from a signature-locked one (403)).
    A url the site refused with a 4xx other than 429 is not asked for again with the same headers for
    _PLAYLIST_REFUSED_FOR seconds."""
    now = time.monotonic()
    asked = (url, frozenset((hdr_map or {}).items()))
    if _PLAYLIST_REFUSED.get(asked, 0) > now:
        return None
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.read(2_000_000).decode("utf-8", "replace")
    except Exception as e:
        code = getattr(e, "code", None)
        log(f"variants: fetch {_redact_url(url)} -> {('HTTP ' + str(code)) if code else type(e).__name__}")
        if isinstance(code, int) and 400 <= code < 500 and code != 429:
            if len(_PLAYLIST_REFUSED) > 200:
                for k in [k for k, t in _PLAYLIST_REFUSED.items() if t <= now]:
                    del _PLAYLIST_REFUSED[k]
            _PLAYLIST_REFUSED[asked] = now + _PLAYLIST_REFUSED_FOR
        return None


def _page_hls_ladder(page_url, hdr_map):
    """Some players inline the whole quality ladder in the watch-page HTML - a JSON list of {quality, url}
    HLS renditions - before the player fetches any single one, so the sniffer only ever sees the playing
    quality's playlist and the menu looks empty/thin. Fetch the page with the page's own headers and read
    those already-signed per-quality master URLs so the menu is complete. Returns {height:int -> url},
    header-authenticated and bounded; empty on any failure (never raises)."""
    if not (page_url or "").startswith(("http://", "https://")):
        return {}
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(page_url, headers=h), timeout=6) as r:
            html = r.read(2_000_000).decode("utf-8", "replace")
    except Exception:
        return {}
    if ".m3u8" not in html:
        return {}
    ladder = {}
    for o in re.findall(r'\{(?:[^{}]|"[^"]*")*\}', html):        # each flat JSON object in the page
        if ".m3u8" not in o:
            continue
        qm = re.search(r'"(?:quality|label|res|height)"\s*:\s*"?(\d{3,4})p?"?', o)
        um = re.search(r'"(?:videoUrl|url|src|file|manifest)"\s*:\s*"([^"]*\.m3u8[^"]*)"', o)
        if not (qm and um):
            continue
        hgt = int(qm.group(1))
        if not (100 <= hgt <= 4320):
            continue
        try:
            u = json.loads('"' + um.group(1) + '"')             # unescape the JS string (\/ etc.) safely
        except Exception:
            u = um.group(1).replace("\\/", "/")
        ladder[hgt] = u
    return ladder


def _codec_family(codecs):
    """Coarse video-codec family from an HLS/DASH CODECS string, for compatibility decisions
    ('' if none/audio-only)."""
    c = (codecs or "").lower()
    if "avc1" in c or "avc3" in c or "h264" in c:
        return "h264"
    if "hvc1" in c or "hev1" in c or "hevc" in c or "h265" in c:
        return "hevc"
    if "vp09" in c or "vp9" in c:
        return "vp9"
    if "av01" in c:
        return "av1"
    if "vp08" in c or "vp8" in c:
        return "vp8"
    return "other" if any(t and not t.startswith("mp4a") and not t.startswith("ec-3") and not t.startswith("ac-3")
                          for t in c.split(",")) else ""


# H.264 first: the one video codec every Cast receiver decodes. When a master offers a resolution in
# several codecs, the most broadly castable is picked so the default plays anywhere; a receiver that
# reports wider support (see stream capabilities) can override this later.
_VCODEC_ORDER = {"h264": 4, "av1": 3, "hevc": 2, "vp9": 1, "vp8": 1}

# Max frame height a TV's H.264 decoder handles. ~1088 (1920x1088) is the near-universal cap regardless of
# panel size - 4K/8K TVs still decode H.264 only to ~1080p (they use HEVC/AV1 above that). A taller H.264
# rendition (a portrait / very-tall video) is auto-dropped to the tallest that fits. Overridable for the
# rare TV whose H.264 decoder genuinely does 4K (SLC_H264_MAXH=2160).
try:
    _H264_MAXH = int(os.environ.get("SLC_H264_MAXH", "1088") or 1088)
except ValueError:
    _H264_MAXH = 1088


def _parse_master_variants(url, text):
    """Video variants ([{quality, url, height, bw, codecs, vcodec}] highest-first, one per resolution) of
    an HLS master playlist body. [] if it carries no #EXT-X-STREAM-INF with a RESOLUTION (i.e. it is a
    media playlist, not a master). When a resolution is offered in several codecs the most broadly
    castable (H.264) is kept. Variant URIs are resolved against url."""
    lines = text.splitlines()
    out = []
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        mres = re.search(r"RESOLUTION=\d+x(\d+)", ln)
        if not mres:
            continue                                     # audio-only / no resolution -> not a pickable quality
        mfps = re.search(r"FRAME-RATE=([\d.]+)", ln)
        mbw = re.search(r"BANDWIDTH=(\d+)", ln)
        mcod = re.search(r'CODECS="([^"]+)"', ln)
        uri = next((s.strip() for s in lines[i + 1:] if s.strip() and not s.strip().startswith("#")), "")
        if not uri:
            continue
        height = int(mres.group(1)); fps = int(round(float(mfps.group(1)))) if mfps else 0
        codecs = mcod.group(1) if mcod else ""
        out.append({"quality": f"{height}p" + (str(fps) if fps > 30 else ""),
                    "url": urllib.parse.urljoin(url, uri), "height": height,
                    "bw": int(mbw.group(1)) if mbw else 0,
                    "codecs": codecs, "vcodec": _codec_family(codecs), "inf": ln.strip()})
    best = {}
    for v in out:
        cur = best.get(v["quality"])
        key = (_VCODEC_ORDER.get(v["vcodec"], 0), v["bw"])
        if cur is None or key > (_VCODEC_ORDER.get(cur["vcodec"], 0), cur["bw"]):
            best[v["quality"]] = v
    return sorted(best.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)


def _one_variant_master(text, base, quality=""):
    """Cut a master with separate audio renditions down to one video variant and the audio group it
    names. The variant is the one of the given quality, or the highest. When the same video is listed
    once per audio codec, the AAC entry is kept. Subtitle and caption groups are dropped. Any other
    playlist is returned unchanged."""
    variants = _parse_master_variants(base, text)
    if not variants or "#EXT-X-MEDIA:TYPE=AUDIO" not in text:
        return text
    pick = next((v for v in variants if v["quality"] == quality), None) or variants[0]
    lines = [ln.strip() for ln in text.splitlines()]
    infs = []
    for i, ln in enumerate(lines):
        if ln.startswith("#EXT-X-STREAM-INF"):
            uri = next((x for x in lines[i + 1:] if x and not x.startswith("#")), "")
            if uri and urllib.parse.urljoin(base, uri) == pick["url"]:
                infs.append(ln)
    inf = next((ln for ln in infs if "mp4a" in ln), infs[0] if infs else pick["inf"])
    mg = re.search(r'AUDIO="([^"]+)"', inf)
    if not mg:
        return text
    audio = [ln for ln in lines if ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln
             and f'GROUP-ID="{mg.group(1)}"' in ln]
    if not audio:
        return text
    inf = re.sub(r',(?:SUBTITLES|CLOSED-CAPTIONS)=(?:"[^"]*"|[^,]*)', "", inf)
    head = [ln for ln in lines if ln.startswith(("#EXT-X-VERSION", "#EXT-X-INDEPENDENT-SEGMENTS"))]
    return "\n".join(["#EXTM3U"] + head + audio + [inf, pick["url"]]) + "\n"


_MASTER_NAMES = ("index.m3u8", "master.m3u8", "playlist.m3u8")


def _master_url_candidates(url):
    """Sibling- and parent-directory master-playlist URLs to try when a sniffed HLS URL is a media
    (variant) playlist. A player fetches the master once then rides a variant, so the sniffer usually
    captures the variant while the master sits beside it or one directory up (some hosts give each
    rendition its own subdirectory under a shared master). Renditions are commonly named by suffixing the
    master stem with '-'-joined tags (e.g. index-f3-v1-a1, hls-1080p-<hash>), so progressively dropping
    trailing '-' groups recovers stem candidates; the conventional index/master/playlist names are also
    tried, in the same directory first and then the parent. The query string is preserved (hosts sign the
    whole URL), the sniffed URL itself is excluded, and the list is bounded. Highest-priority first."""
    sp = urllib.parse.urlsplit(url)
    # Keep the auth token the host signs into the query, but drop the low-latency blocking-reload params
    # (_HLS_msn/_HLS_part/_HLS_skip): a master playlist has no parts, so a chunklist's _HLS_ query makes
    # the host reject the derived master URL.
    cq = "&".join(kv for kv in sp.query.split("&") if kv and not kv.split("=", 1)[0].lower().startswith("_hls_"))
    base, _, fname = sp.path.rpartition("/")
    stem = fname[:-5] if fname.endswith(".m3u8") else fname
    parts = stem.split("-")
    stems = [f"{'-'.join(parts[:i])}.m3u8" for i in range(1, len(parts))][:3]   # drop trailing '-' groups
    mc = re.match(r"chunklist_.*_([a-z]+)$", stem)   # chunklist_N_video_<n>_llhls -> llhls.m3u8 (LL master)
    if mc:
        stems.insert(0, mc.group(1) + ".m3u8")
    dirs = [(base, stems + list(_MASTER_NAMES))]
    parent = base.rpartition("/")[0]
    if parent and parent != base:
        # a rendition can live in its own subdirectory: try the shared master by the conventional names
        # and by the sniffed file's own name one level up (some packagers reuse the manifest filename).
        dirs.append((parent, [fname] + [n for n in _MASTER_NAMES if n != fname]))
    out, seen = [], set()
    for d, names in dirs:
        for nm in names:
            p = f"{d}/{nm}"
            if p == sp.path or p in seen:                # skip the sniffed URL itself / duplicates
                continue
            seen.add(p)
            out.append(urllib.parse.urlunsplit((sp.scheme, sp.netloc, p, cq, "")))
    return out[:8]


def _playlist_shape(text):
    """A short, secret-free descriptor of a playlist that didn't parse as a master, for diagnosing a new
    host from the log. Only #EXT-X-STREAM-INF attribute lines are surfaced; segment/variant URI lines
    (which carry signed query strings) are never logged."""
    if not text:
        return ""
    if "#EXTM3U" not in text[:64]:
        return " [not m3u8]"
    infs = [ln.strip()[18:][:80] for ln in text.splitlines() if ln.startswith("#EXT-X-STREAM-INF")]
    if infs:
        return f" [STREAM-INF x{len(infs)}: {' | '.join(infs[:3])}]"
    if "#EXTINF" in text:
        return " [media playlist]"
    return " [no STREAM-INF]"


def _headers_list_to_map(headers):
    """['Referer=...', 'Cookie=...'] (the replay list) -> {'Referer': '...', ...} for a fetch. The first
    '=' splits, so a value that itself contains '=' (a signed URL) is preserved."""
    out = {}
    for h in (headers or []):
        name, sep, value = h.partition("=")
        if sep and name:
            out[name] = value
    return out


def _hls_ladder(text, base):
    """The renditions of an HLS master as the proxy offers them to a receiver that changes quality in
    place: {"rungs": [...], "audio": [...]}, highest first. rungs carry the name, url, size, bitrate and
    codecs of each video variant. audio holds the separate audio renditions, as playlist lines with
    absolute urls: those of the group the highest variant names, which every rung then plays with, so
    a change of quality leaves the audio alone. None when the master has fewer than two variants, or
    when it does not declare both the video and the audio codec of each one: the player is told the
    codecs from here, and does not look for them in the media."""
    variants = _parse_master_variants(base, text or "")
    if len(variants) < 2:
        return None
    sound = lambda v: [c.strip() for c in v["codecs"].split(",") if re.match(r"\s*(mp4a|ac-3|ec-3|opus|flac)", c, re.I)]
    group = re.search(r'AUDIO="([^"]+)"', variants[0]["inf"])
    audio = []
    for ln in (text.splitlines() if group else []):
        if ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln and f'GROUP-ID="{group.group(1)}"' in ln:
            audio.append(re.sub(r'URI="([^"]+)"',
                                lambda m: 'URI="' + urllib.parse.urljoin(base, m.group(1)) + '"', ln.strip()))
    rungs = []
    for v in variants:
        video = [c.strip() for c in v["codecs"].split(",") if c.strip() and c.strip() not in sound(v)]
        with_audio = sound(variants[0] if audio else v)
        if not video or not with_audio or (group and not audio):
            return None
        size = re.search(r"RESOLUTION=(\d+x\d+)", v["inf"])
        rate = re.search(r"FRAME-RATE=([\d.]+)", v["inf"])
        span = re.search(r"VIDEO-RANGE=(\w+)", v["inf"])
        rungs.append({"name": v["quality"], "url": v["url"], "height": v["height"], "tbr": v["bw"] / 1000,
                      "fps": int(round(float(rate.group(1)))) if rate else 0, "vcodec": video[0],
                      "codecs": ",".join([video[0]] + with_audio), "size": size.group(1),
                      "range": span.group(1) if span else ""})
    return {"rungs": rungs, "audio": audio}


def _ladder_master(ladder):
    """The master playlist of a ladder (see _hls_ladder). Each variant is /v/<name>.m3u8, the name the
    receiver is asked for a rendition by. No two variants carry the same bandwidth, since the receiver
    opens on a rendition by allowing its bandwidth alone."""
    out, used = ["#EXTM3U", "#EXT-X-VERSION:6"] + ladder["audio"], set()
    group = re.search(r'GROUP-ID="([^"]+)"', ladder["audio"][0]) if ladder["audio"] else None
    for f in ladder["rungs"]:
        bw = max(1, int(f["tbr"] * 1000))
        while bw in used:
            bw += 1
        used.add(bw)
        out.append(f'#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={f["size"]},CODECS="{f["codecs"]}"'
                   + (f',FRAME-RATE={f["fps"]}' if f["fps"] else "")
                   + (f',VIDEO-RANGE={f["range"]}' if f["range"] else "")
                   + (f',AUDIO="{group.group(1)}"' if group else "") + ",CLOSED-CAPTIONS=NONE")
        out.append(f'/v/{f["name"]}.m3u8')
    return "\n".join(out) + "\n"


def _rung_listing(text):
    """A rendition's media playlist with its discontinuity sequence stated, 0 when it gives none. A
    player that appends HLS in sequence places media by its time in the listing only at the start of a
    numbered discontinuity range, and it has to do so after a change of rendition drops buffer."""
    if "#EXTINF" not in text or "#EXT-X-DISCONTINUITY-SEQUENCE" in text:
        return text
    return text.replace("#EXTM3U", "#EXTM3U\n#EXT-X-DISCONTINUITY-SEQUENCE:0", 1)


def _ladder_choice(ladder, quality):
    """The renditions of an HLS ladder to play for a picked quality, first choice first (see
    _rendition_choice). H.264 taller than most decoders take is left for last unless it was picked.
    Empty for a pick that is neither best nor a size, such as the sound alone."""
    if quality != "best" and not re.match(r"\d+p", quality):
        return []
    names = _rendition_choice(ladder["rungs"], quality, max_h=1 << 16) or ladder["rungs"][-1:]
    tall = [f for f in names if f["height"] > _H264_MAXH and _codec_family(f["vcodec"]) == "h264"
            and f["name"] != quality]
    return [f for f in names if f not in tall] + tall


def _resolve_sniffed_master(urls, hdr_map):
    """From the HLS URLs a tab sniffed (newest-first), return (master_url, variants): the URL that is (or
    leads to) the multi-quality master and its video variants, highest-first. A player fetches the master
    once then rides a variant, and separate audio/video tracks or low-latency live playback only work when
    the *master* is cast (so the receiver pairs the tracks and adapts) - yet the sniffer usually reports a
    variant. So this tries each sniffed URL as a master, then falls back to guessing sibling/parent master
    URLs from the newest one (see _master_url_candidates), keeping the richest. Returns (newest_url, []) if
    nothing lists variants. Fetches are time-bounded so an unresponsive host can't stall the caller. Uses
    the sniffed Referer/Origin the host requires. Returns (master_url, variants, playlist_text): the body
    is the master's (or the newest sniffed body when no master was found) so a caller can classify it
    without re-fetching."""
    urls = [u for u in (urls or []) if u and u.startswith(("http://", "https://"))]
    if not urls:
        return "", [], None
    seen, best_url, best, best_text, first_text = set(), urls[0], [], None, None
    merged = {}                                          # quality -> variant, unioned across every master
    deadline = time.monotonic() + 7
    # A live stream sniffs a dozen media chunklists but usually no master. A chunklist/segment is very
    # unlikely to BE a master, so probing them first only burns the time budget before the derived
    # sibling/parent guesses (where a live master like llhls.m3u8 actually is) are reached. Probe the
    # plausible masters (non-chunklist sniffed URLs) and the derived guesses first, but DEFER the
    # chunklist-named URLs to the end rather than dropping them, so an unconventionally chunklist-named
    # master is still tried within the deadline when nothing better was found.
    def _worth_probing(u):
        f = u.split("?")[0].rsplit("/", 1)[-1].lower()
        return not (f.startswith("chunklist") or f.endswith((".ts", ".m4s", ".aac", ".mp4")))
    likely = [u for u in urls if _worth_probing(u)]
    deferred = [u for u in urls if not _worth_probing(u)]

    def _probe(seq):
        nonlocal best_url, best, best_text, first_text
        for u in seq:
            if time.monotonic() >= deadline:
                return True                              # out of the time budget -> stop
            if u in seen:
                continue
            seen.add(u)
            text = _fetch_playlist(u, hdr_map, timeout=3)
            if u == urls[0]:
                first_text = text
            if text is None:
                continue
            vs = _parse_master_variants(u, text)
            for v in vs:                                 # some hosts split qualities across per-quality masters
                cur = merged.get(v["quality"])
                if cur is None or (_VCODEC_ORDER.get(v["vcodec"], 0), v["bw"]) > (_VCODEC_ORDER.get(cur["vcodec"], 0), cur["bw"]):
                    merged[v["quality"]] = v
            if len(vs) > len(best):
                best_url, best, best_text = u, vs, text   # the single richest master = the adaptive cast source
            if len(best) >= 2:                            # one master already lists the full ladder; stop probing
                return True
        return False

    # Probe the sniffed URLs first. Only derive+probe sibling/parent master candidates when NONE of the
    # sniffed URLs is itself a master: guessing master URLs the host doesn't serve is a slow 404 walk that
    # burns the time budget (and delays the cast) once we already hold the master. A live stream that
    # sniffed only chunklists finds no master here, so it still falls through to the guesses + deferred.
    done = _probe(likely)
    if not done and not best:
        _probe(_master_url_candidates(urls[0]) + deferred)
    variants = sorted(merged.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)
    if variants:
        log(f"master: {best_url.split('?')[0][-52:]} -> {len(variants)} ({', '.join(v['quality'] for v in variants)})")
    else:
        log(f"master: none for {urls[0].split('?')[0][-52:]}{_playlist_shape(first_text)}")
    return best_url, variants, (best_text if best else first_text)


def _hls_variants(url, hdr_map):
    """Video variants (highest-first, one per resolution) of the master behind one sniffed URL, or [].
    Convenience wrapper over _resolve_sniffed_master for callers that hold a single URL."""
    return _resolve_sniffed_master([url], hdr_map)[1]


def _prefer_h264_codec(url):
    """Request H.264 in place of AV1 when a URL pins the video codec through a query param (e.g. a
    ...codec...=av1 selector). Cast targets decode H.264 universally but AV1 only spottily, so normalise
    to the broadly-decodable baseline rather than cast a codec the TV can't decode."""
    return re.sub(r'([?&][^=&]*codec[^=&]*=)av1(?=&|$)', r'\g<1>h264', url, flags=re.IGNORECASE)


def _media_signature(buf):
    """Locate a media container inside buf (which may carry a wrapper header). Returns (kind, offset):
    'ts'/'fmp4' and the byte offset where it begins (0 = plain media, >0 = wrapped), or ('', -1) if
    none is found (a genuine image)."""
    if not buf:
        return "", -1
    n = len(buf)

    def _kind_at(o):                                    # what media, if any, begins exactly at o
        if o + 8 <= n and buf[o + 4:o + 8] in (b"ftyp", b"styp", b"moof", b"sidx"):
            return "fmp4"
        if 0 <= o < n and buf[o] == 0x47 and o + 376 < n and buf[o + 188] == 0x47 and buf[o + 376] == 0x47:
            return "ts"
        return ""

    if buf[:8] == b"\x89PNG\r\n\x1a\n":
        # a leading PNG: walk its chunks to IEND for the exact end. A byte scan can match a false sync
        # inside a larger PNG's data and cut the media at the wrong offset; the media begins right after
        # the PNG, so take that offset when a container actually starts there.
        i = 8
        while i + 12 <= n:
            ln = int.from_bytes(buf[i:i + 4], "big")
            typ = buf[i + 4:i + 8]
            i += 12 + ln
            if typ == b"IEND":
                k = _kind_at(i)
                if k:
                    return k, i
                break
            if i > n:
                break
    for tag in (b"ftyp", b"styp", b"moof", b"sidx"):    # an ISO-BMFF box: 4-byte size then the type
        i = buf.find(tag, 4)
        while i >= 4:
            sz = int.from_bytes(buf[i - 4:i], "big")
            if 8 <= sz <= 50_000_000:
                return "fmp4", i - 4
            i = buf.find(tag, i + 1)
    for o in range(min(n, 4096)):                       # MPEG-TS: 0x47 at 3 consecutive 188B boundaries
        if buf[o] == 0x47 and o + 376 < n and buf[o + 188] == 0x47 and buf[o + 376] == 0x47:
            return "ts", o
    return "", -1


def _classify_stream(urls, hdr_map, probe_media=True):
    """Understand a sniffed HLS stream from its content, not its URL shape. Picks the media playlist to cast
    (resolving a master to its variants first) and describes the structure the cast path and the user need.
    Returns:
      {source, role: 'master'|'media', variants, video_codec, container: 'ts'|'fmp4'|'?',
       live: bool, low_latency: bool, separate_av: bool, encryption: ''|'aes-128'|'drm',
       castable: bool, reason: ''|'drm'}
    Reads at most one extra media playlist (for container/liveness/encryption). Header-authenticated,
    bounded. This is the general model every delivery type is reduced to."""
    urls = [_prefer_h264_codec(u) for u in urls]   # cast the broadly-decodable H.264 rendition, not AV1
    master_url, variants, master_text = _resolve_sniffed_master(urls, hdr_map)
    # With a real master use it; with no master cast a bare media playlist - but prefer a video/muxed one
    # over a separate audio-only rendition (a live stream splits video and audio into their own chunklists,
    # and the newest sniffed one is often the audio track, which alone plays as sound with no picture).
    # (_resolve_sniffed_master returns urls[0] as master_url even when it found no master, so key on variants.)
    if variants:
        src = master_url
    elif urls:
        src = next((u for u in urls
                    if "audio" not in u.split("?")[0].rsplit("/", 1)[-1].lower()), urls[0])
    else:
        src = ""
    model = {"source": src, "role": "master" if variants else "media", "variants": variants,
             "video_codec": variants[0]["vcodec"] if variants else "", "container": "?",
             "live": True, "low_latency": False, "separate_av": False, "encryption": "",
             "castable": bool(src), "reason": "", "ladder": None}
    # A resolved master tells us the delivery shape: whether audio is a separate rendition and whether it
    # is low-latency.
    if master_text and variants:
        model["ladder"] = _hls_ladder(master_text, master_url)
        model["separate_av"] = "#EXT-X-MEDIA:TYPE=AUDIO" in master_text
        if "#EXT-X-PART" in master_text or "PRELOAD-HINT" in master_text:
            model["low_latency"] = True
    # The player rides a specific media chunklist - the freshest sniffed non-audio one, distinct from the
    # master. Probe (and cast) that rather than a master variant: a variant URL parsed from the master can
    # lack params the host requires on the real chunklist, making it read as VOD/unavailable when it's live.
    fresh = ""
    if variants:
        fresh = next((u for u in urls
                      if u != master_url
                      and u.split("?")[0].endswith(".m3u8")
                      and "audio" not in u.split("?")[0].rsplit("/", 1)[-1].lower()), "")
    # read one media playlist: the sniffed chunklist the player rides (or the top master variant, or the
    # source itself when it's already media). Reuse a carried-over body only when it's the media we need;
    # otherwise fetch it (the sniffed-master resolver skips chunklists, so a bare-media source's body isn't
    # carried through - without this the container and low-latency flags stay unknown and a live LL stream
    # is cast without live-edge handling). Drop stale blocking-reload params so the probe fetch can't block.
    if probe_media:
        probe = fresh or (variants[0]["url"] if variants else src)
        probe = re.sub(r"&_HLS_[^&]*", "", probe) if probe else probe
        mt = master_text if (master_text and not variants) else (_fetch_playlist(probe, hdr_map, timeout=3) if probe else None)
        if mt is None:
            # the probe couldn't read the media playlist (a signed chunklist can refuse a second fetch);
            # fall back to VOD rather than the initial live guess, since casting a VOD as live drops the
            # seek bar entirely, the worse outcome
            model["live"] = False
    else:
        # Don't fetch the media just to classify it: its signed URL can be single-use (some hosts' per-quality
        # variant playlist 410s on the 2nd fetch), and the proxy fetches it exactly once when it serves - so a
        # classify probe here would burn the token and leave the proxy with a 410. This path is only for a
        # quality picked from a video page's ladder, so it is VOD.
        mt = master_text if (master_text and not variants) else None
        model["live"] = False
    if mt:
        model["container"] = "fmp4" if ("#EXT-X-MAP" in mt or ".m4s" in mt) else ("ts" if ".ts" in mt else "?")
        model["live"] = not ("#EXT-X-ENDLIST" in mt or "PLAYLIST-TYPE:VOD" in mt)
        if "#EXT-X-PART" in mt or "PRELOAD-HINT" in mt:
            model["low_latency"] = True
        km = re.search(r"#EXT-X-KEY:[^\n]*METHOD=([A-Z0-9-]+)", mt)
        if km:
            meth = km.group(1).upper()
            model["encryption"] = "drm" if meth.startswith("SAMPLE-AES") else meth.lower()
        # Image-named segments (.image/.png/.jpg...): most hosts still serve REAL media bytes under those
        # names (naming is free; the player never looks at it), while a few embed the video inside actual
        # pictures, which the receiver can't decode. Judge by the BYTES, not the name: fetch the head of
        # the first segment and locate a media container in it. media_at gives the byte offset (0 = plain
        # media; >0 = media wrapped behind a header the proxy strips); -1 = no media found = truly a
        # picture, reject.
        _segs = [ln.strip() for ln in mt.splitlines() if ln.strip() and not ln.startswith("#")]
        _names = [s.split("?")[0].lower() for s in _segs]
        if _names and sum(s.endswith((".image", ".png", ".jpg", ".jpeg", ".webp", ".gif")) for s in _names[:5]) >= min(2, len(_names)):
            _plu = probe if probe_media else src
            _su = urllib.parse.urljoin(_plu or src, _segs[0]) if _segs else ""
            _head = b""
            try:
                _h = dict(hdr_map or {})
                _h["Range"] = "bytes=0-65535"
                with urllib.request.urlopen(urllib.request.Request(_su, headers=_h), timeout=6) as _r:
                    _head = _r.read(65536)
            except Exception as _e:
                log(f"stream: image-named segment fetch failed ({type(_e).__name__}); rejecting")
            _kind, _at = _media_signature(_head)
            log(f"stream: image-named segment {_su.split('?')[0].rsplit('/', 1)[-1][:40]} "
                f"{len(_head)}B head={_head[:16].hex()} -> {_kind or 'no-media'}@{_at}")
            if _at >= 0:
                # real media under an image name (offset 0), or behind a small image header the proxy
                # strips before serving (offset >0, e.g. a 1x1 PNG prepended so an image CDN accepts it)
                model["container"] = _kind
            else:
                model["castable"], model["reason"] = False, "obfuscated"   # no media at all = a real picture
    # For a live master stream, cast the fresh sniffed chunklist probed above rather than a master variant,
    # which can resolve to a stale or wrong sub-stream (rolled off, or a codec the receiver can't play).
    # fresh is only set when a master resolved, so the override applies to master streams only.
    if model["live"] and fresh:
        model["source"] = fresh
    if model["encryption"] == "drm":
        model["castable"], model["reason"] = False, "drm"
    log(f"stream: {model['role']} {model['container']} {'live' if model['live'] else 'vod'}"
        f"{' LL' if model['low_latency'] else ''}{' split-av' if model['separate_av'] else ''}"
        f" vcodec={model['video_codec'] or '?'}{(' enc=' + model['encryption']) if model['encryption'] else ''}"
        f" src={model['source'].split('?')[0].rsplit('/', 1)[-1][:44]}"
        f" -> {'cast' if model['castable'] else 'reject:' + model['reason']}")
    return model


def _classify_source(url, hdr_map):
    """Probe the cast source once. Returns (kind, is_vod, container, low_latency): kind 'file' for a direct
    media file (served with byte-range seeking), 'hls' for a playlist (reverse-proxied), or 'dash' for a
    DASH manifest (served rewritten at /live.mpd; the receiver fetches the media from the origin);
    container is the extension to expose ('mp4'/'webm'/'mpd'); low_latency marks an LL-HLS media playlist.
    A direct file is always seekable; an HLS with #EXT-X-ENDLIST or a static DASH is too. Falls back to
    ('hls', False, 'mp4', False) on any error, i.e. the current live behavior."""
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-8191"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            head = r.read(8192)
    except Exception:
        return ("hls", False, "mp4", False)
    u = url.split("?")[0].lower()
    if "mpegurl" in ct or u.endswith(".m3u8") or head[:7] == b"#EXTM3U":
        # a low-latency media playlist (blocking reload / partial segments) has a short live window, so
        # the cast must ride near the edge with a shallow buffer or Shaka can't find enough to start.
        ll = b"CAN-BLOCK-RELOAD" in head or b"#EXT-X-PART" in head or b"PRELOAD-HINT" in head
        return ("hls", _hls_is_vod(url, hdr_map), "mp4", ll)
    # A DASH manifest travels under its own type, a bare .mpd path, or just as XML whose root is <MPD>
    # (hosts serve it as text/xml or octet-stream too). type="dynamic" marks a live presentation; a
    # static one (the default) is a seekable VOD.
    if "dash+xml" in ct or u.endswith(".mpd") or (head.lstrip()[:1] == b"<" and b"<MPD" in head):
        return ("dash", b'type="dynamic"' not in head, "mpd", False)
    if ct.startswith(("video/", "audio/")) or u.endswith((".mp4", ".webm", ".m4v", ".mov", ".mkv")):
        return ("file", True, "webm" if ("webm" in ct or u.endswith(".webm")) else "mp4", False)
    return ("hls", False, "mp4", False)


def _ytdlp_cmd():
    """argv prefix to run yt-dlp (SLC_YTDLP override, else the copy shipped beside the helper/exe,
    else one on PATH), or None if it isn't installed. Used only for YouTube VODs, where streamlink
    caps at 360p. The shipped copy comes first because YouTube refuses the urls an out-of-date
    yt-dlp resolves, and that copy is the one the installer and _refresh_ytdlp keep current."""
    cand = os.environ.get("SLC_YTDLP")
    if not cand:
        for d in (os.path.dirname(sys.executable or ""), os.path.dirname(os.path.abspath(__file__))):
            for name in ("yt-dlp", "yt-dlp.exe"):   # .exe covers the bundled Windows binary
                p = os.path.join(d, name)
                if d and os.path.exists(p):
                    cand = p
                    break
            if cand:
                break
    cand = cand or shutil.which("yt-dlp")
    return [cand] if cand else None


def _ffmpeg_bin():
    """Path to ffmpeg (SLC_FFMPEG override, else the binary shipped next to the helper/exe, else one
    on PATH, else /usr/bin/ffmpeg), or None. The shipped binary comes first for the same reason
    yt-dlp's does: it is the one this release was built and tested against."""
    cand = os.environ.get("SLC_FFMPEG")
    if not cand:
        for d in (os.path.dirname(sys.executable or ""), os.path.dirname(os.path.abspath(__file__))):
            for name in ("ffmpeg", "ffmpeg.exe"):   # .exe covers the bundled Windows binary
                p = os.path.join(d, name)
                if d and os.path.exists(p):
                    cand = p
                    break
            if cand:
                break
    cand = cand or shutil.which("ffmpeg")
    if not cand and os.path.exists("/usr/bin/ffmpeg"):
        cand = "/usr/bin/ffmpeg"
    return cand or None


def _yt_whole(info):
    """Whether YouTube serves the source URLs of a resolve through to the end. It gives out some that
    play for the first minute and answer 403 past it, every format of that resolve alike, so two
    bytes near the end of one tell."""
    f = next((f for f in info.get("formats") or [] if f.get("url") and f.get("protocol") == "https"
              and f.get("filesize") and "none" in (f.get("vcodec"), f.get("acodec"))), None)
    if info.get("is_live") or not f:
        return True
    at = int(f["filesize"] * 0.95)
    ua = (f.get("http_headers") or {}).get("User-Agent") or "Mozilla/5.0"
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f["url"], headers={"User-Agent": ua, "Range": f"bytes={at}-{at + 1}"}), timeout=6):
            return True
    except urllib.error.HTTPError as e:
        return e.code != 403
    except OSError:
        return True


def _yt_info(cmd, page_url, tries=4):
    """What yt-dlp reads off a YouTube page, asked again while its source URLs stop after the first
    minute. The last answer is returned when none of them goes further."""
    for n in range(tries):
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        info = json.loads(out.stdout or "") or {}
        if _yt_whole(info):
            break
        log("cast: youtube gave urls that stop after the first minute"
            + ("; asking for new ones" if n + 1 < tries else ""))
    return info


def _resolve_youtube(page_url, max_h=2160, itag=None, codecs="avc"):
    """yt-dlp resolve for a YouTube URL. Returns {'kind':'vod', 'video':url, 'audio':url, 'ua':ua,
    'height':h, ...} for a recorded video (streamlink only exposes 360p for those; yt-dlp reaches the
    DASH ladder), {'kind':'live'} for a live stream (kept on streamlink, which gives its 1080p HLS), or
    None when yt-dlp is unavailable / extraction fails. With itag, that exact video format is used (the
    quality menu picks one); otherwise the best direct-URL (non-SABR) format up to max_h is chosen.
    codecs="avc" restricts the pick to H.264 (what the remux muxes into MPEG-TS); codecs="any" ranks
    every codec (av1 > h264 > vp9) for a path that plays the DASH file as-is."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        info = _yt_info(cmd, page_url)
    except Exception as e:
        log(f"cast: yt-dlp resolve failed: {type(e).__name__}: {str(e)[:80]}")
        return None
    if info.get("is_live"):
        return {"kind": "live"}
    fmts = info.get("formats") or []
    def _direct(f):
        return f.get("url") and f.get("protocol") == "https"
    auds = [f for f in fmts if _direct(f) and f.get("acodec") not in (None, "none")
            and f.get("vcodec") in (None, "none")]
    if not auds:
        return None
    def _vok(f):
        # codecs="avc": H.264 only (what remuxes into MPEG-TS and decodes on every Cast target).
        # codecs="any": the mp4-contained codecs (AV1/H.264). VP9 comes in WebM and is offered through
        # the ladder below.
        vc = f.get("vcodec") or ""
        return vc.startswith("avc") if codecs == "avc" else vc.startswith(("av01", "avc"))
    # Heights of the formats that can't be the main pick here: when one of those is asked for, the
    # main pick is another codec, no taller than it.
    unserved = {str(f.get("format_id")): f["height"] for f in fmts
                if f.get("height") and f.get("vcodec") not in (None, "none") and not _vok(f)}
    if itag and str(itag) in unserved:
        max_h, itag = min(max_h, unserved[str(itag)]), None
    if itag:
        vids = [f for f in fmts if str(f.get("format_id")) == str(itag) and _direct(f)
                and _vok(f) and f.get("acodec") in (None, "none")]
        if not vids:
            return None
        v = vids[0]
    else:
        vids = [f for f in fmts if _direct(f) and _vok(f)
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if not vids:
            return None
        def _vrank(f):
            vc = f.get("vcodec") or ""
            codec_pref = 2 if vc.startswith("av01") else (1 if vc.startswith("avc") else 0)   # av1 > h264 > vp9
            sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0   # prefer SDR (lighter to render than HDR)
            return (f.get("height") or 0, f.get("fps") or 0, sdr, codec_pref, f.get("tbr") or 0)
        v = max(vids, key=_vrank)
    v_avc, ladder = None, []
    if codecs == "any":
        # Every rendition the full manifest lists, for the receiver to play what the device decodes:
        # one per codec, height, frame rate and dynamic range.
        best = {}
        for f in fmts:
            fam = _yt_codec_family(f.get("vcodec"))
            if not (_direct(f) and f.get("acodec") in (None, "none") and f.get("height")
                    and fam in ("AV1", "H.264", "VP9")):
                continue
            k = (fam, f["height"], int(f.get("fps") or 0), _is_hdr(f))
            if k not in best or (f.get("tbr") or 0) > (best[k].get("tbr") or 0):
                best[k] = f
        ladder = list(best.values())
        # the as-is DASH path needs mp4 audio too (opus rides WebM); the remux re-encodes to AAC anyway
        auds = [f for f in auds if (f.get("acodec") or "").startswith("mp4a")] or auds
        # companion H.264 rendition for the manifest: the player keeps a variant every TV decodes and
        # picks the best its hardware can actually play (an AV1 profile a decoder rejects would
        # otherwise leave no playable variant at all)
        avcs = [f for f in fmts if _direct(f) and (f.get("vcodec") or "").startswith("avc")
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if avcs and not (v.get("vcodec") or "").startswith("avc"):
            def _arank(f):
                sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0
                return (f.get("height") or 0, f.get("fps") or 0, sdr, f.get("tbr") or 0)
            v_avc = max(avcs, key=_arank)
    # Prefer the original soundtrack. A video with dubbed tracks lists all of them; yt-dlp gives the
    # original the highest language_preference and puts "original" in its format_note, so dubs rank lower.
    def _audio_rank(f):
        note = (f.get("format_note") or "").lower()
        return (f.get("language_preference") or 0, 1 if "original" in note else 0, f.get("tbr") or 0)
    a = max(auds, key=_audio_rank)
    ua = (v.get("http_headers") or {}).get("User-Agent") or "Mozilla/5.0"
    return {"kind": "vod", "video": v["url"], "audio": a["url"], "ua": ua, "height": v.get("height"),
            # the picked format dicts and runtime feed the on-demand DASH manifest
            "v": v, "a": a, "v_avc": v_avc, "ladder": ladder, "duration": info.get("duration"),
            # exact format pair for the parallel yt-dlp download of the complete file (chunked, so it
            # runs at line rate where a plain streamed fetch of the same URL is throttled to about
            # playback speed). The file keeps the same H.264 pick as the stream: TV receivers decode
            # H.264 universally, while an AV1 or VP9 file can render black or crash the receiver app.
            "fmt": (f"{v.get('format_id')}+{a.get('format_id')}"
                    if v.get("format_id") and a.get("format_id") else "")}


def _rendition_name(f):
    """The name a rendition goes by in the manifest, in its served file and in what the receiver is
    asked to play."""
    return f.get("name") or "v" + re.sub(r"[^\w-]", "-", str(f.get("format_id") or ""))


def _is_hdr(f):
    return "HDR" in (f.get("dynamic_range") or "").upper()


def _mpd_codec(f):
    """The full codec string of a rendition. yt-dlp gives VP9 without its profile and level,
    which a device needs to tell whether it can decode the rendition."""
    vc = f.get("vcodec") or ""
    if vc not in ("vp9", "vp9.2"):
        return vc
    h, fast = f.get("height") or 0, (f.get("fps") or 0) > 30
    level = next((hi if fast else lo for top, lo, hi in (
        (144, 11, 11), (240, 20, 21), (360, 21, 30), (480, 30, 31), (720, 31, 40), (1080, 40, 41),
        (1440, 50, 50), (2160, 50, 51)) if h <= top), 61)
    return f"vp09.02.{level}.10.01.09.16.09.00" if vc == "vp9.2" else f"vp09.00.{level}.08"


def _rendition_choice(ladder, quality, max_h=2160):
    """The renditions of a ladder to play for a picked quality, first choice first. The receiver plays
    the first one its device decodes, so the one picked is followed by all the others no taller than
    it. HDR is played only when picked. Empty when the ladder does not hold the format picked."""
    im, qm = re.match(r"itag:(\w+)$", quality or ""), re.match(r"(\d+)p", quality or "")
    picked = None
    top = int(qm.group(1)) if qm else max_h
    if im:
        picked = next((f for f in ladder if str(f.get("format_id")) == im.group(1)), None)
        if not picked:
            return []
        top = picked.get("height") or 0
    elif qm:
        picked = next((f for f in ladder if f.get("name") == quality), None)
    order = {"AV1": 2, "H.264": 1, "VP9": 0}
    rest = sorted((f for f in ladder if f is not picked and not _is_hdr(f) and (f.get("height") or 0) <= top),
                  key=lambda f: (f.get("height") or 0, f.get("fps") or 0,
                                 order.get(_yt_codec_family(f.get("vcodec")), -1), f.get("tbr") or 0), reverse=True)
    return ([picked] if picked else []) + rest


def _youtube_format_urls(page_url, format_ids):
    """Newly issued source URLs for the given yt-dlp format ids of a YouTube video ({id: url}; ids
    it no longer lists are left out). Empty when yt-dlp is unavailable or the extraction fails."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return {}
    try:
        fmts = _yt_info(cmd, page_url).get("formats") or []
    except Exception as e:
        log(f"cast: yt-dlp re-resolve failed: {type(e).__name__}: {str(e)[:80]}")
        return {}
    want = {str(i) for i in format_ids}
    return {str(f["format_id"]): f["url"] for f in fmts
            if str(f.get("format_id")) in want and f.get("url") and f.get("protocol") == "https"}


def _dash_url_refresher(page_url, format_ids, upstreams, min_gap=10.0):
    """refresh(path, stale_url) for _make_dash_server over a YouTube video: re-resolves the formats
    behind upstreams (path -> source URL; format_ids: path -> yt-dlp format id) and swaps in the new
    URL of each file whose byte length is unchanged (the manifest's byte ranges hold only for the
    same file). Fetches refused together share one re-resolve, and a new one runs at most every
    min_gap seconds. Returns the URL to retry on, or None when there is none."""
    lock = threading.Lock()
    last = [0.0]
    def _clen(u):
        return urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("clen", [""])[0]
    def refresh(path, stale):
        with lock:
            cur = upstreams.get(path)
            if cur and cur != stale:
                return cur                     # another refused fetch already brought a new one
            if time.monotonic() - last[0] < min_gap:
                return None
            last[0] = time.monotonic()
            got = _youtube_format_urls(page_url, format_ids.values())
            renewed = 0
            for p, fid in format_ids.items():
                new = got.get(str(fid))
                if new and _clen(new) == _clen(upstreams.get(p, "")):
                    upstreams[p] = new
                    renewed += 1
            log(f"cast: re-resolved the youtube urls ({renewed}/{len(format_ids)} renewed)")
            new = upstreams.get(path)
            return new if new != stale else None
    return refresh


def _webm_ranges(head):
    """(init_end, index_start, index_end) of a DASH WebM from its first bytes: the header runs up to
    the Cues element, which is the index. None when no Cues come before the first cluster."""
    def number(o, marked):
        n = 9 - head[o].bit_length()             # the leading zeros of the first byte give the length
        v = int.from_bytes(head[o:o + n], "big")
        return (v if marked else v & ((1 << (7 * n)) - 1)), n
    o = 0
    try:
        while o < len(head) - 16:
            eid, n = number(o, True)
            size, m = number(o + n, False)
            if eid == 0x1C53BB6B:                # Cues
                return (o - 1, o, o + n + m + size - 1)
            if eid == 0x1F43B675:                # Cluster
                break
            o += n + m if eid == 0x18538067 else n + m + size     # into the Segment, past anything else
    except IndexError:
        pass
    return None


def _probe_dash_ranges(url, ua):
    """Locate the header and index of a DASH mp4 or WebM by fetching its first bytes and walking the
    box tree. Returns (init_end, index_start, index_end) byte offsets (in an mp4, init = ftyp+moov and
    index = sidx), or None when the layout isn't the expected one."""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-262143", "User-Agent": ua})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            head = r.read()
    except Exception as e:
        log(f"cast: DASH probe fetch failed: {type(e).__name__}: {str(e)[:60]}")
        return None
    if head[:4] == b"\x1a\x45\xdf\xa3":
        found = _webm_ranges(head)
        if not found:
            log("cast: DASH probe found no WebM index ahead of the media")
        return found
    off, moov_end, sidx = 0, 0, None
    while off + 8 <= len(head):
        size = int.from_bytes(head[off:off + 4], "big")
        typ = head[off + 4:off + 8]
        if size == 1 and off + 16 <= len(head):          # 64-bit box length
            size = int.from_bytes(head[off + 8:off + 16], "big")
        if size <= 0:
            break
        if typ == b"moov":
            moov_end = off + size
        elif typ == b"sidx":
            sidx = (off, off + size - 1)
            break
        off += size
    if moov_end and sidx:
        return (moov_end - 1, sidx[0], sidx[1])
    log(f"cast: DASH probe found no mp4 index (moov={bool(moov_end)}, first bytes {head[4:8]!r})")
    return None


def _build_mpd(duration, vlist, a):
    """On-demand DASH manifest over the proxied DASH files (<rendition name>.mp4 / audio.mp4 next to it).
    It declares the full runtime up front and carries the header/index byte ranges, so the player
    shows the complete timeline immediately and fetches any fragment with one range request. One
    video AdaptationSet per rendition: the player keeps only the variants this device can decode,
    so an AV1 profile a TV rejects just drops to the H.264 companion instead of failing the load."""
    ar = a["_ranges"]
    ab = int((a.get("tbr") or 128) * 1000)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
           'profiles="urn:mpeg:dash:profile:isoff-on-demand:2011" '
           f'mediaPresentationDuration="PT{float(duration):.3f}S" minBufferTime="PT2S">',
           '  <Period>']
    for v in vlist:
        vr = v["_ranges"]
        vb = int((v.get("tbr") or 5000) * 1000)
        out += [f'    <AdaptationSet contentType="video" mimeType="video/{"webm" if v.get("ext") == "webm" else "mp4"}">',
                f'      <Representation id="{_rendition_name(v)}" bandwidth="{vb}" codecs="{_mpd_codec(v)}" '
                f'width="{int(v.get("width") or 0)}" height="{int(v.get("height") or 0)}" '
                f'frameRate="{int(v.get("fps") or 30)}">',
                f'        <BaseURL>{_rendition_name(v)}.mp4</BaseURL>',
                f'        <SegmentBase indexRange="{vr[1]}-{vr[2]}"><Initialization range="0-{vr[0]}"/></SegmentBase>',
                '      </Representation>',
                '    </AdaptationSet>']
    out += ['    <AdaptationSet contentType="audio" mimeType="audio/mp4">',
            f'      <Representation id="a" bandwidth="{ab}" codecs="{a.get("acodec")}" '
            f'audioSamplingRate="{int(a.get("asr") or 44100)}">',
            '        <BaseURL>audio.mp4</BaseURL>',
            f'        <SegmentBase indexRange="{ar[1]}-{ar[2]}"><Initialization range="0-{ar[0]}"/></SegmentBase>',
            '      </Representation>',
            '    </AdaptationSet>',
            '  </Period>',
            '</MPD>', '']
    return "\n".join(out)


def _make_dash_server(mpd_text, upstreams, ua, tv="", refresh=None, mpd_all=""):
    """DASH endpoint for the receiver: serves manifest.mpd and forwards ranged fetches of the DASH
    files (upstreams: local path -> source URL) to the source CDN, so fragments stream on demand (a
    seek anywhere lands with one range request; nothing is fetched ahead). Reachable only by the
    cast target + loopback. Range is not a CORS-safelisted request header, so OPTIONS preflights
    are answered too. When the source refuses a URL (403/410), refresh(path, url) gets a new URL for
    the same file and the fetch is retried once on it. The receiver then sees one slow fragment
    instead of an error that stops playback. mpd_all, the manifest with every rendition, goes to a
    receiver that asks for it with all=1, as one that can stay on a chosen rendition does."""
    class _DashHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a):
            pass
        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")
            self.send_header("Cache-Control", "no-store")
        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()
        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            path = self.path.split("?")[0]
            if path == "/manifest.mpd":
                every = mpd_all and re.search(r"[?&]all=1\b", self.path)
                body = (mpd_all if every else mpd_text).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/dash+xml")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return
            up = upstreams.get(path)
            if not up:
                self.send_error(404)
                return
            hdrs = {"User-Agent": ua}
            if self.headers.get("Range"):
                hdrs["Range"] = self.headers["Range"]
            def _refuse(code):
                # The receiver reads this cross-origin, so an error carrying no CORS headers reaches it
                # as an opaque transport failure instead of the status the source actually sent.
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()
                except Exception:
                    pass
            try:
                try:
                    r = urllib.request.urlopen(urllib.request.Request(up, headers=hdrs), timeout=20)
                except urllib.error.HTTPError as e:
                    fresh = refresh(path, up) if refresh and e.code in (403, 410) else None
                    if not fresh:
                        raise
                    log(f"cast: DASH {path} refused by the source: {e.code}; retrying on a new url")
                    r = urllib.request.urlopen(urllib.request.Request(fresh, headers=hdrs), timeout=20)
            except urllib.error.HTTPError as e:
                log(f"cast: DASH {path} refused by the source: {e.code}")
                _refuse(e.code)
                return
            except OSError as e:
                log(f"cast: DASH {path} unreachable: {type(e).__name__}: {str(e)[:60]}")
                _refuse(502)
                return
            try:
                with r:
                    self.send_response(r.status)
                    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                        if r.headers.get(h):
                            self.send_header(h, r.headers[h])
                    self._cors()
                    self.end_headers()
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass                   # the receiver dropped the request, which a seek does routinely
            except OSError as e:
                log(f"cast: DASH {path} broke mid-body: {type(e).__name__}: {str(e)[:60]}")
    return _DashHandler


_H264_ENCODER = {}      # ffmpeg path -> the arguments that encode H.264 with it


def _h264_encoder(ff):
    """The ffmpeg arguments that encode H.264: libx264 where the build has it, else libopenh264,
    which the LGPL builds carry in its place."""
    if ff not in _H264_ENCODER:
        try:
            names = subprocess.run([ff, "-hide_banner", "-encoders"], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20,
                                   creationflags=NO_WINDOW).stdout.decode("utf-8", "replace").split()
        except (OSError, subprocess.SubprocessError):
            names = []
        _H264_ENCODER[ff] = (["libopenh264", "-b:v", "5M"] if "libopenh264" in names and "libx264" not in names
                             else ["libx264", "-preset", "veryfast", "-crf", "21"])
    return _H264_ENCODER[ff]


def _file_relay(url, hdr_map, ext="mp4"):
    """A loopback http address that serves a remote file to ffmpeg, fetching it with the replayed
    headers. They stay off ffmpeg's command line and the Cookie goes only to its own site. ffmpeg
    opens no https connection itself."""
    relay = ThreadingHTTPServer(("127.0.0.1", 0), make_hls_proxy(url, hdr_map, tv="127.0.0.1", media_kind="file"))
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{relay.server_address[1]}/live.{ext}"


def _start_youtube_remux(yt, tmpdir):
    """Remux the YouTube H.264 video + audio into a growing MPEG-TS HLS playlist in tmpdir: video is
    copied (no re-encode, so ~free) and audio -> AAC for broad HLS compatibility. Returns the ffmpeg
    Popen, or None if ffmpeg isn't installed. The child is killed with the helper (PDEATHSIG)."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    ua = {"User-Agent": yt["ua"]}
    # -hls_playlist_type event (not vod): ffmpeg rewrites index.m3u8 after every segment, so playback
    # can start while the remux is still running. vod only writes the playlist at the very end, which
    # would stall the cast. All segments are kept (no sliding window), so seeking works; ffmpeg adds
    # #EXT-X-ENDLIST when it finishes, turning it into a fully seekable VOD.
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-i", _file_relay(yt["video"], ua),
           "-i", _file_relay(yt["audio"], ua),
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    # ffmpeg gets a real log-file handle, not subprocess.DEVNULL: under the no-console frozen helper
    # (CREATE_NO_WINDOW) a DEVNULL stdout/stderr leaves ffmpeg producing no segments. The log in tmpdir
    # also captures a remux failure (cleaned up with the dir).
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()   # the child keeps its own dup
    return proc


def _mp4_moov_at_end(url, hdr_map):
    """True if a progressive MP4 keeps its moov after mdat (not fast-start): a Cast receiver never
    reaches the index and sits in 'loading', so the file has to be remuxed to play. False for a
    fast-start MP4 (moov first), a fragmented MP4 (moof, which streams fine), and on any probe
    failure, where casting the file directly is still worth a try."""
    hdrs = {"Range": "bytes=0-262143"}
    hdrs.update(hdr_map)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=12) as r:
            head = r.read(262144)
    except Exception as e:
        log(f"cast: fast-start probe failed: {type(e).__name__}: {str(e)[:60]}")
        return False
    off = 0
    while off + 8 <= len(head):
        size = int.from_bytes(head[off:off + 4], "big")
        typ = head[off + 4:off + 8]
        if size == 1 and off + 16 <= len(head):          # 64-bit box length
            size = int.from_bytes(head[off + 8:off + 16], "big")
        if typ == b"moov":
            return False              # index before media -> already fast-start
        if typ in (b"mdat", b"moof"):
            return typ == b"mdat"     # mdat first -> moov is at the end; moof -> fragmented (streams fine)
        if size <= 0:
            break
        off += size
    return False


def _start_file_remux(url, hdr_map, tmpdir):
    """Remux a direct media file a Cast device can't start (e.g. a progressive MP4 with its moov at
    the end) into a growing MPEG-TS HLS playlist in tmpdir: video copied (no re-encode), audio -> AAC.
    The event playlist plays while ffmpeg runs and gains #EXT-X-ENDLIST (fully seekable) when it
    finishes. Returns the ffmpeg Popen, or None if ffmpeg isn't installed. Killed with the helper."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    pre = []
    ua = hdr_map.get("User-Agent")
    if ua:
        pre += ["-user_agent", ua]
    extra = "".join(f"{k}: {v}\r\n" for k, v in hdr_map.items() if k.lower() != "user-agent")
    if extra:
        pre += ["-headers", extra]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y", *pre, "-i", url,
           "-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()
    return proc


def _hls_video_codec(url, hdr_map):
    """Best-effort video codec of an HLS source: 'h264', 'av1', 'hevc', or '' if unknown. Reads a
    master's CODECS attribute, else probes the media playlist's fMP4 init segment (#EXT-X-MAP) for its
    codec box. Used to decide whether to transcode a codec the Cast target can't decode (AV1) to H.264."""
    def _name(s):
        s = s.lower()
        if "av01" in s or "av1c" in s: return "av1"
        if "hev1" in s or "hvc1" in s or "hvcc" in s: return "hevc"
        if "avc1" in s or "avc3" in s or "avcc" in s: return "h264"
        return ""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdr_map), timeout=10) as r:
            txt = r.read(1000000).decode("utf-8", "replace")
    except Exception:
        return ""
    if "#EXT-X-STREAM-INF" in txt:                       # master: the CODECS attribute names the codec
        m = re.search(r'CODECS="([^"]+)"', txt)
        return _name(m.group(1)) if m else ""
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)      # media playlist: read the fMP4 init's codec box
    if not m:
        return ""
    try:
        init = urllib.parse.urljoin(url, m.group(1))
        hd = dict(hdr_map); hd["Range"] = "bytes=0-8191"
        with urllib.request.urlopen(urllib.request.Request(init, headers=hd), timeout=10) as r:
            head = r.read(8192)
        return _name(head.decode("latin1", "replace"))
    except Exception:
        return ""


def _hls_media_parts(url, hdr_map):
    """Resolve an HLS url to its media playlist and return (init_url, [(start_s, seg_url), ...]) with
    URIs absolute and each segment's cumulative start time (following one master -> variant hop). The
    raw byte fetch works for any segment naming."""
    def _get(u):
        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr_map), timeout=15) as r:
            return r.read(4000000).decode("utf-8", "replace")
    txt = _get(url)
    if "#EXT-X-STREAM-INF" in txt and "#EXTINF" not in txt:
        for ln in txt.splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                url = urllib.parse.urljoin(url, ln)
                txt = _get(url)
                break
    init = None
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)
    if m:
        init = urllib.parse.urljoin(url, m.group(1))
    segs = []
    t = dur = 0.0
    for ln in txt.splitlines():
        ln = ln.strip()
        md = re.match(r"#EXTINF:([\d.]+)", ln)
        if md:
            dur = float(md.group(1))
        elif ln and not ln.startswith("#"):
            segs.append((t, urllib.parse.urljoin(url, ln)))
            t += dur
    return init, segs


def _start_transcode_h264(url, hdr_map, tmpdir, begin=0):
    """Transcode an HLS source a Cast target can't decode (e.g. AV1) into growing H.264+AAC fMP4 HLS in
    tmpdir, as SEPARATE audio and video renditions (init_v/seg_v_* and init_a/seg_a_*), cut on a 4s
    forced-keyframe cadence so segment numbers map to absolute time. The renditions have to stay
    separate: the source interleaves audio ~10s behind video, so a single muxed output would carry the
    audio a whole source-segment behind. The source is fed to ffmpeg as ONE CONTINUOUS stream over stdin (a
    thread fetches init+segments in order): ffmpeg's own HLS demuxer shifts this source's audio
    timestamps by hundreds of ms across segment boundaries, while the plain file demuxer over the same
    bytes keeps them exact. begin > 0 starts the feed at the source segment containing that time (the
    seek-restart path, so a far seek costs seconds instead of waiting for the encode to reach it); the
    output timestamps then run from 0 with both tracks sharing that segment's start as their zero, and
    the serving side re-times them onto the absolute timeline. Returns (Popen, base_seconds) - base is
    the absolute time of the epoch's zero - or None if unavailable."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    try:
        init_url, segs = _hls_media_parts(url, hdr_map)
    except Exception as e:
        log(f"transcode: source playlist fetch failed ({type(e).__name__})")
        return None
    if not segs:
        return None
    k0 = 0
    for i, (st, _u) in enumerate(segs):
        if st <= begin:
            k0 = i
        else:
            break
    base = segs[k0][0] if k0 else 0.0
    seg_urls = [u for _st, u in segs[k0:]]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-i", "pipe:0",
           "-map", "0:v:0?", "-map", "0:a:0?",
           "-c:v", *_h264_encoder(ff), "-pix_fmt", "yuv420p",
           "-profile:v", "high", "-level:v", "4.0",         # pin the codec so the master's CODECS matches (avc1.640028)
           "-force_key_frames", "expr:gte(t,n_forced*4)",   # a keyframe every 4s -> uniform 4s segments
           "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           # temp_file: a segment is renamed into place only once whole, so "exists" == "complete".
           # Separate audio/video renditions so each track segments on its own PTS (source audio lags).
           "-hls_flags", "independent_segments+temp_file",
           "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init_%v.mp4",
           "-var_stream_map", "v:0,agroup:au,name:v a:0,agroup:au,name:a,default:yes",
           "-master_pl_name", "master.m3u8",
           "-hls_segment_filename", os.path.join(tmpdir, "seg_%v_%05d.m4s"),
           os.path.join(tmpdir, "stream_%v.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()

    def _feed():
        try:
            for u in ([init_url] if init_url else []) + seg_urls:
                data = None
                for _ in range(3):
                    try:
                        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr_map),
                                                    timeout=30) as r:
                            data = r.read()
                        break
                    except Exception:
                        time.sleep(1)
                if data is None:
                    log(f"transcode: source segment fetch failed; stopping the feed "
                        f"({u.rsplit('/', 1)[-1][:40]})")
                    break
                proc.stdin.write(data)
            proc.stdin.close()
        except (BrokenPipeError, ValueError, OSError):
            pass    # the encoder exited (cast torn down); nothing left to feed

    threading.Thread(target=_feed, daemon=True).start()
    return proc, base


def _hls_duration(url, hdr_map):
    """Total duration (seconds) of an HLS VOD, summing the media playlist's #EXTINF (following one
    master -> variant hop). 0 if unknown. Used to declare a transcode's full timeline up front so the
    receiver shows the duration and a seek bar immediately, before the transcode has finished."""
    def _get(u):
        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr_map), timeout=10) as r:
            return r.read(4000000).decode("utf-8", "replace")
    try:
        txt = _get(url)
        if "#EXT-X-STREAM-INF" in txt and "#EXTINF" not in txt:   # master -> follow the first variant
            for ln in txt.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    txt = _get(urllib.parse.urljoin(url, ln)); break
        return round(sum(float(x) for x in re.findall(r'#EXTINF:([\d.]+)', txt)), 3)
    except Exception:
        return 0


def _make_transcode_server(root, duration, source_url, hdr_map, seg_dur=4, tv="", state=None):
    """Serve an on-the-fly transcode as seekable VOD. The receiver loads /manifest.mpd, a static DASH
    MPD declaring the full duration up front (instant total time + seek bar) with SegmentTemplate
    mapping segment N of each track to [N*seg_dur, (N+1)*seg_dur); DASH is the delivery the receiver's
    player places strictly by the segments' internal timestamps (the same path YouTube VOD uses on it).
    Audio and video are SEPARATE representations so each segments on its own PTS and A/V sync holds
    (the source interleaves audio behind video, so a muxed output would drift). Each segment fetch
    long-polls the encoder's matching output; segments are renamed into place when whole (temp_file),
    so existing == complete. A fetch far outside what the current encode will reach soon relaunches
    the encoder at the source segment containing the target (a new 0-based epoch subdir); epoch
    segments are re-timed onto the absolute timeline as they are served (tfdt/sidx shifted by the
    epoch base), so a far seek starts in seconds instead of waiting for the encode to catch up. The
    equivalent HLS playlists stay served for debugging. Cast target + loopback only."""
    import math
    nseg = int(math.ceil(duration / seg_dur)) if duration > 0 else 0
    st = state if state is not None else {}
    st.setdefault("epochs", [{"base": 0.0, "dir": root}])   # oldest -> newest
    st.setdefault("lock", threading.Lock())
    st.setdefault("restarted", 0.0)
    st.setdefault("ts", {})    # per-track fMP4 timescales, read from the root inits

    def _boxes(d, s, e):
        i = s
        while i + 8 <= e:
            sz = int.from_bytes(d[i:i + 4], "big")
            if sz < 8:
                break
            yield d[i + 4:i + 8], i, sz
            i += sz

    def _timescale(kind):
        ts = st["ts"].get(kind)
        if ts:
            return ts
        try:
            d = open(os.path.join(root, f"init_{kind}.mp4"), "rb").read()
            i = d.find(b"mdhd")
            ver = d[i + 4]
            ts = int.from_bytes(d[i + 16:i + 20], "big") if ver == 0 else int.from_bytes(d[i + 24:i + 28], "big")
        except (OSError, ValueError, IndexError):
            ts = 48000 if kind == "a" else 12288
        st["ts"][kind] = ts
        return ts

    def _retime(data, base, tscale):
        # shift a 0-based epoch segment onto the absolute timeline: add the epoch base to the tfdt
        # baseMediaDecodeTime and the sidx earliest_presentation_time (the player places by these)
        if base <= 0:
            return data
        b = bytearray(data)
        off = int(round(base * tscale))
        for typ, i, sz in _boxes(b, 0, len(b)):
            if typ == b"sidx":
                ver = b[i + 8]
                sts = int.from_bytes(b[i + 16:i + 20], "big")
                soff = int(round(base * sts))
                if ver == 0:
                    cur = int.from_bytes(b[i + 20:i + 24], "big")
                    b[i + 20:i + 24] = (cur + soff).to_bytes(4, "big")
                else:
                    cur = int.from_bytes(b[i + 20:i + 28], "big")
                    b[i + 20:i + 28] = (cur + soff).to_bytes(8, "big")
            elif typ == b"moof":
                for _t2, i2, s2 in ((t, o, s) for t, o, s in _boxes(b, i + 8, i + sz) if t == b"traf"):
                    for t3, i3, _s3 in _boxes(b, i2 + 8, i2 + s2):
                        if t3 == b"tfdt":
                            ver = b[i3 + 8]
                            if ver == 0:
                                cur = int.from_bytes(b[i3 + 12:i3 + 16], "big")
                                b[i3 + 12:i3 + 16] = (cur + off).to_bytes(4, "big")
                            else:
                                cur = int.from_bytes(b[i3 + 12:i3 + 20], "big")
                                b[i3 + 12:i3 + 20] = (cur + off).to_bytes(8, "big")
        return bytes(b)

    def _frontier(ep):
        try:
            ns = [int(f[6:11]) for f in os.listdir(ep["dir"])
                  if f.startswith("seg_v_") and f.endswith(".m4s")]
            return max(ns) if ns else -1
        except (OSError, ValueError):
            return -1

    def _maybe_restart(t_abs):
        # the owning epoch won't produce this segment soon: relaunch the encoder right at the source
        # segment containing the target instead of making the receiver wait out the encode
        with st["lock"]:
            ep = st["epochs"][-1]
            proc = st.get("proc")
            alive = proc is not None and proc.poll() is None
            j = int((t_abs - ep["base"]) // seg_dur)
            if alive and 0 <= j <= _frontier(ep) + 12:
                return
            if time.monotonic() - st["restarted"] < 10:    # a fresh epoch needs a few seconds to flow
                return
            nd = os.path.join(root, f"e{int(t_abs)}")
            os.makedirs(nd, exist_ok=True)
            tc = _start_transcode_h264(source_url, hdr_map, nd, begin=t_abs)
            if tc:
                try:
                    if alive:
                        proc.terminate()
                except Exception:
                    pass
                st["proc"] = tc[0]
                st["epochs"].append({"base": tc[1], "dir": nd})
                st["restarted"] = time.monotonic()
                log(f"transcode: {int(t_abs)}s is outside the encode frontier -> "
                    f"restarting the encoder there (epoch base {tc[1]:.1f}s)")

    def _mpd():
        return (f'<?xml version="1.0" encoding="utf-8"?>\n'
                f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"'
                f' profiles="urn:mpeg:dash:profile:isoff-live:2011" type="static"'
                f' mediaPresentationDuration="PT{duration:.3f}S" minBufferTime="PT{seg_dur}S">\n'
                f' <Period id="0" start="PT0S">\n'
                f'  <AdaptationSet id="0" contentType="video" mimeType="video/mp4" segmentAlignment="true">\n'
                f'   <SegmentTemplate timescale="1" duration="{seg_dur}" startNumber="0"'
                f' initialization="init_v.mp4" media="seg_v_$Number%05d$.m4s"/>\n'
                f'   <Representation id="0" codecs="avc1.640028" bandwidth="3000000"/>\n'
                f'  </AdaptationSet>\n'
                f'  <AdaptationSet id="1" contentType="audio" mimeType="audio/mp4" segmentAlignment="true">\n'
                f'   <SegmentTemplate timescale="1" duration="{seg_dur}" startNumber="0"'
                f' initialization="init_a.mp4" media="seg_a_$Number%05d$.m4s"/>\n'
                f'   <Representation id="1" codecs="mp4a.40.2" bandwidth="160000" audioSamplingRate="48000">\n'
                f'    <AudioChannelConfiguration'
                f' schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="2"/>\n'
                f'   </Representation>\n'
                f'  </AdaptationSet>\n'
                f' </Period>\n'
                f'</MPD>\n').encode()

    def _master():
        # Real master: a video rendition + a default audio group, codecs declared so the receiver inits
        # its H.264/AAC decoders up front. avc1.640028 = H.264 High@4.0 (pinned by ffmpeg's -profile/
        # -level); mp4a.40.2 = AAC-LC.
        return ('#EXTM3U\n#EXT-X-VERSION:7\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="au",NAME="audio",DEFAULT=YES,AUTOSELECT=YES,'
                'URI="stream_a.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=3200000,CODECS="avc1.640028,mp4a.40.2",AUDIO="au"\n'
                'stream_v.m3u8\n').encode()

    def _playlist(init, seg_prefix):
        out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{seg_dur + 1}",
               "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0",
               f'#EXT-X-MAP:URI="{init}"']
        for i in range(nseg):
            d = seg_dur if i < nseg - 1 else max(0.1, duration - (nseg - 1) * seg_dur)
            out += [f"#EXTINF:{d:.3f},", f"{seg_prefix}{i:05d}.m4s"]
        out.append("#EXT-X-ENDLIST")
        return ("\n".join(out) + "\n").encode()

    def _read_whole(fpath):
        # a segment counts once its top-level MP4 boxes close exactly at EOF (temp_file makes the rename
        # atomic; the box check also guards against a half-written read)
        try:
            with open(fpath, "rb") as f:
                data = f.read()
        except OSError:
            return None
        i = 0
        while i + 8 <= len(data):
            sz = int.from_bytes(data[i:i + 4], "big")
            if sz < 8 or i + sz > len(data):
                return None
            i += sz
        return data if data and i == len(data) else None

    _dbg = {"pl": False, "seg": False}   # log the first playlist + first segment fetch only

    class _TCHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _cors(self, extra=()):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
        def _send(self, body, ctype):
            self.send_response(200); self.send_header("Content-Type", ctype)
            self._cors([("Content-Length", str(len(body)))]); self.end_headers(); self.wfile.write(body)
        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403); return
            p = self.path.split("?", 1)[0]
            if p.endswith("manifest.mpd"):
                if not _dbg["pl"]:
                    _dbg["pl"] = True
                    log(f"transcode: receiver fetched the manifest ({nseg} segs, {int(duration)}s) "
                        f"client {self.client_address[0]}")
                self._send(_mpd(), "application/dash+xml"); return
            if p.endswith("master.m3u8"):
                self._send(_master(), "application/vnd.apple.mpegurl"); return
            if p.endswith("stream_v.m3u8"):
                self._send(_playlist("init_v.mp4", "seg_v_"), "application/vnd.apple.mpegurl"); return
            if p.endswith("stream_a.m3u8"):
                self._send(_playlist("init_a.mp4", "seg_a_"), "application/vnd.apple.mpegurl"); return
            m_init = re.match(r"/(init_[va]\.mp4)$", p)
            m_seg = re.match(r"/seg_([va])_(\d+)\.m4s$", p)
            data = None
            if m_init:
                fpath = os.path.join(root, m_init.group(1))    # fMP4 init (moov), written before seg 0
                deadline = time.monotonic() + 30
                while data is None and time.monotonic() < deadline:
                    data = _read_whole(fpath)
                    if data is None:
                        time.sleep(0.3)
            elif m_seg:
                kind, num = m_seg.group(1), int(m_seg.group(2))
                if num >= nseg + 2:
                    self.send_error(404); return
                t_abs = num * seg_dur
                deadline = time.monotonic() + 40
                base = 0.0
                while time.monotonic() < deadline:    # long-poll the encoder's output
                    with st["lock"]:
                        ep = st["epochs"][0]
                        for e in reversed(st["epochs"]):   # newest epoch covering this time
                            if t_abs >= e["base"] - 0.5:
                                ep = e
                                break
                    j = max(0, int((t_abs - ep["base"]) // seg_dur))
                    fpath = os.path.join(ep["dir"], f"seg_{kind}_{j:05d}.m4s")
                    # hold a segment until the same index of the other track exists too, so the receiver
                    # gets audio and video for a window together (a track appended much later than the
                    # other desyncs some TVs' MSE); a pair the encoder is long past serves solo
                    other = os.path.join(ep["dir"], f"seg_{'a' if kind == 'v' else 'v'}_{j:05d}.m4s")
                    data = _read_whole(fpath)
                    if data is not None:
                        if os.path.exists(other):
                            base = ep["base"]; break
                        try:
                            if time.time() - os.path.getmtime(fpath) > 6:
                                base = ep["base"]; break
                        except OSError:
                            pass
                        data = None
                    else:
                        _maybe_restart(t_abs)
                    time.sleep(0.25)
                if data is not None and base > 0:
                    data = _retime(data, base, _timescale(kind))
            else:
                self.send_error(404); return
            if data is None:
                log(f"transcode: {p} not ready -> 404")
                self.send_error(404); return
            if not _dbg["seg"]:
                _dbg["seg"] = True
                log(f"transcode: receiver fetched {p} ({len(data)} bytes)")
            self._send(data, "video/mp4")
    return _TCHandler


def _make_dir_server(root, tv=""):
    """CORS-enabled static file server rooted at root (the ffmpeg HLS output dir and the downloaded
    file), reachable only by the cast target + loopback. Serves byte ranges (206), which the receiver
    needs to seek within a local .mp4 (the stdlib handler alone answers every GET with the full body)."""
    class _DirHandler(http.server.SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def __init__(self, *a, **k):
            super().__init__(*a, directory=root, **k)
        def log_message(self, *a):
            pass
        def guess_type(self, path):
            if path.endswith(".m3u8"):
                return "application/vnd.apple.mpegurl"
            if path.endswith(".ts"):
                return "video/mp2t"
            if path.endswith((".m4s", ".mp4")):
                return "video/mp4"
            if path.endswith(".webm"):
                return "video/webm"
            return super().guess_type(path)
        def end_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            super().end_headers()
        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            rng = (self.headers.get("Range") or "").strip()
            m = re.match(r"bytes=(\d*)-(\d*)$", rng)
            fpath = self.translate_path(self.path)
            if m and (m.group(1) or m.group(2)) and os.path.isfile(fpath):
                try:
                    size = os.path.getsize(fpath)
                    start = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2)))
                    end = min(int(m.group(2)), size - 1) if (m.group(1) and m.group(2)) else size - 1
                    if start >= size or start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Type", self.guess_type(fpath))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(end - start + 1))
                    self.end_headers()
                    with open(fpath, "rb") as f:
                        f.seek(start)
                        left = end - start + 1
                        while left > 0:
                            chunk = f.read(min(65536, left))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            super().do_GET()
    return _DirHandler


def run_cast(args):
    """Cast an HLS stream (live or VOD) to the branded receiver. The helper runs an authenticating HLS
    reverse-proxy (make_hls_proxy: injects the sniffed headers/token + CORS, rewrites playlist URLs
    to stay proxied); the receiver's native player handles playback: adaptive sync, gap-jumping,
    fragment/playlist retries and discontinuity handling. Sources that aren't a direct playlist
    (Twitch, etc.) are resolved to their HLS with streamlink first. A finite VOD is cast seekable."""
    global _CAST_RECEIVER_APP
    import pychromecast
    from pychromecast.controllers import BaseController

    if not args.managed:
        kill_previous_proxy()
    _arm_pidfile_cleanup()
    ip = lan_ip(args.tv)
    hdrs = [h for h in os.environ.get("SLC_HEADERS", "").split("\n") if h]
    hdrs += list(args.add_header or [])
    hdr_map = {}
    for h in hdrs:
        if "=" in h:
            k, v = h.split("=", 1)
            hdr_map[k] = v

    source_url = args.media_url or args.url
    if not args.managed:
        _set_cookie_scope(source_url, hdr_map)   # run by hand: the headers were given for this url
    if not source_url:
        log("cast: no source URL to proxy")
        _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)

    # Sites like Twitch/Kick/YouTube aren't a fetchable .m3u8: their stream URL is resolved fresh from
    # the page each time (a sniffed Twitch playlist URL expires quickly). Resolve those with streamlink
    # (Twitch gives its low-latency HLS); a direct .m3u8 is proxied directly. If a listed site can't be
    # resolved, fall back to proxying the given URL.
    _page = args.url or ""
    _low_latency = False
    _win_url, _win_open = "", False   # a window over a recording, opened only by the HLS path below
    _relink = None      # resolves the page again when the source refuses the url being served
    _yt_dir = None      # temp dir + ffmpeg proc, set when a YouTube VOD is remuxed locally
    _yt_ff = None
    _yt_dl = None       # parallel yt-dlp download of the complete file (full-seek hand-off)
    _tc_dur = None      # source duration (s) when transcoding: declare the full timeline for instant seek
    _tc_state = None    # transcode server state (current encoder proc + seek-restart epochs)
    _yt_fname = "full.mp4"   # the downloaded file's name in the serve dir (extension per container)
    _yt_dash = None     # (mpd, upstreams, ua) when YouTube is served as on-demand DASH
    _yt_all = ""        # the manifest with every rendition, for a receiver that changes quality in place
    _yt_ladder = []     # the renditions it lists
    _hls = None         # the renditions of an HLS source (see _hls_ladder), when its master lists several
    _yt_refresh = None  # gets new DASH source URLs when the source refuses the current ones
    if ("youtube.com" in _page) or ("youtu.be" in _page):
        # A YouTube VOD is served as on-demand DASH: the receiver gets the complete timeline at once
        # (total duration + free seek from the first second) and every fragment is range-fetched from
        # the source on demand, so nothing is remuxed or downloaded ahead and the best rendition the
        # TV can decode (4K included) plays as-is. SLC_YT_REMUX=1 forces the H.264 remux path
        # instead; a failed index probe falls back to it on its own. A live YouTube stays on
        # streamlink below (it gives the 1080p HLS ladder).
        _qsel = getattr(args, "quality", "best") or "best"
        _im = re.match(r"itag:(\w+)$", _qsel)
        _qm = re.match(r"(\d+)p", _qsel)
        _maxh = int(_qm.group(1)) if _qm else int(os.environ.get("SLC_YT_MAXH", "2160") or 2160)
        yt = None
        if not os.environ.get("SLC_YT_REMUX"):
            yt = _resolve_youtube(_page, itag=_im.group(1), codecs="any") if _im else None
            if not (yt and yt.get("kind") in ("vod", "live")):
                yt = _resolve_youtube(_page, _maxh, codecs="any")
            if yt and yt.get("kind") == "vod" and float(yt.get("duration") or 0) > 0:
                from concurrent.futures import ThreadPoolExecutor
                _ups = {"/audio.mp4": yt["audio"]}
                _fids = {"/audio.mp4": yt["a"].get("format_id")}
                _main = [_vf for _vf in (yt["v"], yt.get("v_avc")) if _vf]
                _cands = {_rendition_name(_vf): _vf for _vf in (yt.get("ladder") or []) + _main}
                with ThreadPoolExecutor(max_workers=8) as _ex:
                    _arf = _ex.submit(_probe_dash_ranges, yt["audio"], yt["ua"])
                    _found = list(_ex.map(lambda _vf: _probe_dash_ranges(_vf["url"], yt["ua"]), _cands.values()))
                    _ar = _arf.result()
                for (_nm, _vf), _vr in zip(_cands.items(), _found):
                    if _vr:
                        _vf["_ranges"] = _vr
                        _ups[f"/{_nm}.mp4"] = _vf["url"]
                        _fids[f"/{_nm}.mp4"] = _vf.get("format_id")
                _vlist = [_vf for _vf in _main if _vf.get("_ranges")]
                if _vlist and _ar:
                    yt["a"]["_ranges"] = _ar
                    _yt_ladder = [_vf for _vf in _cands.values() if _vf.get("_ranges")]
                    _yt_all = _build_mpd(yt["duration"], _yt_ladder, yt["a"])
                    _yt_dash = (_build_mpd(yt["duration"], _vlist, yt["a"]), _ups, yt["ua"])
                    _yt_refresh = _dash_url_refresher(
                        _page, {k: v for k, v in _fids.items() if v}, _ups)
                    _hs = "+".join(f"{int(_vf.get('height') or 0)}p" for _vf in _vlist)
                    log(f"cast: youtube VOD -> on-demand DASH ({_hs}, full timeline; {len(_yt_ladder)} renditions)")
                else:
                    log("cast: DASH index probe failed; using the local remux instead")
        if _yt_dash is None and (yt is None or yt.get("kind") == "vod"):
            yt = _resolve_youtube(_page, itag=_im.group(1)) if _im else None   # H.264 pair for the remux
            if not (yt and yt.get("kind") == "vod"):
                yt = _resolve_youtube(_page, _maxh)
        if _yt_dash is None and yt and yt.get("kind") == "vod":
            _yt_dir = tempfile.mkdtemp(prefix="slc-yt-")
            _yt_ff = _start_youtube_remux(yt, _yt_dir)
            if _yt_ff:
                log(f"cast: youtube VOD -> yt-dlp + ffmpeg HLS remux ({yt.get('height')}p)")
                # In parallel, download the COMPLETE file with yt-dlp: its chunked fetches run at line
                # rate, while the streamed remux above is throttled by the host to ~playback speed. Once
                # the file lands, the cast is reloaded onto it (a local .mp4 served with byte ranges), so
                # the receiver gets the total duration and free seeking well before the remux would end.
                _ytcmd = _ytdlp_cmd()
                _dlf = yt.get("fmt")
                if _ytcmd and _dlf:
                    try:
                        _dlcmd = _ytcmd + ["-f", _dlf, "--no-playlist",
                                           "--merge-output-format", "mp4",
                                           "-o", os.path.join(_yt_dir, _yt_fname)]
                        _ffb = _ffmpeg_bin()
                        if _ffb:
                            _dlcmd += ["--ffmpeg-location", _ffb]
                        _dllog = open(os.path.join(_yt_dir, "yt-dlp.log"), "w")
                        _yt_dl = subprocess.Popen(_dlcmd + ["--", _page], stdin=subprocess.DEVNULL,
                                                  stdout=_dllog, stderr=subprocess.STDOUT,
                                                  creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
                        _dllog.close()
                        log(f"cast: downloading the full video in parallel "
                            f"({yt.get('height')}p file; free seek once it lands)")
                    except Exception as e:
                        _yt_dl = None
                        log(f"cast: parallel download not started: {type(e).__name__}")
            else:
                shutil.rmtree(_yt_dir, ignore_errors=True)
                _yt_dir = None
                log("cast: ffmpeg not found; falling back to streamlink (360p)")
    if _yt_dash is None and _yt_dir is None and any(
            site in _page for site in ("twitch.tv", "kick.com", "youtube.com", "youtu.be")):
        resolved, _master = _resolve_hls(_page, getattr(args, "quality", None), hdr_map)
        if not resolved:
            # The site answers slowly or not at all now and then; one more ask a moment later
            # usually gets the stream that is there.
            time.sleep(2.0)
            resolved, _master = _resolve_hls(_page, getattr(args, "quality", None), hdr_map)
        if resolved:
            log(f"cast: streamlink resolved {_page.split('//')[-1][:34]} -> HLS (native player)")
            source_url = resolved
            _low_latency = True   # these sources are stable enough to ride closer to the live edge
            _hls = _master_ladder(_master, hdr_map)
            _pick = _ladder_choice(_hls, args.quality or "best") if _hls else []
            if _pick:
                source_url = _pick[0]["url"]
            else:
                _hls = None

            def _relink():
                """Resolves the page again. The renditions get their new urls, and the source's own is
                returned."""
                url, master = _resolve_hls(_page, getattr(args, "quality", None), hdr_map)
                new = {f["name"]: f["url"] for f in ((_master_ladder(master, hdr_map) if _hls else None) or {}).get("rungs", [])}
                for f in (_hls or {}).get("rungs", []):
                    f["url"] = new.get(f["name"], f["url"])
                return url
        else:
            # A broadcast that has ended leaves nothing to resolve. Record that this cast has no live
            # edge behind it, whatever it ends up playing, so nothing offers a way back to one.
            try:
                open(PROXY_NOLIVE_FILE, "w").close()
            except OSError:
                pass
            if getattr(args, "dvr_media", "") and getattr(args, "dvr_start", -1) < 0:
                # The recording of it is right here, so open that from its beginning rather than
                # proxying a page url that serves no media. A named starting point is kept as asked.
                args.dvr_start = 0.0
                log(f"cast: no live stream at {_page[:44]}; opening its recording instead")
            else:
                # The page itself serves no media, so a cast of it can only fail on the television.
                # Report the failure to the popup instead, where it reads as the source being down.
                log(f"cast: could not resolve {_page[:48]} via streamlink; nothing to cast")
                _report_cast_error(503, "unavailable")
                _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)

    # A sniffed HLS master + a resolution picked in the menu -> serve just that variant (no adaptive).
    # Skip this when the control server already resolved the exact media to cast (--src-kind): re-resolving
    # would refetch the source and walk sibling-master guesses again, delaying the cast for no gain.
    _vq = getattr(args, "quality", "best") or "best"
    if _yt_dir is None and args.media_url and re.match(r"\d+p", _vq) and not getattr(args, "src_kind", ""):
        for v in _hls_variants(source_url, hdr_map):
            if v["quality"] == _vq:
                source_url = v["url"]; log(f"cast: sniffed HLS -> variant {_vq}"); break

    # A direct progressive MP4 whose moov sits after mdat never starts on a Cast device (the native
    # player waits forever for the index). Remux it to a growing, immediately-playable HLS (seekable
    # once it ends), reusing the same local-VOD serve path as a YouTube VOD (the elif branch below).
    # Fast-start and fragmented files, and all HLS sources, keep the direct reverse-proxy. The
    # classification is stashed so the else branch below doesn't re-probe (and re-spend) the source URL.
    _src_cls = None
    if _yt_dash is None and _yt_dir is None:
        if getattr(args, "src_kind", ""):
            _src_cls = (args.src_kind, args.src_vod, "mp4", args.src_ll)
        else:
            _src_cls = _classify_source(source_url, hdr_map)
        if (_src_cls[0] == "file" and _src_cls[2] in ("mp4", "m4v", "mov")
                and _mp4_moov_at_end(source_url, hdr_map)):
            _rf = tempfile.mkdtemp(prefix="slc-ff-")
            _ff = _start_file_remux(_file_relay(source_url, hdr_map, _src_cls[2]), {}, _rf)
            if _ff:
                _yt_dir, _yt_ff = _rf, _ff
                log("cast: direct MP4 is not fast-start (moov at end) -> ffmpeg HLS remux")
            else:
                shutil.rmtree(_rf, ignore_errors=True)
                log("cast: MP4 not fast-start but ffmpeg is unavailable; casting as-is (may not start)")
        elif _src_cls[0] == "hls" and not os.environ.get("SLC_ALLOW_AV1"):
            # A Cast target that can't decode the source codec (AV1 on most TVs) fails the LOAD with a
            # decode error, not a proxy/manifest problem. Transcode an AV1 source to H.264 on the fly so
            # it plays; H.264 and unknown codecs keep the direct reverse-proxy (no needless transcode).
            # SLC_ALLOW_AV1=1 opts out for a TV that does decode AV1.
            if _hls_video_codec(source_url, hdr_map) == "av1":
                _rf = tempfile.mkdtemp(prefix="slc-tc-")
                _tc = _start_transcode_h264(source_url, hdr_map, _rf)
                if _tc:
                    _yt_dir, _yt_ff = _rf, _tc[0]
                    _d = _hls_duration(source_url, hdr_map)
                    if _d > 0:
                        _tc_dur = _d      # known duration -> full VOD playlist (instant seek); else event+reload
                    log("cast: source is AV1 (this TV can't decode it) -> transcoding to H.264"
                        + (f" ({int(_d)}s VOD, instant seek)" if _d > 0 else ""))
                else:
                    _tc = None
                    shutil.rmtree(_rf, ignore_errors=True)
                    log("cast: AV1 source but ffmpeg is unavailable; casting as-is (may not play)")

    _ct_load = "application/x-mpegurl"
    if _tc_dur is not None:
        # AV1 transcode with a known duration: serve a static DASH MPD (full timeline up front =
        # instant duration + seek bar) over long-polled segments, audio and video as separate
        # representations so A/V sync holds. Pre-buffer a lead of BOTH before LOAD so playback starts
        # behind the audio frontier (the source interleaves audio late); a far seek relaunches the
        # encoder at the target (epoch subdirs, re-timed while serving).
        _tc_state = {"proc": _yt_ff}
        httpd = ThreadingHTTPServer((ip, args.port),
                                    _make_transcode_server(_yt_dir, _tc_dur, source_url, hdr_map,
                                                           tv=args.tv, state=_tc_state))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _is_vod, _stream_type = True, "BUFFERED"
        _ct_load = "application/dash+xml"
        hls_url = f"http://{ip}:{args.port}/manifest.mpd?vod=1&tc=1"
        _lead = min(8, max(0, int(_tc_dur // 4) - 1))   # audio+video segment index to pre-buffer to
        for _ in range(160):     # up to ~80s for the encoder to build an audio+video lead
            _av = (os.path.exists(os.path.join(_yt_dir, f"seg_v_{_lead:05d}.m4s"))
                   and os.path.exists(os.path.join(_yt_dir, f"seg_a_{_lead:05d}.m4s")))
            if _av or _yt_ff.poll() is not None:
                break
            time.sleep(0.5)
        if not os.path.exists(os.path.join(_yt_dir, "seg_v_00000.m4s")):
            log("cast: transcode produced no output (ffmpeg failed); aborting")
            try:
                _yt_ff.terminate()
            except Exception:
                pass
            shutil.rmtree(_yt_dir, ignore_errors=True)
            httpd.shutdown(); _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
        log(f"transcode DASH at {hls_url} -> cast (VOD, instant seek) to {args.cast_name or args.tv}")
    elif _yt_dash is not None:
        httpd = ThreadingHTTPServer((ip, args.port), _make_dash_server(*_yt_dash, tv=args.tv,
                                                                       refresh=_yt_refresh, mpd_all=_yt_all))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _is_vod, _stream_type = True, "BUFFERED"
        _ct_load = "application/dash+xml"
        # q names the renditions to play, first choice first
        _want = _rendition_choice(_yt_ladder, _qsel, _maxh) or _vlist
        hls_url = f"http://{ip}:{args.port}/manifest.mpd?vod=1&q=" + ",".join(_rendition_name(_vf) for _vf in _want)
        log(f"youtube DASH at {hls_url.split('&q=')[0]} ({_qsel}: {', '.join(_rendition_name(_vf) for _vf in _want[:4])}...) -> cast (VOD, instant full seek) to {args.cast_name or args.tv}")
    elif _yt_dir is not None:
        # Local ffmpeg HLS remux (a YouTube VOD, or a non-fast-start direct file): serve the growing
        # output dir; wait for the first segment before LOAD.
        httpd = ThreadingHTTPServer((ip, args.port), _make_dir_server(_yt_dir, tv=args.tv))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        # Cast the remux as a seekable BUFFERED VOD (?vod=1 tells the receiver to use BUFFERED and
        # drop the live delay). The playlist grows while ffmpeg writes; the cast gains its full seek
        # range from the parallel-download hand-off in the steady loop (or from ffmpeg's own
        # #EXT-X-ENDLIST when the remux finishes first).
        _is_vod, _stream_type = True, "BUFFERED"
        hls_url = f"http://{ip}:{args.port}/index.m3u8?vod=1"
        _ready = False
        for _ in range(60):     # up to ~30s for ffmpeg to lay down the init + first segment
            if os.path.exists(os.path.join(_yt_dir, "index.m3u8")) and \
               any(fn.startswith("seg") for fn in os.listdir(_yt_dir)):
                _ready = True
                break
            if _yt_ff.poll() is not None:     # ffmpeg exited before producing a segment
                break
            time.sleep(0.5)
        if not _ready:
            log("cast: remux produced no output (ffmpeg failed); aborting cast")
            try:
                _yt_ff.terminate()
            except Exception:
                pass
            shutil.rmtree(_yt_dir, ignore_errors=True)
            httpd.shutdown(); _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
        log(f"ffmpeg HLS remux at {hls_url} -> cast (VOD/seekable) to {args.cast_name or args.tv}")
    else:
        # Classify the source once: a direct media file (mp4/webm) is served with byte-range seeking; an
        # HLS playlist keeps the reverse-proxy path. A finite VOD (a file, or an HLS with #EXT-X-ENDLIST)
        # is cast as a seekable BUFFERED stream; a live source stays LIVE. ?vod=1 / ?ll=1 carry that to
        # the receiver (ll=1 also rides closer to the live edge). The proxy ignores the query.
        # The control server passes its own classification (--src-kind) for a sniffed HLS source, so reuse
        # it instead of refetching the source to re-probe (faster start; and it doesn't spend a single-use
        # token). Fall back to probing here for the single-URL path that carried no classification.
        if _src_cls is not None:
            _kind, _is_vod, _container, _ll = _src_cls
        elif getattr(args, "src_kind", ""):
            _kind, _is_vod, _container, _ll = args.src_kind, args.src_vod, "mp4", args.src_ll
        else:
            _kind, _is_vod, _container, _ll = _classify_source(source_url, hdr_map)
        if _ll and not _is_vod:
            _low_latency = True   # LL-HLS live: ride near the edge with a shallow buffer so it can start
        # A live stream asked to open behind its edge is replayed from there, when its own segments are
        # numbered and the numbers still answer. Settled here, before the cast url is built and before
        # anything is loaded, so a source that cannot do it simply casts its live edge as it always has
        # and nothing downstream is left describing a replay that is not happening.
        _replay_anchor = None
        _back = getattr(args, "dvr_back", 0) or 0
        if (_back > 0 or (getattr(args, "dvr_window", 0) or 0) > 0) and _kind == "hls" and not _is_vod:
            _pl = _fetch_playlist(source_url, hdr_map)
            if _pl:
                # Anchored at least a minute back even when the cast opens at the edge: the anchor
                # has to be a segment the source answers for behind the edge.
                _replay_anchor = _dvr_anchor(_pl, source_url, max(_back, 60.0),
                                             lambda u: _seg_answers(u, hdr_map))
            if _replay_anchor:
                _is_vod = True     # it offers a window to move through, not only an edge
                # The window the source itself publishes, which is what the page can move through and
                # therefore all this should offer. Given by the page when it knows; otherwise half a
                # day, which is the order these broadcasts keep.
                _win = getattr(args, "dvr_window", 0.0) or 43200.0
                _REPLAY.update(window=_win, live=_replay_anchor["live"], at=0.0, text="")
                _span = max(1, int(round(_win / _replay_anchor["dur"])))
                _first = max(1, _replay_anchor["live"] - _span + 1)
                if _back > 60:
                    # Where in that window the viewer asked to be.
                    args.start_at = max(0.0, (_replay_anchor["seq"] - _first) * _replay_anchor["dur"])
                    log(f"cast: window {_win / 3600:.1f}h, opening {_back / 3600:.1f}h behind its edge")
                    _got = int((_replay_anchor["live"] - _replay_anchor["seq"]) * _replay_anchor["dur"])
                    log(f"cast: replaying this live stream from {_got}s behind its edge, segment "
                        f"{_replay_anchor['seq']}"
                        + (f" ({int(_back)}s was asked for; it keeps no more)"
                           if _replay_anchor["seq"] > _replay_anchor["want"] else ""))
                else:
                    # A page at the edge opens the window at its edge, where a live load starts.
                    args.start_at = -1.0
                    log(f"cast: window {_win / 3600:.1f}h, opening at its edge")
            else:
                log("cast: this live source cannot be replayed from behind its edge; casting the edge")
        if _kind == "hls" and not _hls and getattr(args, "src_ladder", ""):
            try:
                _hls = json.loads(args.src_ladder)
                _pick = _ladder_choice(_hls, args.quality or "best")[0]
                if not _is_vod and _pick["url"] != source_url:
                    # A live variant can want parameters its master leaves out, so the renditions
                    # stand only if the one to open on answers with a listing.
                    if "#EXTM3U" not in (_fetch_playlist(_pick["url"], hdr_map, timeout=4) or ""):
                        log(f"cast: the source does not serve {_pick['name']} from its master; casting the page's own")
                        _hls = None
            except (ValueError, TypeError, KeyError, IndexError):
                _hls = None
        try:
            _fbs = json.loads(args.fallback_media) if args.fallback_media else []
        except Exception:
            _fbs = []
        try:
            _dvrs = json.loads(args.dvr_media) if args.dvr_media else []
        except Exception:
            _dvrs = []
        # A Kick broadcast keeps a recording that grows while it runs. Served open, it is one window
        # from the start of the broadcast to the recording's edge, which trails the live edge by up to
        # half a minute, and the points asked for are seeks within it rather than loads. A cast asked
        # to open at a point starts in the window; a cast of the edge keeps the low-latency live and
        # moves into the window the first time a point is asked for.
        _win_url, _win_open = "", False
        # Unless the cast was asked to let other devices on the network control it, the receiver
        # takes media commands from this sender alone; the load's url says so.
        _guard_q = "" if getattr(args, "others", False) else "&guard=1"
        if "kick.com" in _page and _kind == "hls" and not _is_vod and not _replay_anchor:
            _qsel = "" if args.quality == "best" else (args.quality or "")
            _rec = ""
            if _dvrs:
                _rec = _recording_among(_dvrs, lambda u: _fetch_playlist(u, hdr_map), _qsel) or ""
            if not _rec:
                _rec = _kick_recording(_page, _qsel)
            if _rec:
                # The window is stitched to the live edge: the recording as it stands when the cast
                # starts, then every live segment from there on, kept by the proxy for as long as
                # the cast runs, so the edge keeps the low-latency live and everything behind it can
                # be moved through. SLC_KICK_STITCH=0 serves the recording alone, whose edge trails
                # the live one by up to half a minute.
                _stitch = os.environ.get("SLC_KICK_STITCH", "1") != "0"
                _REPLAY.update(rec=_rec, rec_text="", rec_at=0.0, rec_dur=0.0, stitch=_stitch,
                               base=None, tail=None, tail_seq=-1)
                _win_url = f"http://{ip}:{args.port}/window.m3u8?rp=1" + ("&ll=1&ts=1" if _stitch else "") + _guard_q
                _win_open = True
                _is_vod = True
                if getattr(args, "dvr_start", -1) >= 0:
                    args.start_at = max(0.0, float(args.dvr_start))
                    args.dvr_start = -1.0
                    log(f"cast: opening the window over the recording at t={int(args.start_at)}s")
                else:
                    args.start_at = -1.0
                    log("cast: opening the window over the recording at its live edge"
                        if _stitch else "cast: opening the window over the recording at the recording's edge")
        httpd = ThreadingHTTPServer((ip, args.port),
                                    make_hls_proxy(source_url, hdr_map, tv=args.tv, media_kind=_kind,
                                                   dvr_anchor=_replay_anchor,
                                                   quality="" if args.quality == "best" else args.quality,
                                                   fallbacks=_fbs, dvr_urls=_dvrs, relink=_relink,
                                                   ladder=_hls))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        # A replayed window is loaded as live: the player keeps refetching it, and the cast framework
        # holds a moving seekable range for it and draws its live bar from that.
        _stream_type = "LIVE" if (_replay_anchor or _win_open or not _is_vod) else "BUFFERED"
        # A cast with its own timeline can be moved through, whether that timeline comes from a
        # finished video or from a live stream being replayed from behind its edge. The popup offers
        # the points to move to; this is how it learns there are any.
        if _is_vod:
            # Which timeline it is, not only that there is one. A recorded video shares its clock with
            # the page's own player, so a point on one is a point on the other. A live stream being
            # replayed starts its at the anchor, which is its own count: the page's position names a
            # moment that does not exist there.
            try:
                with open(PROXY_SEEK_FILE, "w", encoding="utf-8") as _sf:
                    _sf.write("replay" if (_replay_anchor or _win_open) else "vod")
            except OSError:
                pass
        _marks = []
        if _low_latency and _kind != "file" and not _replay_anchor and (not _win_open or _REPLAY["stitch"]):
            _marks.append("ll=1")
        if _replay_anchor or _win_open:
            _marks.append("rp=1")    # a replayed window: live and a whole window deep, moved by distance
        elif _is_vod:
            _marks.append("vod=1")
        if _win_open and _REPLAY["stitch"]:
            _marks.append("ts=1")    # its segments are MPEG-TS, so the receiver need not read one to tell
        if _guard_q:
            _marks.append("guard=1") # the receiver takes media commands from this sender alone
        _path = ("/window.m3u8" if _win_open
                 else (f"/live.{_container}" if _kind in ("file", "dash") else "/live.m3u8"))
        if _hls and _path == "/live.m3u8":
            _want = _ladder_choice(_hls, args.quality or "best")
            _marks.append("q=" + ",".join(f["name"] for f in _want))   # the ones to play, first choice first
            log(f"cast: {len(_hls['rungs'])} renditions, opening on {_want[0]['name']}")
        else:
            _hls = None
        hls_url = f"http://{ip}:{args.port}{_path}" + ("?" + "&".join(_marks) if _marks else "")
        log(f"{_kind} proxy at {hls_url} -> cast ({'VOD/seekable' if _is_vod else 'live'}) to {args.cast_name or args.tv}")

    if not _tcp_open(args.tv, args.cast_port):
        log(f"cast: {args.tv}:{args.cast_port} not reachable. Is the TV on (not in standby)?")
        if httpd:
            httpd.shutdown()
        _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
    try:
        cc = _cast_connect(args.tv, args.cast_port, args.cast_uuid, args.cast_model, args.cast_name)
    except Exception as e:
        log(f"cast connect failed: {type(e).__name__}: {str(e)[:80]}")
        if httpd:
            httpd.shutdown()
        _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
    if not getattr(args, "no_awake", False):
        _held = _keep_awake(f"Casting to {args.cast_name or args.tv}")
        log(f"cast: keeping the computer awake ({_held})" if _held
            else "cast: could not ask the system to stay awake; it may sleep during the cast")

    class _SlcChannel(BaseController):
        """Private receiver channel: sends play/stop, receives {type:'status'} pushes."""
        def __init__(self):
            super().__init__("urn:x-cast:slc")
            self.last = {}
            self.last_at = 0.0
            self.picked = None       # (request number, rendition) of its last answer to a quality request

        def receive_message(self, _message, data):
            if isinstance(data, dict) and data.get("type") == "status":
                self.last = data
                self.last_at = time.time()
                return True
            if isinstance(data, dict) and data.get("type") == "quality":
                self.picked = (data.get("n"), str(data.get("id") or ""))
                return True
            if isinstance(data, dict) and data.get("type") == "tjump":
                # receiver-detected backward playhead jump (its media element watches itself at
                # ~250ms, so this catches what the 2s status samples slide past)
                log(f"cast: playhead jumped back {data.get('from')}s -> {data.get('to')}s")
                return True
            return False

    slc = _SlcChannel()
    try:
        cc.register_handler(slc)
    except AttributeError:
        cc.socket_client.register_handler(slc)

    def _quit():
        # A cast stopped so that another process carries it on leaves the receiver open for it.
        try:
            with open(PROXY_KEEP_FILE, encoding="utf-8") as f:
                carried_on = f.read().strip() == str(os.getpid())
        except OSError:
            carried_on = False
        try:
            if getattr(cc, "app_id", None) == _CAST_RECEIVER_APP and not carried_on:
                try:
                    slc.send_message({"type": "stop"})
                except Exception:
                    pass
                cc.quit_app()
        except Exception:
            pass
        try:
            cc.disconnect()
        except Exception:
            pass
    atexit.register(_quit)

    # Fetch the stream's OWN title (streamlink metadata) in the background while the receiver app
    # launches below, so it reaches the LOAD with no added latency. Falls back to the sender's tab
    # title when streamlink has no title for the source (e.g. a raw HLS URL).
    _stitle = {"t": ""}
    _title_src = args.url or source_url
    _title_thr = None
    if _title_src:
        _title_thr = threading.Thread(
            target=lambda: _stitle.__setitem__("t", fetch_stream_title(_title_src) or ""), daemon=True)
        _title_thr.start()

    # launch the branded receiver and wait for it to come to the foreground
    def _launch_refused():
        """The reason the device gave for refusing the launch it was last asked for, or ''."""
        try:
            lf = cc.socket_client.receiver_controller.launch_failure
            return str(getattr(lf, "reason", "") or "") if lf else ""
        except Exception:
            return ""

    def _launch(app):
        if getattr(cc, "app_id", None) != app:
            try:
                cc.start_app(app)
            except Exception as e:
                # a slow cold launch can outlast the ~10s start_app timeout; the app is still coming up,
                # so wait for it below
                log(f"cast: start_app slow ({type(e).__name__}); waiting for the receiver to foreground")
        for _ in range(40):
            if getattr(cc, "app_id", None) == app or _launch_refused():
                break
            time.sleep(0.5)
        return getattr(cc, "app_id", None) == app

    # A receiver left open by the cast this one carries on keeps its screen: sw=1 has the load go
    # without the loading logo.
    _carry_on = getattr(args, "carry_on", False) and getattr(cc, "app_id", None) == _CAST_RECEIVER_APP
    if not _launch(_CAST_RECEIVER_APP) and _CAST_RECEIVER_APP != _CAST_DEFAULT_APP:
        # The device did not bring the receiver up: it refused the launch, for whatever reason, or
        # it never answered. The cast goes on with the default receiver, and a marker file tells
        # the control server so the popup can say it.
        log(f"cast: the device did not launch {_CAST_RECEIVER_APP} ({_launch_refused() or 'no answer'}); playing on the default receiver")
        _CAST_RECEIVER_APP = _CAST_DEFAULT_APP
        if _launch(_CAST_RECEIVER_APP):
            try:
                open(PROXY_PLAINRX_FILE, "w").close()
            except OSError:
                pass
            # The marker lasts as long as this cast, so a later Stop never quits a default
            # receiver that another sender opened. At exit it is removed before _quit runs,
            # which goes by the app id, not the marker.
            atexit.register(_safe_unlink, PROXY_PLAINRX_FILE)
    if getattr(cc, "app_id", None) != _CAST_RECEIVER_APP:
        log("cast: receiver app did not launch")
        httpd.shutdown(); _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)

    # title for the receiver's native UI: the stream's own title (fetched above) if streamlink found
    # one, else the sender's tab title, else a generic label (never the raw CDN host)
    if _title_thr:
        _title_thr.join(timeout=4)   # usually already finished (it overlapped the app launch above)
    _title = _stitle["t"] or (getattr(args, "title", "") or "").strip() or "En vivo"
    # Standard CAF media LOAD -> the receiver's native player (Shaka) plays the proxied HLS, so the
    # native UI + TV-remote/phone controls + BACK/exit all work. The receiver's shakaConfig keeps
    # playback tolerant of segment gaps and stalls (retries / stall-skip / gap-jump / deep buffer).
    # A cast asked to start inside the recording opens there instead of on the live edge. Opening the
    # edge first suits a cast that is live and gets rewound later; once the broadcast is over there is
    # no edge to open, so that first load fails and the recording is never reached.
    _dvr_base = f"http://{ip}:{args.port}/dvr.m3u8?vod=1" if (httpd and getattr(args, "dvr_media", "")) else ""
    _start_in_dvr = getattr(args, "dvr_start", -1) >= 0 and bool(_dvr_base)
    _first = ((_dvr_base, "application/x-mpegurl", "BUFFERED") if _start_in_dvr
              else (hls_url, _ct_load, _stream_type))
    # A source carrying its own full timeline opens where the viewer's page was sitting: the LOAD
    # names the offset and the receiver starts there. A replayed window counts from its oldest
    # segment, so it takes an offset too; a plain live edge has no earlier point to open at.
    _sa = getattr(args, "start_at", -1)
    if _carry_on:
        _first = (_first[0] + ("&" if "?" in _first[0] else "?") + "sw=1",) + _first[1:]
    _open_at = (max(0.0, args.dvr_start) if _start_in_dvr
                else (max(0.0, _sa) if _sa >= 0 and (_first[2] == "BUFFERED" or _REPLAY["anchor"] or _win_open)
                      else None))
    if _start_in_dvr:
        log(f"cast: opening the recording at t={int(args.dvr_start)}s (not the live edge)")
    elif _open_at is not None:
        log(f"cast: opening at t={int(_open_at)}s")
    mc = cc.media_controller

    def _plain_state():
        """The media status of the default receiver as this loop's state names: playing, buffering,
        paused or idle, or None while there is no status."""
        try:
            mc.update_status()
            time.sleep(0.3)
            ps = str(getattr(mc.status, "player_state", "") or "").lower()
        except Exception:
            return None
        return ps if ps in ("playing", "buffering", "paused", "idle") else None

    def _media_channel_up(timeout=20.0):
        """Wait for the receiver in the foreground to announce its media channel. The library sends
        a load through that channel, and when the device has not listed it yet the library launches
        the default media receiver in our receiver's place instead, which ends the cast at once. A
        device that is slow to bring the receiver up lists the app before its channels."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                up = mc.is_active
                if up() if callable(up) else up:
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        return False

    if not _media_channel_up():
        log("cast: the receiver is up but has not announced its media channel; sending the load anyway")
    # Every load carries the same card, when the cast was asked to show one: what the receiver
    # and the cast controls on the other devices of the network display for it.
    _card = _cast_card(_page or source_url, _title, getattr(args, "thumb", "")) if getattr(args, "meta", False) else None
    if _card:
        log(f"cast: card: {_card.get('title', '')[:60]!r}" + (f" / {_card['subtitle'][:40]}" if _card.get("subtitle") else "")
            + (" with image" if _card.get("images") else ""))

    # Every device on the network can read from the session whatever a load tells the TV about the
    # cast. So without the card, a load names the cast after the add-on alone and leaves the stream's
    # title out. Unless the cast lets other devices control it, every load's url tells the receiver to
    # take media commands from this sender alone, whichever source the load opens.
    _guard_load = not getattr(args, "others", False)

    def _play(url, ct, **kw):
        if _card:
            kw.setdefault("metadata", _card)
            kw["title"] = _card["title"]      # the card's title names the broadcast; the author is its subtitle
        else:
            kw["title"] = "Streaming LAN Cast"
        if _guard_load and "guard=1" not in url:
            url += ("&" if "?" in url else "?") + "guard=1"
        mc.play_media(url, ct, **kw)
    _open_kw = {"current_time": _open_at} if _open_at is not None else {}
    try:
        _play(_first[0], _first[1], title=_title, stream_type=_first[2], **_open_kw)
        try:
            mc.block_until_active(timeout=10)
        except Exception:
            pass
        log("cast: LOAD sent (native Shaka player, tolerant config)")
    except Exception as e:
        log(f"cast: LOAD failed: {type(e).__name__}: {str(e)[:80]}")

    # ---- steady state, DLNA-simple: the receiver self-heals (reconnect loop); we only tear down
    # when the user leaves (app change / stop) or the control connection is truly gone. ----
    POLL = 1.5
    played = False
    # A YouTube remux plays with a live-style window while ffmpeg is still writing; once ffmpeg
    # finishes, index.m3u8 gains #EXT-X-ENDLIST and becomes a finite, fully seekable VOD. Track
    # whether that hand-off still needs to reach the receiver (True = nothing to do: not a remux,
    # or the remux already finished before the LOAD so the first LOAD saw the finite playlist).
    _yt_vod_reloaded = (_yt_ff is None) or (_yt_ff.poll() is not None)
    _yt_switch_at = 0.0        # when the cast was reloaded onto the downloaded file (0 = not switched)
    _yt_pos_at_switch = 0.0
    _yt_file_failed = False    # the switched file didn't play on this TV -> stay on the HLS remux
    lost_at = 0.0                  # when the control connection to the TV dropped, 0 while it holds
    lost_log_at = 0.0
    relaunches = 0                 # receiver relaunches after the TV's cast runtime came back without it
    RECONNECT_FOR = 90             # how long to wait for a dropped control connection: the library
                                   # reconnects on its own every few seconds, and a TV whose cast
                                   # runtime restarts takes up to a minute to answer again
    MAX_RELAUNCHES = 2
    ended_idle_since = 0.0         # since when the receiver has had nothing to play after the broadcast ended
    vod_idle_since = 0.0           # since when the receiver has sat idle after what it played was over
    tele = 0                       # telemetry heartbeat (log latency/buffer every ~10s)
    last_stalls = 0
    stall_times = []               # when the receiver reported each stall
    link_told = False              # the control server has been told the TV takes less than this quality needs
    last_err = None
    load_attempts = 1              # the initial play_media above is attempt 1
    last_load_at = time.monotonic()
    last_progress_at = last_load_at   # when the receiver's buffer last grew under the current LOAD
    deepest_buf = -1.0                # deepest buffer it has reported under the current LOAD
    gave_up = False
    mid_reloads = 0                # mid-play recoveries used (see the watchdog in the loop)
    MAX_MID_RELOADS = 3
    playing_since = 0.0            # start of the current uninterrupted playing stretch
    err_changed_at = 0.0           # when the receiver's error report last changed
    seen_t = (0.0, "")             # last playhead the receiver reported under a playing load, and its source
    seen_bk = 0.0                  # how far behind its live edge that playhead was, for a replayed window
    # Rewind support: the switch between the live edge and the recording is one player LOAD inside
    # this running cast. sw=1 tells the receiver to keep the screen as is instead of showing the
    # loading logo, so the swap reads as a brief gap, not a restart.
    _sw_sep = "&" if "?" in hls_url else "?"
    hls_url_sw = hls_url + _sw_sep + "sw=1"
    dvr_url_sw = (_dvr_base + "&sw=1") if _dvr_base else ""
    cur_src = "win" if _win_open else ("dvr" if _start_in_dvr else "live")   # which source the receiver is on
    _win_sw = (_win_url + "&sw=1") if _win_url else ""

    def _reload_target():
        """What to load to carry on with the source the cast is on, and where: the recording, the
        window or the live edge, with the position the receiver last reported playing. A cast watching
        the recording is not helped by being dropped at the live edge, hours from where the viewer
        was; a failed recording with no edge to keep falls back to the live edge."""
        nonlocal cur_src
        _on_dvr = cur_src == "dvr" and dvr_url_sw
        _on_win = cur_src == "win" and _win_sw
        _re_url = dvr_url_sw if _on_dvr else (_win_sw if _on_win else hls_url_sw)
        _re_ct = "application/x-mpegurl" if _on_dvr else _ct_load
        _re_type = "BUFFERED" if _on_dvr else ("LIVE" if _on_win else _stream_type)
        pos = 0.0
        if _re_type == "BUFFERED":
            try:
                mc.update_status()
                time.sleep(0.3)
                pos = float(mc.status.current_time or 0)
            except Exception:
                pos = 0.0
        if not pos and (_yt_dash is not None or _is_vod) and seen_t[1] == cur_src:
            # an errored load reports no position of its own; resume the video where the
            # receiver last reported playing it
            pos = seen_t[0]
        if not pos and _on_win and seen_t[1] == "win":
            pos = seen_t[0]       # the window counts from the start of the broadcast, as the position does
        if not pos and _REPLAY["anchor"] and not _on_dvr and seen_bk > 30:
            # a replayed window reopens as far behind its edge as it was playing
            _dur = _REPLAY["anchor"]["dur"]
            _span = max(1, int(round(_REPLAY["window"] / _dur)))
            pos = max(0.0, _span * _dur - seen_bk)
        if not _on_dvr and not _on_win:
            cur_src = "live"       # a failed recording with no edge to keep falls back to one
        _what = ("recording" if _on_dvr else ("window" if (_REPLAY["anchor"] or _on_win)
                 else ("video" if _is_vod else "live edge")))
        return _re_url, _re_ct, _re_type, pos, _what

    def _window_move(t=None, behind=None):
        """Move the window already playing, to t seconds from the start of the broadcast or to a
        distance behind its edge. A receiver from 1.36 on takes the distance and seeks against the
        range it holds, so nothing reloads; an older one gets the window loaded again at the point.
        The span last served converts one into the other; until a listing has been served, a point
        is asked for as a load."""
        _span = float(_REPLAY["rec_dur"] or 0)
        _new = _ver_at_least((slc.last or {}).get("ver"), (1, 36))
        if _new and (behind is not None or _span > 0):
            slc.send_message({"type": "behind", "s": behind if behind is not None else max(0.0, _span - t)})
        else:
            _at = t if t is not None else max(0.0, _span - behind)
            _play(_win_sw, _ct_load, title=_title, stream_type="LIVE", current_time=max(0.0, _at))

    _ladder = _hls["rungs"] if _hls else _yt_ladder     # the renditions the receiver can change between
    _yt_bad = set()            # renditions this device declared and then failed to play
    # The rendition on screen: when it was selected (since), the decoded and dropped frame counts that
    # later readings are compared with (base), the last playhead position (t) and when it was read (at),
    # the last seek (moved) and the times it ran out of buffer (stalls).
    watch = {"since": time.monotonic(), "base": None, "t": 0.0, "at": 0.0, "moved": 0.0, "stalls": []}

    def _open_on(names):
        """Have the next load of this cast open on the first of these renditions the device decodes."""
        nonlocal hls_url, hls_url_sw
        hls_url = re.sub(r"([?&]q=)[^&]*", lambda m: m.group(1) + ",".join(names), hls_url)
        hls_url_sw = hls_url + _sw_sep + "sw=1"

    def _playing_name():
        vq = (slc.last or {}).get("vq")
        return vq if vq and any(_rendition_name(f) == vq for f in _ladder) else ""

    def _drop_failed(why):
        """A rendition the device said it decodes and then refused is left out of this cast."""
        m = re.search(r"[?&]q=([^&]*)", hls_url)
        names = [x for x in (m.group(1).split(",") if m else []) if x]
        name = _playing_name() or watch.get("name") or (names[0] if names else "")
        rest = [x for x in names if x != name]
        # only decoder errors count: a network error says nothing about the rendition
        if _hls and played:
            return             # it did play, so the error is the broadcast's
        if not (_ladder and name and rest and re.search(r"shaka/(102|104|110)\b|code=3\d{3}\b|media=[34]/", why or "")):
            return
        _yt_bad.add(name)
        _open_on(rest)
        log(f"cast: the device does not play {name} after all; going on with {rest[0]}")

    def _watch_rendition():
        """Step down from a rendition the device decodes too slowly, or the network does not carry,
        while the quality is the automatic one. One the viewer picked is left alone."""
        if not _ladder or getattr(args, "hold_quality", False) or cur_src != "live":
            return
        now, cur = time.monotonic(), _playing_name()
        try:
            t = float((slc.last or {}).get("t") or 0)
        except (TypeError, ValueError):
            return
        if watch["at"] and abs((t - watch["t"]) - (now - watch["at"])) > 6:
            watch["moved"] = now             # a seek: the wait after it is not the rendition's
        watch.update(t=t, at=now)
        if not cur:
            return
        if cur != watch.get("name"):
            watch.update(name=cur, since=now, base=None, stalls=[])
        ps = re.search(r"@(\d+)k est=(\d+)k dec=(\d+) drop=(\d+)", str((slc.last or {}).get("ps") or ""))
        if not ps or st != "playing" or now - max(watch["since"], watch["moved"], last_load_at) < 15:
            watch["base"] = None
            return
        _rate, est, dec, drop = (int(x) for x in ps.groups())
        if not watch["base"] or dec < watch["base"][1] or drop < watch["base"][2]:
            watch["base"] = (now, dec, drop)
        shown = dec - watch["base"][1]
        lost = drop - watch["base"][2]
        slow = shown > 300 and lost > 0.2 * shown
        # an HLS source can run late by itself, so its stalls do not count here; for the network, only
        # the measured link to the TV steps it down
        starved = not _hls and sum(1 for x in watch["stalls"] if now - x < 90) >= 2
        if now - watch["base"][0] > 30:
            watch["base"] = (now, dec, drop)
        if not (slow or starved):
            return
        have = next(f for f in _ladder if _rendition_name(f) == cur)
        size = (have.get("height") or 0, have.get("fps") or 0)
        lower = [f for f in _rendition_choice(_ladder, "best", size[0])
                 if (f.get("height") or 0, f.get("fps") or 0) < size and _rendition_name(f) not in _yt_bad]
        if starved:
            # only bitrates well under what the network has been measured to carry
            lower = [f for f in lower if (f.get("tbr") or 0) < 0.7 * est] or lower[-1:]
        if not lower:
            return
        log(f"cast: {cur} is too much for " + (f"the network (about {est // 1000} Mb/s)" if starved
            else f"the device ({lost} of {shown} frames dropped)") + "; stepping down")
        watch["stalls"] = []
        _switch_quality(f"{lower[0].get('height')}p{lower[0].get('fps') or ''}", secrets.token_hex(4), lower)

    def _switch_quality(val, n, among=None):
        """Ask the receiver to go on with another rendition of the video it is playing. True once it
        has selected one; False when this source or this receiver cannot, or it does not answer."""
        if not _ladder or cur_src != "live" or not _ver_at_least((slc.last or {}).get("ver"), (1, 61)):
            return False
        want = [f for f in among or (_ladder_choice(_hls, val) if _hls else _rendition_choice(
                    _yt_ladder, val, int(os.environ.get("SLC_YT_MAXH", "2160") or 2160)))
                if _rendition_name(f) not in _yt_bad]
        if not want:
            log(f"cast: quality {val} is not among the renditions on offer")
            return False
        names = [_rendition_name(f) for f in want]
        slc.picked = None
        try:
            slc.send_message({"type": "quality", "ids": names, "n": n})
        except Exception as e:
            log(f"cast: quality request failed: {type(e).__name__}: {str(e)[:60]}")
            return False
        end = time.monotonic() + 3
        while time.monotonic() < end and not (slc.picked and slc.picked[0] == n):
            time.sleep(0.05)
        got = slc.picked[1] if slc.picked and slc.picked[0] == n else ""
        if not got:
            log(f"cast: the receiver did not take quality {val} ({','.join(names)})")
            return False
        _open_on(names)            # a later reload of this cast opens on the same rendition
        watch.update(since=time.monotonic(), base=None)
        log(f"cast: quality {val} -> {got}, without reloading")
        return True

    def _position():
        """Where the video is playing, in seconds, or -1 for a source that has no timeline of its own."""
        if _stream_type != "BUFFERED" or cur_src != "live":
            return -1.0
        t = seen_t[0] if seen_t[1] == cur_src else 0.0
        if t and (slc.last or {}).get("state") == "playing":
            t += min(5.0, max(0.0, time.time() - slc.last_at))
        return round(t, 1) if t else -1.0

    commanded = [0.0]              # when the popup last played or paused, by the monotonic clock

    def _in_window():
        """Whether the cast is playing a window kept behind a live edge."""
        return bool(cur_src == "win" or (cur_src == "live" and _stream_type == "LIVE"
                                         and (_REPLAY["anchor"] or _win_open)))

    def _live_range():
        """The receiver's live range as (start, end), or None. Moving by distance from its end takes
        a receiver from 1.36 on."""
        lr = (slc.last or {}).get("lsr")
        if isinstance(lr, list) and len(lr) >= 2 and _ver_at_least(slc.last.get("ver"), (1, 36)):
            return float(lr[0]), float(lr[1])
        return None

    tv_sound, chosen_sound = _RenderVolume(), _ChosenSound(args.tv)

    def _fixed_volume():
        """Whether the device refuses volume changes over Cast. Several TVs do, and take them as DLNA
        renderers."""
        return str(getattr(getattr(cc, "status", None), "volume_control_type", "")).lower() == "fixed"

    def _player_do(cmd, value):
        if cmd == "pause":
            mc.pause(timeout=4)
            commanded[0] = time.monotonic()
        elif cmd == "play":
            at, edge = _player_now(), _live_range()
            mc.play(timeout=4)
            commanded[0] = time.monotonic()
            # a broadcast with no window behind it resumes at its edge
            if edge and at["live"] and not _in_window() and (at["lag"] or 0) > 4:
                slc.send_message({"type": "behind", "s": 0})
        elif cmd == "behind" and (_in_window() or (value == 0 and cur_src == "live" and _stream_type == "LIVE")):
            slc.send_message({"type": "behind", "s": value})     # 0 is the edge, which every broadcast has
        elif cmd == "seek" and (cur_src == "dvr" or _stream_type == "BUFFERED"):
            # without a resumeState the receiver stays paused or playing, as it was
            mc.send_message({"type": "SEEK", "mediaSessionId": mc.status.media_session_id, "currentTime": value},
                            inc_session_id=True)
        elif cmd in ("volume", "mute", "unmute") and (chosen_sound.now() or _fixed_volume()):
            (chosen_sound.now() or tv_sound).do(cmd, value)
        elif cmd == "volume":
            cc.set_volume(min(100.0, value) / 100, timeout=4)
        elif cmd in ("mute", "unmute"):
            cc.set_volume_muted(cmd == "mute", timeout=4)

    def _player_now():
        """What the popup's player controls show. The receiver's own report is up to two seconds
        old, so right after a play or a pause the state comes from the media status."""
        own = slc.last if _CAST_RECEIVER_APP != _CAST_DEFAULT_APP else None
        told = str(getattr(mc.status, "player_state", "") or "").lower()
        if own:
            st, t = own.get("state"), own.get("t")
            if t is not None and st == "playing":
                t += min(5.0, max(0.0, time.time() - slc.last_at))
            if time.monotonic() - commanded[0] < 3 and told in ("playing", "paused"):
                st = told
        else:
            st, t = told, getattr(mc.status, "adjusted_current_time", None)
        live = cur_src != "dvr" and _stream_type == "LIVE"
        start, end, seek, lag = 0.0, None, False, None
        if live:
            edge = _live_range()
            if edge and own.get("t") is not None:
                lag = round(max(0.0, edge[1] - float(own["t"])), 1)
            if edge and _in_window():
                start, end, seek = edge[0], edge[1], True
        else:
            dur = getattr(mc.status, "duration", None)
            if dur and 0 < dur < 1e7:
                end, seek = round(float(dur), 1), True
        vol = getattr(cc, "status", None)
        if _fixed_volume():
            own_sound = tv_sound
            if not chosen_sound.now():
                tv_sound.follow(cc.cast_info.host)
        else:
            own_sound = (round(vol.volume_level * 100), bool(vol.volume_muted)) if vol else (None, False)
        return {"state": st if st in ("playing", "paused", "buffering") else "idle",
                "t": None if t is None else round(float(t), 1), "start": start, "end": end, "live": live,
                "lag": lag, "seek": seek, "pause": True, **chosen_sound.report(own_sound)}
    _safe_unlink(PROXY_CTL_FILE)   # a stale switch request from an earlier cast must not fire here
    _ctl_seen = 0.0
    MAX_LOAD_ATTEMPTS = 5          # if the receiver reports a load error before playback starts, the
                                   # session just sits idle; re-send the LOAD ourselves up to this many
                                   # times (a source that's slow to start often succeeds on a later try)
    LOAD_RETRY_AFTER = 12          # a LOAD reaches playback anywhere from ~4s to ~25s in, so hold a
                                   # re-send until well past the usual start, else a source that is
                                   # merely slow never gets to finish starting
    LOAD_STUCK_AFTER = 6           # ...and only once the buffer has stopped growing for this long: a
                                   # LOAD still filling its buffer is working, however long it takes
    while True:
        _serve_player(POLL, _player_do, _player_now)
        try:
            connected = bool(cc.socket_client and cc.socket_client.is_connected)
        except Exception:
            connected = True
        if not connected:
            # The library reconnects on its own, every few seconds. The proxy keeps serving
            # meanwhile, so a TV that only lost the control connection plays on, and a TV whose
            # cast runtime restarted is given the time it takes to answer again.
            _now = time.monotonic()
            if lost_at == 0.0:
                lost_at = lost_log_at = _now
                log("cast: control connection to the TV dropped; waiting for it to come back")
            elif _now - lost_at > RECONNECT_FOR:
                log(f"cast: control connection lost for {RECONNECT_FOR}s; shutting down")
                break
            elif _now - lost_log_at > 20:
                lost_log_at = _now
                log(f"cast: still waiting for the TV ({int(_now - lost_at)}s)")
            continue
        _came_back = lost_at != 0.0
        if _came_back:
            log(f"cast: control connection back after {int(time.monotonic() - lost_at)}s")
            lost_at = 0.0
            # The receiver's status follows the reconnect by a moment; judge the app on it.
            for _ in range(10):
                if getattr(cc, "app_id", None) is not None:
                    break
                time.sleep(0.5)
        app = getattr(cc, "app_id", None)
        if app != _CAST_RECEIVER_APP:
            # A TV whose cast runtime restarted comes back on its home screen: launch the
            # receiver again and carry on where the viewer was. A receiver that went away on its
            # own (the viewer left it, or it crashed twice) ends the cast.
            if _came_back and relaunches < MAX_RELAUNCHES and played:
                relaunches += 1
                log(f"cast: the TV came back without the receiver; launching it again ({relaunches}/{MAX_RELAUNCHES})")
                try:
                    cc.start_app(_CAST_RECEIVER_APP)
                except Exception as e:
                    log(f"cast: start_app slow ({type(e).__name__}); waiting for the receiver to foreground")
                for _ in range(40):
                    if getattr(cc, "app_id", None) == _CAST_RECEIVER_APP:
                        break
                    time.sleep(0.5)
                if getattr(cc, "app_id", None) != _CAST_RECEIVER_APP:
                    log("cast: receiver app did not launch again; shutting down")
                    break
                if not _media_channel_up():
                    log("cast: the receiver is up but has not announced its media channel; sending the load anyway")
                _re_url, _re_ct, _re_type, pos, _what = _reload_target()
                log(f"cast: reloading the {_what}" + (f" at t={int(pos)}s" if pos else ""))
                try:
                    if pos:
                        _play(_re_url, _re_ct, title=_title, stream_type=_re_type,
                                      current_time=max(0.0, pos - 2))
                    else:
                        _play(_re_url, _re_ct, title=_title, stream_type=_re_type)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: reload after relaunch failed: {type(e).__name__}: {str(e)[:60]}")
                continue
            log(f"cast: receiver no longer active on the TV (app={app}); shutting down")
            break
        st = slc.last.get("state") if slc.last else None
        # Google's default receiver sends no status of its own on this namespace, so on it the
        # state comes from the standard media status instead.
        if _CAST_RECEIVER_APP == _CAST_DEFAULT_APP:
            st = _plain_state()
        # A broadcast that ended leaves the receiver with nothing more to play; two minutes of that
        # and the cast closes, which takes the session off every device's cast controls.
        if _WIN["ended_at"] and st in (None, "idle", "buffering", "paused"):
            if ended_idle_since == 0.0:
                ended_idle_since = time.monotonic()
            elif time.monotonic() - ended_idle_since > 120:
                log("cast: the broadcast ended and the receiver has nothing left to play; closing the cast")
                break
        else:
            ended_idle_since = 0.0
        if st == "playing" and not played:
            played = True
            log(f"cast: playing (receiver rx={slc.last.get('ver') if slc.last else 'default'})")
        if st == "playing":
            if playing_since == 0.0:
                playing_since = time.monotonic()
            elif mid_reloads and (time.monotonic() - playing_since) > 300:
                mid_reloads = 0        # a long stable stretch earns the recoveries back
        else:
            playing_since = 0.0
        if played and st in ("playing", "buffering", "paused"):
            try:
                _t = float(slc.last.get("t") or 0)
            except (TypeError, ValueError):
                _t = 0.0
            if _t > 0:
                seen_t = (_t, cur_src)
                _lr = slc.last.get("lsr")
                if isinstance(_lr, list) and len(_lr) >= 2:
                    try:
                        seen_bk = max(0.0, float(_lr[1]) - _t)
                    except (TypeError, ValueError):
                        pass
        # Full-seek hand-off: the parallel download landing a complete local .mp4 (served with byte
        # ranges), or the remux finishing (#EXT-X-ENDLIST -> finite HLS), turns the cast into a real
        # VOD. Re-send the LOAD resuming at the current position so the receiver shows the total
        # duration and seeks freely. The receiver telemetry's t is always 0 (shadow-DOM), so the
        # resume position comes from the MEDIA-namespace status instead.
        if not _yt_vod_reloaded and _tc_dur is None:
            _file_ready = (not _yt_file_failed and _yt_dl is not None and _yt_dl.poll() == 0
                           and os.path.exists(os.path.join(_yt_dir, _yt_fname)))
            _hls_done = _yt_ff is not None and _yt_ff.poll() == 0
            if _file_ready or _hls_done:
                _yt_vod_reloaded = True
                pos = 0.0
                try:
                    mc.update_status()
                    time.sleep(0.3)
                    pos = float(mc.status.current_time or 0)
                except Exception:
                    pass
                _nurl = f"http://{ip}:{args.port}/{_yt_fname}?vod=1" if _file_ready else hls_url
                _nct = (("video/webm" if _yt_fname.endswith(".webm") else "video/mp4")
                        if _file_ready else "application/x-mpegurl")
                try:
                    _play(_nurl, _nct, title=_title, stream_type="BUFFERED",
                                  current_time=max(0.0, pos - 1))
                    last_load_at = time.monotonic()
                    log(f"cast: {'full file landed' if _file_ready else 'remux finished'} -> "
                        f"reloading seekable at t={int(pos)}s")
                    if _file_ready:
                        # keep the streaming remux alive until the file confirms below: it is the
                        # fallback if this TV can't decode the downloaded rendition
                        _yt_switch_at = time.monotonic()
                        _yt_pos_at_switch = pos
                except Exception as e:
                    log(f"cast: seekable reload failed: {type(e).__name__}: {str(e)[:60]}")
        # Confirm the file switch: an error after it (e.g. a codec this TV can't decode) falls back
        # to the still-running HLS remux at the same position; a clean stretch confirms the file and
        # stops the throttled stream. Errors in the first seconds are the old pre-switch report still
        # riding the 2s telemetry, so they don't count.
        if _yt_switch_at and not _yt_file_failed:
            _e = slc.last.get("err") if slc.last else None
            _dt = time.monotonic() - _yt_switch_at
            _bad = (_e and _e.startswith("shaka/") and _dt > 4) or (st == "idle" and _dt > 12)
            if _bad:
                _yt_file_failed = True
                _yt_dl = None            # the file path is out; the finite-HLS hand-off can still come
                _yt_vod_reloaded = False
                _yt_switch_at = 0.0
                try:
                    _play(hls_url, "application/x-mpegurl", title=_title,
                                  stream_type="BUFFERED", current_time=max(0.0, _yt_pos_at_switch - 1))
                    last_load_at = time.monotonic()
                    log(f"cast: the downloaded file failed on this TV ({_e or st}); back to the stream remux")
                except Exception as e:
                    log(f"cast: fallback reload failed: {type(e).__name__}: {str(e)[:60]}")
            elif _dt > 25:
                _yt_switch_at = 0.0
                if _yt_ff is not None and _yt_ff.poll() is None:
                    _yt_ff.terminate()   # file confirmed; the throttled stream is superseded
                log("cast: seekable file confirmed")
        # surface the receiver's err/state changes in the log as they happen
        err = slc.last.get("err") if slc.last else None
        if err and err != last_err:
            log(f"cast: receiver err -> {err}")
            last_err = err
            err_changed_at = time.monotonic()
        # Auto-retry a failed initial LOAD: if the receiver reports a load error before playback starts,
        # re-send the LOAD. It hits the same warm proxy for a fresh live playlist, so a source that's
        # slow to start usually catches on a later attempt. Bounded and cooled down so a lingering error
        # (or a genuinely dead source) can't storm.
        #
        # A re-send aborts the LOAD in flight, and the receiver reports that abort as a load error in
        # turn, so retrying on the error alone feeds itself: each attempt restarts buffering from zero
        # and the source never gets a full start out of any of them. Track buffer growth and only
        # re-send a LOAD that has both aged out and stopped making progress.
        if not played:
            buf_now = 0.0
            # buf measures from the playhead to the end of the buffer, so it only reads as a depth
            # while the playhead is inside the buffer. A playhead sitting outside the media reports
            # the distance to it instead, thousands of seconds that never grow, which reads exactly
            # like a load that has stopped.
            if slc.last and slc.last.get("cov"):
                try:
                    buf_now = float(slc.last.get("buf") or 0)
                except (TypeError, ValueError):
                    buf_now = 0.0
            if buf_now > deepest_buf:
                deepest_buf = buf_now
                last_progress_at = time.monotonic()
            # Segments still leaving the proxy are progress whatever the receiver reports, and a
            # recording's are large enough that a few seconds apart is normal.
            if _SEG_SERVED["at"] > last_progress_at:
                last_progress_at = _SEG_SERVED["at"]
        # A load that never reaches playback is a failed start whether or not an error is still being
        # reported: the receiver names the url it is loading in the same field, so the error that
        # started this is gone the moment the next load begins. Waiting for one to still be there
        # leaves the cast that quietly never starts with nothing to arm this at all, and nothing to
        # end it either. The buffer guard above is what separates that from a source merely slow to
        # begin, which keeps filling while it gets there.
        if not played:
            now = time.monotonic()
            if (load_attempts < MAX_LOAD_ATTEMPTS and (now - last_load_at) > LOAD_RETRY_AFTER
                    and (now - last_progress_at) > LOAD_STUCK_AFTER):
                load_attempts += 1
                log(f"cast: load never started ({err or 'nothing reported'}); "
                    f"auto-retry {load_attempts}/{MAX_LOAD_ATTEMPTS}")
                try:
                    # Re-send what this cast opened with. A cast that opened inside a recording, or at
                    # a position, is not the live edge, and a retry aimed there lands somewhere the
                    # viewer never asked for. Nothing has played yet here, so the opening load is
                    # still what the cast is meant to be showing.
                    _drop_failed(err)
                    _play(_first[0] if _start_in_dvr or not _ladder else hls_url, _first[1], title=_title, stream_type=_first[2], **_open_kw)
                    last_load_at = last_progress_at = time.monotonic()
                    deepest_buf = -1.0      # the new LOAD buffers from zero
                except Exception as e:
                    log(f"cast: auto-retry LOAD send failed: {type(e).__name__}: {str(e)[:60]}")
            elif load_attempts >= MAX_LOAD_ATTEMPTS and not gave_up:
                gave_up = True
                log(f"cast: still failing after {MAX_LOAD_ATTEMPTS} loads ({err or 'nothing reported'}); "
                    f"source may be down "
                    f"or too slow to start; re-cast to retry")
                _report_cast_error(504, "no_play")
        # A finished video leaves the receiver idle at its end. The cast closes after three seconds of
        # that, unless a player error or a recent load explains it. Closing takes the receiver off the TV.
        # A broadcast that ended, or that was stopped from another device, leaves it idle too, with that
        # as the idle reason. The cast then closes after ten seconds.
        _over = ""
        if (played and st == "idle" and not (err and err.startswith("shaka/"))
                and time.monotonic() - last_load_at > 15):
            if _stream_type == "BUFFERED":
                _over = "the video played to its end"
            elif cur_src == "live" and not _WIN["ended_at"]:
                _over = {"FINISHED": "the broadcast ended",
                         "CANCELLED": "the playback was stopped"}.get(
                             getattr(mc.status, "idle_reason", None), "")
        if _over:
            if vod_idle_since == 0.0:
                vod_idle_since = time.monotonic()
            elif time.monotonic() - vod_idle_since > (3 if _stream_type == "BUFFERED" else 10):
                log(f"cast: {_over}; closing the cast")
                break
        else:
            vod_idle_since = 0.0
        # A stream that errors out MID-play parks the session idle even though the source usually
        # recovers: a live playlist can advertise a segment its CDN never serves, which kills playback
        # with plenty still buffered, while a fresh LOAD re-anchors past the hole at the live edge (a
        # VOD resumes at its position). Fire only on a fresh fatal error, so a stream that simply
        # finished (idle with a long-stale error report) is left alone; bounded, so one dying over and
        # over ends up reported instead of looping. A reload clears the receiver's error, so one
        # still there eight seconds after a reload is the reload's own, even when it reads the same.
        _refailed = mid_reloads and time.monotonic() - last_load_at > 8
        if (played and st == "idle" and err and err.startswith("shaka/") and _refailed
                and mid_reloads >= MAX_MID_RELOADS and not gave_up):
            gave_up = True
            log(f"cast: still failing after {MAX_MID_RELOADS} reloads ({err.split(' ')[0]})")
            _report_cast_error(504, "no_play")
        if (played and st == "idle" and err and err.startswith("shaka/")
                and (_refailed or (err_changed_at and (time.monotonic() - err_changed_at) < 30))
                and mid_reloads < MAX_MID_RELOADS):
            mid_reloads += 1
            # Recover the source the cast is ON (see _reload_target). Whether the position can be
            # read depends on the load in the player rather than on the source the cast was
            # built from.
            _drop_failed(err)
            _re_url, _re_ct, _re_type, pos, _what = _reload_target()
            log(f"cast: stream errored mid-play ({err.split(' ')[0]}); reloading the {_what} "
                f"({mid_reloads}/{MAX_MID_RELOADS})"
                + (f" at t={int(pos)}s" if pos else ""))
            try:
                if pos:
                    _play(_re_url, _re_ct, title=_title, stream_type=_re_type,
                                  current_time=max(0.0, pos - 2))
                else:
                    _play(_re_url, _re_ct, title=_title, stream_type=_re_type)
                last_load_at = time.monotonic()
            except Exception as e:
                log(f"cast: mid-play reload failed: {type(e).__name__}: {str(e)[:60]}")
            err_changed_at = 0.0       # armed again only by the next error transition
        # A rewind request from the popup, relayed by the control server through the ctl file: swap
        # the LOAD between the live edge and the recording within this same cast.
        try:
            _cmt = os.path.getmtime(PROXY_CTL_FILE)
        except OSError:
            _cmt = 0.0
        if _cmt and _cmt != _ctl_seen:
            _ctl_seen = _cmt
            try:
                with open(PROXY_CTL_FILE, encoding="utf-8") as _cf:
                    _creq = json.load(_cf)
            except Exception:
                _creq = {}
            if _creq.get("go") in ("dvr", "seek") and _win_sw and (cur_src == "win" or _creq.get("go") == "dvr"):
                # A point of the window over the recording: a seek of it once it is playing, and
                # otherwise the load that moves the cast into it.
                try:
                    _t = max(0.0, float(_creq.get("t") or 0))
                except (TypeError, ValueError):
                    _t = 0.0
                try:
                    if cur_src == "win":
                        log(f"cast: moving to t={int(_t)}s within the window")
                        _window_move(t=_t)
                    else:
                        cur_src = "win"
                        try:
                            with open(PROXY_SEEK_FILE, "w", encoding="utf-8") as _sf:
                                _sf.write("replay")
                        except OSError:
                            pass
                        log(f"cast: moving into the window over the recording at t={int(_t)}s")
                        _play(_win_sw, _ct_load, title=_title, stream_type="LIVE", current_time=_t)
                        last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "dvr" and dvr_url_sw:
                try:
                    _t = max(0.0, float(_creq.get("t") or 0))
                except (TypeError, ValueError):
                    _t = 0.0
                cur_src = "dvr"
                log(f"cast: rewinding onto the recording at t={int(_t)}s")
                try:
                    _play(dvr_url_sw, "application/x-mpegurl", title=_title,
                                  stream_type="BUFFERED", current_time=_t)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: rewind load failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "behind" and cur_src == "win" and _win_sw:
                # A distance from the edge of the window over the recording; 0 is its edge.
                try:
                    _bk = max(0.0, float(_creq.get("behind") or 0))
                except (TypeError, ValueError):
                    _bk = 0.0
                log(f"cast: moving to {_bk / 3600:.1f}h behind the window's edge")
                try:
                    _window_move(behind=_bk)
                except Exception as e:
                    log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "behind" and _REPLAY["anchor"]:
                # A point in the window on offer, named by its distance from the edge. The window
                # travels with the broadcast, so the same distance means a later moment each time it
                # is asked for, which is what a viewer watching an hour back expects to stay at.
                try:
                    _bk = max(0.0, float(_creq.get("behind") or 0))
                except (TypeError, ValueError):
                    _bk = 0.0
                log(f"cast: moving to {_bk / 3600:.1f}h behind the edge")
                if _ver_at_least((slc.last or {}).get("ver"), (1, 36)):
                    # The receiver turns the distance into a position against the live range it
                    # holds and seeks the load it is playing, so nothing reloads.
                    try:
                        slc.send_message({"type": "behind", "s": _bk})
                    except Exception as e:
                        log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
                else:
                    # An older receiver gets the window loaded again, opening that far from its edge.
                    _dur = _REPLAY["anchor"]["dur"]
                    _span = max(1, int(round(_REPLAY["window"] / _dur)))
                    _kw = {"current_time": max(0.0, _span * _dur - _bk)} if _bk > 0 else {}
                    try:
                        _play(hls_url_sw, _ct_load, title=_title, stream_type=_stream_type,
                                      **_kw)
                        last_load_at = time.monotonic()
                    except Exception as e:
                        log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "seek":
                try:
                    _t = max(0.0, float(_creq.get("t") or 0))
                except (TypeError, ValueError):
                    _t = 0.0
                _sk_url = dvr_url_sw if (cur_src == "dvr" and dvr_url_sw) else hls_url_sw
                _sk_ct = "application/x-mpegurl" if (cur_src == "dvr" and dvr_url_sw) else _ct_load
                log(f"cast: moving to t={int(_t)}s within this cast")
                try:
                    _play(_sk_url, _sk_ct, title=_title, stream_type="BUFFERED",
                                  current_time=_t)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "quality":
                # An empty value asks for the position alone.
                _val = str(_creq.get("value") or "")
                _done = bool(_val) and _switch_quality(_val, _creq.get("n"))
                if _done and _creq.get("hold"):
                    args.hold_quality = True
                _write_ipc(PROXY_ANS_FILE, {"n": _creq.get("n"), "ok": _done, "t": _position()})
            elif _creq.get("go") == "live":
                if cur_src == "win" and not _win_open:
                    _safe_unlink(PROXY_SEEK_FILE)    # the low-latency live has no window to move through
                cur_src = "live"
                log("cast: back to the live edge")
                try:
                    _play(hls_url_sw, _ct_load, title=_title, stream_type=_stream_type)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: live load failed: {type(e).__name__}: {str(e)[:60]}")
        # A rewound cast that reaches the end of its snapshot has caught up with the broadcast, so
        # carry on at the edge. The watchdog above handles the failing case; this one is a clean finish,
        # meaning idle with no fresh fatal error.
        if (cur_src == "dvr" and st == "idle" and not _start_in_dvr
                and (time.monotonic() - last_load_at) > 15
                and not (err and err.startswith("shaka/") and err_changed_at
                         and (time.monotonic() - err_changed_at) < 30)):
            cur_src = "live"
            log("cast: recording caught up; back to the live edge")
            try:
                _play(hls_url_sw, _ct_load, title=_title, stream_type=_stream_type)
                last_load_at = time.monotonic()
            except Exception as e:
                log(f"cast: live load failed: {type(e).__name__}: {str(e)[:60]}")
        if slc.last:
            stalls = int(slc.last.get("stalls") or 0)
            if stalls > last_stalls:
                log(f"cast: receiver stall (#{stalls}, state {st})")
                last_stalls = stalls
                stall_times.append(time.monotonic())
                if st in ("playing", "buffering") and time.monotonic() - max(watch["since"], watch["moved"], last_load_at) > 15:
                    watch["stalls"].append(time.monotonic())
                del stall_times[:-20]
            # The link to the TV against what the quality needs, from segments the proxy already
            # held in full when the TV asked for them: the source's pace plays no part in those.
            # When the link carries less than the media runs and the receiver keeps stalling, the
            # control server is told once, and it steps the quality down and says so in the popup.
            # A quality the viewer picked is never stepped.
            if not link_told and not getattr(args, "hold_quality", False):
                _now = time.monotonic()
                with _LINK["lock"]:
                    _recent = [s for s in _LINK["samples"] if _now - s[0] < 120]
                if len(_recent) >= 4 and sum(1 for _t in stall_times if _now - _t < 120) >= 3:
                    _ratios = sorted(s[3] / s[2] for s in _recent)        # link pace over media pace
                    if _ratios[len(_ratios) // 2] < 1.05:
                        _mbps = sorted(8 * s[1] / s[2] / 1e6 for s in _recent)[len(_recent) // 2]
                        _need = sorted(8 * s[1] / s[3] / 1e6 for s in _recent)[len(_recent) // 2]
                        link_told = True
                        log(f"cast: the TV takes {_mbps:.1f} Mb/s and this quality needs {_need:.1f}; "
                            f"asking for a lower one")
                        try:
                            with open(PROXY_LINK_FILE, "w", encoding="utf-8") as _lf:
                                json.dump({"mbps": round(_mbps, 1), "need": round(_need, 1),
                                           "ts": time.time(), "pid": os.getpid()}, _lf)
                        except OSError:
                            pass
            _watch_rendition()
            tele += 1
            if tele >= 7:          # ~ every 10s
                tele = 0
                log(f"cast: telemetry rx={slc.last.get('ver')} state={st} buf={slc.last.get('buf')}s "
                    f"t={slc.last.get('t')} cov={slc.last.get('cov')} b0={slc.last.get('b0')} "
                    f"pa={slc.last.get('pa')} rs={slc.last.get('rs')} nl={slc.last.get('nl')} ip={slc.last.get('ip')} want={slc.last.get('want')} lsr={slc.last.get('lsr')} "
                    f"stalls={stalls} err={slc.last.get('err')}"
                    + "".join(f" {k}={slc.last.get(k)}" for k in ("fs", "ae", "keys", "pr", "cmds", "gd", "rej", "sh", "ps", "vq", "ve", "cd")
                              if slc.last.get(k) is not None))

    _quit()
    if httpd:
        httpd.shutdown()
    if _yt_ff:
        try:
            _yt_ff.terminate()
        except Exception:
            pass
    if _tc_state and _tc_state.get("proc") is not None:
        try:
            _tc_state["proc"].terminate()   # the seek-restarted encoder, when one replaced _yt_ff
        except Exception:
            pass
    if _yt_dl:
        try:
            _yt_dl.terminate()
        except Exception:
            pass
    if _yt_dir:
        shutil.rmtree(_yt_dir, ignore_errors=True)
    _safe_unlink(PIDFILE)
    clear_cast_state()
    os._exit(0)

def _delivers(cmd, wait=15):
    """Whether this streamlink command puts out any media. One still silent after wait seconds is
    taken as slow, not as empty."""
    with tempfile.TemporaryFile() as errf:
        try:
            sl = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, creationflags=NO_WINDOW)
        except OSError as e:
            log(f"dlna: streamlink spawn failed: {type(e).__name__}: {str(e)[:80]}")
            return False
        got = []
        t = threading.Thread(target=lambda: got.append(sl.stdout.read(188)), daemon=True)
        t.start()
        t.join(wait)
        ok = not got or bool(got[0])
        sl.kill()
        sl.wait()
        t.join(2)
        sl.stdout.close()
        if not ok:
            errf.seek(0)
            _why = errf.read().decode("utf-8", "replace").strip().splitlines()[-1:]
            log(f"dlna: the source did not open ({_redact_url(' '.join(_why))[-160:]})")
        return ok


def run_proxy(args):
    control_url = _dlna_control_for(args.tv, getattr(args, "dlna_control", ""))
    if not control_url:
        # Nothing to drive: the set is off, on another network, or serves its description somewhere
        # discovery did not find. The cast ends here with an error the popup picks up.
        log(f"dlna: {args.tv} serves no device description discovery can reach; is the TV on and on this network?")
        _report_cast_error(503, "tv_unreachable")
        _safe_unlink(PIDFILE)
        clear_cast_state()
        os._exit(1)
    log(f"TV AVTransport: {control_url}")

    if not args.managed:
        kill_previous_proxy()  # standalone re-run resyncs to live edge (control server does this itself)
    _arm_pidfile_cleanup()
    ip = lan_ip(args.tv)
    local_url = f"http://{ip}:{args.port}/live.ts"
    sl_flags = ["--hls-live-edge", str(args.live_edge),
                "--hls-segment-stream-data",
                "--stream-segment-threads", str(args.threads),
                "--hls-playlist-reload-time", "live-edge",
                "--ringbuffer-size", args.ringbuffer]
    # a sniffed direct media URL (from the extension) takes precedence over resolving the page;
    # prefix the protocol plugin so streamlink uses it regardless of the URL's extension/query.
    target = _proto_target(args.media_url) if args.media_url else args.url
    extra_sl = []
    # replay headers arrive via env (SLC_HEADERS, set by the control server) or --add-header
    # (standalone CLI). Route them through a private 0600 --config file so a Cookie never
    # sits in this process's or streamlink's argv (/proc/<pid>/cmdline is world-readable).
    hdrs = [h for h in os.environ.get("SLC_HEADERS", "").split("\n") if h]
    hdrs += list(args.add_header or [])
    if not args.managed:
        _set_cookie_scope(args.media_url or args.url, hdrs)   # run by hand: the headers were given for this url
    cfg = _write_header_config(hdrs)
    if cfg:
        extra_sl += ["--config", cfg]
        atexit.register(lambda p=cfg: _safe_unlink(p))
    if args.insecure:
        extra_sl += ["--http-no-ssl-verify"]
    # YouTube's live segments carry no PCR clock, and a television's demuxer may not play such a
    # stream for long; rewritten through ffmpeg on the way, the stream gets a clock and regular
    # tables with the same codecs.
    _remux = _ffmpeg_bin() if any(h in (args.url or "") for h in ("youtube.com", "youtu.be")) else None
    recording = _Recording(target, args.quality, _headers_list_to_map(hdrs),
                           known_live=bool(args.src_kind) and not args.src_vod, known_vod=bool(args.src_vod))
    _look = threading.Thread(target=recording.length, daemon=True)
    _look.start()
    # A renderer that connects and gets nothing reports a fault, so the source is opened here first,
    # and one that cannot be read never reaches it.
    if not any(_delivers(_streamlink_cmd(*sl_flags, *extra_sl, "--stdout", "--", target, args.quality))
               for _ in range(2)):
        log("dlna: the source gives nothing to play; the TV was left alone")
        _report_cast_error(503, "unavailable")
        _remove_pidfile()
        clear_cast_state()
        os._exit(1)
    _look.join(3)       # the renderer is told once whether it plays a recording, so the answer is waited for
    if recording.value:
        recording.features = DLNA_RECORDED_CF
    httpd = ThreadingHTTPServer((ip, args.port), make_handler(target, args.quality, sl_flags, extra_sl, tv=args.tv,
                                                              remux=_remux or "", recording=recording))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log(f"live HTTP server at {local_url} (live-edge={args.live_edge}, quality={args.quality}"
        + (", remuxed with a clock" if _remux else "") + ")")
    try:
        with open(PUSH_FILE, "w", encoding="utf-8") as _pf:
            json.dump({"pid": os.getpid(), "control": control_url}, _pf)
    except OSError:
        pass
    atexit.register(_release_renderer, os.getpid())     # stops the renderer when a signal ends the push
    set_and_play(control_url, local_url, args.title or f"LIVE: {args.url}", recording.features)
    log("pushed (live). Ctrl+C stops the server and playback.")
    if not getattr(args, "no_awake", False):
        _held = _keep_awake(f"Casting to {args.tv}")
        log(f"keeping the computer awake ({_held})" if _held
            else "could not ask the system to stay awake; it may sleep during the cast")
    player = _DlnaPlayer(control_url, args.dlna_render, args.dlna_render_desc, recording)
    played, gone, retries = False, 0, 0
    DLNA_MAX_RETRIES = 3
    DLNA_START_WAIT = 60          # seconds a TV gets to start playing, unless it is already taking the stream
    pushed_at = time.monotonic()
    try:
        while True:
            _serve_player(2, player.do, player.now)
            st = player.state = transport_state(control_url)
            if st in ("PLAYING", "TRANSITIONING"):
                played, gone, retries = True, 0, 0   # TV is active (playing or buffering)
            elif (not played and time.monotonic() - pushed_at > DLNA_START_WAIT
                    and _PUSH["sent"] < 1_000_000):
                log(f"DLNA: the TV did not start playing in {DLNA_START_WAIT}s (state {st or 'unreadable'}, "
                    f"it took {_PUSH['sent'] // 1024}KB); shutting down")
                _report_cast_error(504, "no_play")
                _stop_renderer(control_url)
                break
            elif played and st == "PAUSED_PLAYBACK" and recording.length():
                gone, retries = 0, 0             # a recording can stay paused; the source waits for it
            elif played and _PUSH["finished"]:
                log("the recording played to its end; shutting down proxy")
                break
            elif played:
                gone += 1                        # not playing after it started
                if gone >= 3:  # ~6s
                    if st in ("STOPPED", "NO_MEDIA", "NO_MEDIA_PRESENT"):
                        _el = time.monotonic() - _PUSH["since"] if _PUSH["since"] else 0.0
                        log("TV stopped externally; shutting down proxy"    # clean stop -> user stopped
                            + (f" (it took {_PUSH['sent'] // 1024}KB in {_el:.0f}s; the source had delivered "
                               f"{_PUSH['media']:.0f}s of media; {_PUSH['queued'] // 1024}KB were waiting)"
                               if _PUSH["since"] else ""))
                        if _PUSH["since"] and not (_PUSH["sent"] or _PUSH["queued"]):
                            _report_cast_error(503, "unavailable")     # the source gave it nothing to play
                        break
                    # st unreadable/error -> renderer briefly unreachable (a connection blip, not a
                    # deliberate stop) -> re-push a few times before giving up, so it recovers.
                    if retries >= DLNA_MAX_RETRIES:
                        log(f"DLNA: renderer unreachable after {DLNA_MAX_RETRIES} retries; shutting down")
                        break
                    retries += 1; gone = 0
                    log(f"DLNA: renderer unreachable (re-push retry {retries}/{DLNA_MAX_RETRIES})")
                    try:
                        set_and_play(control_url, local_url, args.title or f"LIVE: {args.url}", recording.features)
                    except Exception:
                        pass
    except KeyboardInterrupt:
        _stop_renderer(control_url)
    _safe_unlink(PUSH_FILE)
    httpd.shutdown()
    try:
        os.remove(PIDFILE)
    except OSError:
        pass
    clear_cast_state()   # clean auto-exit (TV stopped) -> drop the persisted cast so no phantom recovery
    os._exit(0)


def main():
    # acting as streamlink: `<helper> --__sl <streamlink args...>` runs the streamlink CLI with each
    # replayed Cookie kept to the site it was captured on
    if len(sys.argv) > 1 and sys.argv[1] == "--__sl":
        sys.argv = ["streamlink"] + sys.argv[2:]
        _load_cookie_sites()
        _install_cookie_scope()
        from streamlink_cli.main import main as _sl_main
        sys.exit(_sl_main())

    if not IS_WIN:
        # Everything the helper writes (its log, the cast state, the temp files it serves from) is
        # for this user alone; most of it sits in a temp dir other users can list.
        os.umask(0o077)
    _install_safe_url_opener()   # http(s) only for every urllib fetch (no file://, no ftp://)
    _load_cookie_sites()
    _install_cookie_scope()
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", default=DEFAULT_URL, help="stream page URL (any site streamlink supports)")
    ap.add_argument("--tv", default=DEFAULT_TV, help="DLNA renderer IP (the extension sets this per device)")
    ap.add_argument("--dlna-control", default="", help=argparse.SUPPRESS)   # the renderer's AVTransport control url, as discovered
    ap.add_argument("--dlna-render", default="", help=argparse.SUPPRESS)    # its RenderingControl one, for the volume
    ap.add_argument("--dlna-render-desc", default="", help=argparse.SUPPRESS)   # and the description of that service
    ap.add_argument("--quality", default="best", help="streamlink quality (best, 720p60, ...)")
    ap.add_argument("--proxy", action="store_true", help="serve as MPEG-TS via our live HTTP server")
    ap.add_argument("--port", type=int, default=8088, help="local proxy port")
    ap.add_argument("--live-edge", type=int, default=2, help="HLS segments behind live edge (1=lowest latency, default 2)")
    ap.add_argument("--threads", type=int, default=3, help="segment download threads")
    ap.add_argument("--ringbuffer", default="8M", help="streamlink ringbuffer size")
    ap.add_argument("--low-latency", action="store_true", help="aggressive: live-edge 1")
    ap.add_argument("--stop", action="store_true", help="just stop playback on the TV")
    ap.add_argument("--media-url", default="", help="direct media URL (HLS/DASH/file) to cast instead of resolving the page")
    ap.add_argument("--fallback-media", default="", help=argparse.SUPPRESS)  # sniffed sibling playlists (JSON) for the proxy's source recovery
    ap.add_argument("--dvr-start", type=float, default=-1.0, help=argparse.SUPPRESS)  # open the recording here instead of the live edge
    ap.add_argument("--start-at", type=float, default=-1.0, help=argparse.SUPPRESS)   # open a seekable VOD at this offset
    ap.add_argument("--dvr-back", type=float, default=0.0, help=argparse.SUPPRESS)    # replay a live stream from this many seconds behind its edge
    ap.add_argument("--dvr-window", type=float, default=0.0, help=argparse.SUPPRESS)  # how much of it the source itself offers
    ap.add_argument("--dvr-media", default="", help=argparse.SUPPRESS)       # recording of the ongoing broadcast (JSON), served at /dvr.m3u8 for rewinding
    ap.add_argument("--src-kind", default="", help=argparse.SUPPRESS)       # control's source classification (hls) -> skip the proxy re-probe
    ap.add_argument("--src-vod", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--src-ll", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--src-ladder", default="", help=argparse.SUPPRESS)     # the renditions of its master (JSON, see _hls_ladder)
    ap.add_argument("--title", default="", help="title to show on the renderer (defaults to the URL)")
    ap.add_argument("--meta", action="store_true", help=argparse.SUPPRESS)    # send title, subtitle and image with the load
    ap.add_argument("--thumb", default="", help=argparse.SUPPRESS)            # the page's own image, for that
    ap.add_argument("--others", action="store_true", help=argparse.SUPPRESS)  # let other senders on the network control the cast
    ap.add_argument("--no-awake", action="store_true", help=argparse.SUPPRESS)  # let the computer sleep during the cast
    ap.add_argument("--carry-on", action="store_true", help=argparse.SUPPRESS)      # goes on with the cast of the process it replaces
    ap.add_argument("--hold-quality", action="store_true", help=argparse.SUPPRESS)  # the viewer picked this quality: never ask for a lower one
    ap.add_argument("--add-header", action="append", default=[], metavar="NAME=VALUE",
                    help="extra HTTP header for streamlink, repeatable (e.g. Referer=..., Cookie=...)")
    ap.add_argument("--insecure", action="store_true", help="don't verify TLS for the media fetch")
    ap.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)   # launched by the control server (it owns kill + pidfile)
    ap.add_argument("--kill-pid", default="", help=argparse.SUPPRESS)           # --stop: kill exactly this proxy pid (managed stop)
    ap.add_argument("--cast", action="store_true", help=argparse.SUPPRESS)      # target a Google Cast device (HLS + pychromecast)
    ap.add_argument("--cast-port", type=int, default=8009, help=argparse.SUPPRESS)
    ap.add_argument("--cast-uuid", default="", help=argparse.SUPPRESS)
    ap.add_argument("--cast-name", default="", help=argparse.SUPPRESS)
    ap.add_argument("--cast-model", default="", help=argparse.SUPPRESS)
    ap.add_argument("--serve", action="store_true", help="run the local control server for the browser extension")
    ap.add_argument("--self-check", action="store_true", help=argparse.SUPPRESS)   # print the version once the dependencies import
    ap.add_argument("--control-port", type=int, default=9988, help="control server port (localhost)")
    args = ap.parse_args()
    if args.low_latency:
        args.live_edge = 1

    if args.self_check:
        if not FROZEN:
            import streamlink, pychromecast, zeroconf   # noqa: F401  (what a cast needs, in this interpreter)
        print(HELPER_VERSION)
        return
    if args.serve:
        serve_control(args.control_port)
    elif args.stop:
        run_stop(args)
    elif args.cast:
        run_cast(args)
    elif args.proxy:
        run_proxy(args)


if __name__ == "__main__":
    main()
