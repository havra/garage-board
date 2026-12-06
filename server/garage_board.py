#!/usr/bin/env python3
"""Garage departure board feed. LAN-only. Secrets stay in-process from the vault."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
BIND = os.environ.get("GARAGE_BOARD_BIND", "10.0.0.20")
PORT = int(os.environ.get("GARAGE_BOARD_PORT", "8878"))
HA_URL = os.environ.get("HASS_URL", "http://10.0.0.222:8123")
ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "board"
CACHE_LOCK = threading.Lock()
CACHE = {"payload": None, "ts": 0.0}
CACHE_TTL = 5.0
NTFY_TTL = 60.0
NTFY_CACHE = {"payload": None, "ts": 0.0}
NTFY_LOCK = threading.Lock()
RENDER_EVENTS = []
RENDER_LOCK = threading.Lock()
RENDER_FILE = Path(os.environ.get("GARAGE_BOARD_STATE", str(ROOT / "state" / "rendered.json")))

KUMA_STATUS = [
    ("sensor.home_assistant_status", "sensor.home_assistant_uptime_1_day", "HA", "HOME AST"),
    ("sensor.traefik_status", "sensor.traefik_uptime_1_day", "TRAEFIK", "PROXY"),
    ("sensor.nas_status", "sensor.nas_uptime_1_day", "NAS", "NAS"),
    ("sensor.dns_status", "sensor.dns_uptime_1_day", "DNS", "HOME DNS"),
    ("sensor.hub_status", None, "HUB", "HUB"),
    ("sensor.printer_status", "sensor.printer_uptime_1_day", "PRINTER", "LASER"),
    ("sensor.vpn_status", "sensor.vpn_uptime_1_day", "VPN", "TUNNEL"),
]

TCP_HOSTS = [
    ("HA", "10.0.0.222", 8123),
    ("HYPERVISOR", "10.0.0.19", 8006),
    ("AGENT", "127.0.0.1", 8080),
    ("APPS", "10.0.0.10", 80),
    ("GRAFANA", "10.0.0.154", 3000),
    ("PROM", "10.0.0.159", 9090),
    ("NTFY", "10.0.0.111", 80),
    ("KUMA", "10.0.0.10", 3001),
]


def vault(name: str) -> str | None:
    """Read a secret from the environment, or from an optional SECRETS_CLI."""
    env_name = name.upper().replace("-", "_")
    if os.environ.get(env_name):
        return os.environ[env_name]
    cli = os.environ.get("SECRETS_CLI")
    if not cli:
        return None
    try:
        p = subprocess.run(
            [cli, "get", name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if p.returncode != 0:
            return None
        return p.stdout.rstrip() or None
    except Exception:
        return None



def http_json(url: str, headers: dict | None = None, timeout: float = 8.0):
    req = Request(url, headers=headers or {})
    with urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, raw, json.loads(raw.decode() or "null")


def http_bytes(url: str, headers: dict | None = None, timeout: float = 8.0):
    req = Request(url, headers=headers or {})
    with urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def now_pt() -> datetime:
    return datetime.now(TZ)


def fmt_time(ts) -> str:
    if ts is None:
        return ""
    if isinstance(ts, (int, float)):
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(TZ)
    else:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(TZ)
        except Exception:
            return str(ts)[11:16] if len(str(ts)) >= 16 else str(ts)[:8]
    return dt.strftime("%H:%M")


def c_to_f(c):
    try:
        return round(float(c) * 9 / 5 + 32)
    except Exception:
        return None


def tcp_ok(host: str, port: int, timeout: float = 0.8) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def state_map(states):
    return {s.get("entity_id"): s for s in states}


def st(states, eid, default="unknown"):
    s = states.get(eid) or {}
    return s.get("state", default)


def attr(states, eid, key, default=None):
    s = states.get(eid) or {}
    return (s.get("attributes") or {}).get(key, default)


def row(flight, origin, destination, note, status, severity, time_label, sort=50):
    return {
        "id": flight,
        "flight": flight,
        "origin": origin,
        "destination": destination,
        "note": note,
        "status": status,
        "severity": severity,
        "time": time_label,
        "sort": sort,
    }


def collect_ha(token):
    rows = []
    src_ok = False
    err = None
    states = {}
    try:
        _, _, data = http_json(
            HA_URL.rstrip("/") + "/api/states",
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        states = state_map(data)
        src_ok = True
    except Exception as e:
        err = type(e).__name__
        return rows, src_ok, err, states

    # Garage light / door
    light = st(states, "light.garage")
    light_t = fmt_time((states.get("light.garage") or {}).get("last_changed"))
    if light == "on":
        rows.append(row("LT01", "GARAGE", "LIGHT", "GARAGE LIGHT ON", "ON", "ok", light_t, 40))
    elif light == "off":
        rows.append(row("LT01", "GARAGE", "LIGHT", "GARAGE LIGHT OFF", "OFF", "info", light_t, 80))
    else:
        rows.append(row("LT01", "GARAGE", "LIGHT", f"STATE {light}", "CHECK", "warn", light_t, 20))

    door = st(states, "cover.garage_door")
    door_t = fmt_time((states.get("cover.garage_door") or {}).get("last_changed"))
    if door == "open":
        rows.append(row("DR01", "GARAGE", "DOOR", "DOOR IS OPEN", "OPEN", "warn", door_t, 15))
    else:
        rows.append(row("DR01", "GARAGE", "DOOR", f"DOOR {door.upper()}", door.upper()[:10], "ok" if door == "closed" else "info", door_t, 70))

    motion = st(states, "binary_sensor.garage_motion")
    motion_t = fmt_time((states.get("binary_sensor.garage_motion") or {}).get("last_changed"))
    if motion == "on":
        rows.append(row("MO01", "GARAGE", "MOTION", "MOTION DETECTED", "ACTIVE", "info", motion_t, 45))

    # Weather
    w = states.get("weather.forecast_home") or {}
    wa = w.get("attributes") or {}
    f = c_to_f(wa.get("temperature"))
    cond = (w.get("state") or "n/a").replace("-", " ").upper()
    hum = wa.get("humidity")
    wind = wa.get("wind_speed")
    note = f"{f}F {cond}" if f is not None else cond
    if hum is not None:
        note += f" RH{int(float(hum))}%"
    if wind is not None:
        try:
            note += f" W{int(round(float(wind)))}KPH"
        except Exception:
            pass
    rows.append(row("WX01", "METNO", "WEATHER", note, cond[:10], "info", fmt_time(w.get("last_updated")), 60))

    # Kuma monitors
    for eid, up_eid, code, name in KUMA_STATUS:
        val = st(states, eid, "")
        if not val or val in ("unknown", "unavailable", ""):
            continue
        up = st(states, up_eid, "") if up_eid else ""
        try:
            up_s = f"{float(up):.0f}% 1D" if up not in ("", "unknown", "unavailable") else ""
        except Exception:
            up_s = ""
        ok = val.lower() == "up"
        rows.append(row(
            "KM" + code[:3],
            "KUMA",
            name,
            (up_s or val.upper()),
            "ON TIME" if ok else "DOWN",
            "ok" if ok else "crit",
            fmt_time((states.get(eid) or {}).get("last_changed")),
            10 if not ok else 55,
        ))

    # NAS security
    syn = st(states, "binary_sensor.nas_security_status")
    if syn == "on":
        rows.append(row("AL01", "NAS", "SECURITY", "NAS SECURITY UNSAFE", "ALERT", "warn",
                        fmt_time((states.get("binary_sensor.nas_security_status") or {}).get("last_changed")), 18))

    # Printer / X1
    pr = st(states, "sensor.printer_job_status", "")
    if pr and pr not in ("unknown", "unavailable", "", "idle", "finish", "finished", "success"):
        sev = "warn" if pr.lower() in ("failed", "error", "offline") else "info"
        rows.append(row("PR01", "PRINTER", "X1 CARBON", f"PRINT {pr.upper()}", pr.upper()[:10], sev,
                        fmt_time((states.get("sensor.printer_job_status") or {}).get("last_changed")),
                        16 if sev == "warn" else 65))

    # EV charger, if present
    twc = st(states, "sensor.ev_charger_status", "")
    if twc and twc not in ("unknown", "unavailable", ""):
        rows.append(row("EV01", "EV", "CHARGER", twc.upper(), twc.upper()[:10],
                        "info", fmt_time((states.get("sensor.ev_charger_status") or {}).get("last_changed")), 75))

    return rows, src_ok, err, states


def collect_prometheus():
    rows = []
    ok = False
    err = None
    try:
        _, _, data = http_json("http://10.0.0.159:9090/api/v1/alerts", timeout=5)
        ok = True
        alerts = (data.get("data") or {}).get("alerts") or []
        firing = [a for a in alerts if (a.get("state") or "").lower() in ("firing", "active", "pending")]
        if not firing:
            rows.append(row("PM01", "PROM", "ALERTS", "NO FIRING RULES", "ON TIME", "ok", fmt_time(now_pt()), 85))
        for i, a in enumerate(firing[:6], start=1):
            labels = a.get("labels") or {}
            ann = a.get("annotations") or {}
            name = labels.get("alertname") or "ALERT"
            inst = labels.get("instance") or labels.get("job") or ""
            summary = ann.get("summary") or ann.get("description") or inst
            sev = "crit" if (labels.get("severity") or "").lower() in ("critical", "page") else "warn"
            rows.append(row(f"PM{i:02d}", "PROM", name[:16], str(summary)[:24], "FIRING", sev, fmt_time(now_pt()), 8))
    except Exception as e:
        err = type(e).__name__
    return rows, ok, err


def collect_grafana():
    rows = []
    ok = False
    err = None
    user = vault("grafana_admin_user") or "admin"
    pw = vault("grafana_pass") or vault("grafana_password")
    if not pw:
        return rows, False, "no_vault"
    import base64
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    headers = {
        "Authorization": f"Basic {token}",
        "Host": "grafana.example.com",
        "Accept": "application/json",
    }
    urls = [
        "http://10.0.0.154:3000/api/alertmanager/grafana/api/v2/alerts?active=true&silenced=false&inhibited=false",
        "http://10.0.0.154:3000/api/prometheus/grafana/api/v1/alerts",
    ]
    try:
        body = None
        for url in urls:
            try:
                _, raw, data = http_json(url, headers=headers, timeout=6)
                body = data
                break
            except HTTPError as e:
                if e.code in (401, 403):
                    err = f"http{e.code}"
                    return rows, False, err
                continue
        if body is None:
            return rows, False, err or "no_endpoint"
        ok = True
        # Normalize to a list of active alerts. Alertmanager v2 returns a list
        # with status.state == "active"; Grafana API returns data.alerts.
        if isinstance(body, list):
            alerts = body
        elif isinstance(body, dict):
            alerts = (body.get("data") or {}).get("alerts") or body.get("alerts") or []
        else:
            alerts = []
        active = []
        for a in alerts:
            state = a.get("status") or a.get("state") or {}
            if isinstance(state, dict):
                stn = (state.get("state") or "").lower()
            else:
                stn = str(state).lower()
            if stn in ("active", "firing", "pending", "alerting"):
                active.append(a)
        if not active:
            rows.append(row("GF01", "GRAFANA", "ALERTS", "NO ACTIVE ALERTS", "ON TIME", "ok", fmt_time(now_pt()), 86))
        for i, a in enumerate(active[:6], start=1):
            labels = a.get("labels") or {}
            name = labels.get("alertname") or labels.get("rulename") or "ALERT"
            summary = (a.get("annotations") or {}).get("summary") or labels.get("instance") or ""
            rows.append(row(f"GF{i:02d}", "GRAFANA", str(name)[:16], str(summary)[:24], "FIRING", "warn", fmt_time(now_pt()), 9))
    except Exception as e:
        err = type(e).__name__
    return rows, ok, err


def collect_ntfy():
    # ntfy rate-limits frequent polling (429); cache results for NTFY_TTL and
    # request a bounded window with since= so repeats are cheap.
    with NTFY_LOCK:
        if NTFY_CACHE["payload"] is not None and (time.time() - NTFY_CACHE["ts"]) < NTFY_TTL:
            return NTFY_CACHE["payload"]
    rows, ok, err = _collect_ntfy_fetch()
    payload = (rows, ok, err)
    if ok:
        with NTFY_LOCK:
            NTFY_CACHE["payload"] = payload
            NTFY_CACHE["ts"] = time.time()
    return payload


def _collect_ntfy_fetch():
    rows = []
    ok = False
    err = None
    messages = []
    for topic in ("alerts", "agents"):
        try:
            _, raw = http_bytes(f"http://10.0.0.111/{topic}/json?poll=1&since=30m", timeout=6)
            ok = True
            # NDJSON or concatenated JSON objects
            text = raw.decode(errors="replace").strip()
            if not text:
                continue
            # try split lines first, else decoder raw objects
            parts = [ln for ln in text.splitlines() if ln.strip()]
            parsed = []
            if parts:
                for ln in parts:
                    try:
                        parsed.append(json.loads(ln))
                    except Exception:
                        parsed = []
                        break
            if not parsed:
                dec = json.JSONDecoder()
                idx = 0
                while idx < len(text):
                    while idx < len(text) and text[idx].isspace():
                        idx += 1
                    if idx >= len(text):
                        break
                    obj, end = dec.raw_decode(text, idx)
                    parsed.append(obj)
                    idx = end
            for m in parsed:
                if not isinstance(m, dict):
                    continue
                if m.get("event") and m.get("event") != "message":
                    continue
                if "message" not in m and "title" not in m:
                    continue
                messages.append(m)
        except Exception as e:
            err = type(e).__name__
    messages.sort(key=lambda m: m.get("time") or 0, reverse=True)
    # de-dup by id
    seen = set()
    uniq = []
    for m in messages:
        mid = m.get("id") or json.dumps(m, sort_keys=True)[:80]
        if mid in seen:
            continue
        seen.add(mid)
        uniq.append(m)
    for i, m in enumerate(uniq[:5], start=1):
        title = (m.get("title") or "").strip()
        msg = (m.get("message") or "").strip().replace("\n", " ")
        note = (title or msg)[:24]
        dest = (title or m.get("topic") or "NTFY")[:16]
        # severity from title
        blob = (title + " " + msg).lower()
        if any(k in blob for k in ("firing", "critical", "down", "failed", "alert")):
            sev, status, sort = "warn", "ALERT", 12
        else:
            sev, status, sort = "info", "NOTICE", 48
        rows.append(row(f"NT{i:02d}", "NTFY", dest, note, status, sev, fmt_time(m.get("time")), sort))
    if ok and not rows:
        rows.append(row("NT01", "NTFY", "TOPICS", "NO RECENT MESSAGES", "QUIET", "ok", fmt_time(now_pt()), 88))
    return rows, ok, err


def collect_tcp():
    rows = []
    downs = []
    ups = []
    for name, host, port in TCP_HOSTS:
        if tcp_ok(host, port):
            ups.append(name)
        else:
            downs.append(name)
            rows.append(row("HS" + name[:3], "HOST", name, f"{host}:{port} NO CONNECT", "DOWN", "crit", fmt_time(now_pt()), 5))
    if not downs:
        rows.append(row("HS01", "HOSTS", "TCP CHECKS", " ".join(ups[:6]), "ON TIME", "ok", fmt_time(now_pt()), 90))
    return rows, True, None


def collect_vpn_watch():
    rows = []
    p = Path(os.environ.get("VPN_WATCH_FILE", str(ROOT / "state" / "vpn_watch.json")))
    if not p.exists():
        return rows, False, "no_state"
    try:
        data = json.loads(p.read_text())
        last_ok = data.get("last_ok_at")
        last_alert = data.get("last_alert_at")
        key = data.get("last_alert_key") or ""
        # if last_ok is newer than last_alert, tunnels are ok
        if last_ok and (not last_alert or float(last_ok) >= float(last_alert)):
            rows.append(row("VP01", "VPN", "TUNNELS", "WATCH OK", "ON TIME", "ok", fmt_time(last_ok), 58))
        else:
            rows.append(row("VP01", "VPN", "TUNNELS", (str(key) or "ALERT")[:24], "ALERT", "warn", fmt_time(last_alert), 11))
        return rows, True, None
    except Exception as e:
        return rows, False, type(e).__name__


def build_payload():
    token = vault("hass_token")
    all_rows = []
    sources = {}

    if token:
        rows, ok, err, _states = collect_ha(token)
        all_rows.extend(rows)
        sources["home_assistant"] = "ok" if ok else f"err:{err}"
    else:
        sources["home_assistant"] = "err:no_token"

    rows, ok, err = collect_prometheus()
    all_rows.extend(rows)
    sources["prometheus"] = "ok" if ok else f"err:{err}"

    rows, ok, err = collect_grafana()
    all_rows.extend(rows)
    sources["grafana"] = "ok" if ok else f"err:{err}"

    rows, ok, err = collect_ntfy()
    all_rows.extend(rows)
    sources["ntfy"] = "ok" if ok else f"err:{err}"

    rows, ok, err = collect_tcp()
    all_rows.extend(rows)
    sources["hosts"] = "ok" if ok else f"err:{err}"

    rows, ok, err = collect_vpn_watch()
    all_rows.extend(rows)
    sources["vpn_watch"] = "ok" if ok else f"err:{err}"

    # Sort: severity weight then sort key
    weight = {"crit": 0, "warn": 1, "info": 2, "ok": 3}
    all_rows.sort(key=lambda r: (weight.get(r.get("severity"), 9), r.get("sort", 50), r.get("flight")))

    # Dedup flight codes by appending
    seen = {}
    for r in all_rows:
        f = r["flight"]
        seen[f] = seen.get(f, 0) + 1
        if seen[f] > 1:
            r["flight"] = (f[:3] + str(seen[f]))[:5]

    crit = sum(1 for r in all_rows if r["severity"] == "crit")
    warn = sum(1 for r in all_rows if r["severity"] == "warn")
    if crit:
        ticker = f"{crit} CRITICAL · {warn} DELAYED · SEE RED ROWS"
    elif warn:
        top = next((r for r in all_rows if r["severity"] == "warn"), None)
        ticker = f"{warn} DELAYED · {top['origin']} {top['destination']} {top['note']}" if top else f"{warn} DELAYED ITEMS"
    else:
        ticker = "ALL SERVICES ON TIME · GARAGE BOARD LIVE"

    now = now_pt()
    src_bits = " ".join(f"{k.upper()}={'OK' if v=='ok' else 'FAIL'}" for k, v in sources.items())
    return {
        "generated": now.isoformat(),
        "station": "HOME GARAGE",
        "ticker": ticker,
        "updated_label": "AS OF " + now.strftime("%H:%M:%S PT"),
        "sources_label": "SOURCES " + src_bits,
        "sources": sources,
        "offline": sources.get("home_assistant") != "ok",
        "rows": all_rows[:14],
    }


def cached_payload():
    with CACHE_LOCK:
        if CACHE["payload"] and (time.time() - CACHE["ts"]) < CACHE_TTL:
            return CACHE["payload"]
    payload = build_payload()
    with CACHE_LOCK:
        CACHE["payload"] = payload
        CACHE["ts"] = time.time()
    return payload


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".json": "application/json; charset=utf-8",
    ".ico": "image/x-icon",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "GarageBoard/1.0"

    def log_message(self, fmt, *args):
        # never log query strings that could contain tokens (none expected)
        sys_stderr = __import__("sys").stderr
        peer = self.client_address[0] if self.client_address else "?"
        print(f"{now_pt().strftime('%Y-%m-%d %H:%M:%S %Z')} {peer} {fmt % args}", file=sys_stderr, flush=True)

    def _send(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not getattr(self, "_suppress_body", False):
            self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path

        if path in ("/api/rendered",):
            ev = {
                "ts": time.time(),
                "iso": now_pt().isoformat(),
                "peer": self.client_address[0] if self.client_address else "",
                "qs": urlparse(self.path).query,
            }
            with RENDER_LOCK:
                RENDER_EVENTS.append(ev)
                del RENDER_EVENTS[:-20]
                try:
                    RENDER_FILE.parent.mkdir(parents=True, exist_ok=True)
                    RENDER_FILE.write_text(json.dumps({"last": ev, "recent": RENDER_EVENTS}, indent=2))
                except Exception:
                    pass
            self._send(200, json.dumps({"ok": True, "ts": ev["ts"]}).encode(), "application/json")
            return
        if path in ("/api/rendered/last",):
            with RENDER_LOCK:
                body = json.dumps({"last": (RENDER_EVENTS[-1] if RENDER_EVENTS else None), "recent": list(RENDER_EVENTS)}).encode()
            self._send(200, body, "application/json")
            return

        if path.startswith("/api/launch"):
            qs = urlparse(self.path).query
            token = vault("hass_token")
            force = "force=1" in qs
            if not force and token and not automation_enabled(token):
                self._send(409, b'{"ok":false,"reason":"automation_disabled"}', "application/json")
                return
            ok = adb_launch("http_api" + ("_force" if force else ""))
            self._send(200, json.dumps({"ok": ok}).encode(), "application/json")
            return
        if path in ("/api/board.json", "/api/board"):
            try:
                payload = cached_payload()
                body = json.dumps(payload, allow_nan=False).encode()
                self._send(200, body, "application/json; charset=utf-8")
            except Exception:
                traceback.print_exc()
                self._send(500, b'{"error":"board_build_failed"}', "application/json")
            return
        if path in ("/", "/index.html"):
            path = "/index.html"
        rel = path.lstrip("/")
        fp = (BOARD / rel).resolve()
        if BOARD.resolve() not in fp.parents and fp != BOARD.resolve() and not str(fp).startswith(str(BOARD.resolve()) + os.sep):
            if fp != (BOARD / "index.html").resolve() and BOARD.resolve() not in fp.parents:
                self._send(403, b"forbidden", "text/plain")
                return
        if not fp.is_file():
            # allow exact board files
            if not (BOARD / rel).is_file():
                self._send(404, b"not found", "text/plain")
                return
            fp = BOARD / rel
        data = fp.read_bytes()
        ctype = MIME.get(fp.suffix, "application/octet-stream")
        self._send(200, data, ctype)

    def do_HEAD(self):
        # HEAD must return headers only, so suppress the body write.
        self._suppress_body = True
        self.do_GET()
        self._suppress_body = False

# --- App launch helper -------------------------------------------------
# Some Android TV integrations expose an empty activity_list and will not
# launch a sideloaded APK via remote.turn_on / play_media. When the staged
# Home Assistant automation is enabled, this process watches the garage
# light over the HA websocket and starts the app with ADB (now authorized).

LAUNCH_PKG = "us.example.garageboard"
LAUNCH_COMPONENT = "us.example.garageboard/.MainActivity"
LAUNCH_TV = "10.0.0.30:5555"
LAUNCH_AUTO = "automation.garage_light_tv_board"
LAUNCH_LIGHT = "light.garage"


def adb_launch(reason: str) -> bool:
    try:
        r = subprocess.run(
            ["adb", "-s", LAUNCH_TV, "shell", "am", "start", "-n", LAUNCH_COMPONENT],
            capture_output=True, text=True, timeout=15,
        )
        print(f"{now_pt().strftime('%Y-%m-%d %H:%M:%S %Z')} adb_launch reason={reason} rc={r.returncode} out={(r.stdout or '').strip()[:200]}", flush=True)
        return r.returncode == 0
    except Exception as e:
        print(f"adb_launch_err {type(e).__name__}", flush=True)
        return False


def automation_enabled(token: str) -> bool:
    try:
        _, _, data = http_json(
            HA_URL.rstrip("/") + f"/api/states/{LAUNCH_AUTO}",
            {"Authorization": f"Bearer {token}"},
            timeout=8,
        )
        return (data or {}).get("state") == "on"
    except Exception:
        return False


def wait_tv_awake(seconds: float = 45.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            r = subprocess.run(
                ["adb", "-s", LAUNCH_TV, "shell", "dumpsys", "power"],
                capture_output=True, text=True, timeout=10,
            )
            for line in (r.stdout or "").splitlines():
                if "mWakefulness=" in line and "Changing" not in line:
                    val = line.split("mWakefulness=", 1)[1].strip().split()[0]
                    if val == "Awake":
                        return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def handle_light_on(token: str, reason: str):
    if not automation_enabled(token):
        print(f"{now_pt().strftime('%Y-%m-%d %H:%M:%S %Z')} light on ignored (automation off)", flush=True)
        return
    print(f"{now_pt().strftime('%Y-%m-%d %H:%M:%S %Z')} light on, waiting for TV awake ({reason})", flush=True)
    awake = wait_tv_awake(50)
    print(f"{now_pt().strftime('%Y-%m-%d %H:%M:%S %Z')} tv_awake={awake}", flush=True)
    adb_launch(reason if awake else reason + "+no_awake")


def launch_watch():
    try:
        import websocket
    except Exception as e:
        print("launch_watch disabled, websocket-client missing:", type(e).__name__, flush=True)
        return
    while True:
        token = vault("hass_token")
        if not token:
            time.sleep(10)
            continue
        ws = None
        try:
            ws = websocket.create_connection(HA_URL.replace("http://", "ws://").replace("https://", "wss://") + "/api/websocket", timeout=20)
            hello = json.loads(ws.recv())
            ws.send(json.dumps({"type": "auth", "access_token": token}))
            auth = json.loads(ws.recv())
            if auth.get("type") != "auth_ok":
                print("launch_watch auth failed", auth.get("type"), flush=True)
                time.sleep(8)
                continue
            ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
            ack = json.loads(ws.recv())
            print(f"{now_pt().strftime('%Y-%m-%d %H:%M:%S %Z')} launch_watch subscribed {ack.get('type')}", flush=True)
            ws.settimeout(60)
            while True:
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    # keepalive ping
                    try:
                        ws.ping()
                    except Exception:
                        break
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                ev = (msg.get("event") or {}).get("data") or {}
                eid = ev.get("entity_id")
                if eid != LAUNCH_LIGHT:
                    continue
                new = (ev.get("new_state") or {}).get("state")
                old = (ev.get("old_state") or {}).get("state")
                if new == "on" and old != "on":
                    threading.Thread(target=handle_light_on, args=(token, "ha_ws_light_on"), daemon=True).start()
        except Exception as e:
            print(f"launch_watch reconnect {type(e).__name__}", flush=True)
            time.sleep(5)
        finally:
            try:
                if ws is not None:
                    ws.close()
            except Exception:
                pass


def main():
    # Fail closed: bind only the requested address (LAN).
    httpd = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"garage-board listening on http://{BIND}:{PORT}/", flush=True)
    threading.Thread(target=launch_watch, name="launch_watch", daemon=True).start()
    httpd.serve_forever()


if __name__ == "__main__":
    main()
