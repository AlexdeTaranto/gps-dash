#!/usr/bin/env python3
# Taranto Bluetooth GPS Dashboard
# Copyright (C) 2026 Alex de Taranto
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# https://github.com/<your-username>/gps-dash
import serial
import curses
import subprocess
import threading
import time
import os
import signal
import sys
import glob
import json
import re
import shutil
import locale
import http.server
from collections import deque
from datetime import datetime, timedelta, timezone

APP_NAME = "TARANTO BLUETOOTH GPS DASHBOARD"
VERSION = "1.7.0"
BUILD = 5        # increment on EVERY change, however small
BUILD_DATE = "2026-07-24"

import argparse

# Overwritten by parse_args() in main(); defaults keep the module
# importable (tests) and behavior identical to no-flags.
ARGS = argparse.Namespace(no_web=False, pin=None, simple=False, interval=1.0,
                          daemon=False, sync_interval=3600.0)


def parse_args():
    p = argparse.ArgumentParser(
        prog="gps-dash",
        description=f"{APP_NAME} v{VERSION} build {BUILD}")
    p.add_argument("--no-web", action="store_true",
                   help="disable the embedded live-map web server")
    p.add_argument("--pin", metavar="PIN",
                   help="Bluetooth PIN to try first when pairing")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--simple", action="store_true",
                      help="minimal text output: fix status, lat, lon, speed")
    mode.add_argument("--daemon", action="store_true",
                      help="headless clock daemon: keep the system clock "
                           "synced to GPS on a schedule (requires sudo)")
    p.add_argument("--interval", type=float, default=1.0, metavar="SEC",
                   help="refresh interval in seconds for --simple output (default 1.0)")
    p.add_argument("--sync-interval", type=float, default=3600.0, metavar="SEC",
                   help="seconds between clock syncs in --daemon mode (default 3600)")
    p.add_argument("--version", action="version",
                   version=f"%(prog)s v{VERSION} build {BUILD} ({BUILD_DATE})")
    return p.parse_args()


PUCK_MAC = None   # cached once discovered
PUCK_NAME = None  # device name as reported by Bluetooth
DEBUG_LOG = "/tmp/gps-dash-debug.log"

# PINs tried in order when pairing; the last successful one is cached
# and tried first on subsequent runs.
PIN_CANDIDATES = ["0000", "1234", "0183"]
PIN_CACHE_FILE = os.path.expanduser("~/.gps-dash-pin")
PIN_PROMPT_CANCELLED = False  # user declined to enter a PIN this session


def pin_candidates():
    pins = []
    if getattr(ARGS, "pin", None):
        pins.append(ARGS.pin)
    try:
        cached = open(PIN_CACHE_FILE).read().strip()
        if cached and cached not in pins:
            pins.append(cached)
    except Exception:
        pass
    for p in PIN_CANDIDATES:
        if p not in pins:
            pins.append(p)
    return pins


def save_pin(pin):
    try:
        with open(PIN_CACHE_FILE, "w") as f:
            f.write(pin)
    except Exception:
        pass


def request_pin_from_ui(timeout=120):
    """Ask the curses UI for a PIN; blocks the reader thread until the
    user answers, cancels, or the timeout expires."""
    with lock:
        gps_data["Pin_Request"] = True
        gps_data["Pin_Response"] = None
        gps_data["Status"] = "Standard PINs failed - enter PIN below"
    t0 = time.time()
    while running and time.time() - t0 < timeout:
        with lock:
            resp = gps_data["Pin_Response"]
        if resp is not None:
            with lock:
                gps_data["Pin_Request"] = False
            return resp.strip() or None
        time.sleep(0.2)
    with lock:
        gps_data["Pin_Request"] = False
    return None

# Names that identify a Bluetooth GPS receiver, any brand.
# "GPS" alone catches most (EMTAC BTGPS, iBT-GPS, BT-GPS...).
GPS_NAME_HINTS = ("GPS", "EMTAC", "HOLUX", "GLOBALSAT", "QSTARZ", "NAVILOCK",
                  "ROYALTEK", "WINTEC", "GNS", "BT-Q", "NEMERIX", "TRANSYSTEM")


def looks_like_gps(text_upper):
    return any(h in text_upper for h in GPS_NAME_HINTS)


def dbg(msg):
    try:
        with open(DEBUG_LOG, "a") as f:
            f.write(f"{datetime.now().strftime('%H:%M:%S.%f')[:-3]} {msg}\n")
    except Exception:
        pass


def run_as_user(cmd, timeout=30):
    """Run a command as the real user when the dashboard runs under sudo."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        cmd = ["sudo", "-u", sudo_user] + cmd
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        dbg(f"CMD {' '.join(cmd)} -> rc={r.returncode} out={r.stdout.strip()!r} err={r.stderr.strip()!r}")
        return r
    except Exception as e:
        dbg(f"CMD {' '.join(cmd)} -> EXCEPTION {e}")
        raise


def blueutil_path():
    for p in ("/opt/homebrew/bin/blueutil", "/usr/local/bin/blueutil"):
        if os.path.exists(p):
            return p
    return shutil.which("blueutil")


def find_puck_mac(bu):
    """Find a Bluetooth GPS (any brand) in blueutil --paired output."""
    global PUCK_MAC, PUCK_NAME
    if PUCK_MAC:
        return PUCK_MAC
    try:
        r = run_as_user([bu, "--paired"])
        for line in r.stdout.splitlines():
            if looks_like_gps(line.upper()):
                m = re.search(r'address: ([0-9a-fA-F][0-9a-fA-F][-:](?:[0-9a-fA-F]{2}[-:]){4}[0-9a-fA-F]{2})', line)
                if m:
                    PUCK_MAC = m.group(1)
                    n = re.search(r'name: "([^"]+)"', line)
                    if n:
                        PUCK_NAME = n.group(1)
                    dbg(f"paired-list match: {PUCK_MAC} name={PUCK_NAME!r}")
                    return PUCK_MAC
    except Exception:
        pass
    return None


def double_connect(bu, mac):
    """The puck's magic knock: two --connect commands in quick succession.
    Empirically, the first wakes its Bluetooth stack (and fails), the
    second lands. Always fire both, back-to-back, no checks in between."""
    try:
        run_as_user([bu, "--connect", mac], timeout=15)
    except Exception:
        pass
    time.sleep(0.3)
    try:
        run_as_user([bu, "--connect", mac], timeout=15)
    except Exception:
        pass


MAC_RE = r'address: ([0-9a-fA-F]{2}[-:](?:[0-9a-fA-F]{2}[-:]){4}[0-9a-fA-F]{2})'


def discover_puck_mac():
    """Find the GPS via Bluetooth, not /dev: paired list first,
    then an active inquiry scan for GPS-looking devices."""
    global PUCK_MAC, PUCK_NAME
    bu = blueutil_path()
    if not bu:
        return None, "blueutil not found"
    mac = find_puck_mac(bu)
    if mac:
        return mac, "paired list"
    with lock:
        gps_data["Status"] = "Scanning Bluetooth for GPS device..."
        gps_data["Port_Name"] = "Bluetooth inquiry..."
    try:
        r = run_as_user([bu, "--inquiry", "10"], timeout=45)
        for line in r.stdout.splitlines():
            if looks_like_gps(line.upper()):
                m = re.search(MAC_RE, line)
                if m:
                    PUCK_MAC = m.group(1)
                    n = re.search(r'name: "([^"]+)"', line)
                    if n:
                        PUCK_NAME = n.group(1)
                    dbg(f"inquiry match: {PUCK_MAC} name={PUCK_NAME!r}")
                    return PUCK_MAC, "inquiry scan"
    except Exception as e:
        return None, f"inquiry failed: {e}"
    return None, "no GPS device in range"


def bt_startup_sequence():
    """The proven ritual, run at every application start:
    discover -> unpair -> pair (PIN) -> wait for node -> double-connect."""
    bu = blueutil_path()
    if not bu:
        with lock:
            gps_data["Status"] = "blueutil missing (brew install blueutil)"
        return False
    mac, how = discover_puck_mac()
    dbg(f"startup: discover -> {mac} ({how})")
    if not mac:
        with lock:
            gps_data["Status"] = f"No BT GPS found ({how})"
        return False
    with lock:
        gps_data["Status"] = f"Unpairing {mac}..."
    try:
        run_as_user([bu, "--unpair", mac], timeout=20)
    except Exception:
        pass
    time.sleep(2)
    paired_pin = None
    for pin in pin_candidates():
        with lock:
            gps_data["Status"] = f"Pairing (trying PIN {pin})..."
        try:
            r = run_as_user([bu, "--pair", mac, pin], timeout=45)
            if r.returncode == 0:
                paired_pin = pin
                break
        except Exception:
            pass
        time.sleep(1)
    if not paired_pin:
        global PIN_PROMPT_CANCELLED
        if not PIN_PROMPT_CANCELLED and not getattr(ARGS, "daemon", False):
            user_pin = request_pin_from_ui()
            if user_pin:
                with lock:
                    gps_data["Status"] = f"Pairing (PIN {user_pin})..."
                try:
                    r = run_as_user([bu, "--pair", mac, user_pin], timeout=45)
                    if r.returncode == 0:
                        paired_pin = user_pin
                except Exception:
                    pass
            else:
                PIN_PROMPT_CANCELLED = True  # don't nag again this session
    if not paired_pin:
        with lock:
            gps_data["Status"] = "Pairing FAILED - is the puck on? (wrong PIN?)"
        return False
    save_pin(paired_pin)
    dbg(f"startup: paired with PIN {paired_pin}")
    with lock:
        gps_data["Status"] = "Paired - waiting for serial port..."
    for _ in range(15):
        if find_gps_port():
            break
        time.sleep(1)
    with lock:
        gps_data["Status"] = "Connecting (double-tap)..."
    double_connect(bu, mac)
    dbg("startup: sequence complete")
    return True

MAP_PORT = 8765

MAP_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Taranto Live GPS</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
  html,body{margin:0;height:100%;font-family:-apple-system,Menlo,monospace}
  #map{height:100%}
  #hud{position:absolute;top:10px;right:10px;z-index:1000;background:rgba(20,22,28,.88);
       color:#d8dee9;padding:10px 14px;border-radius:10px;font-size:13px;line-height:1.5;
       min-width:210px;box-shadow:0 2px 10px rgba(0,0,0,.4)}
  #hud b{color:#8fbcbb}
  #status{font-weight:bold}
  .live{color:#a3be8c}.dead{color:#bf616a}
  label{user-select:none;cursor:pointer}
</style></head><body>
<div id="map"></div>
<div id="hud">
  <div id="status" class="dead">Waiting for data...</div>
  <div><b>Time:</b> <span id="t">-</span></div>
  <div><b>Sats:</b> <span id="s">-</span> &nbsp;<b>Alt:</b> <span id="a">-</span></div>
  <div><b>Fix:</b> <span id="f">-</span> &nbsp;<b>HDOP:</b> <span id="hd">-</span> &nbsp;<b>VDOP:</b> <span id="vd">-</span></div>
  <div><b>Used:</b> <span id="u">-</span></div>
  <div><b>Est. error:</b> <span id="e">-</span></div>
  <div style="margin-top:8px"><b>SNR (dB)</b> <span style="color:#7b8494;font-size:11px">outlined = used in fix</span></div>
  <div id="bars" style="display:flex;align-items:flex-end;gap:3px;height:52px;margin-top:3px"></div>
  <div style="margin-top:6px"><label><input type="checkbox" id="conf"> 95% confidence circle</label></div>
  <div><b>Speed:</b> <span id="v">-</span></div>
  <div><b>Course:</b> <span id="h">-</span></div>
  <div style="margin-top:6px"><label><input type="checkbox" id="follow" checked> Follow position</label></div>
  <div><label><input type="checkbox" id="trail" checked> Show trail</label></div>
</div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const map = L.map('map').setView([0,0], 2);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
  {maxZoom: 19, attribution: '&copy; OpenStreetMap'}).addTo(map);
let marker = null, firstFix = true;
const UERE_M = 5.0;   // ranging error budget for old single-freq GPS, metres
let sigmas = 1;        // 1 = ~65% confidence, 2 = ~95%
const acc = L.circle([0,0], {radius: 0, color:'#ebcb8b', weight:1.5,
  fillColor:'#ebcb8b', fillOpacity:0.15, interactive:false});
const trail = L.polyline([], {color:'#5e81ac', weight:3, opacity:.8}).addTo(map);
async function tick(){
  try{
    const r = await fetch('/pos'); const d = await r.json();
    const st = document.getElementById('status');
    st.textContent = d.status;
    st.className = d.status === 'LIVE FIX' ? 'live' : 'dead';
    document.getElementById('t').textContent = d.time;
    document.getElementById('s').textContent = d.sats;
    document.getElementById('a').textContent = d.alt;
    document.getElementById('v').textContent = d.speed;
    document.getElementById('h').textContent = d.heading;
    document.getElementById('f').textContent = d.fix;
    document.getElementById('hd').textContent = d.hdop;
    document.getElementById('vd').textContent = d.vdop;
    document.getElementById('u').textContent = d.used;
    const bars = document.getElementById('bars');
    const usedSet = new Set((d.used || '').split(','));
    bars.innerHTML = '';
    (d.sv || []).forEach(sat => {
      const snr = sat.snr || 0;
      const h = Math.max(3, Math.min(42, snr / 50 * 42));
      const col = snr === 0 ? '#4c566a'
                : snr < 20  ? '#bf616a'
                : snr < 33  ? '#ebcb8b'
                :             '#a3be8c';
      const wrap = document.createElement('div');
      wrap.style.cssText = 'display:flex;flex-direction:column;align-items:center;width:17px';
      wrap.title = 'PRN ' + sat.prn + ' | SNR ' + snr + ' dB'
        + (sat.el !== null ? ' | elev ' + sat.el + '\u00b0 az ' + sat.az + '\u00b0' : '');
      const bar = document.createElement('div');
      bar.style.cssText = 'width:11px;height:' + h + 'px;background:' + col
        + ';border-radius:2px 2px 0 0;'
        + (usedSet.has(sat.prn) ? 'outline:1.5px solid #eceff4;' : 'opacity:.75;');
      const lbl = document.createElement('div');
      lbl.textContent = sat.prn;
      lbl.style.cssText = 'font-size:9px;color:#9aa4b2;margin-top:1px';
      wrap.appendChild(bar); wrap.appendChild(lbl); bars.appendChild(wrap);
    });
    if(d.lat !== null && d.lon !== null){
      const p = [d.lat, d.lon];
      if(!marker){ marker = L.marker(p).addTo(map); acc.addTo(map); } else { marker.setLatLng(p); }
      const h = parseFloat(d.hdop);
      const el = document.getElementById('e');
      if(isFinite(h)){
        const r = h * UERE_M * sigmas;
        acc.setLatLng(p); acc.setRadius(r);
        el.textContent = '\u00b1' + r.toFixed(0) + ' m (' + (sigmas===1?'~65%':'~95%') + ')';
      } else {
        acc.setRadius(0); el.textContent = '-';
      }
      if(document.getElementById('trail').checked){
        const pts = trail.getLatLngs();
        if(!pts.length || map.distance(pts[pts.length-1], p) > 1){ trail.addLatLng(p); }
      }
      if(firstFix){ map.setView(p, 17); firstFix = false; }
      else if(document.getElementById('follow').checked){ map.panTo(p); }
    }
  }catch(e){
    const st = document.getElementById('status');
    st.textContent = 'Dashboard not reachable'; st.className = 'dead';
  }
}
setInterval(tick, 1000); tick();
document.getElementById('conf').addEventListener('change', function(){ sigmas = this.checked ? 2 : 1; });
</script></body></html>"""


class MapHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # keep curses screen clean

    def do_GET(self):
        if self.path == '/pos':
            with lock:
                payload = {
                    'lat': gps_data['Lat_Val'], 'lon': gps_data['Lon_Val'],
                    'status': gps_data['Status'], 'sats': gps_data['Satellites'],
                    'speed': gps_data['Speed'], 'heading': gps_data['Heading'],
                    'alt': gps_data['Altitude'], 'time': gps_data['UTC_Time'],
                    'fix': gps_data['Fix_Type'], 'hdop': gps_data['HDOP'],
                    'vdop': gps_data['VDOP'], 'pdop': gps_data['PDOP'],
                    'used': gps_data['Sats_Used'],
                    'sv': gps_data['Sats_View'],
                }
            body = json.dumps(payload).encode()
            ctype = 'application/json'
        else:
            body = MAP_HTML.encode()
            ctype = 'text/html; charset=utf-8'
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)


def map_server_thread():
    try:
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', MAP_PORT), MapHandler)
        srv.serve_forever()
    except OSError:
        pass  # port taken (e.g. second instance); dashboard still works


def open_map_in_browser():
    if getattr(ARGS, "no_web", False):
        return "Live map disabled (--no-web)"
    url = f"http://127.0.0.1:{MAP_PORT}"
    sudo_user = os.environ.get("SUDO_USER")
    # When running under sudo, open the browser as the real user,
    # not root, so it lands in the normal GUI session.
    cmd = ["sudo", "-u", sudo_user, "open", url] if sudo_user else ["open", url]
    try:
        subprocess.run(cmd, capture_output=True, timeout=10)
        return f"Live map opened: {url}"
    except Exception as e:
        return f"Map open failed: {e}"

# GPS week-number rollover correction for old receivers (10-bit week
# counter wraps every 1024 weeks / ~19.7 years). This puck's firmware
# is one epoch behind, so we add 1024 weeks to the reported date.
GPS_ROLLOVER_WEEKS = 1024

# NMEA timestamps describe a moment in the past by the time we parse them:
# fix-to-sentence delay, 4800-baud serialization, Bluetooth, buffering.
# Empirically ~0.5-0.8s. Added before rounding so the synced clock lands
# closer to true time. Tune by eye against a reference clock.
LATENCY_COMPENSATION_S = 0.65


def correct_gps_datetime(raw_date, raw_time, compensate=False):
    """NMEA ddmmyy + hhmmss(.sss) -> rollover-corrected UTC datetime, or None.
    With compensate=True, adds fractional seconds + pipeline latency and
    rounds to the nearest whole second (for clock-setting)."""
    try:
        dt = datetime(
            year=2000 + int(raw_date[4:6]),
            month=int(raw_date[2:4]),
            day=int(raw_date[0:2]),
            hour=int(raw_time[0:2]),
            minute=int(raw_time[2:4]),
            second=int(raw_time[4:6]),
            tzinfo=timezone.utc,
        )
        dt += timedelta(weeks=GPS_ROLLOVER_WEEKS)
        if compensate:
            frac = 0.0
            if '.' in raw_time:
                try:
                    frac = float('0' + raw_time[raw_time.index('.'):])
                except ValueError:
                    pass
            dt += timedelta(seconds=frac + LATENCY_COMPENSATION_S)
            # round to nearest whole second
            if dt.microsecond >= 500000:
                dt += timedelta(seconds=1)
            dt = dt.replace(microsecond=0)
        return dt
    except (ValueError, IndexError):
        return None

gps_data = {
    "Status": "Scanning for hardware...", "Port_Name": "None Found",
    "Lat": "N/A", "Lon": "N/A", "UTC_Time": "N/A", "UTC_Date": "N/A",
    "Speed": "0.0 knots", "Heading": "0.0°", "Altitude": "N/A", "Satellites": "0",
    "Raw_Time": "", "Raw_Date": "", "Sync_Message": "Press 'S' to sync Mac clock",
    "Lat_Val": None, "Lon_Val": None,
    "Fix_Type": "N/A", "PDOP": "N/A", "HDOP": "N/A", "VDOP": "N/A", "Sats_Used": "-",
    "Sats_View": [],
    "Link_Start": None, "Link_Last": None, "Link_Rate": 0.0, "Link_Total": 0,
    "Link_Dropouts": 0, "Link_LongestGap": 0.0, "Link_Reconnects": -1,
    "Pin_Request": False, "Pin_Response": None,
    "Raw_Log": []
}

lock = threading.Lock()
running = True
global_ser = None


def find_gps_port():
    """Locate the GPS serial node, any brand: prefer a node derived from
    the discovered device name, fall back to GPS name hints."""
    ports = glob.glob('/dev/cu.*')
    exclude = ("BLUETOOTH-INCOMING-PORT", "DEBUG-CONSOLE")
    candidates = [p for p in ports
                  if not any(e in os.path.basename(p).upper() for e in exclude)]
    if PUCK_NAME:
        san = re.sub(r'[^A-Za-z0-9]', '', PUCK_NAME).upper()
        if san:
            for p in candidates:
                node = re.sub(r'[^A-Za-z0-9]', '', os.path.basename(p)).upper()
                if san[:10] in node:
                    return p
    for p in candidates:
        if looks_like_gps(os.path.basename(p).upper()):
            return p
    return None


def force_system_teardown(signum, frame):
    global running, global_ser
    running = False
    try:
        curses.nocbreak()
        curses.echo()
        curses.curs_set(1)
        curses.endwin()
    except Exception:
        pass
    if global_ser and global_ser.is_open:
        try:
            global_ser.close()
        except Exception:
            pass
    sys.exit(0)


signal.signal(signal.SIGINT, force_system_teardown)
signal.signal(signal.SIGTERM, force_system_teardown)
signal.signal(signal.SIGHUP, force_system_teardown)


def convert_to_degrees(raw_value, direction):
    """Return (formatted_string, decimal_float_or_None)."""
    if not raw_value or raw_value == '':
        return "N/A", None
    try:
        dot_idx = raw_value.find('.')
        if dot_idx < 2:
            return "N/A", None
        degrees = float(raw_value[:dot_idx - 2])
        minutes = float(raw_value[dot_idx - 2:])
        decimal_degrees = degrees + (minutes / 60.0)
        if direction in ['S', 'W']:
            decimal_degrees = -decimal_degrees
        return f"{decimal_degrees:.6f}°", decimal_degrees
    except (ValueError, IndexError):
        return "Format Error", None


def read_serial_thread():
    global running, gps_data, global_ser
    gsv_accum = []  # accumulates satellites across a multi-sentence GSV set
    while running:
        # The full pairing ritual runs at startup AND after every dead
        # session. Empirical finding: after a puck power-cycle, only
        # unpair -> pair -> double-tap restores the stream; a mere
        # reconnect never does (the puck invalidates its link key).
        while running and not bt_startup_sequence():
            with lock:
                gps_data["Port_Name"] = "Waiting for GPS device..."
            time.sleep(5)
        if not running:
            break
        target_port = find_gps_port()
        if not target_port:
            with lock:
                gps_data["Status"] = "Serial port missing after pairing"
                gps_data["Port_Name"] = "Searching..."
            time.sleep(2)
            continue
        with lock:
            gps_data["Port_Name"] = target_port
        try:
            global_ser = serial.Serial(target_port, 4800, timeout=1, rtscts=False, dsrdtr=False, xonxoff=False)
            with lock:
                gps_data["Link_Reconnects"] += 1  # first open lands at 0
            rate_times = deque()
            timeout_counter = 0
            while running:
                try:
                    raw_line = global_ser.readline()
                except Exception:
                    break
                if not raw_line:
                    timeout_counter += 1
                    if timeout_counter > 5:
                        with lock:
                            gps_data["Status"] = f"TIMEOUT (reconnecting in {12 - timeout_counter}s)"
                    if timeout_counter > 12:
                        # Link is dead. Only the full pairing ritual
                        # brings this puck back - break to the outer
                        # loop, which re-runs it.
                        with lock:
                            gps_data["Status"] = "Link dead - re-running pairing ritual..."
                        break
                    continue
                timeout_counter = 0
                now = time.time()
                rate_times.append(now)
                while rate_times and now - rate_times[0] > 10:
                    rate_times.popleft()
                with lock:
                    if gps_data["Link_Start"] is None:
                        gps_data["Link_Start"] = now
                    last = gps_data["Link_Last"]
                    if last is not None:
                        gap = now - last
                        if gap > gps_data["Link_LongestGap"]:
                            gps_data["Link_LongestGap"] = gap
                        if gap > 5.0:
                            gps_data["Link_Dropouts"] += 1
                    gps_data["Link_Last"] = now
                    gps_data["Link_Total"] += 1
                    gps_data["Link_Rate"] = len(rate_times) / 10.0
                line = raw_line.decode('ascii', errors='ignore').strip()
                if not line or not line.startswith('$'):
                    continue
                with lock:
                    gps_data["Raw_Log"].append(line)
                    if len(gps_data["Raw_Log"]) > 5:
                        gps_data["Raw_Log"].pop(0)
                if line.startswith('$GPRMC'):
                    parts = line.split(',')
                    if len(parts) >= 11:
                        status = "LIVE FIX" if parts[2] == 'A' else "Searching..."
                        raw_time = parts[1]
                        raw_date = parts[9]
                        utc_time = "N/A"
                        utc_date = "N/A"
                        if len(raw_time) >= 6 and len(raw_date) >= 6:
                            corrected = correct_gps_datetime(raw_date, raw_time)
                            if corrected:
                                utc_time = corrected.strftime("%H:%M:%S UTC")
                                utc_date = corrected.strftime("%d/%m/%Y")
                        elif len(raw_time) >= 6:
                            utc_time = f"{raw_time[0:2]}:{raw_time[2:4]}:{raw_time[4:6]} UTC"
                        lat, lat_val = convert_to_degrees(parts[3], parts[4])
                        lon, lon_val = convert_to_degrees(parts[5], parts[6])
                        speed = "0.0 knots"
                        if parts[7]:
                            try:
                                knots = float(parts[7])
                                speed = f"{knots:.1f} kts ({knots * 1.15078:.1f} mph)"
                            except ValueError:
                                pass
                        heading = "0.0°"
                        if parts[8]:
                            try:
                                heading = f"{float(parts[8]):.1f}°"
                            except ValueError:
                                pass
                        with lock:
                            gps_data["Status"] = status
                            gps_data["Raw_Time"] = raw_time
                            gps_data["Raw_Date"] = raw_date
                            gps_data["UTC_Time"] = utc_time
                            gps_data["Lat"] = lat
                            gps_data["Lon"] = lon
                            gps_data["Lat_Val"] = lat_val
                            gps_data["Lon_Val"] = lon_val
                            gps_data["Speed"] = speed
                            gps_data["Heading"] = heading
                            gps_data["UTC_Date"] = utc_date
                elif line.startswith('$GPGSV'):
                    # $GPGSV,total_msgs,msg_num,sats_in_view,(prn,elev,az,snr)x4*CS
                    body = line.split('*')[0]
                    parts = body.split(',')
                    if len(parts) >= 4:
                        try:
                            total_msgs = int(parts[1])
                            msg_num = int(parts[2])
                        except ValueError:
                            total_msgs = msg_num = None
                        if msg_num is not None:
                            if msg_num == 1:
                                gsv_accum = []
                            i = 4
                            while i + 3 < len(parts):
                                prn = parts[i]
                                if prn:
                                    try:
                                        snr = int(parts[i + 3]) if parts[i + 3] else 0
                                    except ValueError:
                                        snr = 0
                                    try:
                                        el = int(parts[i + 1]) if parts[i + 1] else None
                                        az = int(parts[i + 2]) if parts[i + 2] else None
                                    except ValueError:
                                        el = az = None
                                    gsv_accum.append({'prn': prn, 'el': el, 'az': az, 'snr': snr})
                                i += 4
                            if msg_num == total_msgs:
                                snapshot = sorted(
                                    gsv_accum,
                                    key=lambda s: int(s['prn']) if s['prn'].isdigit() else 999)
                                with lock:
                                    gps_data["Sats_View"] = snapshot
                elif line.startswith('$GPGSA'):
                    parts = line.split(',')
                    if len(parts) >= 18:
                        fix_map = {'1': 'No Fix', '2': '2D', '3': '3D'}
                        fix_type = fix_map.get(parts[2], 'N/A')
                        used_ids = [p for p in parts[3:15] if p]
                        pdop = parts[15] if parts[15] else "N/A"
                        hdop = parts[16] if parts[16] else "N/A"
                        vdop = parts[17].split('*')[0] if parts[17] else ""
                        vdop = vdop if vdop else "N/A"
                        with lock:
                            gps_data["Fix_Type"] = fix_type
                            gps_data["PDOP"] = pdop
                            gps_data["HDOP"] = hdop
                            gps_data["VDOP"] = vdop
                            gps_data["Sats_Used"] = ",".join(used_ids) if used_ids else "-"
                elif line.startswith('$GPGGA'):
                    parts = line.split(',')
                    if len(parts) >= 11:
                        sats = parts[7] if parts[7] else "0"
                        altitude = "N/A"
                        if parts[9] and parts[10]:
                            altitude = f"{parts[9]} {parts[10]}"
                        with lock:
                            gps_data["Satellites"] = sats
                            gps_data["Altitude"] = altitude
        except Exception as e:
            with lock:
                gps_data["Status"] = f"Connecting... ({str(e)})"
            time.sleep(1)
        finally:
            if global_ser and global_ser.is_open:
                try:
                    global_ser.close()
                except Exception:
                    pass
            # Give bluetoothd a moment to fully tear down the old link
            # before the outer loop reopens the port (= new connect attempt).
            if running:
                time.sleep(3)


def sync_system_clock():
    global gps_data
    with lock:
        r_time = gps_data["Raw_Time"]
        r_date = gps_data["Raw_Date"]
        status = gps_data["Status"]
    if status != "LIVE FIX" or not r_time or not r_date:
        return "Sync Failed: Need active satellite Fix."
    corrected = correct_gps_datetime(r_date, r_time, compensate=True)
    if not corrected:
        return "Sync Failed: Could not parse GPS date/time."
    try:
        # macOS date format: [[[mm]dd]HH]MM[[cc]yy][.ss] -> MMDDhhmmYYYY.ss
        mac_date_string = corrected.strftime("%m%d%H%M%Y.%S")
        res1 = subprocess.run(["systemsetup", "-setusingnetworktime", "off"], capture_output=True)
        res2 = subprocess.run(["date", "-u", mac_date_string], capture_output=True)
        if res2.returncode != 0:
            err = res2.stderr.decode(errors='ignore').strip() or "permission denied (try sudo)"
            return f"Sync Failed: {err}"
        return f"SUCCESS! Clock set to {corrected.strftime('%H:%M:%S')} UTC (NTP disabled)"
    except Exception as e:
        return f"Sync Error: {str(e)}"


def draw_snr_bars(stdscr, sats, used_csv, top, left, max_y, max_x):
    """Vertical SNR bar chart: one column per satellite in view,
    numeric SNR perched on top of each bar."""
    if not sats or left + 8 >= max_x:
        return
    H = 7  # bar height in rows (one row reserved above for the number)
    used = set(u for u in used_csv.split(',') if u)
    try:
        stdscr.addstr(top, left, "SNR (dB)          outlined = used", curses.A_BOLD | curses.A_DIM)
    except curses.error:
        return
    for idx, s in enumerate(sats):
        x = left + idx * 3
        if x + 2 >= max_x:
            break
        snr = s.get('snr') or 0
        h = 0 if snr <= 0 else max(1, min(H, round(snr / 50.0 * H)))
        if snr == 0:
            attr = curses.A_DIM
        elif snr < 20:
            attr = curses.color_pair(1)
        elif snr < 33:
            attr = curses.color_pair(2)
        else:
            attr = curses.color_pair(3)
        for row in range(H):
            y = top + 2 + row
            if y >= max_y - 1:
                break
            filled = (H - row) <= h
            ch = "██" if filled else ("▁▁" if (snr == 0 and row == H - 1) else "  ")
            try:
                stdscr.addstr(y, x, ch, attr)
            except curses.error:
                pass
        if snr > 0:
            num_y = top + 2 + (H - h) - 1
            if 0 <= num_y < max_y - 1:
                try:
                    stdscr.addstr(num_y, x, f"{snr:2d}", attr)
                except curses.error:
                    pass
        prn = s.get('prn', '?')
        lattr = (curses.A_BOLD | curses.A_REVERSE) if prn in used else curses.A_DIM
        try:
            stdscr.addstr(top + 2 + H, x, f"{prn:>2}"[:2], lattr)
        except curses.error:
            pass


def draw_link_stats(stdscr, d, top, left, max_y, max_x):
    """Serial link health panel: the numbers behind 'seems stable'."""
    if left + 20 >= max_x or top + 6 >= max_y:
        return
    now = time.time()
    start = d.get("Link_Start")
    if start:
        up = int(now - start)
        uptime = f"{up // 3600:02d}:{(up % 3600) // 60:02d}:{up % 60:02d}"
    else:
        uptime = "--:--:--"
    last = d.get("Link_Last")
    ago = (now - last) if last is not None else None
    ago_s = f"{ago:5.1f}s" if ago is not None else "  n/a"
    stale = ago is not None and ago > 3.0
    lines = [
        ("LINK STATS", curses.A_BOLD | curses.A_DIM, 0),
        (f"Uptime:     {uptime}", 0, 0),
        (f"Rate:       {d.get('Link_Rate', 0):.1f} msg/s   Total: {d.get('Link_Total', 0)}", 0, 0),
        (f"Last data:  {ago_s} ago", curses.color_pair(1) | curses.A_BOLD if stale else curses.color_pair(3), 0),
        (f"Dropouts:   {d.get('Link_Dropouts', 0)}   Longest gap: {d.get('Link_LongestGap', 0):.1f}s", 0, 0),
        (f"Reconnects: {max(0, d.get('Link_Reconnects', 0))}", 0, 0),
    ]
    for i, (text, attr, _) in enumerate(lines):
        if top + i >= max_y - 1:
            break
        try:
            stdscr.addstr(top + i, left, text[:max_x - left - 1], attr)
        except curses.error:
            pass


def start_background_threads():
    threading.Thread(target=read_serial_thread, daemon=True).start()
    if not getattr(ARGS, "no_web", False):
        threading.Thread(target=map_server_thread, daemon=True).start()

    def warm_mac_cache():
        bu = blueutil_path()
        if bu:
            find_puck_mac(bu)
    threading.Thread(target=warm_mac_cache, daemon=True).start()


def run_simple(interval):
    """Cut-down text mode: one line per refresh - fix, lat, lon, speed.
    Pipes and logs cleanly; Ctrl-C to quit."""
    print(f"{APP_NAME} v{VERSION} build {BUILD} - simple mode "
          f"(interval {interval:.1f}s, Ctrl-C to quit)", flush=True)
    global running
    while running:
        with lock:
            d = gps_data.copy()
        if d.get("Pin_Request") and d.get("Pin_Response") is None:
            try:
                entered = input("Bluetooth PIN for GPS (blank to cancel): ")
            except (EOFError, KeyboardInterrupt):
                entered = ""
            with lock:
                gps_data["Pin_Response"] = entered
            continue
        stamp = datetime.now().strftime("%H:%M:%S")
        fix = d.get("Fix_Type", "N/A")
        status = d.get("Status", "?")
        lock_txt = f"{status} ({fix})" if fix != "N/A" else status
        print(f"{stamp} | {lock_txt:<32.32} | Lat {d.get('Lat', 'N/A'):>12} | "
              f"Lon {d.get('Lon', 'N/A'):>12} | {d.get('Speed', 'N/A')}", flush=True)
        time.sleep(max(0.1, interval))


def run_daemon(sync_interval):
    """Headless clock daemon: acquire a fix, sync the system clock,
    repeat on schedule. Failed syncs retry in 60s; no fix delays,
    never skips. Logs one line per event."""
    def log(msg):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"{stamp} {msg}", flush=True)
        dbg(f"daemon: {msg}")

    log(f"{APP_NAME} v{VERSION} build {BUILD} - clock daemon "
        f"(sync every {sync_interval:.0f}s)")
    if os.geteuid() != 0:
        log("WARNING: not running as root - clock syncs WILL fail. Run with sudo.")
    global running
    next_sync = 0.0        # sync as soon as a fix exists
    last_wait_log = 0.0
    while running:
        now = time.time()
        if now >= next_sync:
            with lock:
                status = gps_data["Status"]
                sats = gps_data["Satellites"]
            if status == "LIVE FIX":
                msg = sync_system_clock()
                log(f"sync: {msg}")
                if msg.startswith("SUCCESS"):
                    next_sync = now + sync_interval
                else:
                    next_sync = now + 60  # retry soon, not next hour
            else:
                if now - last_wait_log > 300:
                    log(f"waiting for fix (status: {status}, sats: {sats})")
                    last_wait_log = now
                next_sync = now + 30
        time.sleep(5)


def draw_dashboard(stdscr):
    global running, gps_data
    curses.curs_set(0)
    try:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_RED, -1)
        curses.init_pair(2, curses.COLOR_YELLOW, -1)
        curses.init_pair(3, curses.COLOR_GREEN, -1)
    except curses.error:
        pass  # monochrome terminal: bars still draw, attrs fall back
    stdscr.nodelay(True)
    stdscr.timeout(100)
    show_stream = True
    while running:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        with lock:
            d = gps_data.copy()
            log_lines = list(d["Raw_Log"])
        try:
            if max_y <= 25 or max_x <= 60:
                stdscr.addstr(0, 0, "Terminal window too small!")
                stdscr.addstr(1, 0, f"Current size: {max_x}x{max_y}")
                stdscr.addstr(2, 0, "Please enlarge your Terminal window to at least 62x28.")
                stdscr.addstr(4, 0, "Press [Q] to Exit.")
            else:
                banner_w = max_x - 1
                stdscr.addstr(0, 0, "=" * banner_w, curses.A_BOLD)
                title_bar = APP_NAME.center(banner_w)
                ver_tag = f" v{VERSION} build {BUILD} "
                if banner_w > len(ver_tag) + len(APP_NAME) + 4:
                    title_bar = title_bar[:banner_w - len(ver_tag)] + ver_tag
                stdscr.addstr(1, 0, title_bar, curses.A_REVERSE)
                stdscr.addstr(2, 0, "=" * banner_w, curses.A_BOLD)
                stdscr.addstr(4, 2, f"Active Port:    {d['Port_Name']}")
                stdscr.addstr(5, 2, f"GPS Status:     {d['Status']}  ({d['Fix_Type']})")
                stdscr.addstr(6, 2, f"Satellites:     {d['Satellites']} tracked  [IDs: {d['Sats_Used']}]")
                stdscr.addstr(7, 2, f"DOP P/H/V:      {d['PDOP']} / {d['HDOP']} / {d['VDOP']}")
                stdscr.addstr(8, 0, "-----------------------------------------------")
                stdscr.addstr(9, 2, f"Date:           {d['UTC_Date']}")
                stdscr.addstr(10, 2, f"Time:           {d['UTC_Time']}")
                stdscr.addstr(11, 0, "-----------------------------------------------")
                stdscr.addstr(12, 2, f"Latitude:       {d['Lat']}")
                stdscr.addstr(13, 2, f"Longitude:      {d['Lon']}")
                stdscr.addstr(14, 2, f"Altitude:       {d['Altitude']}")
                stdscr.addstr(15, 0, "-----------------------------------------------")
                stdscr.addstr(16, 2, f"Ground Speed:   {d['Speed']}")
                stdscr.addstr(17, 2, f"True Course:    {d['Heading']}")
                stdscr.addstr(18, 0, "===============================================", curses.A_BOLD)
                stdscr.addstr(19, 2, f"System Action:  {d['Sync_Message']}", curses.A_STANDOUT)
                stdscr.addstr(20, 2, "Controls: [S] Sync | [M] Map | [D] Stream | [Q] Quit")
                if show_stream:
                    stdscr.addstr(22, 0, "=== LIVE NMEA DATA STREAM FROM SERIAL PORT ===", curses.A_BOLD | curses.A_DIM)
                    start_row = 23
                    if not log_lines:
                        stdscr.addstr(start_row, 2, "[ No data bytes arriving. Check GPS green LED indicator ]", curses.A_DIM)
                    else:
                        for i, log_line in enumerate(log_lines):
                            if start_row + i < max_y - 1:
                                truncated_line = log_line[:(max_x - 4)]
                                stdscr.addstr(start_row + i, 2, truncated_line)
                else:
                    stdscr.addstr(22, 0, "=== NMEA stream hidden - press [D] to show ===", curses.A_DIM)
                draw_snr_bars(stdscr, d.get("Sats_View", []), d.get("Sats_Used", ""),
                              top=4, left=52, max_y=max_y, max_x=max_x)
                draw_link_stats(stdscr, d, top=14, left=52, max_y=max_y, max_x=max_x)
        except curses.error:
            pass
        if d.get("Pin_Request") and d.get("Pin_Response") is None:
            prompt = " Bluetooth PIN for GPS (Enter blank to cancel): "
            row = min(max_y - 2, 21)
            try:
                stdscr.addstr(row, 2, prompt, curses.A_STANDOUT)
                stdscr.refresh()
                curses.echo()
                curses.curs_set(1)
                stdscr.nodelay(False)
                entered = stdscr.getstr(row, 2 + len(prompt) + 1, 16).decode('utf-8', 'ignore')
            except Exception:
                entered = ""
            finally:
                try:
                    curses.noecho()
                    curses.curs_set(0)
                    stdscr.nodelay(True)
                    stdscr.timeout(100)
                except curses.error:
                    pass
            with lock:
                gps_data["Pin_Response"] = entered
            continue
        stdscr.refresh()
        try:
            key = stdscr.getch()
            if key in [ord('q'), ord('Q')]:
                running = False
                break
            elif key in [ord('d'), ord('D')]:
                show_stream = not show_stream
            elif key in [ord('m'), ord('M')]:
                result_msg = open_map_in_browser()
                with lock:
                    gps_data["Sync_Message"] = result_msg
            elif key in [ord('s'), ord('S')]:
                with lock:
                    gps_data["Sync_Message"] = "Syncing with atomic clocks..."
                stdscr.refresh()
                result_msg = sync_system_clock()
                with lock:
                    gps_data["Sync_Message"] = result_msg
        except curses.error:
            pass


def main():
    global running, ARGS
    ARGS = parse_args()
    dbg(f"=== {APP_NAME} v{VERSION} build {BUILD} ({BUILD_DATE}) starting "
        f"(simple={ARGS.simple} no_web={ARGS.no_web} pin={'set' if ARGS.pin else 'none'}) ===")
    try:
        locale.setlocale(locale.LC_ALL, '')
    except locale.Error:
        pass
    start_background_threads()
    try:
        if ARGS.daemon:
            try:
                run_daemon(ARGS.sync_interval)
            except KeyboardInterrupt:
                pass
        elif ARGS.simple:
            try:
                run_simple(ARGS.interval)
            except KeyboardInterrupt:
                pass
        else:
            curses.wrapper(draw_dashboard)
    finally:
        running = False
        if global_ser and global_ser.is_open:
            try:
                global_ser.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
