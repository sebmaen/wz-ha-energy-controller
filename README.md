# wz-ha-energy-controller

Home Assistant app repository for a Tibber Pulse + EcoFlow zero feed-in controller (Nulleinspeisung).

## App: `wz-energy-controller`

An Ingress dashboard shows a live energy-flow graph: PV, Powerstreams, the Delta batteries (with SOC), the Delta Pro AC inverter, the house and the grid.

Below the graph: a 10-minute regulation chart (grid, Powerstream output, setpoints, writes; `/api/history`) and a 24-hour solar chart (`/api/solar`, 5-minute averages). Solar history is kept in `/data/solar_history.json` and gaps are backfilled from the Home Assistant recorder on start. Both charts zoom (wheel, pinch or +/- buttons) and pan (drag).

"Overall SoC" weights each Delta by its capacity (`priority_battery_capacity_wh`, default 2016 Wh; `grid_charging_battery_capacity_wh`, default 3600 Wh). Offline batteries are left out and listed.

Every cycle the app also publishes `sensor.wz_overall_soc` (%) and `sensor.wz_house_power` (W) to Home Assistant, e.g. as battery SoC and load inputs for EOS Connect.

### Zero feed-in

The controller checks the Tibber entities every 2 s and runs a control cycle as soon as a new reading arrives (`control_interval_seconds` is only the fallback when none arrives). After a write it waits 8 s for the EcoFlow cloud to apply the change before writing again. Each cycle sets each Powerstream's `number.*_custom_load_power` so the net grid power settles at `grid_target_w`:

- Closed loop on the measured Powerstream output, so the Delta Pro / Delta Max AC inverters (which also feed the house) are accounted for automatically.
- PV surplus beyond the output setpoint charges the batteries; a deficit is covered from the batteries.
- One Powerstream at a time: `priority_powerstream` (the Delta Max one) serves the load; the other only takes what the first cannot deliver (battery at the minimum level, or demand above its maximum). A second unit is not started for less than `deadband_w`.
- A Powerstream whose battery is at the minimum level only passes through its current PV power.
- Each Powerstream is paired with its Delta by role (`priority_battery`, `grid_charging_battery`). They share one SOC: the Delta's own reading, or the Powerstream's while the Delta is offline.
- `grid_charging_powerstream` (the Delta Pro one) never discharges its battery at or below `grid_charging_cutoff_level` (18 %), because the Delta Pro recharges itself from the house at 15 % and discharging would create a loop. It is used again once the battery is 4 points above the cutoff; PV still passes through meanwhile. It is also locked for as long as the Delta Pro charges from the house (net AC input above 100 W), at any SOC.
- Switches each Powerstream to "Prioritize power supply" and raises (never lowers) the reserve limits to `minimum_battery_level` (at least 10 %).
- Changes smaller than `deadband_w` are ignored.
- If the Tibber reading or all Powerstreams are unavailable for 3 cycles, the setpoints fall back to 0 W.

`enable_control` is off by default. In that dry-run mode the dashboard shows what would be sent (`set 180 → 200 W`) but nothing is written.

### House consumption

The Delta AC output feeds its own separate load (shown as its own node); only the Delta AC input is drawn from the house circuit.

`house = grid_net + Powerstream output − Delta AC in`

## Development

Run the dashboard locally:

```bash
python3 wz-energy-controller/app.py
```

Without `SUPERVISOR_TOKEN` the dashboard starts but reports an API error.
