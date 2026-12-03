#!/usr/bin/env python3
"""Arylic keeper: makes Arylic (LinkPlay) speakers plug-and-play.

Every few seconds it checks each speaker over the LinkPlay HTTP API.
When a speaker is powered on and reachable it:
  * sets its volume once (so knob/app changes don't stick week to week),
  * joins it to the group leader so all speakers stay in sync,
  * fades the configured stream in during play hours,
  * fades it out and stops it outside them.

A web page (control_port, default 8090) has Play/Stop overrides and a Settings
page that edits everything in the config and applies it without a restart.

Standard library only. Config: config.json next to this file, or the path in
ARYLIC_KEEPER_CONFIG. Run with --dry-run to print actions without sending them.
"""
import copy
import datetime as dt
import html
import http.server
import ipaddress
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

DRY_RUN = "--dry-run" in sys.argv
ONCE = "--once" in sys.argv

HERE = os.path.dirname(os.path.abspath(globals().get("__file__", "./x")))  # no __file__ when embedded in compose
CONFIG_PATH = os.environ.get("ARYLIC_KEEPER_CONFIG") or os.path.join(HERE, "config.json")
STATE_PATH = os.environ.get("ARYLIC_KEEPER_STATE") or os.path.join(os.path.dirname(CONFIG_PATH), "state.json")
WAKE = threading.Event()  # set by the web page so changes apply right away
LOCK = threading.Lock()
STATE = {"override": None}  # {"mode": "on"|"off", "until": ISO time} or None

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_LABELS = dict(zip(DAYS, ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]))
MAX_SPEAKERS = 6
MAX_WINDOWS = 5

DEFAULT_CONFIG = {
    "title": "Foyer & Outside Music",
    "stream_url": "http://streaming.live365.com/a03402",
    "stream_name": "Christian Praise Worship Radio (Live365)",
    "source": "stream_usb",
    "usb_shuffle": True,
    "speakers": [],
    "group": True,
    "play_hours": [{"days": "sun", "start": "07:00", "end": "14:00"}],
    "stop_outside_hours": True,
    "disable_voice_prompt": True,
    "fade_in_seconds": 6,
    "fade_out_seconds": 6,
    "poll_seconds": 10,
    "control_port": 8090,
}

RETRY_AFTER = {}  # speaker ip -> time before which we don't try starting again
SWITCH_AFTER = {}  # speaker ip -> time before which we don't retry a failed Hype/Radio switch
CFG = {}        # live config; replaced as a whole when Settings are saved
SPEAKERS = []   # live Speaker objects built from CFG


def log(msg):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def load_state():
    try:
        with open(STATE_PATH) as f:
            STATE.update(json.load(f))
    except (OSError, ValueError):
        pass


def save_state():
    try:
        write_json(STATE_PATH, STATE)
    except OSError as e:
        log(f"could not save state: {e!r}")


def api(ip, command, timeout=3):
    """Call a LinkPlay httpapi command. Returns parsed JSON, raw text, or None if unreachable."""
    url = f"http://{ip}/httpapi.asp?command={urllib.parse.quote(command, safe=':/?=&.,_-')}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            text = r.read().decode("utf-8", "replace").strip()
    except Exception:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def send(ip, command):
    if DRY_RUN:
        log(f"  [dry-run] {ip} <- {command}")
        return "OK"
    return api(ip, command, timeout=6)


# ---------------------------------------------------------------- schedule

def expand_days(spec):
    days = set()
    for part in (spec or "mon-sun").lower().split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            i, j = DAYS.index(a), DAYS.index(b)
            rng = range(i, j + 1) if i <= j else list(range(i, 7)) + list(range(0, j + 1))
            days.update(DAYS[k] for k in rng)
        elif part:
            days.add(part)
    return days


def in_play_hours(cfg, now=None):
    """play_hours: list of {"days": "sun" / "mon-fri" / "sat,sun", "start": "07:00", "end": "14:00"}.
    Empty means always on."""
    windows = cfg.get("play_hours") or []
    if not windows:
        return True
    now = now or dt.datetime.now()
    today, hm = DAYS[now.weekday()], now.strftime("%H:%M")
    return any(today in expand_days(w.get("days")) and w.get("start", "00:00") <= hm < w.get("end", "24:00")
               for w in windows)


def should_play(cfg, now=None):
    """Returns (play?, reason). A manual override beats the schedule until it expires."""
    now = now or dt.datetime.now()
    with LOCK:
        ov = STATE.get("override")
        if ov and dt.datetime.fromisoformat(ov["until"]) <= now:
            log("override expired, back to schedule")
            STATE["override"] = ov = None
            save_state()
    if ov:
        until = dt.datetime.fromisoformat(ov["until"])
        label = "on" if ov["mode"] == "on" else "off"
        return ov["mode"] == "on", f"Manual {label} until {until:%a %-I:%M %p}"
    if in_play_hours(cfg, now):
        return True, "On (schedule)"
    return False, "Off (schedule)"


def fmt_time(t):
    return dt.datetime.strptime(t, "%H:%M").strftime("%-I:%M %p").replace(":00", "")


def days_text(spec):
    d = expand_days(spec)
    if d == set(DAYS):
        return "Every day"
    if d == set(DAYS[:5]):
        return "Mon–Fri"
    if d == {"sat", "sun"}:
        return "Sat & Sun"
    return ", ".join(DAY_LABELS[x] for x in DAYS if x in d)


def schedule_text(cfg):
    w = cfg.get("play_hours") or []
    if not w:
        return "always on"
    return "; ".join(f"{days_text(x.get('days'))} {fmt_time(x.get('start', '00:00'))}–{fmt_time(x.get('end', '23:59'))}"
                     for x in w)


# ---------------------------------------------------------------- speakers

class Speaker:
    def __init__(self, conf):
        self.name = conf["name"]
        self.ip = conf["ip"]
        self.volume = conf.get("volume")
        self.online = False
        self.status = None

    def __repr__(self):
        return f"{self.name}({self.ip})"


def ramp(targets, seconds):
    """Step the volume of each (speaker, start, end) together over `seconds`."""
    steps = max(1, int(seconds * 4))  # 4 steps a second is smooth enough on these units
    for i in range(1, steps + 1):
        for s, a, b in targets:
            send(s.ip, f"setPlayerCmd:vol:{round(a + (b - a) * i / steps)}")
        time.sleep(seconds / steps)


SOURCES = {
    "stream": "Internet stream only",
    "stream_usb": "Internet stream, USB drive as backup",
    "usb": "USB drive only",
}
OUR_MODES = {str(m) for m in range(10, 20)}  # LinkPlay playlist modes: 10 = URL stream, 11 = USB drive


def wait_playing(ip, seconds):
    """Poll until the speaker reports 'play'. A stream that can't connect never gets there."""
    end = time.time() + seconds
    while time.time() < end:
        st = api(ip, "getPlayerStatus")
        if isinstance(st, dict) and st.get("status") == "play":
            hush()  # playback starting can also restore the input's saved volume
            return True
        hush()
        time.sleep(0.15 if QUIET else 0.5)  # check often while holding silent, to catch a volume jump fast
    return DRY_RUN


def wait_stopped(ip, seconds):
    """Poll until the speaker no longer reports playing or loading."""
    if DRY_RUN:
        return True
    end = time.time() + seconds
    while time.time() < end:
        st = api(ip, "getPlayerStatus")
        if not (isinstance(st, dict) and st.get("status") in ("play", "load")):
            return True
        time.sleep(0.5)
    return False


def internet_up(ip):
    info = api(ip, "getStatusEx")
    return not (isinstance(info, dict) and info.get("internet") == "0")


QUIET = set()  # speakers being started silently for a fade-in; held at volume 0 until the ramp


def hush():
    """Re-apply volume 0 to speakers being started for a fade-in. Changing input (radio <-> USB)
    makes the speaker jump to that input's saved volume, which would blast before the fade."""
    for ip in list(QUIET):
        send(ip, "setPlayerCmd:vol:0")


def play_usb(cfg, ip):
    """Switch to the USB drive and play its music, looping (shuffled if set)."""
    send(ip, "setPlayerCmd:switchmode:udisk")
    hush()
    time.sleep(1.5)
    hush()
    send(ip, "setPlayerCmd:playLocalList:1")
    hush()
    time.sleep(1)
    send(ip, f"setPlayerCmd:loopmode:{2 if cfg.get('usb_shuffle', True) else 0}")  # 2 shuffle+repeat, 0 repeat all
    return wait_playing(ip, 25)  # a freshly plugged-in drive takes a while to be read


def wanted_kind():
    """'usb' or 'stream' when a Play button asked for a particular source (Hype / Radio), else None."""
    ov = STATE.get("override") or {}
    return ov.get("source") if ov.get("mode") == "on" and ov.get("source") in ("usb", "stream") else None


def source_for(cfg, kind):
    """The source setting to start with: Hype forces the USB drive; Radio uses the stream (keeping
    the USB backup if Settings has it); no request uses Settings as is."""
    if kind == "usb":
        return "usb"
    if kind == "stream":
        return "stream_usb" if cfg.get("source") == "stream_usb" else "stream"
    return cfg.get("source", "stream")


def start_source(cfg, ip, stream, source=None):
    """Start a source. Returns 'stream', 'usb', or None if nothing would play."""
    source = source or cfg.get("source", "stream")
    if source in ("stream", "stream_usb"):
        if source == "stream_usb" and not internet_up(ip):
            log(f"  speaker {ip} reports no internet, using the USB drive")
        else:
            send(ip, f"setPlayerCmd:play:{stream}")
            hush()
            if wait_playing(ip, 12):
                return "stream"
            log(f"  stream didn't start on {ip}" + (", trying the USB drive" if source == "stream_usb" else ""))
            if source == "stream":
                return None
    if play_usb(cfg, ip):
        return "usb"
    log(f"  USB drive didn't play on {ip} (no drive, or no music on it?)")
    return None


def fade_in(cfg, leader, members, stream, source=None):
    """Start silent, wait for audio, then bring each speaker up to its volume. Returns the source started.
    Only the leader is told what to play; grouped members play what the leader sends them, so a
    shuffled USB drive on the leader gives every speaker the same track."""
    secs = float(cfg.get("fade_in_seconds", 6))
    for s in members:
        PENDING_VOLUME.pop(s.ip, None)
        send(s.ip, "setPlayerCmd:vol:0" if secs > 0 else f"setPlayerCmd:vol:{int(s.volume or 50)}")
    if secs > 0:
        QUIET.update(s.ip for s in members)
    try:
        started = start_source(cfg, leader.ip, stream, source)
        if started:
            time.sleep(0.5)
            hush()  # one last time, right before the ramp takes over
    finally:
        QUIET.clear()
    targets = [(s, 0, int(s.volume if s.volume is not None else 50)) for s in members]
    if started and secs > 0:
        ramp(targets, secs)
    elif not started:  # put the volume back so someone using the speaker by hand isn't stuck at zero
        for s, _, v in targets:
            send(s.ip, f"setPlayerCmd:vol:{v}")
    return started


def fade_out(cfg, leader, members):
    """Bring each speaker down from wherever it is, stop, then put the volume back for next time."""
    secs = float(cfg.get("fade_out_seconds", 6))
    targets = []
    for s in members:
        st = api(s.ip, "getPlayerStatus")
        cur = int(st.get("vol", 0)) if isinstance(st, dict) else 0
        targets.append((s, cur, 0))
    if secs > 0:
        ramp(targets, secs)
    send(leader.ip, "setPlayerCmd:stop")
    for s, _, _ in targets:
        if not wait_stopped(s.ip, 10):
            send(s.ip, "setPlayerCmd:stop")
    if secs > 0:
        # Leave the volume at 0. These speakers report "stopped" while the stream is still
        # audibly draining, so putting the volume back now brings the music back at full level.
        # tick() puts it back RESTORE_DELAY seconds later if the speaker is still quiet; the next
        # fade-in starts from 0 regardless.
        due = time.time() + RESTORE_DELAY
        for s, cur, _ in targets:
            PENDING_VOLUME[s.ip] = (due, int(s.volume if s.volume is not None else cur))


RESTORE_DELAY = 30
PENDING_VOLUME = {}  # ip -> (when, volume): volume to put back after a fade-out


def restore_pending_volumes(speakers):
    now = time.time()
    for s in speakers:
        due = PENDING_VOLUME.get(s.ip)
        if not due or not s.online or now < due[0]:
            continue
        if (s.status or {}).get("status") in ("play", "load"):
            PENDING_VOLUME.pop(s.ip)  # something else is playing now; leave its volume alone
            continue
        send(s.ip, f"setPlayerCmd:vol:{due[1]}")
        PENDING_VOLUME.pop(s.ip)


def tick(cfg, speakers):
    if not speakers:
        return
    stream = cfg["stream_url"]
    playing_allowed, _ = should_play(cfg)
    manual_off = (STATE.get("override") or {}).get("mode") == "off"
    leader = speakers[0]  # first speaker in the list leads the group

    # 1. Reachability + first-contact setup
    for s in speakers:
        status = api(s.ip, "getPlayerStatus", timeout=1.5)  # short: an unplugged speaker shouldn't delay the buttons
        was_online = s.online
        s.online = isinstance(status, dict)
        s.status = status if s.online else None
        if s.online and not was_online:
            log(f"{s} came online")
            if cfg.get("disable_voice_prompt", True):
                send(s.ip, "PromptDisable")
            if s.volume is not None:
                send(s.ip, f"setPlayerCmd:vol:{int(s.volume)}")
        elif was_online and not s.online:
            log(f"{s} went offline")

    online = [s for s in speakers if s.online]
    if not online:
        return
    restore_pending_volumes(online)

    # 2. Grouping: everyone joins the leader when the leader is up
    group = cfg.get("group", True) and len(speakers) > 1
    if group and leader.online:
        slaves = api(leader.ip, "multiroom:getSlaveList") or {}
        joined = {x.get("ip") for x in (slaves.get("slave_list") or [])} if isinstance(slaves, dict) else set()
        for s in online:
            if s is leader or s.ip in joined:
                continue
            log(f"{s} joining group led by {leader}")
            send(s.ip, f"ConnectMasterAp:JoinGroupMaster:eth{leader.ip}:wifi0.0.0.0")
            if s.volume is not None:
                time.sleep(2)
                send(s.ip, f"setPlayerCmd:vol:{int(s.volume)}")

    # 3. Play/stop. With grouping, only the leader is driven (members follow).
    #    If the leader is offline, each member plays on its own until it returns.
    drive = [leader] if (group and leader.online) else online
    ours = STATE.setdefault("ours", {})        # speakers we started, so we only ever stop our own music
    playing_src = STATE.setdefault("source_now", {})  # what we started on each: "stream" or "usb"
    now = time.time()
    kind = wanted_kind()  # Hype ("usb") or Radio ("stream") button, if one was pressed
    source = source_for(cfg, kind)

    def mark_started(s, members, started):
        ours[s.ip], playing_src[s.ip] = True, started
        for m in members:  # so /api/status says "playing" now, not at the next poll
            m.status = dict(m.status or {}, status="play", mode="10" if started == "stream" else "11")
            ours[m.ip] = True
            playing_src[m.ip] = started

    for s in drive:
        members = online if (group and s is leader) else [s]  # group members fade with the leader
        info = s.status or {}
        st = info.get("status", "")
        if info.get("mode") not in OUR_MODES and ours.get(s.ip):
            ours[s.ip] = False  # someone switched it to another source (Spotify, AirPlay, Bluetooth...)
            save_state()
        if playing_allowed and st not in ("play", "load"):
            if now < RETRY_AFTER.get(s.ip, 0):
                continue  # last attempt failed; don't hammer the speaker every few seconds
            log(f"{s} is '{st or 'idle'}', starting {SOURCES.get(source, source).lower()} (fade in)")
            started = fade_in(cfg, s, members, stream, source)
            if started:
                log(f"{s} playing from {'the USB drive' if started == 'usb' else 'the internet stream'}")
                mark_started(s, members, started)
                RETRY_AFTER.pop(s.ip, None)
            else:
                RETRY_AFTER[s.ip] = now + 60
            save_state()
        elif playing_allowed and st == "play" and not ours.get(s.ip) and info.get("mode") in ("10", "11"):
            # Our stream (mode 10) or the USB drive (mode 11) is playing, but we didn't record starting
            # it: a slow drive that began after we stopped waiting, or a restart of this app. Claim it,
            # so the status and the buttons show it as playing and Stop can fade it out.
            started = "usb" if info.get("mode") == "11" else "stream"
            log(f"{s} is playing {'the USB drive' if started == 'usb' else 'the internet stream'}; treating it as ours")
            mark_started(s, members, started)
            RETRY_AFTER.pop(s.ip, None)
            save_state()
        elif (playing_allowed and st == "play" and ours.get(s.ip) and kind
              and playing_src.get(s.ip) != kind and now >= SWITCH_AFTER.get(s.ip, 0)):
            # Hype pressed while the radio plays, or Radio while hype plays: fade out, switch, fade in.
            log(f"{s} switching to {'the USB drive' if kind == 'usb' else 'the internet stream'} (fade out, fade in)")
            STATE["switching"] = True
            try:
                fade_out(cfg, s, members)
                started = fade_in(cfg, s, members, stream, source)
            finally:
                STATE["switching"] = False
            if started:
                mark_started(s, members, started)
                if started != kind:  # e.g. Radio pressed with no internet, so the USB backup played
                    SWITCH_AFTER[s.ip] = now + 300
            else:
                ours[s.ip] = False
                for m in members:
                    m.status = dict(m.status or {}, status="stop")
                SWITCH_AFTER[s.ip] = now + 60
            save_state()
        elif (playing_allowed and st == "play" and ours.get(s.ip) and playing_src.get(s.ip) == "usb"
              and kind != "usb" and cfg.get("source") == "stream_usb" and now >= RETRY_AFTER.get(s.ip, 0)):
            # On the USB backup: every few minutes, go back to the stream once the internet is back.
            RETRY_AFTER[s.ip] = now + 300
            if internet_up(s.ip):
                log(f"{s} internet is back, switching from the USB drive to the stream")
                fade_out(cfg, s, members)
                started = fade_in(cfg, s, members, stream)
                playing_src[s.ip] = started or "usb"
                ours[s.ip] = bool(started)
                save_state()
        elif not playing_allowed and st in ("play", "load") and (
                manual_off  # the Stop button means stop, whatever is playing
                or (cfg.get("stop_outside_hours", True) and (info.get("Title") == stream or ours.get(s.ip)))):
            # The speaker drops the URL from Title once song metadata arrives, hence the "ours" flag.
            log(f"{s} {'stopped from control page' if manual_off else 'outside play hours'}, fading out")
            fade_out(cfg, s, members)
            for m in members:
                ours[m.ip] = False
                m.status = dict(m.status or {}, status="stop")
            save_state()


# ---------------------------------------------------------------- config

def load_config():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        log(f"no config at {CONFIG_PATH}, writing defaults; add speakers on the Settings page")
        write_json(CONFIG_PATH, cfg)
    return cfg


def apply_config(cfg):
    """Swap in a new config. Keeps what we know about speakers whose IP didn't change,
    and pushes a changed volume straight to a speaker that's online."""
    global CFG, SPEAKERS
    old = {s.ip: s for s in SPEAKERS}
    new = []
    for c in cfg["speakers"]:
        s = Speaker(c)
        prev = old.get(s.ip)
        if prev:
            s.online, s.status = prev.online, prev.status
            if s.online and s.volume is not None and s.volume != prev.volume:
                send(s.ip, f"setPlayerCmd:vol:{int(s.volume)}")
        new.append(s)
    CFG, SPEAKERS = cfg, new


def parse_settings(form):
    """Turn the Settings form into a config dict. Returns (cfg, errors)."""
    get = lambda k, d="": (form.get(k, [d])[0] or "").strip()
    errors = []
    cfg = copy.deepcopy(CFG)

    cfg["title"] = get("title") or DEFAULT_CONFIG["title"]
    cfg["stream_name"] = get("stream_name")
    cfg["source"] = get("source") if get("source") in SOURCES else "stream"
    cfg["usb_shuffle"] = bool(get("usb_shuffle"))
    url = get("stream_url")
    if cfg["source"] != "usb" and not re.match(r"^https?://\S+$", url):
        errors.append("Stream link must start with http:// or https://")
    cfg["stream_url"] = url

    speakers = []
    for i in range(MAX_SPEAKERS):
        name, ip, vol = get(f"sp{i}_name"), get(f"sp{i}_ip"), get(f"sp{i}_vol")
        if not name and not ip:
            continue
        label = name or f"Speaker {i + 1}"
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            errors.append(f"{label}: “{ip}” isn't an IP address like 192.168.1.50")
        try:
            v = int(vol)
            if not 0 <= v <= 100:
                raise ValueError
        except ValueError:
            errors.append(f"{label}: volume must be a number from 0 to 100")
            v = 50
        speakers.append({"name": label, "ip": ip, "volume": v})
    if len({s["ip"] for s in speakers}) != len(speakers):
        errors.append("Two speakers have the same IP address")
    cfg["speakers"] = speakers

    windows = []
    for i in range(MAX_WINDOWS):
        days = [d for d in DAYS if get(f"w{i}_{d}")]
        start, end = get(f"w{i}_start"), get(f"w{i}_end")
        if not days and not start and not end:
            continue
        if not days:
            errors.append(f"Schedule row {i + 1}: tick at least one day")
            continue
        if not (re.match(r"^\d\d:\d\d$", start) and re.match(r"^\d\d:\d\d$", end)) or start >= end:
            errors.append(f"Schedule row {i + 1}: pick a start time before the end time")
            continue
        windows.append({"days": ",".join(days), "start": start, "end": end})
    cfg["play_hours"] = windows

    for key, label in (("fade_in_seconds", "Fade in"), ("fade_out_seconds", "Fade out")):
        try:
            v = float(get(key, "0"))
            if not 0 <= v <= 60:
                raise ValueError
            cfg[key] = int(v) if v == int(v) else v
        except ValueError:
            errors.append(f"{label} must be 0–60 seconds")

    cfg["group"] = bool(get("group"))
    cfg["stop_outside_hours"] = bool(get("stop_outside_hours"))
    cfg["disable_voice_prompt"] = bool(get("disable_voice_prompt"))
    return cfg, errors


# ---------------------------------------------------------------- web pages

CSS = """
:root{--bg:#f6f5f2;--card:#fff;--ink:#1d1d1b;--mute:#6b6a66;--on:#1f7a4d;--off:#a33;--line:#e3e1dc;--field:#fbfaf8}
@media (prefers-color-scheme:dark){:root{--bg:#151513;--card:#1f1f1c;--ink:#f1f0ec;--mute:#9c9a94;--line:#33322e;--field:#262623}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.4 system-ui,-apple-system,sans-serif}
main{max-width:520px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:15px;text-transform:uppercase;letter-spacing:.04em;color:var(--mute);margin:0 0 10px}
.sub{color:var(--mute);margin:0 0 20px;font-size:15px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin-bottom:16px}
.state{font-size:20px;font-weight:600} .state.on{color:var(--on)} .state.off{color:var(--off)}
ul{list-style:none;padding:0;margin:10px 0 0} li{display:flex;justify-content:space-between;padding:6px 0;border-top:1px solid var(--line);font-size:15px}
form{margin:0} button{width:100%;font:inherit;font-weight:600;padding:14px;border-radius:12px;border:1px solid var(--line);background:var(--card);color:var(--ink);margin-top:10px;cursor:pointer}
button.go{background:var(--on);color:#fff;border-color:var(--on)} button.stop{background:var(--off);color:#fff;border-color:var(--off)}
.hint{color:var(--mute);font-size:14px;margin:6px 0 0}
a{color:inherit} .top{display:flex;justify-content:space-between;align-items:baseline;gap:12px}
label{display:block;font-size:14px;color:var(--mute);margin:10px 0 4px}
input[type=text],input[type=number],input[type=time],input[type=url],select{width:100%;font:inherit;padding:10px;border-radius:10px;border:1px solid var(--line);background:var(--field);color:var(--ink)}
.row{display:grid;grid-template-columns:1.2fr 1.3fr .7fr;gap:8px;align-items:end;padding:8px 0;border-top:1px solid var(--line)}
.row:first-of-type{border-top:0}
.win{padding:10px 0;border-top:1px solid var(--line)} .win:first-of-type{border-top:0}
.days{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px}
.days label{display:inline-flex;align-items:center;gap:4px;margin:0;padding:6px 9px;border:1px solid var(--line);border-radius:999px;color:var(--ink);font-size:14px}
.times{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.check{display:flex;gap:10px;align-items:flex-start;margin:12px 0 0;color:var(--ink);font-size:16px}
.check input{margin-top:4px;width:18px;height:18px}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.err{background:#fbe9e9;color:#7a1d1d;border:1px solid #e9b8b8;border-radius:12px;padding:12px 14px;margin-bottom:16px;font-size:15px}
.ok{background:#e7f4ec;color:#1b5e3b;border:1px solid #b9dcc7;border-radius:12px;padding:12px 14px;margin-bottom:16px;font-size:15px}
@media (prefers-color-scheme:dark){.err{background:#3a1f1f;color:#f3c4c4;border-color:#5a2c2c}.ok{background:#1d3327;color:#bfe6cd;border-color:#2c5240}}
.help details{border-top:1px solid var(--line);padding:10px 0} .help details:first-of-type{border-top:0}
.help summary{cursor:pointer;font-weight:600;font-size:16px}
.help ol{margin:8px 0 0;padding-left:22px;font-size:15px;color:var(--ink)} .help ol li{display:list-item;border:0;padding:3px 0}
"""

TROUBLESHOOTING = """
<details{open_offline}><summary>A speaker says “offline”</summary><ol>
<li>Check it's plugged in and has power. After plugging it in, give it about a minute to start up and join the Wi-Fi.</li>
<li>Make sure it's on the <b>church Wi-Fi</b>, not the guest network or someone's home Wi-Fi. If it was moved or reset, reconnect it with the Arylic <b>4Stream</b> app.</li>
<li>Check its IP address in the 4Stream app (the speaker's device info) matches the one on the <a href="/settings">Settings</a> page. If it changed, fix it there and ask whoever runs the router to reserve that address.</li>
</ol></details>
<details><summary>Speakers are online but nothing is playing</summary><ol>
<li>Read the line at the top of this page. Outside the schedule it says so: press <b>Play now</b>.</li>
<li>If it says stopped for today, press <b>Back to normal schedule</b> (or <b>Play now</b>).</li>
<li>Check the church internet: can your phone load a website on the church Wi-Fi? With USB backup turned on, the speakers switch to the USB drive within about 15 seconds. With no drive plugged in, there's nothing to play.</li>
<li>If the volume was turned down on the speaker or in the app, unplug the speaker for 10 seconds and plug it back in. It comes back at the volume set on the Settings page.</li>
</ol></details>
<details><summary>Only one speaker is playing, or they're out of sync</summary><ol>
<li>Both speakers have to show online above. The first speaker on the Settings page leads, and the others join it automatically.</li>
<li>Unplug the one that's wrong for 10 seconds and plug it back in. It rejoins within about 30 seconds.</li>
</ol></details>
<details><summary>The USB drive won't play</summary><ol>
<li>The music must be in a folder called <b>music</b> on a FAT32 or exFAT flash drive.</li>
<li>Plug the drive into the <b>first</b> speaker on the Settings page (the leader), then give it a minute to read the drive.</li>
<li>On the Settings page, check <b>Play from</b> is set to use the USB drive.</li>
</ol></details>
<details><summary>Music starts or stops at the wrong time</summary><ol>
<li>Check the schedule on the <a href="/settings">Settings</a> page. Times are US Eastern.</li>
<li>A <b>Play now</b> or <b>Stop for today</b> press overrides the schedule until it runs out. Press <b>Back to normal schedule</b> to clear it.</li>
</ol></details>
<details><summary>Nothing above helped</summary><ol>
<li>Your phone or laptop has to be on the church network to reach this page and for its buttons to work.</li>
<li>Restart the <b>Foyer Music</b> app from the ZimaOS dashboard. Settings are kept.</li>
<li>Unplug both speakers for 10 seconds, then plug them back in.</li>
<li>Without this server at all: short-press the round button on the speaker to step through its inputs, for example to USB.</li>
</ol></details>
"""


def page(title, body):
    return (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>")


def home_page(cfg, speakers):
    e = html.escape
    play, reason = should_play(cfg)
    def state_of(s):
        if not s.online:
            return "offline"
        st = (s.status or {}).get("status", "?")
        if st == "play" and STATE.get("ours", {}).get(s.ip):
            return "playing USB drive" if STATE.get("source_now", {}).get(s.ip) == "usb" else "playing stream"
        return st
    rows = "".join(f"<li><span>{e(s.name)}</span><span>{e(state_of(s))}</span></li>"
                   for s in speakers) or "<li><span>No speakers yet</span><span><a href='/settings'>Add one</a></span></li>"
    return page(cfg.get("title", "Music"), f"""
<div class="top"><h1>{e(cfg.get('title', 'Music'))}</h1><a href="/settings">Settings</a></div>
<p class="sub">{e('USB drive' if cfg.get('source') == 'usb' else (cfg.get('stream_name') or cfg['stream_url']))}{' · USB backup' if cfg.get('source') == 'stream_usb' else ''}</p>
<div class="card"><div class="state {'on' if play else 'off'}">{e(reason)}</div><ul>{rows}</ul></div>
<div class="card">
<form method="post" action="/radio?h=2"><button class="go">Play radio for 2 hours</button></form>
<form method="post" action="/hype?h=2"><button class="go">Play hype (USB drive) for 2 hours</button></form>
<form method="post" action="/on?h=6"><button class="go">Play now for 6 hours</button></form>
<form method="post" action="/off"><button class="stop">Stop for the rest of today</button></form>
<form method="post" action="/schedule"><button>Back to normal schedule</button></form>
</div>
<p class="hint">Normal schedule: {e(schedule_text(cfg))}. Changes take effect within a few seconds.</p>
<div class="card help"><h2>Troubleshooting</h2>{TROUBLESHOOTING.replace('{open_offline}', ' open' if any(not s.online for s in speakers) else '')}</div>""")


def settings_page(cfg, errors=(), saved=False):
    e = html.escape
    def val(x):
        return e("" if x is None else str(x), quote=True)

    msgs = ""
    if errors:
        msgs = "<div class='err'><b>Not saved:</b><br>" + "<br>".join(e(x) for x in errors) + "</div>"
    elif saved:
        msgs = "<div class='ok'>Saved. Changes are live.</div>"

    have = list(cfg.get("speakers", []))
    sp = (have + [{}] * MAX_SPEAKERS)[:min(MAX_SPEAKERS, max(len(have) + 1, 2))]  # existing rows + one empty
    sp_rows = "".join(f"""<div class="row">
<div><label>Name</label><input type="text" name="sp{i}_name" value="{val(s.get('name'))}" placeholder="{'Foyer' if i == 0 else ''}"></div>
<div><label>IP address</label><input type="text" name="sp{i}_ip" value="{val(s.get('ip'))}" inputmode="decimal" placeholder="192.168.x.x"></div>
<div><label>Volume</label><input type="number" name="sp{i}_vol" min="0" max="100" value="{val(s.get('volume', 50) if s else '')}"></div>
</div>""" for i, s in enumerate(sp))

    win = list(cfg.get("play_hours", []))
    shown = win + [{}] if len(win) < MAX_WINDOWS else win
    w_rows = ""
    for i, w in enumerate(shown):
        on = expand_days(w.get("days")) if w else set()
        boxes = "".join(f"<label><input type='checkbox' name='w{i}_{d}' value='1'{' checked' if d in on else ''}>{DAY_LABELS[d]}</label>" for d in DAYS)
        w_rows += f"""<div class="win"><div class="days">{boxes}</div>
<div class="times"><div><label>Start</label><input type="time" name="w{i}_start" value="{val(w.get('start'))}"></div>
<div><label>End</label><input type="time" name="w{i}_end" value="{val(w.get('end'))}"></div></div></div>"""

    def chk(key, label, hint):
        return (f"<label class='check'><input type='checkbox' name='{key}' value='1'{' checked' if cfg.get(key) else ''}>"
                f"<span>{label}<br><span class='hint'>{hint}</span></span></label>")

    return page("Settings", f"""
<div class="top"><h1>Settings</h1><a href="/">Back</a></div>
<p class="sub">Saving applies right away. No restart needed.</p>
{msgs}
<form method="post" action="/settings">
<div class="card"><h2>Page</h2>
<label>Page title</label><input type="text" name="title" value="{val(cfg.get('title'))}"></div>

<div class="card"><h2>Music</h2>
<label>Play from</label>
<select name="source">{''.join(f"<option value='{k}'{' selected' if cfg.get('source', 'stream') == k else ''}>{v}</option>" for k, v in SOURCES.items())}</select>
<p class="hint">With the USB backup, the speakers switch to the drive when the internet or the station is down, and back to the station when it returns (checked every 5 minutes).</p>
{chk('usb_shuffle', 'Shuffle the USB music', 'Off plays the drive in order, repeating.')}
<label>Station name (shown on the page)</label><input type="text" name="stream_name" value="{val(cfg.get('stream_name'))}">
<label>Stream link</label><input type="url" name="stream_url" value="{val(cfg.get('stream_url'))}" placeholder="http://...">
<p class="hint">A direct audio stream link (MP3 or AAC), not a web page. Live365 links look like http://streaming.live365.com/a12345.</p></div>

<div class="card"><h2>Speakers</h2>{sp_rows}
<p class="hint">The first speaker leads the group. Clear a name and IP to remove a speaker. Save to get another empty row. Give each speaker a reserved IP on the router so it never changes.</p>
{chk('group', 'Play in sync as one group', 'Other speakers join the first one so they play exactly together.')}</div>

<div class="card"><h2>Schedule</h2>{w_rows}
<p class="hint">Music plays during any of these times. Clear a row's days and times to remove it. Save to get another empty row. With no rows, it plays all the time.</p>
{chk('stop_outside_hours', 'Stop at the end of the schedule', 'Only stops this station; anything someone casts themselves is left alone.')}</div>

<div class="card"><h2>Fades</h2><div class="pair">
<div><label>Fade in (seconds)</label><input type="number" name="fade_in_seconds" min="0" max="60" step="0.5" value="{val(cfg.get('fade_in_seconds'))}"></div>
<div><label>Fade out (seconds)</label><input type="number" name="fade_out_seconds" min="0" max="60" step="0.5" value="{val(cfg.get('fade_out_seconds'))}"></div></div>
<p class="hint">0 means start and stop instantly.</p>
{chk('disable_voice_prompt', 'Silence the start-up voice', 'Turns off the speaker’s spoken “connected” announcement.')}</div>

<button class="go" type="submit">Save settings</button>
</form>""")


def make_handler():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, body, code=200):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def redirect(self, where):
            self.send_response(303)
            self.send_header("Location", where)
            self.end_headers()

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/settings":
                self.reply(settings_page(CFG, saved="saved" in u.query))
            elif u.path == "/":
                self.reply(home_page(CFG, SPEAKERS))
            elif u.path.startswith("/api/"):
                self.api(u)
            else:
                self.reply(page("Not found", "<p>Not found. <a href='/'>Home</a></p>"), 404)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/settings":
                n = int(self.headers.get("Content-Length") or 0)
                form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)
                cfg, errors = parse_settings(form)
                if errors:
                    return self.reply(settings_page(cfg, errors), 400)
                with LOCK:
                    write_json(CONFIG_PATH, cfg)
                    apply_config(cfg)
                log(f"settings saved: speakers={SPEAKERS}, schedule={schedule_text(cfg)}, stream={cfg['stream_url']}")
                WAKE.set()
                return self.redirect("/settings?saved=1")

            if u.path.startswith("/api/"):
                return self.api(u)
            if not control(u.path, u.query, "control page"):
                return self.reply(page("Not found", "<p>Not found.</p>"), 404)
            self.redirect("/")

        def api(self, u):
            """Plain-HTTP API for Bitfocus Companion and similar: GET or POST, JSON back."""
            if u.path != "/api/status" and not control(u.path[4:], u.query, "api"):
                return self.reply_json({"error": "unknown command", "commands": API_COMMANDS}, 404)
            self.reply_json(status_json())

        def reply_json(self, obj, code=200):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    return Handler


API_COMMANDS = ["/api/status", "/api/play?h=2", "/api/radio?h=2", "/api/hype?h=2", "/api/stop",
                "/api/toggle?h=2", "/api/schedule"]


def control(path, query, caller):
    """Applies a Play/Stop/Schedule command. Returns False for an unknown path.
    /on and /play: play now for h hours (default 2); add source=usb or source=stream to pick one.
    /radio: play the internet stream. /hype: play the USB drive only.
    /off and /stop: stop until midnight.
    /toggle: stop if music should be playing now, otherwise play for h hours. /schedule: back to normal."""
    now = dt.datetime.now()
    params = urllib.parse.parse_qs(query)
    if path == "/toggle":
        path = "/off" if should_play(CFG, now)[0] else "/on"
    source = {"/hype": "usb", "/radio": "stream"}.get(path) or params.get("source", [None])[0]
    if source in ("hype",):
        source = "usb"
    if source in ("radio",):
        source = "stream"
    if path in ("/hype", "/radio"):
        path = "/play"
    try:
        hours = min(max(float(params.get("h", ["2"])[0]), 0.1), 24)
    except ValueError:
        hours = 2
    with LOCK:
        if path in ("/on", "/play"):
            STATE["override"] = {"mode": "on", "until": (now + dt.timedelta(hours=hours)).isoformat(timespec="seconds")}
            if source in ("usb", "stream"):
                STATE["override"]["source"] = source
            SWITCH_AFTER.clear()  # a fresh press always gets a fresh try
        elif path in ("/off", "/stop"):
            midnight = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            STATE["override"] = {"mode": "off", "until": midnight.isoformat(timespec="seconds")}
        elif path == "/schedule":
            STATE["override"] = None
        else:
            return False
        save_state()
    log(f"{caller}: {path} -> override={STATE['override']}")
    WAKE.set()
    return True


def status_json():
    play, reason = should_play(CFG)
    ov = STATE.get("override")
    speakers = []
    for s in SPEAKERS:
        st = (s.status or {}).get("status") if s.online else "offline"
        speakers.append({"name": s.name, "ip": s.ip, "online": s.online,
                         "playing": bool(s.online and st == "play" and STATE.get("ours", {}).get(s.ip)),
                         "source": STATE.get("source_now", {}).get(s.ip)})
    playing = any(x["playing"] for x in speakers)
    online = any(x["online"] for x in speakers)
    # playing/stopped are settled; starting/stopping mean a fade (or a speaker's start-up) is under way.
    kind = wanted_kind()
    now_src = next((x["source"] for x in speakers if x["playing"]), None)  # "stream" or "usb"
    if not online:
        state = "offline"
    elif STATE.get("switching") and play:
        state = "switching"
    elif playing:
        state = "playing" if play else "stopping"
    else:
        state = "starting" if play else "stopped"
    if kind and state == "playing" and now_src != kind and not SWITCH_AFTER:
        state = "switching"  # the button was just pressed; the next tick starts the switch
    # requested: which source a Play/Hype/Radio press asked for, else what Settings will use.
    requested = kind or ("usb" if CFG.get("source") == "usb" else "stream")
    return {"state": state, "source": now_src, "requested": requested, "should_play": play, "reason": reason,
            "override": ov["mode"] if ov else "none", "playing": playing,
            "speakers_online": sum(x["online"] for x in speakers), "speakers": speakers}


def main():
    apply_config(load_config())
    load_state()
    log(f"arylic-keeper watching {SPEAKERS}, stream={CFG['stream_url']}, config={CONFIG_PATH}"
        + (" [DRY RUN]" if DRY_RUN else ""))
    port = int(os.environ.get("ARYLIC_KEEPER_PORT") or CFG.get("control_port") or 8090)
    if not ONCE:
        srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), make_handler())
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log(f"control page on http://<this-host>:{port}/")
    while True:
        try:
            tick(CFG, SPEAKERS)  # takes the current config each round, so Settings changes apply live
        except Exception as e:  # never die; a speaker doing something odd shouldn't stop the loop
            log(f"error: {e!r}")
        if ONCE:
            return
        WAKE.wait(CFG.get("poll_seconds", 10))
        WAKE.clear()


if __name__ == "__main__":
    main()
