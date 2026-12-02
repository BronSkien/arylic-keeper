# Foyer Music (arylic-keeper)

Keeps Arylic S10+ speakers plug-and-play. When a speaker is powered on, it plays the
station on schedule, in sync with the other speakers, with fades in and out.

- **Control page:** `http://SERVER:8090`. Play now, Stop for today, Back to schedule.
- **Settings page:** `http://SERVER:8090/settings`. Station, speakers, volumes, schedule,
  fades, USB backup. Saving applies straight away with no restart.
- Settings live in `/data/config.json`; Play/Stop overrides live in `/data/state.json`.

## Install on ZimaOS (compose only)

1. ZimaOS dashboard → App Store → **Custom Install** (the `+`) → **Import**.
2. Paste the whole of [`docker-compose.yml`](docker-compose.yml) → **Install**.
   It pulls `ghcr.io/bronskien/arylic-keeper:latest`; there are no files to copy.
3. Open `http://ZIMA-IP:8090/settings`, add the speakers (name, IP, volume) and save.

Settings are kept in `/DATA/AppData/arylic-keeper/data` and survive updates and reinstalls.
For a different port, change both `8090`s in the compose file before installing.

The Zima box must be able to reach the speakers' network. **Run only one copy per set of
speakers**; two copies would fight over them.

## Updating

1. Change `arylic_keeper.py` and push to `main`. GitHub Actions builds a new image
   (amd64 and arm64) and publishes it as `latest`, in about two minutes.
2. On the Zima box, restart the app (or open its settings and press Save). The compose
   uses `pull_policy: always`, so it pulls the new image when the container is recreated.
   From a terminal, `docker compose pull && docker compose up -d` in the app folder, or
   `docker pull ghcr.io/bronskien/arylic-keeper:latest` then restart, does the same.

Speaker settings are not affected by updates.

## Bitfocus Companion (Stream Deck buttons at front of house)

The app has a small HTTP API. Every command works as a plain GET or POST and answers with
the current status as JSON.

| Command | What it does |
|---|---|
| `/api/play?h=2` | Play now for `h` hours (default 2, up to 24), using the source set in Settings |
| `/api/radio?h=2` | Play the internet radio (with the USB backup if Settings has it) |
| `/api/hype?h=2` | Play the USB drive ("hype" music) only |
| `/api/stop` | Stop for the rest of today |
| `/api/toggle?h=2` | Stop if music should be playing now, otherwise play for `h` hours |
| `/api/schedule` | Back to the normal schedule |
| `/api/status` | Status only, changes nothing |

**Setup in Companion:**

1. Connections → add **Generic: HTTP Requests**. Set the base URL to the Zima box,
   for example `http://192.168.5.204:8090`.
2. Make a button, add the action **GET**, and set its URL to the command, for example
   `/api/play?h=2`. Make one button per command you want: Play, Stop, Back to schedule.
   Or use a single `/api/toggle` button.

The computer running Companion has to be on the church network and able to reach the Zima
box. The speakers only play if they're plugged in and online; a Play press while they're
off takes effect when they come on, as long as the override hasn't run out.

`/api/status` returns, for example:

```json
{"state": "playing", "should_play": true, "reason": "Manual on until Sun 1:30 PM", "override": "on",
 "playing": true, "speakers_online": 2, "speakers": [{"name": "Foyer", "online": true, "playing": true, "source": "stream"}]}
```

`state` is the one to show on a button:

| State | Meaning |
|---|---|
| `starting` | Play pressed, fading in |
| `playing` | Music is playing |
| `switching` | Radio and Hype changing over: fade out, switch, fade in |
| `stopping` | Stop pressed, fading out |
| `stopped` | Nothing is playing |
| `offline` | No speaker can be reached |

`source` is what is playing now (`stream` or `usb`). `requested` is what was asked for: the
last Radio or Hype press, or else Settings. `should_play` is what the app wants (schedule or
override). `override` is `on`, `off` or `none`.

**Switching between Radio and Hype:** pressing one while the other plays fades out,
switches source, and fades back in. A true crossfade isn't possible, because each speaker
plays one source at a time.

**Companion setup used at Field of Grace** (page 6, buttons 1/5–1/7):

- A trigger, "Foyer Music status", runs `GET /api/status` every 2 seconds and saves the
  reply in `$(custom:foyer_music_status)`. Each button press saves its reply there too.
- Expression variables read it: `$(expression:foyer_music_state)` is
  `jsonpath($(custom:foyer_music_status), '$.state')`, and
  `$(expression:foyer_music_override)` reads `$.override` the same way.
- Button feedbacks compare those as text, for example
  `$(expression:foyer_music_state) == 'starting'`. Compare text, not true/false: Companion's
  `jsonpath` doesn't hand back a usable true/false, so `== true` is always false.

## USB drive backup

Settings → Music → **Play from** has three choices:

- **Internet stream only**
- **Internet stream, USB drive as backup** (default). If the speaker reports no internet, or
  the station won't start within about 12 seconds, it plays the USB drive instead. Every
  5 minutes it checks whether the internet is back, and if so fades back to the station.
- **USB drive only**

Put the music in a folder called `music` on a FAT32 or exFAT flash drive. The speaker
indexes every song on the drive, so keep only the music you want on it.

**The master speaker:** the **first** speaker on the Settings page leads the group. Only the
master is told what to play. It shuffles its own drive, and the other speakers play what
the master sends them, so everyone hears the same track.

**A drive in every speaker:** give each speaker an identical drive anyway. If the master
is offline, each speaker plays its own drive, though then they won't be on the same track.

**The Hype button** (`/api/hype`) plays the drive even when the internet is fine. **Radio**
or **Back to schedule** returns to the stream.

**Without the server at all:** short-press the speaker's mode button to step through its
inputs to USB. Long-press is standby.

## Notes

- **Time zone:** US Eastern with daylight saving (`TZ` in the compose file). If the
  schedule is off by hours, check that line.
- **Logs:** ZimaOS dashboard → app → Logs, or `docker logs -f arylic-keeper`.
- **Testing on a Mac:** `python3 arylic_keeper.py --dry-run` prints what it would send to
  the speakers without sending it. It needs only Python 3, no packages.
- **Speaker IPs:** reserve them on the router (DHCP reservation) so they never change.
