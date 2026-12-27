import bisect
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.getenv("SUPERVISOR_TOKEN", "")
API = "http://supervisor/core/api"
OPTIONS_PATH = "/data/options.json"
PORT = 8099
GAIN = 0.8  # damps oscillation caused by EcoFlow cloud latency
RESUME_MARGIN = 4  # SOC points above the cutoff before the battery is used again
CHARGE_LOCK_W = 100  # net AC charging power above which the Delta counts as charging from the house
MAX_BLOCKED_CYCLES = 3
FAST_POLL_SECONDS = 2  # how often the meter entities are checked for a new reading
MIN_CYCLE_SECONDS = 3
SETTLE_SECONDS = 8  # the EcoFlow cloud needs this long to apply a command and report it back

LOCK = threading.Lock()
LATEST = {"ready": False}
HISTORY = deque(maxlen=400)  # one point per control cycle, roughly the last hour
SOLAR_PATH = "/data/solar_history.json"
SOLAR_BUCKET = 300
SOLAR_WINDOW = 24 * 3600
SOLAR = {}  # bucket start (epoch s) -> [watt sum, sample count]
SOC_PATH = "/data/soc_history.json"
SOC = {}  # bucket start (epoch s) -> [overall SoC % sum, sample count]


def clamped(raw, key, default, low, high):
    try:
        return max(low, min(high, int(raw.get(key, default))))
    except (TypeError, ValueError):
        return default


def load_options():
    try:
        with open(OPTIONS_PATH, encoding="utf-8") as file:
            raw = json.load(file)
    except (OSError, json.JSONDecodeError):
        raw = {}
    return {
        "enable_control": bool(raw.get("enable_control", False)),
        "minimum_battery_level": clamped(raw, "minimum_battery_level", 10, 10, 100),
        "control_interval_seconds": clamped(raw, "control_interval_seconds", 15, 10, 300),
        "grid_target_w": clamped(raw, "grid_target_w", 15, 0, 200),
        "deadband_w": clamped(raw, "deadband_w", 15, 5, 100),
        "priority_powerstream": raw.get("priority_powerstream") or "wohnzimmer_powerstream",
        "grid_charging_powerstream": raw.get("grid_charging_powerstream") or "powerstream_2",
        "grid_charging_cutoff_level": clamped(raw, "grid_charging_cutoff_level", 18, 10, 60),
        "priority_battery": raw.get("priority_battery") or "delta_max",
        "grid_charging_battery": raw.get("grid_charging_battery") or "delta_pro",
        "priority_battery_capacity_wh": clamped(raw, "priority_battery_capacity_wh", 2016, 100, 20000),
        "grid_charging_battery_capacity_wh": clamped(raw, "grid_charging_battery_capacity_wh", 3600, 100, 20000),
        "tibber_power_entity": raw.get("tibber_power_entity") or "sensor.tibber_pulse_bergstr_5c_leistung",
        "tibber_export_entity": raw.get("tibber_export_entity") or "sensor.tibber_pulse_bergstr_5c_einspeiseleistung",
    }


def ha_request(path, payload=None, timeout=8):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        API + path,
        data=data,
        method="GET" if data is None else "POST",
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        return json.loads(body) if body else None


def fetch_states():
    return {item["entity_id"]: item for item in ha_request("/states")}


def num(states, entity_id):
    try:
        return float(states[entity_id]["state"])
    except (KeyError, TypeError, ValueError):
        return None


def text(states, entity_id):
    return (states.get(entity_id) or {}).get("state")


def attr(states, entity_id, key):
    return ((states.get(entity_id) or {}).get("attributes") or {}).get(key)


def discover(states, suffix):
    pattern = re.compile(r"^sensor\.(.+)_%s$" % suffix)
    return sorted({m.group(1) for entity_id in states for m in [pattern.match(entity_id)] if m})


def device_name(states, prefix):
    friendly = attr(states, "sensor.%s_status" % prefix, "friendly_name") or ""
    return re.sub(r"\s+status$", "", friendly, flags=re.I) or prefix.replace("_", " ").title()


def read_powerstream(states, prefix):
    sensor = lambda key: "sensor.%s_%s" % (prefix, key)
    setpoint = "number.%s_custom_load_power" % prefix
    mode_entity = "select.%s_power_supply_mode" % prefix
    min_entity = "number.%s_min_discharge_level" % prefix
    pv = sum(num(states, sensor(key)) or 0.0 for key in ("solar_1_watts", "solar_2_watts"))
    out = num(states, sensor("inverter_output_watts"))
    online = text(states, sensor("status")) == "online"
    rated = num(states, sensor("rated_power"))
    max_w = attr(states, setpoint, "max")
    supply_option = next(
        (o for o in (attr(states, mode_entity, "options") or []) if "supply" in o.lower()), None
    )
    return {
        "id": prefix,
        "name": device_name(states, prefix),
        "online": online,
        "pv_w": pv,
        "out_w": out,
        "soc": num(states, sensor("battery_charge")),
        "batt_w": (pv - (out or 0.0)) if online else 0.0,  # + charging, - discharging
        "setpoint_entity": setpoint if setpoint in states else None,
        "setpoint_w": num(states, setpoint),
        "max_w": float(max_w if max_w is not None else (rated or 800.0)),
        "mode_entity": mode_entity if mode_entity in states else None,
        "mode": text(states, mode_entity),
        "mode_supply_option": supply_option,
        "min_entity": min_entity if min_entity in states else None,
        "min_level": num(states, min_entity),
        "battery_id": None,
        "planned_w": None,
        "battery_locked": False,
        "soc_source": None,
    }


def read_battery(states, prefix):
    sensor = lambda key: "sensor.%s_%s" % (prefix, key)
    min_entity = "number.%s_min_discharge_level" % prefix
    ac_in = num(states, sensor("ac_in_power")) or 0.0
    ac_out = num(states, sensor("ac_out_power")) or 0.0
    soc = num(states, sensor("battery_level"))
    if soc is None:
        soc = num(states, sensor("main_battery_level"))
    online = text(states, sensor("status")) == "online"
    if not online:
        soc = None  # an offline device may still hold a stale value
    return {
        "id": prefix,
        "name": device_name(states, prefix),
        "online": online,
        "soc": soc,
        "soc_source": "delta" if soc is not None else None,
        "ac_in_w": ac_in,
        "ac_out_w": ac_out,
        "min_entity": min_entity if min_entity in states else None,
        "min_level": num(states, min_entity),
    }


def pair_batteries(powerstreams, batteries, options):
    """Pair by configured role, not by SOC, so the pairing holds while a Delta is offline.

    Each pair shares one SOC: the Delta's own reading, or the Powerstream's when the Delta is offline.
    """
    for p in powerstreams:
        p["soc"] = p["soc"] if p["online"] else None  # an offline Powerstream may hold a stale value
        p["soc_source"] = "powerstream" if p["soc"] is not None else None
    by_id = {b["id"]: b for b in batteries}
    roles = ((options["priority_powerstream"], options["priority_battery"]),
             (options["grid_charging_powerstream"], options["grid_charging_battery"]))
    for ps_id, battery_id in roles:
        p = next((u for u in powerstreams if u["id"] == ps_id), None)
        b = by_id.get(battery_id)
        if not p or not b:
            continue
        p["battery_id"] = b["id"]
        if b["soc"] is not None:
            p["soc"], p["soc_source"] = b["soc"], "delta"
        else:
            b["soc"], b["soc_source"] = p["soc"], p["soc_source"]


def build_snapshot(states, options):
    imported = num(states, options["tibber_power_entity"])
    exported = num(states, options["tibber_export_entity"]) or 0.0
    net = None if imported is None else imported - exported
    powerstreams = [read_powerstream(states, p) for p in discover(states, "inverter_output_watts")]
    batteries = [read_battery(states, p) for p in discover(states, "ac_out_power")]
    pair_batteries(powerstreams, batteries, options)
    capacity = {options["priority_battery"]: options["priority_battery_capacity_wh"],
                options["grid_charging_battery"]: options["grid_charging_battery_capacity_wh"]}
    for b in batteries:
        b["capacity_wh"] = capacity.get(b["id"])
    sized = [b for b in batteries if b["capacity_wh"]]
    known = [b for b in sized if b["soc"] is not None]
    known_wh = sum(b["capacity_wh"] for b in known)
    stored_wh = sum(b["soc"] / 100 * b["capacity_wh"] for b in known)
    overall = {
        "soc": 100 * stored_wh / known_wh if known_wh else None,
        "stored_wh": stored_wh,
        "capacity_wh": known_wh,
        "missing": [b["name"] for b in sized if b["soc"] is None],
    }
    supply = sum(p["out_w"] or 0.0 for p in powerstreams if p["online"])
    # Delta AC output feeds its own separate load; only AC input is drawn from the house circuit.
    delta_input = sum(b["ac_in_w"] for b in batteries if b["online"])
    return {
        "grid": {"net_w": net, "import_w": imported, "export_w": exported},
        "house_w": None if net is None else max(0.0, net + supply - delta_input),
        "powerstreams": powerstreams,
        "batteries": batteries,
        "overall": overall,
    }


def update_locks(state, powerstreams, batteries, options):
    """Keep the grid-charging battery's Powerstream off while it is low or charging from the house, to avoid a loop."""
    target = options["grid_charging_powerstream"]
    cutoff = options["grid_charging_cutoff_level"]
    charging = False
    for p in powerstreams:
        if p["id"] != target:
            continue
        b = next((x for x in batteries if x["id"] == p["battery_id"]), None)
        charging = bool(b and b["online"] and b["ac_in_w"] - b["ac_out_w"] > CHARGE_LOCK_W)
        if p["soc"] is None:
            continue
        if p["soc"] <= cutoff:
            state["locked"].add(target)
        elif p["soc"] >= cutoff + RESUME_MARGIN:
            state["locked"].discard(target)
    return state["locked"] | ({target} if charging else set())


def battery_locked(unit, options, locked):
    at_floor = unit["soc"] is not None and unit["soc"] <= options["minimum_battery_level"] + 1
    return unit["id"] in locked or at_floor


def plan_targets(units, net_w, options, locked=()):
    """Closed loop on the meter, served by the priority Powerstream first; the next one only takes the rest."""
    ordered = sorted(units, key=lambda u: (u["id"] != options["priority_powerstream"], u["id"]))
    current = sum(u["out_w"] or 0.0 for u in ordered)
    ceiling = sum(u["max_w"] for u in ordered)
    remaining = max(0.0, min(ceiling, current + GAIN * (net_w - options["grid_target_w"])))
    targets = {}
    for index, u in enumerate(ordered):
        cap = min(u["max_w"], u["pv_w"]) if battery_locked(u, options, locked) else u["max_w"]
        take = min(remaining, cap)
        if index > 0 and take < options["deadband_w"]:
            take = 0.0
        targets[u["id"]] = int(round(take))
        remaining -= take
    return targets


def apply_targets(snapshot, targets, options):
    actions, warnings = [], []

    def call(domain, service, payload, label):
        try:
            ha_request("/services/%s/%s" % (domain, service), payload)
            actions.append(label)
        except Exception as error:
            warnings.append("%s failed: %s" % (label, error))

    for p in snapshot["powerstreams"]:
        if not p["online"]:
            continue
        if p["mode_entity"] and p["mode_supply_option"] and p["mode"] != p["mode_supply_option"]:
            call("select", "select_option",
                 {"entity_id": p["mode_entity"], "option": p["mode_supply_option"]},
                 "%s mode" % p["name"])
        if p["id"] in targets and p["setpoint_entity"]:
            target = targets[p["id"]]
            if p["setpoint_w"] is None or abs(target - p["setpoint_w"]) >= options["deadband_w"]:
                call("number", "set_value",
                     {"entity_id": p["setpoint_entity"], "value": target},
                     "%s -> %d W" % (p["name"], target))
    # Reserve limits are only ever raised to the configured minimum, never lowered.
    for device in snapshot["powerstreams"] + snapshot["batteries"]:
        if device["online"] and device["min_entity"] and device["min_level"] is not None \
                and device["min_level"] < options["minimum_battery_level"]:
            call("number", "set_value",
                 {"entity_id": device["min_entity"], "value": options["minimum_battery_level"]},
                 "%s reserve" % device["name"])
    return actions, warnings


def bucket_add(store, now, value):
    """Caller holds LOCK. Returns True when a new bucket was opened."""
    key = int(now // SOLAR_BUCKET) * SOLAR_BUCKET
    opened = key not in store
    entry = store.setdefault(key, [0.0, 0])
    entry[0] += value
    entry[1] += 1
    for old in [k for k in store if k < now - SOLAR_WINDOW]:
        del store[old]
    return opened


def history_save():
    """Caller holds LOCK."""
    for store, path in ((SOLAR, SOLAR_PATH), (SOC, SOC_PATH)):
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as file:
                json.dump(store, file)
            os.replace(path + ".tmp", path)
        except OSError as error:
            print("history not saved:", error, flush=True)


def history_load():
    cutoff = time.time() - SOLAR_WINDOW
    for store, path in ((SOLAR, SOLAR_PATH), (SOC, SOC_PATH)):
        try:
            with open(path, encoding="utf-8") as file:
                saved = json.load(file)
            with LOCK:
                store.update({int(k): v for k, v in saved.items() if int(k) >= cutoff})
        except (OSError, ValueError, AttributeError):
            pass


def parse_ts(value):
    if isinstance(value, (int, float)):
        return float(value)
    return datetime.fromisoformat(value).timestamp()


def recorded_series(entities, start, now, fallback):
    """Recorder history per entity as (times, values); non-numeric states become `fallback`."""
    stamp = lambda t: urllib.parse.quote(time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(t)))
    path = "/history/period/%s?filter_entity_id=%s&end_time=%s&minimal_response&no_attributes" % (
        stamp(start), ",".join(entities), stamp(now))
    series = []
    for rows in ha_request(path, timeout=90) or []:
        points = []
        for row in rows:
            try:
                value = float(row["state"])
            except (KeyError, TypeError, ValueError):
                value = fallback
            points.append((parse_ts(row.get("last_changed") or row.get("lu") or start), value))
        series.append(([t for t, _ in points], [v for _, v in points]))
    return series


def sample_points(series, key):
    """Five held values per series inside the bucket starting at `key`."""
    out = []
    for times, values in series:
        row = []
        for step in range(5):
            index = bisect.bisect_right(times, key + 30 + 60 * step) - 1
            row.append(values[index] if index >= 0 else None)
        out.append(row)
    return out


def missing_buckets(store, now):
    current = int(now // SOLAR_BUCKET) * SOLAR_BUCKET
    first = (int(now - SOLAR_WINDOW) // SOLAR_BUCKET + 1) * SOLAR_BUCKET
    return [k for k in range(first, current, SOLAR_BUCKET) if k not in store]


def solar_backfill(states, now):
    """Fill buckets missing from the last 24 h (first start, add-on downtime) from the HA recorder."""
    entities = [e for p in discover(states, "inverter_output_watts")
                for e in ("sensor.%s_solar_1_watts" % p, "sensor.%s_solar_2_watts" % p) if e in states]
    if not entities:
        return
    series = recorded_series(entities, now - SOLAR_WINDOW, now, 0.0)
    with LOCK:
        for key in missing_buckets(SOLAR, now):
            rows = sample_points(series, key)
            SOLAR[key] = [sum(sum(v or 0.0 for v in row) / len(row) for row in rows), 1]
        history_save()


def soc_backfill(states, now):
    options = load_options()
    caps, entities = {}, []
    for battery, cap in ((options["priority_battery"], options["priority_battery_capacity_wh"]),
                         (options["grid_charging_battery"], options["grid_charging_battery_capacity_wh"])):
        entity = next((e for e in ("sensor.%s_battery_level" % battery, "sensor.%s_main_battery_level" % battery) if e in states), None)
        if entity:
            entities.append(entity)
            caps[entity] = cap
    if not entities:
        return
    series = recorded_series(entities, now - SOLAR_WINDOW, now, None)
    weights = [caps[e] for e in entities]
    with LOCK:
        for key in missing_buckets(SOC, now):
            rows = sample_points(series, key)
            socs = []
            for step in range(5):
                known = [(w, row[step]) for w, row in zip(weights, rows) if row[step] is not None]
                if known:
                    socs.append(sum(w * v for w, v in known) / sum(w for w, _ in known))
            if socs:
                SOC[key] = [sum(socs) / len(socs), 1]
        history_save()


def history_startup():
    history_load()
    for backfill in (solar_backfill, soc_backfill):
        try:
            backfill(fetch_states(), time.time())
        except Exception as error:
            print("%s failed: %s" % (backfill.__name__, error), flush=True)


def run_cycle(state):
    options = load_options()
    snapshot = {"grid": {"net_w": None, "import_w": None, "export_w": None}, "house_w": None,
                "powerstreams": [], "batteries": []}
    warnings, actions, planned, status = [], [], {}, "waiting"
    connected = True
    try:
        snapshot = build_snapshot(fetch_states(), options)
    except Exception as error:
        connected = False
        warnings.append("Home Assistant API: %s" % error)

    units = [p for p in snapshot["powerstreams"] if p["online"] and p["setpoint_entity"]]
    net = snapshot["grid"]["net_w"]
    blocker = None
    if connected and net is None:
        blocker = "Tibber power unavailable"
    elif connected and not units:
        blocker = "No online Powerstream"

    if connected and blocker is None:
        state["blocked"] = 0
        locked = update_locks(state, snapshot["powerstreams"], snapshot["batteries"], options)
        planned = plan_targets(units, net, options, locked)
        for p in snapshot["powerstreams"]:
            p["planned_w"] = planned.get(p["id"])
            p["battery_locked"] = p["online"] and battery_locked(p, options, locked)
        if options["enable_control"]:
            if time.monotonic() - state["last_write"] >= SETTLE_SECONDS:
                actions, errors = apply_targets(snapshot, planned, options)
                warnings += errors
                if actions:
                    state["last_write"] = time.monotonic()
            status = "active"
        else:
            status = "dry-run"
    elif connected:
        warnings.append(blocker)
        status = "blocked"
        state["blocked"] += 1
        if options["enable_control"] and state["blocked"] == MAX_BLOCKED_CYCLES:
            # Without a meter reading the last setpoint could export, so fall back to 0.
            actions, errors = apply_targets(snapshot, {p["id"]: 0 for p in units}, options)
            warnings += errors

    with LOCK:
        LATEST.clear()
        LATEST.update(snapshot)
        LATEST.update({
            "ready": True,
            "connected": connected,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "control": {
                "enabled": options["enable_control"],
                "status": status,
                "target_grid_w": options["grid_target_w"],
                "minimum_battery_level": options["minimum_battery_level"],
                "actions": actions,
                "warnings": warnings,
            },
        })
        if connected:
            online = [p for p in snapshot["powerstreams"] if p["online"]]
            HISTORY.append({
                "t": int(time.time()),
                "grid_w": net,
                "out_w": sum(p["out_w"] or 0.0 for p in online),
                "set_w": sum(p["setpoint_w"] or 0.0 for p in online),
                "plan_w": sum(planned.values()) if planned else None,
                "house_w": snapshot["house_w"],
                "wrote": any("->" in a for a in actions),
            })
            opened = bucket_add(SOLAR, time.time(), sum(p["pv_w"] for p in online))
            overall_soc = snapshot["overall"]["soc"]
            if overall_soc is not None:
                opened = bucket_add(SOC, time.time(), overall_soc) or opened
            if opened:
                history_save()
    if connected:
        publish_sensors(snapshot)


def publish_sensors(snapshot):
    """Expose values EOS Connect reads from Home Assistant; REST-created states need no entity registry."""
    sensors = (
        ("sensor.wz_overall_soc", snapshot["overall"]["soc"], 1, "WZ overall battery SoC", "%", "battery"),
        ("sensor.wz_house_power", snapshot["house_w"], 0, "WZ house power", "W", "power"),
    )
    for entity, value, digits, name, unit, device_class in sensors:
        if value is None:
            continue
        try:
            ha_request("/states/" + entity, {
                "state": str(round(value, digits)),
                "attributes": {"friendly_name": name, "unit_of_measurement": unit,
                               "device_class": device_class, "state_class": "measurement"},
            })
        except Exception as error:
            print("publishing %s failed: %s" % (entity, error), flush=True)


def meter_stamp(options):
    """Cheap change detector: a new meter reading shows up as a new last_updated."""
    stamps = []
    for entity in (options["tibber_power_entity"], options["tibber_export_entity"]):
        try:
            stamps.append(ha_request("/states/" + entity).get("last_updated"))
        except Exception:
            stamps.append(None)
    return tuple(stamps)


def control_loop():
    state = {"blocked": 0, "locked": set(), "last_write": float("-inf")}
    last_run, last_stamp = float("-inf"), None
    while True:
        options = load_options()
        stamp = meter_stamp(options)
        waited = time.monotonic() - last_run
        # Run on every new meter reading; control_interval_seconds is only the fallback.
        if waited >= options["control_interval_seconds"] or (stamp != last_stamp and waited >= MIN_CYCLE_SECONDS):
            try:
                run_cycle(state)
            except Exception as error:
                print("cycle failed:", error, flush=True)
            last_run, last_stamp = time.monotonic(), stamp
        time.sleep(FAST_POLL_SECONDS)


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WZ Energy Controller</title>
<style>
  :root { --ink:#17211a; --muted:#66756b; --paper:#eef3ec; --panel:#fff; --line:#d8e0d4; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--paper); color:var(--ink); font-family:"IBM Plex Sans","Segoe UI",sans-serif; }
  header { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; padding:16px 24px; border-bottom:1px solid var(--line); background:#f8faf7; }
  h1 { margin:0; font-size:19px; }
  main { max-width:960px; margin:auto; padding:20px; }
  .badge { border-radius:999px; padding:5px 12px; font-size:13px; background:#e3ebe0; }
  .badge.live { background:#cfeedd; color:#17582f; }
  .badge.dry { background:#f7e7c8; color:#704a10; }
  .badge.bad { background:#f6d4d2; color:#8a2420; }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:12px; margin-bottom:14px; }
  svg { width:100%; height:auto; display:block; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; }
  .kpi span { display:block; font-size:12px; color:var(--muted); text-transform:uppercase; }
  .kpi b { font-size:20px; }
  .kpi small { display:block; font-size:11px; color:var(--muted); }
  .zbtns button { min-width:34px; height:28px; border:1px solid var(--line); background:#fff; border-radius:6px; font-size:15px; color:var(--ink); cursor:pointer; }
  .warn { color:#8a2420; font-size:14px; margin:4px 0 0; }
  .node .box { fill:#fff; stroke:#b9c6bd; stroke-width:1.5; }
  .node .t { font-size:11px; fill:var(--muted); text-anchor:middle; }
  .node .v { font-size:17px; font-weight:700; fill:var(--ink); text-anchor:middle; }
  .node .s { font-size:11px; fill:var(--muted); text-anchor:middle; }
  .node.off { opacity:.45; }
  .lbl { font-size:12px; font-weight:600; text-anchor:middle; fill:#33433a; paint-order:stroke; stroke:#fff; stroke-width:4px; }
  .flow { stroke-dasharray:7 6; animation:dash .8s linear infinite; }
  .axis { font-size:11px; fill:var(--muted); }
  svg.zoom { cursor:grab; touch-action:pan-y; user-select:none; }
  .legend { display:flex; gap:16px; font-size:12px; color:var(--muted); margin:0 0 6px 6px; flex-wrap:wrap; }
  .legend i { display:inline-block; width:14px; height:3px; margin-right:5px; vertical-align:middle; }
  @keyframes dash { to { stroke-dashoffset:-13; } }
</style>
</head>
<body>
<header>
  <h1>WZ Energy Controller</h1>
  <span class="badge" id="mode">Starting</span>
</header>
<main>
  <div class="card"><svg id="graph" viewBox="0 0 800 460" role="img" aria-label="Energy flow"></svg></div>
  <div class="card">
    <div class="legend"><span><i style="background:#c0504d"></i>Grid (Tibber)</span><span><i style="background:#2f6fdb"></i>Powerstream output</span><span><i style="background:#8a97c4"></i>Setpoint sent</span><span>● write</span><span>- - grid target</span><span id="chartspan"></span><span class="zbtns"><button data-z="chart:in" aria-label="Zoom in">+</button> <button data-z="chart:out" aria-label="Zoom out">−</button> <button data-z="chart:reset" aria-label="Reset zoom">⟲</button></span><span>pinch / wheel: zoom, drag: pan</span></div>
    <svg id="chart" class="zoom" viewBox="0 0 800 220" role="img" aria-label="Regulation history"></svg>
  </div>
  <div class="card">
    <div class="legend"><span><i style="background:#d99a00"></i>Solar input (all Powerstreams, 5 min average)</span><span><i style="background:#2f6fdb"></i>Overall SoC (right axis)</span><span id="solarspan"></span><span id="solarkwh"></span><span class="zbtns"><button data-z="solar:in" aria-label="Zoom in">+</button> <button data-z="solar:out" aria-label="Zoom out">−</button> <button data-z="solar:reset" aria-label="Reset zoom">⟲</button></span><span>pinch / wheel: zoom, drag: pan</span></div>
    <svg id="solar" class="zoom" viewBox="0 0 800 200" role="img" aria-label="Solar history"></svg>
  </div>
  <div class="card">
    <div class="kpis" id="kpis"></div>
    <div id="warnings"></div>
  </div>
</main>
<script>
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const watts = v => v == null ? '–' : Math.round(v) + ' W';
const COLOR = {solar:'#d99a00', battery:'#2f6fdb', import:'#c0504d', export:'#2e9b5f', ac:'#7a4fc4'};
const PAD_L = 46;
const cache = {};
// end: absolute window end in epoch s, null follows live data
const views = {
  chart: {span: 600, initial: 600, min: 30, limit: 600, end: null, tEnd: null, padR: 12},
  solar: {span: 86400, initial: 86400, min: 1800, limit: 86400, end: null, tEnd: null, padR: 40}
};

function viewWindow(vw, tEnd) {
  vw.span = Math.max(vw.min, Math.min(vw.span, vw.limit));
  const end = vw.end == null ? tEnd : Math.max(tEnd - vw.limit + vw.span, Math.min(vw.end, tEnd));
  vw.end = end >= tEnd - 1 ? null : end;
  return [end - vw.span, end];
}

function spanLabel(vw) {
  const s = vw.span, t = s >= 3600 ? (Math.round(s / 360) / 10) + ' h' : s >= 60 ? Math.round(s / 60) + ' min' : Math.round(s) + ' s';
  return (vw.end == null ? 'last ' : 'window ') + t;
}

function zoomAt(vw, f, factor) {
  const anchor = viewWindow(vw, vw.tEnd)[0] + f * vw.span;
  vw.span = Math.max(vw.min, Math.min(vw.limit, vw.span * factor));
  vw.end = anchor + (1 - f) * vw.span;
}

const redraws = {};
function attachZoom(id, redraw) {
  const svg = document.getElementById(id), vw = views[id];
  redraws[id] = redraw;
  const frac = e => { const r = svg.getBoundingClientRect(); return Math.max(0, Math.min(1, ((e.clientX - r.left) / r.width * 800 - PAD_L) / (800 - PAD_L - vw.padR))); };
  svg.addEventListener('wheel', e => {
    if (vw.tEnd == null) return;
    e.preventDefault();
    zoomAt(vw, frac(e), e.deltaY < 0 ? 0.8 : 1.25);
    redraw();
  }, {passive: false});
  const ptrs = new Map();
  svg.addEventListener('pointerdown', e => { ptrs.set(e.pointerId, {x: e.clientX, y: e.clientY}); svg.setPointerCapture(e.pointerId); });
  svg.addEventListener('pointermove', e => {
    const prev = ptrs.get(e.pointerId);
    if (!prev || vw.tEnd == null) return;
    const now = {x: e.clientX, y: e.clientY}, other = [...ptrs].find(([k]) => k !== e.pointerId);
    ptrs.set(e.pointerId, now);
    if (other) {
      const o = other[1], before = Math.hypot(prev.x - o.x, prev.y - o.y), after = Math.hypot(now.x - o.x, now.y - o.y);
      if (before < 10 || after < 10) return;
      zoomAt(vw, frac({clientX: (now.x + o.x) / 2}), before / after);
    } else {
      const r = svg.getBoundingClientRect();
      vw.end = viewWindow(vw, vw.tEnd)[1] - (now.x - prev.x) / r.width * 800 / (800 - PAD_L - vw.padR) * vw.span;
    }
    redraw();
  });
  const release = e => ptrs.delete(e.pointerId);
  svg.addEventListener('pointerup', release);
  svg.addEventListener('pointercancel', release);
  svg.addEventListener('dblclick', () => { vw.span = vw.initial; vw.end = null; redraw(); });
}

document.querySelectorAll('.zbtns button').forEach(b => b.addEventListener('click', () => {
  const [id, act] = b.dataset.z.split(':'), vw = views[id];
  if (vw.tEnd == null) return;
  if (act === 'reset') { vw.span = vw.initial; vw.end = null; } else zoomAt(vw, 0.5, act === 'in' ? 0.5 : 2);
  redraws[id]();
}));

function box(cx, cy, w, h, title, main, sub, o) {
  o = o || {};
  const x = cx - w / 2, y = cy - h / 2, hasBar = o.soc != null;
  const pct = hasBar ? Math.max(0, Math.min(100, o.soc)) : 0;
  const bar = hasBar
    ? '<rect x="' + (x + 10) + '" y="' + (y + h - 12) + '" width="' + (w - 20) + '" height="5" rx="2.5" fill="#e3e9e2"/>' +
      '<rect x="' + (x + 10) + '" y="' + (y + h - 12) + '" width="' + (pct / 100 * (w - 20)) + '" height="5" rx="2.5" fill="' + (pct <= o.min ? '#c0504d' : '#2e9b5f') + '"/>'
    : '';
  return '<g class="node' + (o.off ? ' off' : '') + '"><rect class="box" x="' + x + '" y="' + y + '" width="' + w + '" height="' + h + '" rx="10"/>' +
    '<text class="t" x="' + cx + '" y="' + (y + 16) + '">' + esc(title) + '</text>' +
    '<text class="v" x="' + cx + '" y="' + (y + h / 2 + (hasBar ? 3 : 7)) + '">' + esc(main) + '</text>' +
    (sub ? '<text class="s" x="' + cx + '" y="' + (y + h - (hasBar ? 17 : 8)) + '">' + esc(sub) + '</text>' : '') + bar + '</g>';
}

function edge(d, w, color, lx, ly) {
  const a = Math.abs(w || 0), on = a >= 3;
  return '<path d="' + d + '" class="' + (on ? 'flow' : '') + '" fill="none" stroke="' + (on ? color : '#cfd8d2') + '" stroke-width="' + (on ? 2 + Math.min(5, a / 250) : 1.5) + '"/>' +
    (on ? '<text class="lbl" x="' + lx + '" y="' + ly + '">' + Math.round(a) + ' W</text>' : '');
}

function render(d) {
  const ctl = d.control || {};
  const min = ctl.minimum_battery_level || 10;
  const rowY = [130, 330], pvY = [42, 418];
  const ps = (d.powerstreams || []).slice(0, 2);
  const slots = [null, null];
  ps.forEach((p, i) => { slots[i] = (d.batteries || []).find(b => b.id === p.battery_id) || null; });
  const spare = (d.batteries || []).filter(b => slots.indexOf(b) < 0);
  for (let i = 0; i < 2; i++) if (!slots[i] && spare.length) slots[i] = spare.shift();

  let edges = '', nodes = '';
  ps.forEach((p, i) => {
    const y = rowY[i];
    edges += i === 0 ? edge('M300 68 V100', p.pv_w, COLOR.solar, 330, 90) : edge('M300 392 V360', p.pv_w, COLOR.solar, 330, 382);
    edges += i === 0 ? edge('M375 130 C420 130 400 205 440 205', p.out_w, COLOR.battery, 412, 158)
                     : edge('M375 330 C420 330 400 255 440 255', p.out_w, COLOR.battery, 412, 316);
    const b = slots[i];
    if (b && p.battery_id === b.id) {
      const w = p.batt_w || 0;
      edges += edge(w >= 0 ? 'M225 ' + y + ' H165' : 'M165 ' + y + ' H225', w, COLOR.battery, 195, y - 8);
    }
    nodes += box(300, pvY[i], 150, 52, 'Solar', watts(p.pv_w), '', {off: !p.online});
    nodes += box(300, y, 150, 60, p.name, p.online ? watts(p.out_w) : 'offline',
      p.online ? (p.battery_locked ? 'battery locked → ' + (p.planned_w == null ? 0 : p.planned_w) + ' W' : (p.setpoint_w != null ? 'set ' + Math.round(p.setpoint_w) + (p.planned_w != null ? ' → ' + p.planned_w : '') + ' W' : '')) : '', {off: !p.online});
  });
  slots.forEach((b, i) => {
    if (!b) return;
    const lane = i === 0 ? 224 : 236;
    const toBattery = i === 0 ? 'M440 224 H90 V163' : 'M440 236 H90 V297';
    edges += edge(toBattery, b.ac_in_w, COLOR.ac, 200, lane - 6);
    const top = i === 0, loadY = top ? 42 : 418;
    if (b.online) {
      edges += edge(top ? 'M90 97 V68' : 'M90 363 V392', b.ac_out_w, COLOR.ac, 122, top ? 86 : 382);
      nodes += box(90, loadY, 150, 52, b.name + ' load', watts(b.ac_out_w), '');
    }
    const ac = b.soc_source === 'powerstream' ? 'SOC via Powerstream' : (b.ac_in_w || b.ac_out_w ? 'AC ↓' + Math.round(b.ac_in_w) + ' ↑' + Math.round(b.ac_out_w) + ' W' : (b.online ? 'AC idle' : ''));
    nodes += box(90, rowY[i], 150, 66, b.name, b.soc == null ? '–' : Math.round(b.soc) + ' %', ac, {soc: b.soc, min: min, off: !b.online});
  });

  const net = d.grid ? d.grid.net_w : null;
  edges += edge(net != null && net < 0 ? 'M600 230 H645' : 'M645 230 H600', net, net != null && net < 0 ? COLOR.export : COLOR.import, 622, 220);
  nodes += box(520, 230, 160, 100, 'House', watts(d.house_w), 'excl. Delta loads');
  nodes += box(710, 230, 120, 60, 'Grid (Tibber)', net == null ? '–' : (net >= 0 ? '↓ ' : '↑ ') + watts(Math.abs(net)), net == null ? '' : (net >= 0 ? 'import' : 'export'));
  document.getElementById('graph').innerHTML = edges + nodes;

  const badge = document.getElementById('mode');
  const label = {active:'Live control', 'dry-run':'Dry-run', blocked:'Blocked', waiting:'Waiting'}[ctl.status] || 'Starting';
  badge.textContent = label;
  badge.className = 'badge ' + (ctl.status === 'active' ? 'live' : ctl.status === 'dry-run' ? 'dry' : ctl.status === 'blocked' ? 'bad' : '');

  const out = ps.filter(p => p.online).reduce((s, p) => s + (p.out_w || 0), 0);
  const plan = ps.filter(p => p.online && p.planned_w != null).reduce((s, p) => s + p.planned_w, 0);
  const kpi = (k, v, sub) => '<div class="kpi"><span>' + k + '</span><b>' + v + '</b>' + (sub ? '<small>' + esc(sub) + '</small>' : '') + '</div>';
  const ov = d.overall;
  const overallSub = ov && ov.capacity_wh ? (ov.stored_wh / 1000).toFixed(2) + ' / ' + (ov.capacity_wh / 1000).toFixed(2) + ' kWh' + (ov.missing.length ? ' (' + ov.missing.join(', ') + ' offline)' : '') : '';
  document.getElementById('kpis').innerHTML =
    kpi('Grid now', net == null ? '–' : (net >= 0 ? '+' : '') + Math.round(net) + ' W') +
    kpi('Grid target', '+' + (ctl.target_grid_w || 0) + ' W') +
    kpi('Solar now', Math.round(ps.filter(p => p.online).reduce((s, p) => s + (p.pv_w || 0), 0)) + ' W') +
    kpi('Overall SoC', ov && ov.soc != null ? Math.round(ov.soc) + ' %' : '–', overallSub) +
    kpi('Powerstream out', Math.round(out) + (ctl.status === 'dry-run' || ctl.status === 'active' ? ' → ' + plan : '') + ' W') +
    kpi('Min. battery', min + ' %');
  const warnings = ctl.warnings || [];
  document.getElementById('warnings').innerHTML = warnings.map(w => '<p class="warn">' + esc(w) + '</p>').join('') +
    (ctl.status === 'dry-run' ? '<p class="warn" style="color:#704a10">Dry-run: enable_control is off, nothing is sent to the Powerstreams.</p>' : '');
}

async function refresh() {
  try {
    const [d, h, sol] = await Promise.all([
      fetch('api/status', {cache: 'no-store'}).then(r => r.json()),
      fetch('api/history', {cache: 'no-store'}).then(r => r.json()),
      fetch('api/solar', {cache: 'no-store'}).then(r => r.json())
    ]);
    if (d.ready) render(d);
    cache.h = h; cache.target = d.control ? d.control.target_grid_w : 0; cache.sol = sol;
    drawChart(cache.h, cache.target);
    drawSolar(cache.sol);
  } catch (e) { document.getElementById('mode').textContent = 'Offline'; }
}

function drawChart(h, target) {
  const svg = document.getElementById('chart');
  const W = 800, H = 220, L = PAD_L, R = views.chart.padR, T = 12, B = 26;
  if (!h || h.length < 2) { svg.innerHTML = '<text class="axis" x="400" y="110" text-anchor="middle">collecting data…</text>'; return; }
  const tEnd = h[h.length - 1].t, vw = views.chart;
  vw.tEnd = tEnd; vw.limit = Math.max(600, tEnd - h[0].t);
  const [tStart, winEnd] = viewWindow(vw, tEnd), SPAN = vw.span;
  document.getElementById('chartspan').textContent = spanLabel(vw);
  const pts = h.filter(p => p.t >= tStart - 60 && p.t <= winEnd);
  const vals = pts.flatMap(p => [p.grid_w, p.out_w, p.set_w]).filter(v => v != null);
  const lo = Math.min(0, target, ...vals) - 10, hi = Math.max(50, target, ...vals) + 10;
  const x = t => L + (Math.min(Math.max(t, tStart), winEnd) - tStart) / SPAN * (W - L - R);
  const y = v => T + (hi - v) / (hi - lo) * (H - T - B);
  const step = (key, color, width) => {
    let d = '', prev = null;
    pts.forEach(p => {
      if (p[key] == null) return;
      d += prev == null ? 'M' + x(p.t).toFixed(1) + ' ' + y(p[key]).toFixed(1) : ' H' + x(p.t).toFixed(1) + ' V' + y(p[key]).toFixed(1);
      prev = p[key];
    });
    d += prev == null ? '' : ' H' + x(winEnd).toFixed(1);
    return '<path d="' + d + '" fill="none" stroke="' + color + '" stroke-width="' + width + '" stroke-linejoin="round"/>';
  };
  let s = '';
  const tick = (hi - lo) > 300 ? 100 : 50;
  for (let v = Math.ceil(lo / tick) * tick; v <= hi; v += tick) {
    s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="' + (v === 0 ? '#9aa8a0' : '#e3e9e2') + '"/>' +
         '<text class="axis" x="' + (L - 6) + '" y="' + (y(v) + 4) + '" text-anchor="end">' + v + '</text>';
  }
  s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(target) + '" y2="' + y(target) + '" stroke="#c0504d" stroke-dasharray="4 4" opacity=".6"/>';
  s += step('set_w', '#8a97c4', 1.5) + step('out_w', '#2f6fdb', 2.5) + step('grid_w', '#c0504d', 2.5);
  pts.filter(p => p.wrote && p.t >= tStart).forEach(p => { s += '<circle cx="' + x(p.t) + '" cy="' + y(p.out_w) + '" r="4" fill="#2f6fdb" stroke="#fff" stroke-width="1.5"/>'; });
  const stepS = [10, 30, 60, 120, 300, 600, 1200].find(n => SPAN / n <= 6) || 1200;
  for (let m = Math.ceil((tEnd - winEnd) / stepS); tEnd - m * stepS >= tStart; m++) {
    const label = m === 0 ? 'now' : '-' + (stepS < 60 ? m * stepS + ' s' : m * stepS / 60 + ' min');
    s += '<text class="axis" x="' + x(tEnd - m * stepS) + '" y="' + (H - 6) + '" text-anchor="middle">' + label + '</text>';
  }
  svg.innerHTML = s;
}
function drawSolar(data) {
  const svg = document.getElementById('solar');
  const W = 800, H = 200, L = PAD_L, R = views.solar.padR, T = 12, B = 26, BUCKET = 300;
  if (!data || !data.length) { svg.innerHTML = '<text class="axis" x="400" y="100" text-anchor="middle">collecting data…</text>'; return; }
  const tEnd = Math.floor(Date.now() / 1000), vw = views.solar;
  vw.tEnd = tEnd;
  const [tStart, winEnd] = viewWindow(vw, tEnd), SPAN = vw.span;
  document.getElementById('solarspan').textContent = spanLabel(vw);
  const pts = data.filter(p => p[0] + BUCKET > tStart && p[0] < winEnd);
  if (!pts.length) { svg.innerHTML = ''; return; }
  const peak = Math.max(0, ...pts.map(p => p[1]));
  const tick = peak > 1500 ? 500 : peak > 600 ? 200 : peak > 250 ? 100 : 50;
  const hi = Math.ceil(Math.max(peak, 1) / tick) * tick;
  const x = t => L + (Math.min(Math.max(t, tStart), winEnd) - tStart) / SPAN * (W - L - R);
  const y = v => T + (hi - v) / hi * (H - T - B);
  let s = '';
  for (let v = 0; v <= hi; v += tick) {
    s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="' + (v === 0 ? '#9aa8a0' : '#e3e9e2') + '"/>' +
         '<text class="axis" x="' + (L - 6) + '" y="' + (y(v) + 4) + '" text-anchor="end">' + v + '</text>';
  }
  let line = '', area = '';
  pts.forEach((p, i) => {
    const x0 = x(p[0]).toFixed(1), x1 = x(p[0] + BUCKET).toFixed(1), yy = y(p[1]).toFixed(1);
    line += (i === 0 ? 'M' : ' L') + x0 + ' ' + yy + ' L' + x1 + ' ' + yy;
  });
  area = line + ' L' + x(pts[pts.length - 1][0] + BUCKET).toFixed(1) + ' ' + y(0) + ' L' + x(pts[0][0]).toFixed(1) + ' ' + y(0) + ' Z';
  s += '<path d="' + area + '" fill="#d99a00" opacity=".22"/><path d="' + line + '" fill="none" stroke="#d99a00" stroke-width="1.8" stroke-linejoin="round"/>';
  const ys = v => T + (100 - v) / 100 * (H - T - B);
  let soc = '', open = false;
  pts.forEach(p => {
    if (p[2] == null) { open = false; return; }
    const x0 = x(p[0]).toFixed(1), x1 = x(p[0] + BUCKET).toFixed(1), yy = ys(p[2]).toFixed(1);
    soc += (open ? ' L' : ' M') + x0 + ' ' + yy + ' L' + x1 + ' ' + yy;
    open = true;
  });
  if (soc) s += '<path d="' + soc + '" fill="none" stroke="#2f6fdb" stroke-width="2" stroke-linejoin="round"/>';
  [0, 50, 100].forEach(v => { s += '<text class="axis" x="' + (W - R + 6) + '" y="' + (ys(v) + 4) + '" style="fill:#2f6fdb">' + v + ' %</text>'; });
  const stepS = [900, 1800, 3600, 7200, 14400].find(n => SPAN / n <= 7) || 14400;
  const tz = -new Date().getTimezoneOffset() * 60;
  for (let t = Math.floor((winEnd + tz) / stepS) * stepS - tz; t > tStart; t -= stepS) {
    s += '<text class="axis" x="' + x(t) + '" y="' + (H - 6) + '" text-anchor="middle">' + new Date(t * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) + '</text>';
  }
  svg.innerHTML = s;
  document.getElementById('solarkwh').textContent = (data.reduce((a, p) => a + p[1] * BUCKET, 0) / 3.6e6).toFixed(2) + ' kWh in 24 h';
}
attachZoom('chart', () => drawChart(cache.h, cache.target));
attachZoom('solar', () => drawSolar(cache.sol));
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def respond(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("", "/"):
            self.respond(PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/status":
            with LOCK:
                body = json.dumps(LATEST).encode("utf-8")
            self.respond(body, "application/json")
        elif path == "/api/history":
            with LOCK:
                body = json.dumps(list(HISTORY)).encode("utf-8")
            self.respond(body, "application/json")
        elif path == "/api/solar":
            with LOCK:
                body = json.dumps([[k, v[0] / v[1], SOC[k][0] / SOC[k][1] if k in SOC else None]
                                   for k, v in sorted(SOLAR.items()) if v[1]]).encode("utf-8")
            self.respond(body, "application/json")
        else:
            self.respond(b'{"error": "not found"}', "application/json", 404)

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    print("SUPERVISOR_TOKEN present:", bool(TOKEN), flush=True)
    threading.Thread(target=history_startup, daemon=True).start()
    threading.Thread(target=control_loop, daemon=True).start()
    print("WZ Energy Controller listening on port %d" % PORT, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
