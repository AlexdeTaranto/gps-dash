# Taranto Bluetooth GPS Dashboard

A terminal dashboard (with a live web map) for vintage Bluetooth SPP GPS receivers on macOS — the little battery-powered "pucks" of the mid-2000s that predate iPhones, but not satellites.

Point it at a 20-year-old Bluetooth GPS and it will find it, pair with it, coax a data stream out of it, correct its firmware's confused sense of *what year it is*, and give you live position, satellite signal bars, dilution-of-precision figures, link statistics, an in-browser moving map — and, if you like, set your Mac's clock from space.

```
====================================================================================
                    TARANTO BLUETOOTH GPS DASHBOARD              v1.7.0 build 5
====================================================================================

  Active Port:    /dev/cu.EMTACBTGPS123456654321       SNR (dB)      outlined = used
  GPS Status:     LIVE FIX  (3D)
  Satellites:     05 tracked  [IDs: 25,04,24,06,09]           39          33
  DOP P/H/V:      2.6 / 1.3 / 2.2                             ██    28    ██
------------------------------------------------                ██    ██    ██
  Date:           22/07/2026                                  ██    ██ 17 ██
  Time:           22:54:20 UTC                                ██    ██ ██ ██
------------------------------------------------                ██ ▁▁ ██ ██ ██
  Latitude:       90.000000°                                  25 09 24 06 04
  Longitude:      0.000000°
  Altitude:       0.0 M                                  LINK STATS
------------------------------------------------        Uptime:     00:00:48
  Ground Speed:   0.2 kts (0.2 mph)                      Rate:       4.5 msg/s
  True Course:    192.9°                                 Last data:  0.1s ago
====================================================================================Dropouts: 0
  System Action:  Press 'S' to sync Mac clock            Reconnects: 0
  Controls: [S] Sync | [M] Map | [D] Stream | [Q] Quit
```

## Features

- **Fully autonomous connection.** At every launch (and after every link death) the app runs the complete recovery ritual: discover the device over Bluetooth, unpair, re-pair, wait for the serial node, then issue **two connect commands in quick succession** — because that, empirically, is the only sequence some of these receivers respect.
- **Brand-agnostic device detection.** Finds any Bluetooth GPS by name (EMTAC, Holux, GlobalSat, Qstarz, Navilock, RoyalTek, Wintec, GNS, or anything with "GPS" in the name), via the paired list or an active inquiry scan. No hardcoded device paths.
- **PIN negotiation.** Tries the standard PINs (`0000`, `1234`, `0183`), remembers whichever worked, and prompts you in-app for anything exotic. Or supply one with `--pin`.
- **GPS week-number rollover correction.** Old receivers with 10-bit week counters report dates 1,024 weeks (~19.7 years) in the past. The dashboard adds the missing epoch, so a puck that thinks it's 2006 displays — and syncs — the correct date. Time-of-week is unaffected by the rollover, so the time was never wrong; only the calendar.
- **Clock sync (`S`).** Sets the Mac system clock from the GPS, with the rollover correction, NMEA fractional seconds, and a tunable pipeline-latency compensation (~0.65 s) applied. Disables network time first (`systemsetup -setusingnetworktime off`) so NTP doesn't immediately overwrite it. It won't beat NTP for accuracy — but it needs no network at all.
- **Live web map (`M`).** An embedded local web server (127.0.0.1:8765) serves a Leaflet/OpenStreetMap page with a live marker, breadcrumb trail, follow mode, and a **confusion circle** — the estimated position error, radius = HDOP × 5 m, breathing in real time as the satellite geometry changes. Toggle between ~65% and ~95% confidence.
- **Satellite signal bars** in both UIs: per-satellite SNR with numeric values, colored red/yellow/green (<20 / 20–32 / ≥33 dB), dim stubs for satellites in view but unheard, and highlighting for the ones actually used in the fix.
- **DOP readout.** PDOP / HDOP / VDOP from `$GPGSA`, plus fix type (2D/3D) and the IDs of the satellites in the solution.
- **Link statistics.** Uptime, message rate, seconds-since-last-data (green/red at a glance), dropout count, longest gap, and reconnect count — turning "seems stable" into a measured verdict.
- **Simple mode** (`--simple`) for logging and headless use: one timestamped line per interval with fix status, latitude, longitude, and speed. Pipe it to `tee` and your endurance test writes its own report.
- **Clock daemon mode** (`--daemon`): headless service that keeps the system clock synced to GPS on a schedule (hourly by default, `--sync-interval` to change). Waits for a fix, syncs, retries failed syncs after 60 s, and logs one timestamped line per event. Pair it with launchd and your Mac keeps satellite time across reboots — no network required.

## Requirements

- macOS (tested on Apple Silicon; uses `/dev/cu.*` serial semantics, `blueutil`, `systemsetup`, `date`)
- Python 3 with [pyserial](https://pypi.org/project/pyserial/)
- [blueutil](https://github.com/toy/blueutil) — `brew install blueutil`
- A Bluetooth SPP GPS receiver, ideally one old enough to remember the Blair government
- `sudo` for the clock-sync feature (the dashboard itself runs fine without it; syncing the system clock does not)

```bash
brew install blueutil
python3 -m venv gps-env && source gps-env/bin/activate
pip install pyserial
```

## Usage

```bash
sudo python3 gps-dash.py                 # full dashboard
python3 gps-dash.py --simple             # minimal line output (no curses)
python3 gps-dash.py --simple --interval 10
python3 gps-dash.py --no-web             # disable the map server
python3 gps-dash.py --pin 0183           # try this PIN first when pairing
sudo python3 gps-dash.py --daemon        # clock daemon, hourly sync
sudo python3 gps-dash.py --daemon --sync-interval 900 --no-web
python3 gps-dash.py --version
```

`--simple` and `--daemon` are mutually exclusive. Daemon mode requires root (it sets the system clock) and never prompts for a PIN — run interactively once first so the working PIN is cached.

Keys in the full dashboard:

| Key | Action |
|-----|--------|
| `S` | Sync the Mac system clock to GPS time |
| `M` | Open the live map in your browser |
| `D` | Show/hide the raw NMEA stream |
| `Q` | Quit |

On first launch the app pairs the device itself — you don't need to touch the macOS Bluetooth panel at all. If the device is off, it waits and retries until it appears.

## Running as a service (launchd)

To keep the clock daemon alive across reboots, create `/Library/LaunchDaemons/com.taranto.gpsclock.plist` (adjust paths to your install):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
 "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.taranto.gpsclock</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string>
    <string>/Users/you/gps-dash.py</string>
    <string>--daemon</string><string>--no-web</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/var/log/gpsclock.log</string>
  <key>StandardErrorPath</key><string>/var/log/gpsclock.log</string>
</dict></plist>
```

Then `sudo launchctl load /Library/LaunchDaemons/com.taranto.gpsclock.plist` and watch `/var/log/gpsclock.log`.

**Caveat:** launchd daemons run as root outside any user session, and some `blueutil` operations are sensitive to session context. Test the plist route before trusting it; a tmux session running `sudo python3 gps-dash.py --daemon` is a battle-tested alternative.

## How it works (and why it's like this)

Bluetooth SPP GPS receivers look simple: pair once, open the serial port, read NMEA. In practice, elderly units misbehave in specific, reproducible ways, and every design decision in this program was forced by an experiment:

- **The pairing ritual.** Some receivers invalidate their stored link key whenever a session ends abruptly or the unit power-cycles. After that, no amount of reconnecting works — the radio link even *appears* to come up while the data channel stays dead. The only reliable recovery is a full unpair → re-pair → connect cycle. So that's what the app does, at startup and after every dead session. No shortcuts exist; we checked.
- **The double-tap.** One `blueutil --connect` is often not enough: the first attempt wakes the device's Bluetooth stack (and fails), the second lands. Two connects, back-to-back, 0.3 s apart. Always.
- **`/dev/cu.*`, never `/dev/tty.*`.** The call-out device opens immediately regardless of carrier, which keeps the reconnect state machine responsive. The dial-in device blocks until carrier detect and would freeze the reader thread exactly when recovery logic is most needed.
- **Week rollover.** GPS broadcasts a 10-bit week number that wraps every 1,024 weeks. Firmware from the 2000s resolves it into the wrong epoch, yielding dates ~19.6 years in the past — with perfectly correct time-of-day. The fix is pure arithmetic: `+ timedelta(weeks=1024)`. (Valid until the next rollover in 2038, at which point this constant becomes 2048 and the receiver becomes eligible for a museum.)
- **Sub-second sync compensation.** NMEA timestamps describe a moment already ~0.5–0.8 s in the past by the time they're parsed (fix latency, 4800-baud serialization, Bluetooth, buffering). The clock sync adds the sentence's fractional seconds plus a tunable latency constant, then rounds — landing within a couple hundred milliseconds of true time. Real GPS timekeeping uses a PPS hardware pulse; a Bluetooth puck can't deliver one, so this is about the physical limit.

## Configuration

The knobs live as constants near the top of the file:

| Constant | Default | Meaning |
|----------|---------|---------|
| `GPS_NAME_HINTS` | (list) | Device-name substrings that identify a GPS |
| `PIN_CANDIDATES` | `0000, 1234, 0183` | PINs tried when pairing |
| `GPS_ROLLOVER_WEEKS` | `1024` | Week-rollover correction (one epoch) |
| `LATENCY_COMPENSATION_S` | `0.65` | Clock-sync pipeline latency allowance |
| `MAP_PORT` | `8765` | Local port for the live map |
| `UERE_M` (in the map JS) | `5.0` | Ranging error budget for the confusion circle |

The last successful PIN is cached in `~/.gps-dash-pin`. Debug output (every `blueutil` call and its result) goes to `/tmp/gps-dash-debug.log`.

## Troubleshooting

- **"No BT GPS found"** — the device is off, out of range, or its name matches no hint. Add its name to `GPS_NAME_HINTS`.
- **Paired but silent** — the app will detect the dead stream (~12 s) and re-run the full ritual automatically. If it loops forever, check `/tmp/gps-dash-debug.log` for which step is failing.
- **"Sync Failed: permission denied"** — clock sync needs `sudo`. In daemon mode you'll see a warning at startup if not root.
- **Daemon can't pair a new device** — daemon mode never prompts for a PIN. Run the full dashboard interactively once; the working PIN is cached in `~/.gps-dash-pin` and the daemon uses it from then on.
- **Date shows the wrong decade** — congratulations, you have found a second rollover. Change `GPS_ROLLOVER_WEEKS` to `2048`.
- **The Bluetooth panel says "Not Connected"** — normal for SPP devices; the link is established on demand and the panel is not a reliable indicator. Trust the LINK STATS panel instead.

## History

Built in one long, empirical debugging session with a 2005-era EMTAC BTGPS that (in order): arrived with a truncated script, refused to show "Connected", turned out to have an unstable link key, reported the year as 2006, demanded a rapid double-connect as its secret knock, and finally surrendered a LIVE FIX. Every quirk-handling feature in this program exists because a theory was disproven by that device. The dashboard is named in its honour — and in spite of it.

## License

[GNU GPL v3](LICENSE) — Copyright (C) 2026 Alex de Taranto. Free to use, study, modify, and share; if you distribute this program or a derivative of it, it stays free and the source travels with it.
