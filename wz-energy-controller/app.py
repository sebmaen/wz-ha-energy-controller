import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SUPERVISOR_TOKEN = os.getenv("SUPERVISOR_TOKEN", "")
HA_API = "http://supervisor/core/api"
OPTIONS_PATH = "/data/options.json"


def load_options():
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as file:
            options = json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        options = {}
    return {
        "enable_control": bool(options.get("enable_control", False)),
        "minimum_battery_level": max(10, min(100, int(options.get("minimum_battery_level", 10)))),
        "maximum_charge_level": max(10, min(100, int(options.get("maximum_charge_level", 100)))),
        "control_interval_seconds": max(10, min(3600, int(options.get("control_interval_seconds", 30)))),
        "tibber_power_entity": options.get("tibber_power_entity", "sensor.tibber_pulse_bergstr_5c_leistung"),
        "tibber_export_entity": options.get("tibber_export_entity", "sensor.tibber_pulse_bergstr_5c_einspeiseleistung"),
        "homeassistant_url": ("http://192.168.68.92:8123" if any(marker in options.get("homeassistant_url", "") for marker in ("homeassistant:8123", "172.30.32.1")) else str(options.get("homeassistant_url", "http://192.168.68.92:8123")).strip().rstrip("/")),
        "homeassistant_token": str(options.get("homeassistant_token", "")).strip(),
    }


def ha_get(path):
    options = load_options()
    token = options["homeassistant_token"] or SUPERVISOR_TOKEN
    if not token:
        CONTROL_STATE["warnings"] = ["Home Assistant token is missing"]
        return None
    base_urls = [
        options["homeassistant_url"] + "/api",
        "http://192.168.68.92:8123/api",
        HA_API,
        "http://homeassistant:8123/api",
    ]
    last_error = None
    last_errors = []
    for base_url in dict.fromkeys(base_urls):
        request = urllib.request.Request(
            base_url + path,
            headers={"Authorization": "Bearer " + token},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as error:
            last_error = error
            last_errors.append(base_url + " -> " + str(error))
            continue
    if last_error:
        CONTROL_STATE["warnings"] = ["API routes failed: " + "; ".join(str(error) for error in last_errors)]
        return None


def ha_post(path, payload):
    options = load_options()
    token = options["homeassistant_token"] or SUPERVISOR_TOKEN
    if not token:
        return False
    base_url = options["homeassistant_url"] + "/api"
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        base_url + path,
        data=body,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def classify(entity_id, friendly_name):
    text = (entity_id + " " + friendly_name).lower()
    if "tibber" in text or "pulse" in text:
        return "Tibber"
    if "ecoflow" in text or "powerstream" in text or "delta" in text:
        return "EcoFlow"
    if "eos" in text or "akkudoktor" in text:
        return "EOS"
    return None


def parse_number(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


CONTROL_STATE = {
    "mode": "waiting",
    "last_run": None,
    "grid_power_w": None,
    "export_power_w": None,
    "battery_soc": None,
    "actions": [],
    "warnings": [],
}


def find_state(states, entity_id):
    return next((state for state in states if state.get("entity_id") == entity_id), None)


def find_entities(states, terms, domains=None):
    matches = []
    for state in states:
        entity_id = state.get("entity_id", "")
        if domains and not any(entity_id.startswith(domain + ".") for domain in domains):
            continue
        text = (entity_id + " " + state.get("attributes", {}).get("friendly_name", "")).lower()
        if all(term in text for term in terms):
            matches.append(state)
    return matches


def set_ecoflow_limits(states, options, battery_soc=None, export_power=None):
    actions = []
    minimum = max(10, int(options["minimum_battery_level"]))
    maximum = max(minimum, int(options["maximum_charge_level"]))

    for state in states:
        entity_id = state.get("entity_id", "")
        text = (entity_id + " " + state.get("attributes", {}).get("friendly_name", "")).lower()
        if not entity_id.startswith("number."):
            continue
        if "ecoflow" not in text and not any(marker in text for marker in ("delta", "powerstream", "pro", "max")):
            continue

        if "min" in text and "discharge" in text:
            actions.append((entity_id, "number/set_value", {"entity_id": entity_id, "value": minimum}))
        elif "backup reserve" in text:
            actions.append((entity_id, "number/set_value", {"entity_id": entity_id, "value": minimum}))
        elif "max" in text and "charge" in text:
            actions.append((entity_id, "number/set_value", {"entity_id": entity_id, "value": maximum}))
        elif "ac" in text and "charging" in text and "power" in text:
            if battery_soc is not None and battery_soc < 100 and export_power is not None:
                charging_power = max(0, min(4000, int(export_power)))
            else:
                charging_power = 0
            actions.append((entity_id, "number/set_value", {"entity_id": entity_id, "value": charging_power}))
    return actions


def control_loop():
    while True:
        options = load_options()
        states = ha_get("/states") or []
        tibber_power = find_state(states, options["tibber_power_entity"])
        tibber_export = find_state(states, options["tibber_export_entity"])
        grid_power = parse_number(tibber_power.get("state")) if tibber_power else None
        export_power = parse_number(tibber_export.get("state")) if tibber_export else None

        soc_states = find_entities(states, ("battery",), ("sensor",))
        soc_candidates = [state for state in soc_states if any(term in state.get("entity_id", "").lower() for term in ("level", "soc"))]
        soc_values = [parse_number(state.get("state")) for state in soc_candidates]
        soc_values = [value for value in soc_values if value is not None]
        battery_soc = min(soc_values) if soc_values else None

        CONTROL_STATE.update({
            "last_run": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "api_connected": SUPERVISOR_TOKEN != "",
            "grid_power_w": grid_power,
            "export_power_w": export_power,
            "battery_soc": battery_soc,
            "actions": [],
            "warnings": [],
        })

        if not options["enable_control"]:
            CONTROL_STATE["mode"] = "waiting"
            time.sleep(options["control_interval_seconds"])
            continue

        if battery_soc is None:
            CONTROL_STATE["mode"] = "blocked"
            CONTROL_STATE["warnings"].append("No enabled EcoFlow battery SOC entity found")
            time.sleep(options["control_interval_seconds"])
            continue

        if grid_power is None:
            CONTROL_STATE["mode"] = "blocked"
            CONTROL_STATE["warnings"].append("Tibber live power entity unavailable")
            time.sleep(options["control_interval_seconds"])
            continue

        if battery_soc < 10:
            CONTROL_STATE["mode"] = "reserve"
        elif export_power is not None and export_power > 100:
            CONTROL_STATE["mode"] = "use_surplus"
        else:
            CONTROL_STATE["mode"] = "balance"

        for entity_id, path, payload in set_ecoflow_limits(states, options, battery_soc, export_power):
            if ha_post("/services/" + path, payload):
                CONTROL_STATE["actions"].append(entity_id)
            else:
                CONTROL_STATE["warnings"].append("Failed to update " + entity_id)

        time.sleep(options["control_interval_seconds"])


def dashboard_status():
    states = ha_get("/states") or []
    devices = {"Tibber": [], "EcoFlow": [], "EOS": []}
    for state in states:
        attributes = state.get("attributes", {})
        friendly_name = attributes.get("friendly_name", state["entity_id"])
        category = classify(state["entity_id"], friendly_name)
        if category:
            devices[category].append({
                "entity_id": state["entity_id"],
                "name": friendly_name,
                "state": state.get("state", "unknown"),
                "unit": attributes.get("unit_of_measurement", ""),
            })

    counts = {name: len(items) for name, items in devices.items()}
    options = load_options()
    return {
        "connected": bool(SUPERVISOR_TOKEN or options["homeassistant_token"]),
        "control_enabled": options["enable_control"],
        "minimum_battery_level": load_options()["minimum_battery_level"],
        "maximum_charge_level": load_options()["maximum_charge_level"],
        "counts": counts,
        "devices": devices,
        "control": CONTROL_STATE,
    }


PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>WZ Energy Controller</title>
  <style>
    :root { --ink:#17211a; --paper:#eef3ec; --panel:#fff; --green:#247a4a; --amber:#bd7a16; --line:#d8e0d4; }
    * { box-sizing:border-box; }
    body { margin:0; background:var(--paper); color:var(--ink); font-family:"IBM Plex Sans", "Segoe UI", sans-serif; }
    header { padding:20px 24px; border-bottom:1px solid var(--line); background:#f8faf7; }
    h1 { margin:0; font-size:20px; }
    main { max-width:1100px; margin:auto; padding:24px; }
    .summary { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; }
    .card { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:16px; }
    .card h2 { margin:0 0 8px; font-size:14px; text-transform:uppercase; }
    .count { font-size:34px; font-weight:700; }
    .status { margin:20px 0 12px; display:flex; gap:8px; flex-wrap:wrap; }
    .badge { border-radius:999px; padding:6px 10px; font-size:13px; background:#e3ebe0; }
    .badge.warning { background:#f7e7c8; color:#704a10; }
    table { width:100%; border-collapse:collapse; background:var(--panel); }
    th,td { text-align:left; border-bottom:1px solid var(--line); padding:10px 12px; }
    th { font-size:12px; text-transform:uppercase; }
    td:last-child { text-align:right; }
    .section { margin-top:18px; }
    @media (max-width:700px) { .summary { grid-template-columns:1fr; } main { padding:16px; } th:nth-child(1),td:nth-child(1) { display:none; } }
  </style>
</head>
<body>
  <header><h1>WZ Energy Controller</h1></header>
  <main>
    <div class="status">
      <span class="badge" id="connection">Connecting</span>
      <span class="badge warning" id="control">Control disabled</span>
    </div>
    <div class="summary" id="summary"></div>
    <section class="section">
      <h2>Control status</h2>
      <table><tbody>
        <tr><td>Mode</td><td id="mode">waiting</td></tr>
        <tr><td>Battery SOC</td><td id="soc">unknown</td></tr>
        <tr><td>Tibber grid power</td><td id="grid">unknown</td></tr>
        <tr><td>Tibber export</td><td id="export">unknown</td></tr>
        <tr><td>Last run</td><td id="last-run">never</td></tr>
        <tr><td>Warnings</td><td id="warnings">none</td></tr>
      </tbody></table>
    </section>
    <div id="entities"></div>
  </main>
  <script>
    async function refresh() {
      const response = await fetch('api/status', {cache:'no-store'});
      const data = await response.json();
      document.querySelector('#connection').textContent = data.connected ? 'Home Assistant connected' : 'API unavailable';
      document.querySelector('#control').textContent = data.control_enabled ? 'Control enabled' : 'Control disabled';
      document.querySelector('#mode').textContent = data.control.mode;
      document.querySelector('#soc').textContent = data.control.battery_soc === null ? 'unknown' : data.control.battery_soc + ' %';
      document.querySelector('#grid').textContent = data.control.grid_power_w === null ? 'unknown' : data.control.grid_power_w + ' W';
      document.querySelector('#export').textContent = data.control.export_power_w === null ? 'unknown' : data.control.export_power_w + ' W';
      document.querySelector('#last-run').textContent = data.control.last_run || 'never';
      document.querySelector('#warnings').textContent = data.control.warnings.length ? data.control.warnings.join('; ') : 'none';
      document.querySelector('#summary').innerHTML = Object.entries(data.counts).map(([name,count]) =>
        `<article class="card"><h2>${name}</h2><div class="count">${count}</div></article>`
      ).join('');
      document.querySelector('#entities').innerHTML = Object.entries(data.devices).map(([name,items]) =>
        items.length ? `<section class="section"><h2>${name}</h2><table><thead><tr><th>Entity</th><th>Name</th><th>State</th></tr></thead><tbody>` +
        items.slice(0,30).map(item => `<tr><td>${item.entity_id}</td><td>${item.name}</td><td>${item.state} ${item.unit}</td></tr>`).join('') +
        `</tbody></table></section>` : ''
      ).join('');
    }
    refresh();
    setInterval(refresh, 15000);
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("", "/"):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/status":
            self.send_json(dashboard_status())
            return
        self.send_json({"error": "not found"}, 404)

    def log_message(self, format, *args):
        print(format % args, flush=True)


if __name__ == "__main__":
    print("SUPERVISOR_TOKEN present:", bool(SUPERVISOR_TOKEN), flush=True)
    controller_thread = threading.Thread(target=control_loop, daemon=True)
    controller_thread.start()
    server = ThreadingHTTPServer(("0.0.0.0", 8099), Handler)
    print("WZ Energy Controller listening on port 8099", flush=True)
    server.serve_forever()
