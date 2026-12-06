#!/usr/bin/env python3
"""Measure garage light ON -> TV on -> Garage Board visible.

Run on hermes. Enables the staged automation only for the test window,
cycles the light, turns the TV off directly between cycles, then disables
the automation and restores the original light state.
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
TV = "10.0.0.30:5555"
PKG = "us.example.garageboard"
LIGHT = "light.garage_zw_garage"
TV_MP = "media_player.sony_kd_43x80j_4"
AUTO_EID = "automation.garage_light_sony_tv_board"
AUTO_ID = "garage_board_tv"
HA = "http://10.0.0.222:8123"
CYCLES = int(os.environ.get("GARAGE_BOARD_CYCLES", "4"))
TIMEOUT = float(os.environ.get("GARAGE_BOARD_TIMEOUT", "75"))

def vault(name):
    p = subprocess.run(["hermes-secrets", "get", name], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=15)
    if p.returncode != 0:
        raise SystemExit(f"vault miss {name}")
    return p.stdout.rstrip("\n")

TOKEN = vault("hass_token")

def now():
    return time.time()

def iso(ts=None):
    return datetime.fromtimestamp(ts or now(), TZ).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " PT"

def ha(method, path, payload=None, timeout=20):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        HA + path, data=data, method=method,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if not raw:
            return r.status, None
        try:
            return r.status, json.loads(raw.decode())
        except Exception:
            return r.status, raw.decode()

def ha_get(path):
    return ha("GET", path)[1]

def service(domain, service, payload):
    return ha("POST", f"/api/services/{domain}/{service}", payload)

def entity(eid):
    return ha_get(f"/api/states/{eid}") or {}

def adb(*args, timeout=15):
    r = subprocess.run(["adb", "-s", TV, *args], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr

def adb_shell(cmd, timeout=15):
    rc, out, err = adb("shell", cmd, timeout=timeout)
    return (out or "") + (err or "")

def wakefulness():
    out = adb_shell("dumpsys power | grep mWakefulness=")
    for line in out.splitlines():
        if "mWakefulness=" in line and "Changing" not in line:
            return line.split("mWakefulness=", 1)[1].strip().split()[0]
    return out.strip()[:80] or "?"

def resumed_app():
    out = adb_shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
    if not out.strip():
        out = adb_shell("dumpsys activity activities | grep -E 'topResumedActivity|mResumedActivity'")
    return " ".join(out.split())

def tv_is_asleep(w=None):
    w = (w or wakefulness()).lower().strip()
    # Dreaming is the screensaver — the panel is still on.
    return w in ("asleep", "dozing") or w.startswith("asleep") or w.startswith("dozing")

def last_render(since=0.0):
    try:
        req = urllib.request.Request("http://10.0.0.20:8878/api/rendered/last")
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode())
        for ev in reversed(data.get("recent") or []):
            if ev.get("peer") == "10.0.0.30" and float(ev.get("ts") or 0) >= since:
                return ev
        last = data.get("last") or {}
        if last.get("peer") == "10.0.0.30" and float(last.get("ts") or 0) >= since:
            return last
    except Exception:
        return None
    return None

def app_on_top(text=None):
    text = text or resumed_app()
    return PKG in text

def clear_logcat():
    adb("logcat", "-c", timeout=10)

def pull_logcat():
    rc, out, err = adb("logcat", "-d", "-v", "epoch", "-s", "GarageBoard:I", "GarageBoard:E", timeout=15)
    return out or ""

def parse_log_ts(line, key):
    # "1763....  I/GarageBoard: FIRST_RENDER ms=123 ts=1763..."
    if key not in line:
        return None
    # epoch format: "seconds.ms  pid uid I GarageBoard: msg" or "seconds.ms I/GarageBoard( pid): msg"
    try:
        first = line.split()[0]
        return float(first)
    except Exception:
        return None

def wait_until(predicate, timeout, interval=0.2, samples=None):
    t0 = now()
    last = None
    while now() - t0 < timeout:
        t = now()
        try:
            val = predicate()
        except Exception as e:
            val = f"err:{type(e).__name__}"
        last = val
        if samples is not None:
            samples.append((t, val))
        if val is True or (not isinstance(val, (str, dict, tuple)) and val):
            return True, t, last
        # predicate may return (bool, extra)
        if isinstance(val, tuple) and val and val[0] is True:
            return True, t, val
        time.sleep(interval)
    return False, now(), last

def turn_tv_off():
    service("media_player", "turn_off", {"entity_id": TV_MP})
    # Don't wait 5 min; confirm from the TV itself.
    ok, t, last = wait_until(lambda: tv_is_asleep(), timeout=40, interval=0.3)
    return ok, last

def turn_light(on: bool):
    service("light", "turn_on" if on else "turn_off", {"entity_id": LIGHT})

def wait_light(want, timeout=15):
    def pred():
        st = (entity(LIGHT).get("state") or "")
        return st == want
    return wait_until(pred, timeout=timeout, interval=0.15)

def set_auto(on: bool):
    service("automation", "turn_on" if on else "turn_off", {"entity_id": AUTO_EID})
    time.sleep(0.4)

def traces():
    # REST: /api/config/automation/trace or websocket
    try:
        data = ha_get(f"/api/config/automation/trace/{AUTO_ID}")
        return data
    except Exception as e:
        return {"error": type(e).__name__, "msg": str(e)[:200]}

def cycle(n, results):
    print(f"\n===== CYCLE {n} start {iso()} =====", flush=True)
    # TV must be off first
    w = wakefulness()
    print(f"  pre TV wakefulness={w}", flush=True)
    if not tv_is_asleep(w):
        ok, last = turn_tv_off()
        print(f"  TV off confirm={ok} wakefulness={last}", flush=True)
        if not ok:
            # last resort adb power key once
            adb_shell("input keyevent 26")
            ok, t, last = wait_until(lambda: tv_is_asleep(), timeout=20, interval=0.3)
            print(f"  TV power-key fallback confirm={ok} wakefulness={last}", flush=True)
    else:
        print("  TV already off", flush=True)

    # Light must be off so the next ON is a rising edge
    lst = entity(LIGHT).get("state")
    print(f"  pre light={lst}", flush=True)
    if lst != "off":
        turn_light(False)
        ok, t, _ = wait_light("off", timeout=12)
        print(f"  light off confirm={ok}", flush=True)
        # motion may bounce it back; if it comes back before we start, turn off again once
        time.sleep(0.8)
        if entity(LIGHT).get("state") != "off":
            turn_light(False)
            wait_light("off", timeout=8)
            print(f"  light re-off, now={entity(LIGHT).get('state')}", flush=True)

    if entity(LIGHT).get("state") != "off":
        print("  WARNING: light did not stay off (likely motion automation). Will still pulse off/on.", flush=True)

    clear_logcat()
    samples = []
    t_cmd = now()
    turn_light(True)
    ok_light, t_light_seen, _ = wait_light("on", timeout=10)
    light_ent = entity(LIGHT)
    light_changed = light_ent.get("last_changed")
    auto_ent = entity(AUTO_EID)
    auto_trig = auto_ent.get("attributes", {}).get("last_triggered") if isinstance(auto_ent, dict) else None

    t_awake = None
    t_app = None
    t_render = None
    last_w = None
    last_app = None
    deadline = now() + TIMEOUT
    while now() < deadline:
        t = now()
        try:
            w = wakefulness()
        except Exception:
            w = "?"
        try:
            app = resumed_app()
        except Exception:
            app = "?"
        last_w, last_app = w, app
        samples.append((t, w, app))
        if t_awake is None and str(w).lower() == "awake":
            t_awake = t
            print(f"  TV awake at {iso(t)} (+{t-t_cmd:.2f}s) app={app}", flush=True)
        if t_app is None and app_on_top(app):
            t_app = t
            print(f"  app on top at {iso(t)} (+{t-t_cmd:.2f}s)", flush=True)
        if t_app is not None and t_render is None:
            ev = last_render(since=t_cmd - 1)
            if ev:
                t_render = float(ev["ts"])
                print(f"  FIRST_RENDER(beacon) at {iso(t_render)} (+{t_render-t_cmd:.2f}s) ev={ev}", flush=True)
            else:
                log = pull_logcat()
                for key in ("FIRST_RENDER", "PAGE_LOADED"):
                    if key in log:
                        for line in log.splitlines():
                            if key in line:
                                ts = parse_log_ts(line, key)
                                t_render = ts if ts and ts >= t_cmd - 2 else t
                                print(f"  {key} at {iso(t_render)} (+{t_render-t_cmd:.2f}s) line={line.strip()[:180]}", flush=True)
                                break
                    if t_render is not None:
                        break
        if t_awake is not None and t_app is not None and t_render is not None:
            break
        time.sleep(0.2)

    # refresh light/automation timestamps
    light_ent = entity(LIGHT)
    auto_ent = entity(AUTO_EID)
    light_changed = light_ent.get("last_changed")
    auto_trig = (auto_ent.get("attributes") or {}).get("last_triggered") if isinstance(auto_ent, dict) else None
    tr = None
    try:
        tr = traces()
    except Exception as e:
        tr = {"error": str(e)[:200]}

    rec = {
        "cycle": n,
        "t_cmd_iso": iso(t_cmd),
        "t_cmd": t_cmd,
        "light_on_ok": ok_light,
        "light_last_changed": light_changed,
        "automation_last_triggered": auto_trig,
        "t_awake": t_awake,
        "t_awake_iso": iso(t_awake) if t_awake else None,
        "t_app": t_app,
        "t_app_iso": iso(t_app) if t_app else None,
        "t_render": t_render,
        "t_render_iso": iso(t_render) if t_render else None,
        "dt_trigger_s": None,
        "dt_tv_power_s": (t_awake - t_cmd) if t_awake else None,
        "dt_launch_s": (t_app - t_awake) if (t_app and t_awake) else None,
        "dt_page_s": (t_render - t_app) if (t_render and t_app) else None,
        "dt_total_s": (t_render - t_cmd) if t_render else ((t_app - t_cmd) if t_app else None),
        "last_wakefulness": last_w,
        "last_app": last_app,
        "timeout": t_render is None,
        "trace_ok": not (isinstance(tr, dict) and tr.get("error")),
    }
    # trigger delay from HA last_changed if parseable
    try:
        if light_changed:
            dt = datetime.fromisoformat(light_changed.replace("Z", "+00:00")).timestamp()
            rec["dt_trigger_s"] = dt - t_cmd
            rec["dt_tv_power_from_light_s"] = (t_awake - dt) if t_awake else None
    except Exception:
        pass
    results.append(rec)
    print(f"  RESULT total={rec['dt_total_s']} power={rec['dt_tv_power_s']} launch={rec['dt_launch_s']} page={rec['dt_page_s']}", flush=True)

    # Between cycles: turn TV off directly, confirm screen off
    ok, last = turn_tv_off()
    print(f"  post TV off confirm={ok} wakefulness={last}", flush=True)
    return rec

def main():
    orig_light = entity(LIGHT).get("state")
    orig_tv = entity(TV_MP).get("state")
    print(f"original light={orig_light} tv={orig_tv} at {iso()}", flush=True)
    # Enable automation only for the test
    set_auto(True)
    auto_state = entity(AUTO_EID).get("state")
    print(f"automation enabled? state={auto_state}", flush=True)
    results = []
    try:
        for i in range(1, CYCLES + 1):
            try:
                cycle(i, results)
            except Exception as e:
                print(f"CYCLE {i} ERROR {type(e).__name__}: {e}", flush=True)
                results.append({"cycle": i, "error": f"{type(e).__name__}: {e}"})
    finally:
        print("\nDisabling automation and restoring light...", flush=True)
        try:
            set_auto(False)
        except Exception as e:
            print("failed to disable automation", type(e).__name__, flush=True)
        # restore light
        try:
            if orig_light == "on":
                turn_light(True)
            elif orig_light == "off":
                turn_light(False)
        except Exception as e:
            print("failed to restore light", type(e).__name__, flush=True)
        print(f"final automation={entity(AUTO_EID).get('state')} light={entity(LIGHT).get('state')} tv_mp={entity(TV_MP).get('state')} wake={wakefulness()}", flush=True)

    def col(key):
        vals = [r[key] for r in results if isinstance(r.get(key), (int, float))]
        return vals

    print("\n===== SUMMARY =====")
    print(json.dumps(results, indent=2, default=str))
    for key, label in (
        ("dt_trigger_s", "trigger (cmd->HA last_changed)"),
        ("dt_tv_power_s", "TV power-on (cmd->Awake)"),
        ("dt_tv_power_from_light_s", "TV power-on (light change->Awake)"),
        ("dt_launch_s", "launch (Awake->app on top)"),
        ("dt_page_s", "page (app->FIRST_RENDER/PAGE_LOADED)"),
        ("dt_total_s", "total (cmd->rendered)"),
    ):
        vals = col(key)
        if vals:
            med = statistics.median(vals)
            print(f"{label}: n={len(vals)} values={[round(v,2) for v in vals]} median={med:.2f}s")
        else:
            print(f"{label}: no samples")
    out = PathWrite = __import__("pathlib").Path
    dest = out("/root/garage-board/tools/latency-results.json")
    dest.write_text(json.dumps({"at": iso(), "original_light": orig_light, "original_tv": orig_tv, "cycles": results}, indent=2, default=str))
    print(f"wrote {dest}")

if __name__ == "__main__":
    main()
