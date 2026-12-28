// Streaming LAN Cast popup: loopback fetch to the local helper (127.0.0.1:9988).
// CONTROL / TOKEN_HEADER / DETECT_PERM come from constants.js (loaded first in popup.html).
// Pages the helper resolves itself. Everything else goes through the sniffer, which is the general
// path, so this list routes rather than restricts. Matched on the host: a page that carries another
// address in its query string is not that host and must not be routed as if it were.
const SUPPORTED = ["kick.com", "twitch.tv", "youtube.com", "youtu.be"];
function isSupported(u) {
  let h;
  try { h = new URL(u).hostname.toLowerCase(); } catch { return false; }
  return SUPPORTED.some(s => h === s || h.endsWith("." + s));
}
const $ = (id) => document.getElementById(id);

let selectedId = null;
let castingDev = null;   // the device the running cast plays on ({host, name, kind}), for a re-cast to it
let pickerActive = false;
let scanTimer = null;
let statusTimer = null;
let activeUrl = "";
let themeMode = "auto";
let suppressUntil = 0;   // ignore casting:false during a quality re-cast (brief proxy gap)
let recastHold = false;  // the next /cast carries a quality the viewer picked: the helper never steps it down
let autoNote = null;     // the quality step the helper last reported, for the "back up" control
let pagePos = 0;         // where the page's own player sits, offered as a starting point
let pageDur = 0;         // its runtime, as the page's own player reports it
let pageLive = false;    // the page says it is showing a broadcast that is still running
let pageLiveKnown = false; // ...and has said so, or the opposite, at least once
let pageBehind = 0;      // how far behind its edge that broadcast is being watched
let castBehind = 0;      // the distance the next cast should open at, for a replayable live source
let castSeekable = false;  // the running cast carries its own timeline, so it can be asked for a moment
let pageWindow = 0;        // how much of its broadcast the page itself offers to move through
let castReplay = false;    // ...and that timeline is one we built, so moving means anchoring it again
let castBehindNow = 0;     // how far behind its edge the page is, for a replay that follows it
let posTick = 0;         // throttles re-reading that position while the popup stays open
let castFrom = -1;       // a point inside the recording to open the cast at, -1 = the live edge
// quality menu state per trigger: current value ("best" or "itag:NNN") + the /qualities format matrix
const qCtx = { quality: { value: "best", matrix: [], qualities: [] }, castQuality: { value: "best", matrix: [], qualities: [], url: "" } };
let authToken = "";           // per-install secret shared with the helper (set in options)
const deviceMap = new Map();

const RECAST_SUPPRESS_MS = 11000;   // ignore casting:false this long after a re-cast (helper relaunch grace)
const RECAST_REENABLE_MS = 4000;    // re-enable the dropdown after this (proxy is up by then)

const ICON = {
  auto: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" stroke="none"/></svg>',
  light: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
  dark: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>'
};

// ---- i18n ----
function t(key, subs) { return browser.i18n.getMessage(key, subs) || key; }
// For a string that reaches a screen: a missing catalogue entry falls back to readable text, never the key name.
function tOr(key, fallback) { return browser.i18n.getMessage(key) || fallback; }

// ---- inline notice (replaces native alert(): it renders clipped in this 300px popup) ----
let noticeTimer = 0;
function notify(msg, kind) {       // kind: "" = info, "err" = error
  const el = $("notice");
  el.textContent = msg;
  el.classList.toggle("err", kind === "err");
  el.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { el.hidden = true; }, 7000);
}
// why a running cast failed, as /status reports it -> the message shown
const PERROR_KEY = { expired: "errStreamExpired", unavailable: "errStreamUnavailable",
  tv_unreachable: "errTvUnreachable", no_play: "errTvNoPlay" };
// map a /cast failure to a clear message: a known reason -> localized string,
// otherwise the generic "couldn't cast" plus the helper's detail.
const FAIL_KEY = { drm: "errDrm", unplayable: "errStreamUnavailable", restarting: "errHelperRestart" };
function castFailMsg(r) {
  const k = r && FAIL_KEY[r.reason];
  if (k) { const m = t(k); if (m && m !== k) return m; }
  return t("errCantCast") + (r && r.error ? "\n" + r.error : "");
}

// ---- theme (auto by default; sun/moon control cycles auto -> light -> dark) ----
function resolveTheme() {
  return themeMode !== "auto" ? themeMode
    : (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
}
function applyTheme() {
  const eff = resolveTheme();
  document.documentElement.setAttribute("data-theme", eff);
  document.documentElement.style.colorScheme = eff;
  const b = $("themeBtn");
  const icon = new DOMParser().parseFromString(ICON[themeMode], "image/svg+xml");
  b.replaceChildren(document.importNode(icon.documentElement, true));
  b.title = t(themeMode === "auto" ? "themeAuto" : themeMode === "light" ? "themeLight" : "themeDark");
}
async function initTheme() {
  themeMode = (await browser.storage.local.get("theme")).theme || "auto";
  applyTheme();
  matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => { if (themeMode === "auto") applyTheme(); });
  $("themeBtn").addEventListener("click", () => {
    themeMode = themeMode === "auto" ? "light" : themeMode === "light" ? "dark" : "auto";
    browser.storage.local.set({ theme: themeMode });
    applyTheme();
  });
}

async function call(path, opts) {
  const init = { cache: "no-store", headers: authToken ? { [TOKEN_HEADER]: authToken } : {} };
  if (opts && opts.method) init.method = opts.method;
  if (opts && opts.body != null) {
    init.body = opts.body;
    init.headers["Content-Type"] = "application/x-www-form-urlencoded";
  }
  // A caller that is holding up the first view can cap the wait: a connection to a port nothing
  // listens on is refused immediately on some systems and left hanging on others, and the popup has
  // nothing to show until this answers.
  let timer;
  if (opts && opts.timeoutMs) {
    const ac = new AbortController();
    init.signal = ac.signal;
    timer = setTimeout(() => ac.abort(), opts.timeoutMs);
  }
  let r;
  try { r = await fetch(CONTROL + path, init); }
  finally { clearTimeout(timer); }
  if (r.status === 401 || r.status === 403) {
    const e = new Error("unauthorized"); e.unauthorized = true; throw e;
  }
  return r.json();
}
function whatOf(s) { return (s.title || "").trim() || (s.url || ""); }
// The recording of what this tab is playing, if it has one. The sniffer resolves it in the background
// while the page runs; when it has not got there yet, ask the helper directly rather than offering
// nothing. A page only fetches its recording once the viewer rewinds, so a lookup that comes up empty
// is worth repeating while the picker is open.
let recUrl = "";            // the recording once known; kept for the life of the popup
let recLive = false;        // ...and whether the broadcast it records is still running
let recTried = 0;           // when the last fruitless lookup ran, so retries stay cheap but keep coming
async function tabRecording(tabId) {
  if (recUrl) return recUrl;
  if (Date.now() - recTried < 4000) return "";
  recTried = Date.now();
  const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId }).catch(() => null);
  if (det && det.rec) return (recUrl = det.rec);
  const srcs = ((det && det.sources) || []).filter(s => s.type === "hls");
  // The helper can name a Kick page's recording on its own, so that page is asked about even
  // before anything crossed the wire.
  let page = "";
  try { page = ((await activeTab()).url || ""); } catch {}
  const kick = /(^|\.)kick\.com$/.test((() => { try { return new URL(page).hostname; } catch { return ""; } })());
  if (!srcs.length && !kick) return "";
  const hs = {};
  if (srcs.length) for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(srcs[0].headers, k); if (v) hs[k] = v; }
  const body = "urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url).slice(0, 6)))
             + "&h=" + encodeURIComponent(JSON.stringify(hs))
             + (kick ? "&page=" + encodeURIComponent(page) : "");
  try {
    const r = await call("/recording", { method: "POST", body });
    recLive = !!(r && r.live);
    return (recUrl = (r && r.rec) || "");
  } catch { return ""; }
}
// A point in a recording, spelled out: 45s, 12m 34s, 1h 13m 13s. Empty units are dropped from the
// front, so a short position stays short.
function hms(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), x = sec % 60;
  return h ? h + "h " + m + "m " + x + "s" : m ? m + "m " + x + "s" : x + "s";
}
function view(name) {
  $("booting").hidden = true;            // a real view is up; the first-paint stand-in is done
  $("noHelper").hidden = name !== "noHelper";
  $("needToken").hidden = name !== "needToken";
  $("pickerView").hidden = name !== "picker";
  $("castingView").hidden = name !== "casting";
}
function setLive(on) { $("title").classList.toggle("live", on); }
function setSpin(on) { $("spin").classList.toggle("on", on); }
function setQSpin(on) { $("castQSpin").classList.toggle("on", on); }
function setPickQSpin(on) { const e = $("qSpin"); if (e) e.classList.toggle("on", on); }   // picker-view quality trigger
function castEnabled() { $("castBtn").disabled = !selectedId; }
async function activeTab() {
  const [tb] = await browser.tabs.query({ active: true, currentWindow: true });
  return tb || {};
}

async function init() {
  let ping;
  try { ping = await call("/ping", { timeoutMs: 2500 }); }
  catch (e) { stopAll(); setLive(false); return view(e && e.unauthorized ? "needToken" : "noHelper"); }
  checkHelperVersion(ping);
  syncHelperUpdates(ping);
  let status = {};
  try { status = await call("/status"); } catch {}
  if (status.casting) {
    showCasting(status.name || status.device || "", whatOf(status), status.url, status.quality, devOf(status));
    showMoves(status);
  } else await showPicker();
  startStatusPoll();
}

let helperInPlace = false;   // the helper can say whether it changed the quality without a new cast

// Prompt when the local helper is behind the latest published version. The helper reports `latest`
// (and `min_ext`, the minimum extension that helper needs) from the release manifest, so a helper-only
// release can nudge without shipping a new extension. Only prompt when this extension can actually drive
// that helper: if the latest helper needs a newer extension than this one, stay quiet until the store
// updates the extension. A helper too old to report `latest` falls back to comparing against this
// extension's own version.
function checkHelperVersion(ping) {
  const mm = (v) => { const p = String(v || "").split("."); return (Number(p[0]) || 0) * 1e6 + (Number(p[1]) || 0) * 1e3 + (Number(p[2]) || 0); };
  const helper = ping && ping.version;
  helperInPlace = mm(helper) >= mm("0.6.5");
  let behind;
  if (ping && ping.latest) {
    const helperOld = !helper || mm(helper) < mm(ping.latest);
    const extOk = !ping.min_ext || mm(browser.runtime.getManifest().version) >= mm(ping.min_ext);
    behind = helperOld && extOk;
  } else {
    behind = !helper || mm(helper) < mm(browser.runtime.getManifest().version);
  }
  // A helper that installs updates itself needs no nudge, unless an install failed or it cannot.
  if (ping && ping.auto_update === true && !ping.auto_update_off && !ping.update_failed) behind = false;
  helperUpdateReady = (ping && ping.update_ready) || "";
  if (!updatingHelper) $("helperOld").hidden = !behind;
}

// "Update it" asks a helper that can replace itself to install the new version now; the notice then
// waits for the restarted helper to report it. An older helper, or one that cannot, gets the
// download page instead.
let helperUpdateReady = "", updatingHelper = false;
async function updateHelperNow() {
  updatingHelper = true;
  const link = $("updateHelperLink");
  link.textContent = t("updatingHelper");
  const stop = (msg) => {
    updatingHelper = false;
    helperUpdateReady = "";                  // the next click opens the download page
    link.textContent = t("updateHelper");
    if (msg) notify(msg, "err");
  };
  let r = {};
  try { r = await call("/update", { method: "POST", body: "" }); } catch {}
  if (!r.ok) {
    if (r.error === "casting") { updatingHelper = false; link.textContent = t("updateHelper"); notify(t("updateBusyMsg"), "err"); }
    else stop(t("updateFailedMsg"));
    return;
  }
  const until = Date.now() + 180000;
  while (Date.now() < until) {
    await new Promise((res) => setTimeout(res, 2000));
    let p = null;
    try { p = await call("/ping", { timeoutMs: 2000 }); } catch {}
    if (p && p.version === r.version) {
      updatingHelper = false;
      link.textContent = t("updateHelper");
      checkHelperVersion(p);
      syncHelperUpdates(p);
      return;
    }
  }
  stop(t("updateFailedMsg"));
}

// Send the update setting chosen in the options to a helper that reports another one (it was not
// running when the option changed), and say once that the helper updated itself.
async function syncHelperUpdates(ping) {
  if (!ping) return;
  let st = {};
  try { st = await browser.storage.local.get(["autoUpdate", "updateSeen"]); } catch {}
  if (typeof st.autoUpdate === "boolean" && typeof ping.auto_update === "boolean" && st.autoUpdate !== ping.auto_update) {
    call("/settings", { method: "POST", body: "auto_update=" + (st.autoUpdate ? "1" : "0") }).catch(() => {});
  }
  const up = ping.updated;
  if (up && up.to && up.to === ping.version && st.updateSeen !== up.to) {
    notify(t("helperUpdatedMsg", [up.to]), "");
    browser.storage.local.set({ updateSeen: up.to }).catch(() => {});
  }
}
function stopAll() { stopScan(); stopStatusPoll(); }

// Shows the ways the running cast can be moved through: the jumps on offer and the player controls.
function showMoves(s) {
  // s.dvr: there is a recording of the broadcast to switch onto, and a live edge to come back to.
  // s.seekable: the cast carries its own timeline and is asked for another moment of it. "vod" is a
  // finished video, with no live edge to return to; "replay" is a window over a broadcast.
  const dv = !!(s.casting && s.dvr);
  const sk = !!(s.casting && s.seekable && !s.dvr);
  // A window built over a recording reports both: the recording it came from and the window it
  // has become, and the window is what the controls move through.
  const replay = !!(s.casting && s.seekable === "replay");
  $("rewindRow").hidden = !(dv || sk);
  // A cast that opened inside a recording because the broadcast is over has no edge to return to.
  $("backLive").hidden = (sk && s.seekable !== "replay") || !!s.nolive;
  // A replay offers the window the broadcast itself keeps, and the window travels with it, so all
  // three controls are points of one thing: its oldest moment, where the page is, and its edge.
  castReplay = replay;
  if (replay) $("backLive").hidden = false;
  if ((dv || sk) && posTick-- <= 0) {   // the page keeps playing, so refresh the point on offer
    posTick = 2;
    refreshPosition();
  }
  castSeekable = sk;
  renderPlayer(s);
  if (!$("player").hidden && !$("goLive").hidden) $("backLive").hidden = true;   // the player has its own
}
function startStatusPoll() {
  stopStatusPoll();
  statusTimer = setInterval(async () => {
    let s; try { s = await call("/status"); } catch { return; }
    const inCasting = !$("castingView").hidden;
    // The casting stream's source failed (a signed url expired / a 4xx): stop it and tell the user to
    // reload the page. suppressUntil bounds it to one notice per cast; gated on inCasting so a lingering
    // flag never disturbs the picker.
    if (s.perror && inCasting && Date.now() >= suppressUntil) {
      suppressUntil = Date.now() + RECAST_SUPPRESS_MS;
      try { await call("/stop"); } catch {}
      try { await browser.storage.session.remove("castQuals"); } catch {}
      notify(t(PERROR_KEY[s.preason] || "errStreamExpired"), "err");
      return showPicker();
    }
    showMoves(s);
    if (s.casting && !inCasting) showCasting(s.name || s.device || "", whatOf(s), s.url, s.quality, devOf(s));
    else if (!s.casting && inCasting) { if (Date.now() < suppressUntil) return; showPicker(); }
    else if (s.casting && inCasting) {
      showDevice(s.name || s.device || "");
      $("castingTitle").textContent = whatOf(s);
      // recover the quality dropdown if state arrived after the view was shown (e.g. helper restart)
      if (s.url && s.url !== qCtx.castQuality.url) populateCastQuality(s.url, s.quality);
      // the helper may have stepped the quality itself: the trigger names what plays now
      else if (s.quality && s.quality !== qCtx.castQuality.value) { qCtx.castQuality.value = s.quality; qSyncTrig("castQuality"); }
      renderAuto(s);
      $("rxNote").hidden = !(s.casting && s.plainrx);
    }
  }, 1500);
}

// A quality step the helper took because the TV pulled less than the quality needs: show the
// measured and needed rates and offer the way back up. Without a lower quality to step to, it only
// reports the shortfall.
function renderAuto(s) {
  const a = (s.casting && s.auto && s.auto.from) ? s.auto : null;
  autoNote = a;
  const box = $("autoNote");
  if (!a) { box.hidden = true; return; }
  const mb = (x) => String(Math.round((Number(x) || 0) * 10) / 10);
  if (a.to) {
    $("autoText").textContent = t("autoDownMsg", [a.to, mb(a.mbps), a.from, mb(a.need)]);
    $("autoUp").textContent = t("autoBackBtn", [a.from]);
    $("autoUp").hidden = false;
  } else {
    $("autoText").textContent = t("autoNoLowerMsg", [mb(a.mbps), a.from, mb(a.need)]);
    $("autoUp").hidden = true;
  }
  box.hidden = false;
}

// Back to the quality the helper stepped down from. The helper keeps that pick for the rest of the
// cast and does not step it down again.
async function backUpQuality() {
  const a = autoNote;
  if (!a || !a.from) return;
  $("autoUp").disabled = true;
  try { await changeCastQuality(a.from); }
  finally { $("autoUp").disabled = false; $("autoNote").hidden = true; }
}
function stopStatusPoll() { if (statusTimer) { clearInterval(statusTimer); statusTimer = null; } }

// The point the Position control offers while a cast that can be moved is playing: where the page's
// own player currently sits. On a page showing a running broadcast the point worth naming is how far
// back it is being watched, which its own player answers; its position counts from somewhere else
// entirely. Read when the casting view opens and every few seconds after, since the page keeps playing.
// What the page's player reported, in the shape the helper's log keeps: live or not, how far
// behind the edge, the window, then the frames read, where the answer came from, window, behind,
// position, runtime, whether it sits at the edge, and any error reading it.
function pageNote(pm) {
  const live = !!pm.live, behind = live && !pm.atEdge ? (pm.behind || 0) : 0;
  return `${live ? 1 : 0}/${Math.floor(behind)}/${Math.floor(live ? (pm.dvrWindow || 0) : 0)}`
    + `/f${pm.frames || 0}/${pm.liveSrc || "-"}/w${Math.floor(pm.dvrWindow || 0)}/b${Math.floor(pm.behind || 0)}/t${Math.floor(pm.t || 0)}`
    + `/d${pm.d === Infinity ? "inf" : Math.floor(pm.d || 0)}`
    + (pm.atEdge ? `/edge` : ``) + (pm.err ? `/${pm.err}` : ``);
}
// Tell the helper what the page reported, for its log; it answers the ping as it always does.
function tellPage(pm) {
  call(`/ping?pg=${encodeURIComponent(pageNote(pm))}`).catch(() => {});
}
let posBusy = false;
async function refreshPosition() {
  if (posBusy) return;
  posBusy = true;
  try {
    const tb = await activeTab();
    const pm = tb.id != null ? await readPageMedia(tb.id) : { t: 0 };
    tellPage(pm);
    pagePos = pm.t || 0;
    const shown = pm.live ? (pm.atEdge ? 0 : (pm.behind || 0)) : pagePos;
    castBehindNow = pm.live && !pm.atEdge ? (pm.behind || 0) : 0;
    const enough = pm.live ? shown > 60 : shown > 30;
    $("rewindHere").querySelector(".lbl").textContent =
      enough ? hms(shown) : tOr("rewindHere", "Position");
    $("rewindHere").hidden = !enough;      // a page at the edge has no point of its own to offer
  } catch {} finally { posBusy = false; }
}

// ---- player controls: where the cast is, play or pause, and the device's volume. The helper reports
// them with /status; between two reports the position advances on the popup's own clock. ----
const player = { now: null, at: 0, timer: null, seeking: false, volBusy: false, hold: {}, volNext: null };
// After a command, the reports that were on their way still tell the old state: the control keeps what
// the viewer chose until a report agrees with it, or for a few seconds.
function held(what, reported, near = 0) {
  const h = player.hold[what];
  if (!h) return reported;
  const same = typeof h.v === "number" ? reported != null && Math.abs(reported - h.v) <= near : reported === h.v;
  if (same || Date.now() > h.until) { delete player.hold[what]; return reported; }
  return h.v;
}
function holdOn(what, v) { player.hold[what] = { v, until: Date.now() + 6000 }; }
function command(what, v) {
  return call(`/control?do=${what}` + (v == null ? "" : `&v=${v}`)).catch(() => notify(t("errNoHelper"), "err"));
}
function renderPlayer(s) {
  const p = (s && s.casting && s.player && s.player.state !== "idle") ? s.player : null;
  $("player").hidden = !p;
  player.now = p;
  if (!p) { player.hold = {}; return; }
  player.at = Date.now();
  p.state = held("state", p.state === "buffering" && player.hold.state ? player.hold.state.v : p.state);
  if (player.hold.pos) {
    // held as a distance from the end on a window, whose end moves
    const want = p.live ? p.end - player.hold.pos.v : player.hold.pos.v;
    if (p.t != null && Math.abs(p.t - want) <= 6 || Date.now() > player.hold.pos.until) delete player.hold.pos;
    else p.t = want;
  }
  const paused = p.state === "paused";
  $("playBtn").hidden = !p.pause;
  $("playBtn").querySelector(".i-play").style.display = paused ? "" : "none";
  $("playBtn").querySelector(".i-pause").style.display = paused ? "none" : "";
  label("playBtn", paused ? tOr("playLabel", "Play") : tOr("pauseLabel", "Pause"));
  p.sound = held("sound", p.sound);
  if (player.hold.sound) p.vol = null;        // the volume reported is still the other equipment's
  const vol = p.vol != null, gear = p.sounds || [];
  for (const id of ["muteBtn", "vol", "volNum"]) $(id).hidden = !vol;
  $("soundBtn").hidden = !gear.length;
  $("volRow").hidden = !vol && !gear.length;
  $("soundBtn").classList.toggle("on", !!p.sound);
  const mine = gear.find(g => g.id === p.sound);
  label("soundBtn", tOr("soundPick", "Choose what the volume controls") + (mine ? ": " + mine.name : ""));
  $("soundNote").hidden = vol;
  $("soundNote").textContent = !mine ? tOr("soundPick", "Choose what the volume controls")
    : p.soundLost && !player.hold.sound ? t("soundLost", [mine.name]) : mine.name + "…";
  if (!gear.length) $("soundMenu").hidden = true;
  if (vol) {
    p.muted = held("muted", p.muted);
    p.vol = held("vol", p.vol, 1);
    if (!player.volBusy) showVolume(p.vol, p.muted);
  }
  p.lag = held("lag", p.lag, 4);
  p.bar = p.end != null && p.t != null && p.end > p.start;
  $("seek").hidden = !p.bar;
  $("seek").disabled = !p.seek;
  $("back10").hidden = $("fwd10").hidden = !(p.bar && p.seek);
  $("posEnd").hidden = p.live || !p.bar;
  $("goLive").hidden = !p.live || p.lag == null || !!s.nolive;
  tickPlayer();
  if (!player.timer) player.timer = setInterval(tickPlayer, 500);
}
// A time as a player's bar writes it: 4:07, 1:13:09.
function clock(sec) {
  sec = Math.max(0, Math.floor(sec));
  const two = (n) => String(n).padStart(2, "0"), h = Math.floor(sec / 3600);
  return (h ? h + ":" + two(Math.floor(sec % 3600 / 60)) : Math.floor(sec / 60)) + ":" + two(sec % 60);
}
function label(id, text) { $(id).title = text; $(id).setAttribute("aria-label", text); }
// Fills a bar up to its value.
function fill(id) { $(id).style.setProperty("--v", $(id).value / ($(id).max || 1)); }
function showVolume(v, muted) {
  $("vol").value = v;
  fill("vol");
  $("volNum").textContent = v;
  $("muteBtn").querySelector(".i-on").style.display = muted ? "none" : "";
  $("muteBtn").querySelector(".i-off").style.display = muted ? "" : "none";
  label("muteBtn", muted ? tOr("unmuteLabel", "Unmute") : tOr("muteLabel", "Mute"));
}
function tickPlayer() {
  const p = player.now;
  if (!p || player.seeking) return;
  // the end of a window advances with the broadcast, playing or not
  const gone = (Date.now() - player.at) / 1000;
  if (!p.bar) {
    const lag = p.lag == null ? 0 : p.lag + (p.state === "paused" ? gone : 0);
    $("posNow").textContent = p.live && p.lag != null ? showEdge(lag, 5) : "";
    return;
  }
  const end = p.end + (p.live ? gone : 0);
  const at = Math.min(end, Math.max(p.start, p.t + (p.state === "playing" ? gone : 0)));
  $("seek").max = Math.round(end - p.start);
  $("seek").value = Math.round(at - p.start);
  showTimes(at - p.start, end - p.start);
}
function showTimes(at, span) {
  fill("seek");
  const live = player.now && player.now.live;
  $("posNow").textContent = live ? showEdge(Math.max(0, span - at), 15) : clock(at);
  $("posEnd").textContent = clock(span);
}
// The live control: a mark while the cast is at the edge, and the way back to it from further than
// near seconds behind. Returns that distance as text, empty at the edge.
function showEdge(behind, near) {
  const on = behind < near;
  $("goLive").classList.toggle("on", on);
  $("goLive").querySelector(".lbl").textContent = on ? tOr("backLive", "Live") : tOr("goLive", "Go live");
  return on ? "" : "-" + clock(behind);
}
label("seek", tOr("seekLabel", "Playback position"));
label("vol", tOr("volumeLabel", "Volume"));
label("back10", tOr("back10Label", "Back 10 seconds"));
label("fwd10", tOr("fwd10Label", "Forward 10 seconds"));
$("playBtn").addEventListener("click", () => {
  const p = player.now;
  if (!p) return;
  const next = p.state === "paused" ? "playing" : "paused";
  command(next === "paused" ? "pause" : "play");
  tickPlayer();
  p.t = p.t == null ? null : p.t + (p.state === "playing" ? (Date.now() - player.at) / 1000 : 0);
  delete player.hold.state;
  renderPlayer({ casting: true, player: { ...p, state: next } });
  holdOn("state", next);
});
$("seek").addEventListener("input", () => {
  player.seeking = true;
  showTimes(Number($("seek").value), Number($("seek").max));
});
$("seek").addEventListener("change", () => {
  player.seeking = false;
  moveTo(Number($("seek").value));
});
$("back10").addEventListener("click", () => { moveTo(Number($("seek").value) - 10, 400); });
$("fwd10").addEventListener("click", () => { moveTo(Number($("seek").value) + 10, 400); });
$("goLive").addEventListener("click", () => {
  const p = player.now;
  if (!p || $("goLive").classList.contains("on")) return;
  if (p.bar) moveTo(Number($("seek").max));
  else {
    command("behind", 0);
    delete player.hold.lag;
    renderPlayer({ casting: true, player: { ...p, lag: 0 } });
    holdOn("lag", 2);
  }
  if (p.state === "paused") $("playBtn").click();
});
// Moves the cast to a point of its bar, in seconds from the start of it. With a wait, in milliseconds,
// a further move within it takes the place of this one: the device drops its buffer on each jump out
// of it, so several quick taps go out as one jump.
let moveTimer = 0, sendMove = null;
window.addEventListener("pagehide", () => { if (sendMove) sendMove(); });   // a tap still waiting when the popup closes
function moveTo(sec, wait = 0) {
  const p = player.now;
  if (!p || !p.seek) return;
  const max = Number($("seek").max), at = Math.min(max, Math.max(0, sec)), behind = max - at;
  clearTimeout(moveTimer);
  sendMove = () => {
    clearTimeout(moveTimer);
    sendMove = null;
    if (p.live) command("behind", behind < 10 ? 0 : behind); else command("seek", at);
  };
  moveTimer = setTimeout(sendMove, wait);
  delete player.hold.pos;
  renderPlayer({ casting: true, player: { ...p, t: p.start + at, end: p.live ? p.start + at + behind : p.end } });
  holdOn("pos", p.live ? behind : at);
}
// A dragged volume is sent as it moves, one request at a time, and always ends on the last value.
async function sendVolume(v) {
  player.volNext = v;
  if (player.volBusy) return;
  player.volBusy = true;
  while (player.volNext != null) {
    const next = player.volNext;
    player.volNext = null;
    await command("volume", next);
    await new Promise(r => setTimeout(r, 200));
  }
  player.volBusy = false;
}
$("vol").addEventListener("input", () => {
  const v = Number($("vol").value), p = player.now;
  if (!p) return;
  if (p.muted) { command("unmute"); holdOn("muted", false); p.muted = false; }
  p.vol = v;
  holdOn("vol", v);
  showVolume(v, false);
  sendVolume(v);
});
// The menu of equipment the volume can belong to: the TV of this cast first, then the rest.
function drawSoundMenu() {
  const p = player.now, menu = $("soundMenu");
  if (!p) return;
  menu.replaceChildren();
  for (const g of [{ id: "", name: $("castingName").textContent }, ...(p.sounds || [])]) {
    const it = qmk("div", "qm-item" + (g.id === (p.sound || "") ? " sel" : ""));
    it.appendChild(qmk("span", "qm-l", g.name));
    it.addEventListener("click", () => pickSound(g.id));
    menu.appendChild(it);
  }
}
async function pickSound(id) {
  $("soundMenu").hidden = true;
  const p = player.now;
  if (!p || id === (p.sound || "")) return;
  let r;
  try { r = await call("/sound?id=" + encodeURIComponent(id)); } catch { return notify(t("errNoHelper"), "err"); }
  if (!r.ok) return notify(t("errNoHelper"), "err");
  delete player.hold.vol;
  delete player.hold.muted;
  renderPlayer({ casting: true, player: { ...p, vol: null, sound: id } });
  holdOn("sound", id);
}
$("soundBtn").addEventListener("click", () => {
  const menu = $("soundMenu");
  if (menu.hidden) drawSoundMenu();
  menu.hidden = !menu.hidden;
});
$("muteBtn").addEventListener("click", () => {
  const p = player.now;
  if (!p) return;
  p.muted = !p.muted;
  command(p.muted ? "mute" : "unmute");
  holdOn("muted", p.muted);
  showVolume(p.vol, p.muted);
});

function devOf(s) { return s && s.device ? { host: s.device, name: s.name || s.device, kind: s.kind || "dlna" } : null; }
// The device's name, which is cut when it is long; its tooltip says it whole.
function showDevice(name) {
  $("castingName").textContent = name;
  $("castingName").title = name ? tOr("castingTo", "Casting to") + " " + name : "";
}
function showCasting(name, what, url, quality, dev) {
  stopScan();
  setLive(true);
  if (dev) castingDev = dev;
  showDevice(name);
  $("castingTitle").textContent = what || "";
  $("autoNote").hidden = true;
  $("rxNote").hidden = true;
  populateCastQuality(url || "", quality || "best");
  view("casting");
  refreshReplaceRow(url || "");
}

// Whether a page of one of the SUPPORTED sites is a video or a channel, and not its home page, a search
// or a listing.
function hasVideo(u) {
  const { hostname, pathname: p, searchParams } = new URL(u);
  if (/(^|\.)youtu\.be$/i.test(hostname)) return p.length > 1;
  if (/(^|\.)youtube\.com$/i.test(hostname)) {
    return (p === "/watch" && searchParams.has("v")) || /^\/(live|shorts|embed)\/./.test(p) || /\/live\/?$/.test(p);
  }
  return /^\/(?!(browse|categories|category|directory|downloads|drops|following|inventory|jobs|p|search|settings|store|subscriptions|turbo|wallet)(\/|$))[\w-]/i.test(p);
}

// Offer the active tab in place of the running cast, when it is another page with something to cast.
async function refreshReplaceRow(castUrl) {
  const row = $("replaceRow");
  row.hidden = true;
  const tb = await activeTab();
  const url = tb.url || "";
  if (!castingDev || !/^https?:/.test(url) || url === castUrl) return;
  let castable = isSupported(url) && hasVideo(url);
  if (!isSupported(url) && tb.id != null) {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    castable = !!(det && det.sources && det.sources.length);
  }
  row.hidden = !castable;
}

// ---- quality menu: a custom trigger + drill-down (resolution -> codec/range). A native <select>
// can't show the codec/dynamic-range variants, and a floating cascade would clip against the 300px
// popup edge, so each resolution drills down in place. Picks a value the helper casts by itag. ----
function qmk(tag, cls, txt) { const e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }
function qLabel(id) {
  const c = qCtx[id];
  if (!c.value || c.value === "best") return t("qualityBest");
  const m = /^itag:(\w+)$/.exec(c.value);
  if (m) for (const r of c.matrix) { const s = r.fps.length === 1; for (const fp of r.fps) for (const o of fp.opts)
    if (o.itag === m[1]) return r.res + "p" + (s ? fp.fps : "") + " · " + o.codec + (o.range === "HDR" ? " HDR" : ""); }
  return c.value;
}
function qSyncTrig(id) { const b = $(id); if (!b) return; b.dataset.q = qCtx[id].value; b.querySelector(".qtl").textContent = qLabel(id); }
// is the current pick still offered by the freshly-loaded source? (else it should fall back to best)
function qValid(id) {
  const c = qCtx[id], v = c.value;
  if (!v || v === "best") return true;
  const m = /^itag:(\w+)$/.exec(v);
  if (m) { for (const r of c.matrix) for (const fp of r.fps) for (const o of fp.opts) if (o.itag === m[1]) return true; return false; }
  return (c.qualities || []).includes(v);
}
function qMenuRoot(id, menu, onPick) {
  menu.replaceChildren();
  const c = qCtx[id];
  const auto = qmk("div", "qm-item" + (c.value === "best" ? " sel" : "")); auto.appendChild(qmk("span", "qm-l", t("qualityBest")));
  auto.addEventListener("click", () => onPick("best")); menu.appendChild(auto);
  const flat = c.qualities || [];
  if (c.matrix.length || flat.length) menu.appendChild(qmk("div", "qm-sep"));
  if (c.matrix.length) {                        // YouTube: resolution -> codec/range drill-down
    for (const r of c.matrix) {
      const s = r.fps.length === 1, it = qmk("div", "qm-item");
      it.appendChild(qmk("span", "qm-l", r.res + "p" + (s ? r.fps[0].fps : "")));
      const badge = r.res >= 2160 ? "4K" : (r.res >= 1080 ? "HD" : ""); if (badge) it.appendChild(qmk("span", "qm-badge", badge));
      it.appendChild(qmk("span", "qm-chev", "›"));
      it.addEventListener("click", () => qMenuRes(id, menu, r, onPick));
      menu.appendChild(it);
    }
  } else {                                       // other sources (streamlink): a flat list of qualities
    for (const q of flat) {
      const it = qmk("div", "qm-item" + (c.value === q ? " sel" : ""));
      it.appendChild(qmk("span", "qm-l", q));
      it.addEventListener("click", () => onPick(q));
      menu.appendChild(it);
    }
  }
}
function qMenuRes(id, menu, r, onPick) {
  menu.replaceChildren();
  const s = r.fps.length === 1;
  const back = qmk("div", "qm-back"); back.appendChild(qmk("span", "qm-chev", "‹")); back.appendChild(qmk("span", null, r.res + "p" + (s ? r.fps[0].fps : "")));
  back.addEventListener("click", () => qMenuRoot(id, menu, onPick)); menu.appendChild(back);
  for (const fp of r.fps) for (const o of fp.opts) {
    const val = "itag:" + o.itag, it = qmk("div", "qm-item" + (qCtx[id].value === val ? " sel" : ""));
    it.appendChild(qmk("span", "qm-l", (s ? "" : fp.fps + "p · ") + o.codec + (o.range === "HDR" ? " · HDR" : "")));
    if (o.tbr) it.appendChild(qmk("span", "qm-hint", o.tbr + " Mbps"));
    it.addEventListener("click", () => onPick(val)); menu.appendChild(it);
  }
}
function qToggleMenu(id, onPick) {
  const menu = $(id + "Menu"), wasOpen = !menu.hidden;
  $("qualityMenu").hidden = true; $("castQualityMenu").hidden = true;
  if (wasOpen) return;
  qCtx[id]._pick = (val) => {
    menu.hidden = true;
    if (val === qCtx[id].value) return;         // no change -> don't re-cast / cut the TV
    qCtx[id].value = val; qSyncTrig(id); onPick(val);
  };
  qMenuRoot(id, menu, qCtx[id]._pick);
  menu.hidden = false;
}
// re-render an already-open menu once the format matrix loads (opened before /qualities came back)
function qRefresh(id) {
  const menu = $(id + "Menu");
  if (menu && !menu.hidden && qCtx[id]._pick) qMenuRoot(id, menu, qCtx[id]._pick);
}

// fill the casting-view quality dropdown from the renditions of the stream being cast
async function populateCastQuality(url, current) {
  qCtx.castQuality.value = current || "best";
  qCtx.castQuality.url = url || "";
  qCtx.castQuality.matrix = [];
  qCtx.castQuality.qualities = [];      // clear stale: a previous cast's list (even from another tab) must not linger
  $("castQualityMenu").hidden = true;   // and close a menu that could still be showing that old list
  qSyncTrig("castQuality");
  if (!url) return;
  setQSpin(true);
  try {
    if (isSupported(url)) {
      const res = await call("/qualities?url=" + encodeURIComponent(url));
      if ($("castingView").hidden || qCtx.castQuality.url !== url) return;   // view changed / a newer populate won
      qCtx.castQuality.matrix = res.matrix || [];
      qCtx.castQuality.qualities = res.qualities || [];
    } else {
      // A sniffed site's renditions are fixed for the whole cast, so use the list captured at cast time.
      // It's stored extension-wide (storage.session), so ANY window's cast view shows it without a
      // re-fetch and without depending on which tab is active.
      let cq = null;
      try { cq = (await browser.storage.session.get("castQuals")).castQuals; } catch {}
      // A supplied-address cast has no rendition list to offer; deriving one from whatever tab is
      // open would list renditions of a different source, and picking one re-casts that source.
      if (cq && cq.url === url && cq.manual) return;
      if (cq && cq.url === url && (cq.qualities || []).length) {
        if ($("castingView").hidden || qCtx.castQuality.url !== url) return;
        qCtx.castQuality.qualities = cq.qualities;
      } else {
        // no stored list (e.g. the helper recovered a cast across a restart) -> read the cast page's own
        // renditions, but only when this window is actually on it (else we'd list a different tab's).
        const tb = await activeTab();
        if (!tb || tb.url !== url) return;
        const [det, lr] = await Promise.all([
          browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null),
          readPageLadder(tb.id),
        ]);
        const srcs = ((det && det.sources) || []).filter(s => s.type === "hls");
        if (!srcs.length) return;
        const hs = {};
        for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(srcs[0].headers, k); if (v) hs[k] = v; }
        const body = "url=" + encodeURIComponent(srcs[0].url)
          + "&h=" + encodeURIComponent(JSON.stringify(hs))
          + "&urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url)))
          + "&ladder=" + encodeURIComponent(JSON.stringify(lr.ladder || {}));
        const res = await call("/qualities", { method: "POST", body });
        if ($("castingView").hidden || qCtx.castQuality.url !== url) return;
        qCtx.castQuality.qualities = res.qualities || [];
      }
    }
  } catch { return; }
  finally { setQSpin(false); }
  qSyncTrig("castQuality");
  qRefresh("castQuality");
}

// change quality while casting. The helper changes it inside the running cast where the source lists its
// renditions (/quality). Otherwise it re-casts a streamlink site itself. A sniffed site's stream is then a
// fixed per-quality url, so switching means re-casting the picked quality's own url. Only the tab actually
// on the cast page can rebuild that, so guard on it.
async function changeCastQuality(val) {
  const url = qCtx.castQuality.url || "";
  setQSpin(true);
  suppressUntil = Date.now() + RECAST_SUPPRESS_MS;             // cover the helper's ~10s relaunch grace
  try {
    if (url && !isSupported(url)) {
      const res = helperInPlace ? await call("/quality?value=" + encodeURIComponent(val) + "&hold=1&only=1") : null;
      if (res && (res.inplace || res.unchanged)) { setTimeout(() => setQSpin(false), 1000); return; }
      const tb = await activeTab();
      if (tb && tb.url === url) { qCtx.quality.value = val; recastHold = true; await castCurrentTab({ replace: true }); }   // re-cast at the new quality
    } else {
      await call("/quality?value=" + encodeURIComponent(val) + "&hold=1");
    }
  } catch { notify(t("errNoHelper"), "err"); }
  setTimeout(() => setQSpin(false), RECAST_REENABLE_MS);       // proxy is up by then
}

// Offer to start a cast inside the recording, when this tab has one.
// A live stream can be cast from behind its edge only where the helper can ask its source for
// earlier segments, which today means YouTube; every other site keeps the plain cast it has always
// had. Offering the choice more widely would promise a rewind that arrives at the live edge anyway.
function replayableLive(url) {
  let h;
  try { h = new URL(url).hostname; } catch { return false; }
  return /(^|\.)youtube\.com$/.test(h) || /(^|\.)youtu\.be$/.test(h);
}

async function refreshStartRow() {
  const row = $("startRow");
  const tb = await activeTab();
  if (tb.id == null || !isSupported(tb.url || "")) { row.hidden = true; $("castRow").hidden = false; return; }
  const shown = readPageMedia(tb.id).then(async (pm) => {
    // A player reporting a finite runtime with its position right behind it may be a broadcast
    // whose runtime grows (see readPageMedia): read it again a moment later before deciding.
    if (!pm.live && Number.isFinite(pm.d) && pm.d > 1 && pm.d - (pm.t || 0) < 60) {
      await new Promise(r => setTimeout(r, 2200));
      const again = await readPageMedia(tb.id).catch(() => null);
      if (again && again.url) pm = again;
    }
    tellPage(pm);
    pagePos = pm.t || 0;
    pageDur = pm.d || 0;
    // A player that is starting up reports a runtime of nothing for a moment, which says nothing
    // about what it is about to show: what it showed last stands until it answers, and on a page
    // that has not answered yet, what the site is known to keep.
    const settled = pm.live || (Number.isFinite(pm.d) && pm.d > 1);
    pageLive = settled ? !!pm.live : (pageLiveKnown ? pageLive : replayableLive(tb.url || ""));
    pageLiveKnown = pageLiveKnown || settled;
    // On a running broadcast the point on offer is how far back it is being watched, which the page's
    // player answers directly. Sitting at the edge is nothing to offer at all.
    pageBehind = pageLive && !pm.atEdge ? (pm.behind || 0) : 0;
    pageWindow = pageLive ? (pm.dvrWindow || 0) : 0;
    const off = pageLive ? pageBehind : pagePos;
    const enough = pageLive ? pageBehind > 60 : pagePos > 30;
    $("startAtHere").querySelector(".lbl").textContent =
      enough ? hms(off) : tOr("rewindHere", "Position");
    $("startAtHere").hidden = !enough;     // a page at the edge has no point of its own to offer
  }).catch(() => {});
  const rec = await tabRecording(tb.id);
  await shown;
  // With a recording in hand these replace the plain cast: on a page whose broadcast has ended there
  // is no live to cast, and where there is one the casting view still offers a way back to it. A page
  // with no separate recording still gets them once its own player is known to sit inside a finite
  // video, which is what a source that casts as a seekable VOD looks like from here.
  // A page still showing a running broadcast is left out: its cast opens on the live edge, which has
  // no earlier point to start from, so the buttons would promise something they cannot deliver.
  const atPos = !rec && (pageLive
    ? replayableLive(tb.url || "") && pageBehind > 60
    : Number.isFinite(pageDur) && pageDur > 0 && pagePos > 30);
  // A running broadcast offers its beginning only where something reaches back to it: a recording,
  // or a window the source keeps behind its edge, whose oldest moment is the source's answer. The
  // edge itself is offered on any running broadcast, which a page moved back into its recording
  // still is: the helper says so for a channel it looked up, and a channel page with a recording
  // is one on a site that keeps recordings of running broadcasts only.
  $("startAtZero").hidden = !!pageLive && !rec && !replayableLive(tb.url || "");
  const kickChannel = /^https?:\/\/(www\.)?kick\.com\/[^/?#]+\/?$/i.test(tb.url || "");
  $("startLive").hidden = !(pageLive || recLive || (kickChannel && !!rec));
  // A device reached over DLNA takes a continuous stream of the live edge and nothing else, so
  // the points to start from are offered only to a device that plays through the receiver.
  const dev = deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  const offers = !!(dev && dev.kind === "cast") && (rec || atPos);
  row.hidden = !offers;
  $("castRow").hidden = !!offers;
}

async function showPicker() {
  setLive(false);
  view("picker");
  qCtx.castQuality.url = ""; qCtx.castQuality.value = "best";   // reset casting-view menu tracking
  deviceMap.clear(); rowMap.clear(); $("devices").replaceChildren();
  selectedId = (await browser.storage.local.get("lastDevice")).lastDevice || null;
  const tb = await activeTab();
  if ((tb.url || "") !== activeUrl) { recUrl = ""; recLive = false; recTried = 0; }   // another page, another recording
  activeUrl = tb.url || "";
  try { mergeDevices((await call("/devices")).devices || []); }
  catch { stopAll(); setLive(false); return view("noHelper"); }
  startScan();
  loadQualities();
  refreshDetectUI();
  updateSourceStatus();
  refreshStartRow();
}

function startScan() { if (pickerActive) return; pickerActive = true; setSpin(true); scanLoop(); }
function stopScan() { pickerActive = false; if (scanTimer) { clearTimeout(scanTimer); scanTimer = null; } setSpin(false); }
async function scanLoop() {
  if (!pickerActive) return;
  let res;
  try { res = await call("/devices?fresh=1"); }
  catch { stopAll(); setLive(false); return view("noHelper"); }
  if (!pickerActive) return;
  mergeDevices(res.devices || []);
  updateSourceStatus();              // refresh the detected-source line while the picker is open
  refreshStartRow();                 // the recording may only surface once the page fetches it
  scanTimer = setTimeout(scanLoop, 1200);
}

// A device reachable more than one way (Cast and DLNA) comes as one entry per way, sharing a
// group. The list shows one row per group with a chip per way; a row with two ways lets the user
// choose between them, and the selection is always one entry, so the cast goes out the chosen way.
const rowMap = new Map();      // group -> row element
const wayPick = new Map();     // group -> kind last chosen for it
function groupOf(d) { return d.group || d.id; }
function entriesOf(group) {
  return [...deviceMap.values()].map(r => r.device).filter(d => groupOf(d) === group);
}
function pickedEntry(group) {
  const es = entriesOf(group);
  if (!es.length) return null;
  const want = wayPick.get(group);
  return es.find(d => want && d.kind === want) || es.find(d => d.preferred) || es[0];
}
function mergeDevices(found) {
  const ids = new Set(found.map(d => d.id));
  for (const [id, rec] of [...deviceMap]) {
    if (ids.has(id)) rec.misses = 0;
    else { rec.misses++; if (rec.misses >= 2) { deviceMap.delete(id); if (selectedId === id) selectedId = null; } }
  }
  for (const d of found) {
    if (deviceMap.has(d.id)) deviceMap.get(d.id).device = d;
    else deviceMap.set(d.id, { device: d, misses: 0 });
  }
  const groups = new Set([...deviceMap.values()].map(r => groupOf(r.device)));
  for (const [g, el] of [...rowMap]) if (!groups.has(g)) { el.remove(); rowMap.delete(g); }
  for (const g of groups) { if (!rowMap.has(g)) addDeviceEl(g); else updateDeviceEl(g); }
  if (!selectedId && deviceMap.size) {
    const first = pickedEntry(groupOf([...deviceMap.values()][0].device));
    selectedId = first ? first.id : null;
  }
  refreshSelectionUI(); updatePlaceholder(); castEnabled();
}

function addDeviceEl(group) {
  const lab = document.createElement("label");
  lab.className = "dev"; lab.dataset.group = group;
  const radio = document.createElement("input"); radio.type = "radio"; radio.name = "dev";
  const name = document.createElement("span"); name.className = "name";
  const ways = document.createElement("span"); ways.className = "ways";
  const model = document.createElement("span"); model.className = "model";
  lab.append(radio, name, ways, model);
  lab.addEventListener("click", (e) => {
    if (e.target.closest(".way")) return;
    const d = pickedEntry(group); if (d) selectDevice(d.id);
  });
  $("devices").appendChild(lab);
  rowMap.set(group, lab);
  updateDeviceEl(group);
}
function updateDeviceEl(group) {
  const el = rowMap.get(group); if (!el) return;
  const es = entriesOf(group);
  const shown = (selectedId && es.find(d => d.id === selectedId)) || pickedEntry(group);
  if (!shown) return;
  el.querySelector(".name").textContent = shown.name;
  el.querySelector(".model").textContent = shown.model || "";
  const ways = el.querySelector(".ways");
  ways.replaceChildren();
  // A chip for each way the device can be reached: a single chip names the only way there is, and
  // two let the user choose between them.
  for (const d of es.slice().sort((a, b) => (a.kind === "cast" ? 0 : 1) - (b.kind === "cast" ? 0 : 1))) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "way"; b.dataset.id = d.id;
    b.textContent = d.kind === "cast" ? "Cast" : "DLNA";
    b.addEventListener("click", (e) => { e.preventDefault(); wayPick.set(group, d.kind); selectDevice(d.id); b.blur(); });
    ways.appendChild(b);
  }
}
function removeDeviceEl(id) {
  const rec = deviceMap.get(id); if (!rec) return;
  deviceMap.delete(id);
  const g = groupOf(rec.device);
  if (!entriesOf(g).length) { const el = rowMap.get(g); if (el) el.remove(); rowMap.delete(g); }
  else updateDeviceEl(g);
}

function selectDevice(id) {
  selectedId = id;
  const rec = deviceMap.get(id);
  if (rec) wayPick.set(groupOf(rec.device), rec.device.kind);
  browser.storage.local.set({ lastDevice: id });
  refreshSelectionUI(); castEnabled();
}
function refreshSelectionUI() {
  const cur = selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  for (const [g, el] of rowMap) {
    const sel = !!cur && groupOf(cur) === g;
    el.classList.toggle("sel", sel);
    const r = el.querySelector("input"); if (r) r.checked = sel;
    for (const b of el.querySelectorAll(".way")) b.classList.toggle("on", sel && b.dataset.id === selectedId);
    if (sel) { el.querySelector(".name").textContent = cur.name; el.querySelector(".model").textContent = cur.model || ""; }
  }
}
function updatePlaceholder() {
  let ph = $("devices").querySelector(".ph");
  if (rowMap.size === 0 && !ph) {
    ph = document.createElement("div"); ph.className = "ph muted center";
    ph.textContent = t("searching"); $("devices").appendChild(ph);
  } else if (rowMap.size > 0 && ph) ph.remove();
}

function pickHeader(headers, name) {   // sniffed headers keep original casing; match case-insensitively
  if (!headers) return "";
  const ln = name.toLowerCase();
  for (const k in headers) if (k.toLowerCase() === ln) return headers[k];
  return "";
}
// Read a quality ladder the page lists in its own player config (a set of {quality, url} HLS renditions
// exposed before any one is fetched, so the sniffer only ever sees the playing quality). Runs in the
// loaded page's MAIN world via activeTab (the isolated world can't see inline <script> globals), reads
// the rendition list directly, and falls back to scanning the HTML. No re-fetch (which hosts bot-block);
// the page's own auth already applies. Returns {ladder:{height:url}, diag:{...}}.
async function readPageLadder(tabId) {
  const diag = { scripting: !!(browser.scripting && browser.scripting.executeScript) };
  if (!diag.scripting) return { ladder: {}, diag };
  try {
    const res = await browser.scripting.executeScript({
      target: { tabId },
      world: "MAIN",
      func: async () => {
        // Read-only scan of the page HTML for the player's rendition list ({quality, url} objects). No
        // touching of window globals (some sites boobytrap them and break their own player when read).
        // Targeted: find each HLS url, then read the quality from its immediate enclosing object. This
        // avoids scanning the whole (multi-MB) document for every JSON object.
        const out = {}, d = { htmlLen: 0, hits: 0 };
        const push = (q, u) => {
          const h = parseInt(q, 10);
          if (h >= 100 && h <= 4320 && /\.m3u8/.test(u) && out[h] === undefined) out[h] = String(u);
        };
        try {
          const html = document.documentElement.outerHTML; d.htmlLen = html.length;
          const urlRe = /"(?:videoUrl|url|src|file|manifest)"\s*:\s*"([^"]*\.m3u8[^"]*)"/g;
          let m;
          while ((m = urlRe.exec(html))) {
            d.hits++;
            let a = m.index; const lo = Math.max(0, m.index - 2000);
            while (a > lo && html[a] !== "{") a--;
            let b = m.index; const hi = Math.min(html.length, m.index + 2000);
            while (b < hi && html[b] !== "}") b++;
            const o = html.slice(a, b + 1);
            const q = o.match(/"(?:quality|label|res|height)"\s*:\s*"?(\d{3,4})p?"?/);
            if (q) { try { push(q[1], JSON.parse('"' + m[1] + '"')); } catch { push(q[1], m[1].replace(/\\\//g, "/")); } }
          }
          // Some players don't inline the m3u8 URLs; mediaDefinitions[].videoUrl points at a remote list
          // endpoint (.../media/hls/?s=...) that returns the per-quality URLs only when fetched. Fetch it
          // right here in the page: it's same-origin, so the browser attaches the session cookie itself and
          // the helper never handles it. Only when nothing was inlined.
          if (!Object.keys(out).length) {
            const rm = html.match(/"videoUrl"\s*:\s*"([^"]*?\\?\/media\\?\/hls\\?\/[^"]*?)"/);
            if (rm) {
              let ru; try { ru = JSON.parse('"' + rm[1] + '"'); } catch { ru = rm[1].replace(/\\\//g, "/"); }
              try {
                const resp = await fetch(ru, { credentials: "include" });
                const arr = await resp.json();
                for (const it of (Array.isArray(arr) ? arr : [])) {
                  const h = parseInt(it && it.quality, 10);
                  if (h >= 100 && h <= 4320 && it && typeof it.videoUrl === "string" && out[h] === undefined) out[h] = it.videoUrl;
                }
                d.resolved = Object.keys(out).length;
              } catch (e) { d.rerr = String(e).slice(0, 50); }
            }
          }
        } catch (e) { d.err = String(e).slice(0, 60); }
        return { out, d };
      },
    });
    const r = (res && res[0] && res[0].result) || {};
    return { ladder: r.out || {}, diag: Object.assign(diag, r.d || {}) };
  } catch (e) { diag.execErr = String(e).slice(0, 80); return { ladder: {}, diag }; }
}

async function loadQualities() {
  qCtx.quality.matrix = []; qCtx.quality.qualities = [];   // keep the picked value across stop/re-cast
  setPickQSpin(true);                                      // show it's loading so the menu isn't opened empty
  try {
    let body = "url=" + encodeURIComponent(activeUrl || "");
    if (!activeUrl || !isSupported(activeUrl)) {
      // not a streamlink-resolvable page: read the sniffed HLS sources; the helper finds the master among
      // them and lists its variants, plus reads any full ladder the watch page inlines in its HTML.
      const tb = await activeTab();
      // The sniffed sources and the page-ladder read are independent; run them together so the page scan
      // overlaps the background wakeup instead of stacking in series.
      const [det, lr] = await Promise.all([
        browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null),
        readPageLadder(tb.id),                    // the full ladder read straight from the loaded page
      ]);
      // instant: the background precomputes this tab's qualities as the page plays, so show that cached
      // list right away (like the already-warm device list). The refresh below still runs so a rendition
      // that appeared after the precompute lands too.
      const pc = det && det.qualities;
      if (pc && (pc.qualities || []).length) {
        qCtx.quality.qualities = pc.qualities;
        qCtx.quality.matrix = pc.matrix || [];
        if (!qValid("quality")) qCtx.quality.value = "best";
        qSyncTrig("quality"); qRefresh("quality"); setPickQSpin(false);
      }
      const srcs = ((det && det.sources) || []).filter(s => s.type === "hls" || s.type === "dash");
      if (!srcs.length) {
        if (!(qCtx.quality.qualities || []).length) { qCtx.quality.value = "best"; qSyncTrig("quality"); }
        return;
      }
      const hs = {};   // Referer/Origin/UA that the host needs to serve the master (never the Cookie, in a URL)
      for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(srcs[0].headers, k); if (v) hs[k] = v; }
      body = "url=" + encodeURIComponent(srcs[0].url)
           + "&h=" + encodeURIComponent(JSON.stringify(hs))
           + "&urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url)))
           + "&ladder=" + encodeURIComponent(JSON.stringify(lr.ladder || {}))
           + "&ldiag=" + encodeURIComponent(JSON.stringify(lr.diag || {}));
    }
    let res;
    try { res = await call("/qualities", { method: "POST", body }); }
    catch { return; }
    qCtx.quality.matrix = res.matrix || [];
    qCtx.quality.qualities = res.qualities || [];
    if (!qValid("quality")) qCtx.quality.value = "best";     // the pick isn't offered by this source
    qSyncTrig("quality");
    qRefresh("quality");
  } finally {
    setPickQSpin(false);
  }
}

// ---- generic-site discovery (optional webRequest + <all_urls>, granted from the popup) ----
// DETECT_PERM is defined in constants.js (loaded first in popup.html).
async function hasDetectPermission() {
  try { return await browser.permissions.contains(DETECT_PERM); } catch { return false; }
}
async function refreshDetectUI() {
  $("enableDetect").hidden = await hasDetectPermission();
}
async function enableDetection() {
  let granted = false;
  try { granted = await browser.permissions.request(DETECT_PERM); } catch {}
  await refreshDetectUI();
  if (granted) notify(t("detectEnabledReload"));
}
async function detectedSource(tabId) {
  try {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId });
    return (det && det.sources && det.sources[0]) || null;
  } catch { return null; }
}
// Every HLS source the sniffer captured for the tab (newest-first). The player fetches the master once
// then rides a variant, so the master is usually in here alongside the variant; the helper picks it out
// to list qualities and to cast adaptive / paired audio+video.
async function detectedHlsSources(tabId) {
  try {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId });
    return ((det && det.sources) || []).filter(s => s.type === "hls");
  } catch { return []; }
}
// live "source detected" indicator for unknown sites, so the user sees the sniffer working
async function updateSourceStatus() {
  const st = $("status");
  const tb = await activeTab();
  const url = tb.url || "";
  if (!url || isSupported(url)) { st.textContent = ""; return; }
  if (!(await hasDetectPermission())) { st.textContent = ""; return; }   // enableDetect button covers this
  const src = await detectedSource(tb.id);
  st.textContent = src ? `${t("sourceDetected")} (${src.type.toUpperCase()})` : t("sourceNone");
}

// A stream address supplied in the picker, for a page whose media the sniffer cannot reach. Only
// counts while the field is showing, so a leftover value can't silently override a normal cast.
function manualMedia() {
  const row = $("manualRow"), inp = $("manualUrl");
  const v = row && !row.hidden && inp ? inp.value.trim() : "";
  return /^https?:\/\//i.test(v) ? v : "";
}

// What the page's own <video> elements point at, for a source that never crossed the wire. Only an
// ordinary address is usable: a MediaSource-fed element carries a blob: url, a buffer inside that
// page, which can be neither re-fetched nor opened by a target. The largest element across every
// reachable frame wins (players commonly live in an embed); blobOnly = a video exists, unreachable.
async function readPageMedia(tabId) {
  if (!(browser.scripting && browser.scripting.executeScript)) return { url: "", blobOnly: false };
  const probe = () => {
    // A live edge and a recording look alike from the media element: on a stream that has run for
    // hours with its whole window seekable, the runtime and the seekable end both sit still while
    // playback advances. The page's player answers for what it is showing now. The page's own
    // markup (isLiveBroadcast without an endDate) describes what the page first loaded, which on a
    // site that moves between videos without reloading can be another video altogether, so it is
    // read only when the player answers nothing. The player's live styling is the last word.
    const mp = document.querySelector('#movie_player');
    let live = false, liveSrc = "";
    try {
      const pr = mp && mp.getPlayerResponse ? mp.getPlayerResponse() : null;
      const vd = pr && pr.videoDetails;
      if (vd) { live = !!vd.isLive; liveSrc = "p"; }
    } catch (e) {}
    if (!liveSrc) {
      const lb = document.querySelector('meta[itemprop="isLiveBroadcast"]');
      if (lb) {
        live = String(lb.content || "").toLowerCase() !== "false"
               && !document.querySelector('meta[itemprop="endDate"]');
        liveSrc = "m";
      }
    }
    if (!live && mp && mp.classList && mp.classList.contains("ytp-live")) { live = true; liveSrc += "c"; }
    // A running broadcast's media element reports a runtime that is a placeholder, so how far behind
    // the edge it is being watched cannot be taken from it: on one stream it read as 188 days, on
    // another as fourteen hours, and neither moved with playback. The page's own player keeps the
    // seekable bounds that do mean something, and says whether it is sitting at the edge at all.
    let behind = 0, atEdge = false, dvrWindow = 0;
    try {
      const ps = mp && mp.getProgressState ? mp.getProgressState() : null;
      if (ps && isFinite(ps.seekableEnd) && isFinite(ps.current)) {
        behind = Math.max(0, ps.seekableEnd - ps.current);
        dvrWindow = Math.max(0, ps.seekableEnd - (ps.seekableStart || 0));
        atEdge = !!ps.isAtLiveHead;
      }
    } catch (e) {}
    // The address comes from the largest element with an ordinary one. The position comes from
    // the element that is playing, else the largest: a page that moves between a broadcast and a
    // recording of it can keep both elements around, the same size, the idle one at zero.
    let best = "", bestArea = -1, blobOnly = false, bestT = 0, bestD = 0, el = null, elScore = -1;
    for (const v of document.querySelectorAll("video")) {
      const s = v.currentSrc || v.src || "";
      if (!s) continue;
      const a = (v.videoWidth || v.clientWidth || 0) * (v.videoHeight || v.clientHeight || 0);
      if (/^https?:\/\//i.test(s)) {
        if (a > bestArea) { bestArea = a; best = s; }
      } else {
        blobOnly = true;                       // a MediaSource src still reports a usable position
      }
      const score = (!v.paused && v.readyState >= 2 ? 1e12 : 0) + a;
      if (score > elScore) { elScore = score; el = v; bestT = v.currentTime || 0; bestD = v.duration || 0; }
    }
    // Away from the player above, the element itself says what it is showing. A running broadcast
    // reports no runtime, or a placeholder of months, and its seekable range is the window it can
    // move through, the range's end being its live edge; its position counts from wherever
    // playback began. A recording reports its runtime, and its position is a point of it.
    if (!mp && el) {
      if (bestD === Infinity || bestD > 1e7) {
        live = true; liveSrc = "e"; atEdge = true;
        try {
          const sk = el.seekable;
          if (sk && sk.length) {
            const end = sk.end(sk.length - 1);
            behind = Math.max(0, end - (el.currentTime || 0));
            dvrWindow = Math.max(0, end - sk.start(0));
            // Bounds as long as the runtime placeholder say nothing about where the edge is.
            if (!isFinite(behind) || behind > 259200) { behind = 0; dvrWindow = 0; }
            atEdge = behind < 12;
          }
        } catch (e) {}
      } else if (bestD > 0) {
        live = false; liveSrc = "e";
      }
    }
    // The page's own preview image, for the card a cast can show.
    let og = "";
    try {
      const im = document.querySelector('meta[property="og:image"], meta[name="twitter:image"]');
      og = (im && im.content) || "";
    } catch (e) {}
    return { url: best, area: bestArea, blobOnly, t: bestT, d: bestD, live, liveSrc, behind, atEdge, dvrWindow, og };
  };
  // In the page's own world, where a player that answers for its live bounds is reachable: those are
  // methods the page script hangs on its element, and an isolated world sees the element without
  // them. The media element itself reads the same either way, so a world that cannot be had costs
  // only the live bounds.
  // The page's own frame first, which is where the player of every site handled here lives; the
  // frames inside it only when that one shows no video, since a page can carry dozens of them and
  // reaching into each is what makes the reading slow.
  let res, err = "";
  const why = (e) => String((e && e.message) || e).slice(0, 60);
  const hasVideo = (rs) => (rs || []).some((f) => f && f.result && (f.result.url || f.result.blobOnly));
  try {
    res = await browser.scripting.executeScript({ target: { tabId }, world: "MAIN", func: probe });
    if (!hasVideo(res)) {
      res = await browser.scripting.executeScript({ target: { tabId, allFrames: true }, world: "MAIN", func: probe });
    }
  } catch (e1) {
    err = why(e1);
    try {
      res = await browser.scripting.executeScript({ target: { tabId }, func: probe });
      if (!hasVideo(res)) {
        res = await browser.scripting.executeScript({ target: { tabId, allFrames: true }, func: probe });
      }
    } catch (e4) { return { url: "", blobOnly: false, err: err + "|" + why(e4) }; }
  }
  let url = "", area = -1, blobOnly = false, t = 0, d = 0, live = false, liveSrc = "", og = "";
  let behind = 0, atEdge = false, dvrWindow = 0;
  for (const f of res || []) {
    const r = f && f.result;
    if (!r) continue;
    if (r.og && !og) og = r.og;
    if (r.url && r.area > area) { area = r.area; url = r.url; }
    if (r.t > t) { t = r.t; d = r.d || 0; }   // the runtime of the frame the position came from
    blobOnly = blobOnly || !!r.blobOnly;
    if (r.live && !live) { live = true; liveSrc = r.liveSrc || ""; }   // the frame carrying the page's own player is the one that knows
    if (r.behind > behind) { behind = r.behind; atEdge = !!r.atEdge; }
    else if (r.atEdge) atEdge = true;
    // The page reports the window wherever its player sits, the edge included, where how far behind
    // it is reads as zero.
    if ((r.dvrWindow || 0) > dvrWindow) dvrWindow = r.dvrWindow;
  }
  // A running broadcast whose element reports a finite runtime is one whose runtime is the end of
  // what has arrived so far: it grows in step with the clock, and the position sits a few seconds
  // short of it. Two readings a few seconds apart tell it from a video, which keeps its runtime.
  const now = Date.now();
  if (!live && Number.isFinite(d) && d > 0 && probeSeen.at && now - probeSeen.at >= 1500) {
    const grew = d - probeSeen.d, dt = (now - probeSeen.at) / 1000;
    if (grew >= 0.7 * dt && grew <= 1.5 * dt + 2 && d - t < 60) {
      live = true; liveSrc = (liveSrc || "e") + "g";
      behind = Math.max(0, d - t); atEdge = behind < 12; dvrWindow = 0;
    }
  }
  probeSeen = { d, t, at: now };
  return { url, blobOnly, t, d, live, liveSrc, behind, atEdge, dvrWindow, og, err, frames: (res || []).length };
}
let probeSeen = { d: 0, t: 0, at: 0 };   // the last reading of the page's player, for the growth check above

// Read off the path, so a signed query string does not hide the extension.
function isHlsPlaylist(u) {
  let p;
  try { p = new URL(u).pathname.toLowerCase(); } catch { return false; }
  return p.endsWith(".m3u8") || p.endsWith(".m3u");
}

// The button casts whichever source is in play, so its label follows the field.
function syncCastLabel() {
  $("castBtn").textContent = manualMedia() ? tOr("castUrlButton", "Cast this URL")
                                           : tOr("castButton", "Cast this tab");
}

// The site an address belongs to, as near to the browser's rule as a short list allows: the last two
// labels of its host name, or the last three under a two-letter country code whose second level is a
// generic one (example.co.uk, example.com.ar). Under a shared domain (CDNs, object storage, static
// hosting, where unrelated parties each get a host name) and for an IP address, the site is the host
// itself. The helper's _site_of groups addresses the same way; keep the two in step.
const GENERIC_SLD = ["ac", "biz", "co", "com", "edu", "go", "gob", "gov", "info", "int", "ltd", "me", "mil",
                     "ne", "net", "nic", "nom", "or", "org", "plc", "sch"];
const SHARED_DOMAINS = ["akamai.net", "akamaihd.net", "akamaized.net", "amazonaws.com", "appspot.com",
  "azureedge.net", "azurefd.net", "b-cdn.net", "backblazeb2.com", "blogspot.com", "cdn77.org",
  "cloudflarestorage.com", "cloudfront.net", "digitaloceanspaces.com", "edgekey.net", "edgesuite.net",
  "fastly.net", "fastlylb.net", "firebaseapp.com", "fly.dev", "github.io", "githubusercontent.com",
  "gitlab.io", "googleapis.com", "googleusercontent.com", "googlevideo.com", "herokuapp.com", "llnwd.net",
  "myshopify.com", "netlify.app", "ngrok-free.app", "ngrok.io", "onrender.com", "pages.dev", "r2.dev",
  "trycloudflare.com", "vercel.app", "wasabisys.com", "web.app", "windows.net", "workers.dev"];
function siteOf(u) {
  let h = "";
  try { h = new URL(u).hostname.toLowerCase().replace(/\.$/, ""); } catch { return ""; }
  if (!h || h.includes(":") || h.startsWith("[") || /^[0-9.]+$/.test(h)) return h;
  if (SHARED_DOMAINS.some(d => h === d || h.endsWith("." + d))) return h;
  const p = h.split(".");
  const n = p.length >= 3 && p[p.length - 1].length === 2 && GENERIC_SLD.includes(p[p.length - 2]) ? 3 : 2;
  return p.slice(-n).join(".");
}

// replace: cast this tab in place of the running cast, on the device that cast plays on
async function castCurrentTab(opts = {}) {
  const replace = !!opts.replace;
  const picked = selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  const dev = replace ? (castingDev || picked) : picked;
  if (!dev) return;
  $("castBtn").disabled = true;
  const tb = await activeTab();
  const url = tb.url || "";
  const quality = qCtx.quality.value || "best";
  let media = "", headers = "", medias = "", ladder = "", dvrRec = "", pgNote = "", pageImage = "";
  let castOpts = {};
  try { castOpts = await browser.storage.local.get(["castMeta", "castOthers", "castAwake"]); } catch {}
  const supplied = manualMedia();
  // A supplied address is unrelated to the open page, so the tab's title names the wrong thing; sent
  // empty, the helper reads a title off the page url, which is the tab again. So send a fixed label.
  const what = supplied ? tOr("manualTitle", "Stream") : ((tb.title || "").trim() || url);
  if (supplied) {
    media = supplied;
    // The source list is what has the helper read the stream from its content, so an on-demand one
    // keeps its seek bar (a bare media url is treated as live). The list is read as HLS playlists:
    // a direct file or a DASH manifest in it would be served through the wrong proxy.
    if (isHlsPlaylist(supplied)) medias = JSON.stringify([supplied]);
    // Carry over the headers the sniffer captured on this tab. A host that checks Referer or Origin
    // refuses a request arriving without them, so the address alone is not enough to fetch it. The
    // Cookie goes along only from a source of the same site as the address: a browser sends a site's
    // cookies to that site alone.
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    const withHeaders = (det && det.sources || []).filter(s => s.headers && Object.keys(s.headers).length);
    const sameSite = withHeaders.find(s => siteOf(s.url) === siteOf(supplied));
    const seen = sameSite || withHeaders[0];
    const hs = Object.assign({}, (seen && seen.headers) || {});
    if (!sameSite) for (const k of Object.keys(hs)) if (k.toLowerCase() === "cookie") delete hs[k];
    headers = JSON.stringify(hs);
  } else if (!isSupported(url)) {
    // unknown site -> use the media the background sniffer captured. Prefer the HLS sources (the helper
    // casts the master among them); fall back to any single sniffed source (e.g. a direct file).
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    const hls = ((det && det.sources) || []).filter(s => s.type === "hls");
    const src = hls[0] || (det && det.sources && det.sources[0]) || null;
    if (!src) {
      // Nothing crossed the wire; ask the page what its own elements point at.
      const el = await readPageMedia(tb.id);
      pageImage = el.og || "";
      if (!el.url) {
        castEnabled();
        notify(el.blobOnly
          ? tOr("errBlobSource", "This page's video has no address that can be cast.")
          : ((await hasDetectPermission()) ? t("noSourceFound") : t("enableDetectHint")));
        return;
      }
      media = el.url;
    } else {
      media = src.url;
      headers = JSON.stringify(src.headers || {});
      if (hls.length) medias = JSON.stringify(hls.map(s => s.url));
      // per-quality URLs read from the page (inline, or resolved in-page from a remote list endpoint) so a
      // picked quality can be cast by its own url. For a remote list this re-fetches -> fresh, unexpired urls.
      ladder = JSON.stringify((await readPageLadder(tb.id)).ladder || {});
    }
  } else {
    // A helper-resolved page may also expose a recording of the ongoing broadcast, which its player
    // fetches over the wire once the viewer rewinds. Every sniffed playlist goes along as a candidate;
    // the helper tells the recording apart from the live window by content, and only then offers a
    // rewind. Watching live stays on the low-latency edge either way.
    dvrRec = await tabRecording(tb.id);
    // Read the page again now: what it shows may have moved since the picker was drawn, and a
    // popup opened onto a running cast never drew it at all.
    const pm = await readPageMedia(tb.id);
    pageLive = !!pm.live;
    pageBehind = pageLive && !pm.atEdge ? (pm.behind || 0) : 0;
    pageWindow = pageLive ? (pm.dvrWindow || 0) : 0;
    pgNote = pageNote(pm);
    pageImage = pm.og || "";
  }
  // A YouTube broadcast that keeps a window behind its edge is cast as that window wherever the page
  // sits, so the television can move back through it even when the cast opens at the edge.
  const castWindow = !dvrRec && !supplied && pageWindow > 0
    && (castBehind > 0 || (pageLive && replayableLive(url)));
  try {
    // POST: the captured request headers (incl. Cookie) go in the body, never the URL/query.
    const body =
      `url=${encodeURIComponent(url)}&device=${encodeURIComponent(dev.host)}` +
      `&name=${encodeURIComponent(dev.name)}&title=${encodeURIComponent(what)}` +
      `&quality=${encodeURIComponent(quality)}&kind=${encodeURIComponent(dev.kind || "dlna")}` +
      (media ? `&media=${encodeURIComponent(media)}&headers=${encodeURIComponent(headers)}` : ``) +
      (medias ? `&medias=${encodeURIComponent(medias)}` : ``) +
      (ladder ? `&ladder=${encodeURIComponent(ladder)}` : ``) +
      (dvrRec ? `&dvrrec=${encodeURIComponent(dvrRec)}` : ``) +
      (dvrRec && castFrom >= 0 ? `&dvrstart=${Math.floor(castFrom)}` : ``) +
      (!dvrRec && castFrom > 0 ? `&start=${Math.floor(castFrom)}` : ``) +
      (!dvrRec && castBehind > 0 ? `&behind=${Math.floor(castBehind)}` : ``) +
      (castWindow ? `&window=${Math.floor(pageWindow)}` : ``) +
      // what the page reported, for the helper's log
      (pgNote ? `&pg=${encodeURIComponent(pgNote)}` : ``) +
      // what the cast shows the other devices on the network, and whether they can control it (settings page)
      (castOpts.castMeta ? `&meta=1` : ``) +
      (castOpts.castMeta && pageImage ? `&thumb=${encodeURIComponent(pageImage)}` : ``) +
      (castOpts.castOthers ? `&others=1` : ``) +
      (castOpts.castAwake === false ? `&awake=0` : ``) +
      // a quality the viewer picked while casting holds: the helper never steps it down
      (recastHold ? `&hold=1` : ``) +
      (replace ? `&replace=1` : ``);
    castFrom = -1; castBehind = 0;      // consumed: a later plain cast opens on the live edge
    recastHold = false;
    const r = await call("/cast", { method: "POST", body });
    if (r.ok) {
      // remember this cast's quality list extension-wide so the cast view shows it in any window/tab
      // without re-deriving it (the renditions don't change for the life of the cast).
      try { await browser.storage.session.set({ castQuals: { url: r.url || url, manual: !!supplied,
        qualities: supplied ? [] : (qCtx.quality.qualities || []) } }); } catch {}
      showCasting(r.name || dev.name, whatOf(r) || what, r.url || url, r.quality || quality,
                  { host: dev.host, name: dev.name, kind: dev.kind || "dlna" });
    }
    else { castEnabled(); notify(castFailMsg(r), "err"); }
  } catch (e) {
    castEnabled(); notify(e && e.unauthorized ? t("needTokenHint") : t("errNoHelper"), "err");
  }
}

async function stopCast() {
  try { await call("/stop"); } catch {}
  try { await browser.storage.session.remove("castQuals"); } catch {}   // the cached quality list is stale now
  await showPicker();
}

$("castBtn").addEventListener("click", () => castCurrentTab());
$("replaceBtn").addEventListener("click", async () => {
  $("replaceBtn").disabled = true;
  suppressUntil = Date.now() + RECAST_SUPPRESS_MS;   // the old cast stops before the new one is up
  qCtx.quality.value = "best"; qCtx.quality.qualities = [];   // the old video's qualities don't apply to this one
  await castCurrentTab({ replace: true });
  $("replaceBtn").disabled = false;
});
$("quality").addEventListener("click", () => qToggleMenu("quality", () => {}));
$("castQuality").addEventListener("click", () => qToggleMenu("castQuality", changeCastQuality));
document.addEventListener("click", (e) => {   // click outside a trigger/menu closes any open menu
  if (e.target.closest(".qtrig") || e.target.closest(".qmenu") || e.target.closest("#soundBtn")) return;
  $("soundMenu").hidden = true;
  $("qualityMenu").hidden = true; $("castQualityMenu").hidden = true;
}, true);
$("enableDetect").addEventListener("click", enableDetection);
$("stopBtn").addEventListener("click", stopCast);
$("autoUp").addEventListener("click", backUpQuality);
$("retryHelper").addEventListener("click", init);
$("getHelper").addEventListener("click", () => browser.tabs.create({ url: SITE_URL }));
$("openOptions").addEventListener("click", () => browser.runtime.openOptionsPage());
$("manualToggle").addEventListener("click", () => {
  const row = $("manualRow");
  row.hidden = !row.hidden;
  if (!row.hidden) $("manualUrl").focus();
  syncCastLabel();
});
$("manualUrl").addEventListener("input", syncCastLabel);
$("manualPaste").addEventListener("click", async () => {
  try { $("manualUrl").value = (await navigator.clipboard.readText()).trim(); }
  catch { $("manualUrl").focus(); }   // clipboard read blocked -> the keyboard paste still works
  syncCastLabel();
});
$("startAtZero").addEventListener("click", () => {
  // The beginning of a window kept behind a live edge is however far back the source reaches, asked
  // for as more distance than any broadcast has; a recording's beginning is its moment zero.
  if (pageLive && !recUrl) { castBehind = FROM_THE_TOP; castFrom = -1; } else { castFrom = 0; castBehind = 0; }
  castCurrentTab();
});
$("startLive").addEventListener("click", () => { castFrom = -1; castBehind = 0; castCurrentTab(); });
$("startAtHere").addEventListener("click", () => {
  if (pageLive) { castBehind = pageBehind; castFrom = -1; } else { castFrom = pagePos; }
  castCurrentTab();
});
// A recorded video the device lets the bar move through goes to a moment as the bar does, within the
// load that is playing. False when this cast is not one, so the caller asks for a load there.
function jumpTo(sec) {
  const p = player.now;
  if (!castSeekable || castReplay || !p || p.live || !p.seek) return false;
  moveTo(sec);
  return true;
}
// A cast with a recording behind it is switched onto that recording at a moment; one carrying its
// own timeline is asked for a moment of what it is already playing. Same two points, different verb.
function rewindTo(sec) {
  const at = Math.max(0, Math.floor(sec));
  return castSeekable ? `/rewind?seek=1&t=${at}` : `/rewind?t=${at}`;
}
// Following the page on a replay is not a move within what is playing: the replay is anchored again,
// this time where the page is, and starts over from there. Its beginning is the same request with
// more distance asked for than any broadcast has, which the helper answers with the oldest moment
// the source still keeps.
function rewindFollow(sec) {
  return `/rewind?behind=${Math.max(0, Math.floor(sec))}`;
}
const FROM_THE_TOP = 864000;   // further back than any window reaches, so it lands on its oldest
$("rewindStart").addEventListener("click", async () => {
  if (jumpTo(0)) return;
  try { await call(castReplay ? rewindFollow(FROM_THE_TOP) : rewindTo(0)); }
  catch { notify(t("errNoHelper"), "err"); }
});
$("rewindHere").addEventListener("click", async () => {
  // A page that answers how far behind the edge it sits names the point by that distance; one that
  // answers only its own time names it by that time, which a window over a recording counts the same way.
  if (jumpTo(pagePos)) return;
  try { await call(castReplay && castBehindNow > 0 ? rewindFollow(castBehindNow) : rewindTo(pagePos)); }
  catch { notify(t("errNoHelper"), "err"); }
});
$("backLive").addEventListener("click", async () => {
  // On a replay the edge is a point of the window like any other, reached by asking for no distance
  // behind it; on a cast with a recording it is the other source, and switching back to it.
  try { await call(castReplay ? rewindFollow(0) : "/rewind?live=1"); }
  catch { notify(t("errNoHelper"), "err"); }
});
$("notice").addEventListener("click", () => { $("notice").hidden = true; clearTimeout(noticeTimer); });
$("helperOld").addEventListener("click", (e) => {
  e.preventDefault();
  if (updatingHelper) return;
  if (helperUpdateReady) updateHelperNow();
  else browser.tabs.create({ url: SITE_URL + "#update" });
});

// boot
localize();
initTheme();
(async () => {
  const st = await browser.storage.local.get(["token"]);
  authToken = st.token || "";
  init();
})();
