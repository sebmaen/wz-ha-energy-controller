# wz-ha-energy-controller

Home Assistant app repository for a Tibber Pulse + EcoFlow zero feed-in controller (Nulleinspeisung).

## App: `wz-energy-controller`

An Ingress dashboard shows a live energy-flow graph: PV, Powerstreams, the Delta batteries (with SOC), the Delta Pro AC inverter, the house and the grid.

### Zero feed-in

Every `control_interval_seconds` the controller reads the Tibber meter and sets each Powerstream's `number.*_custom_load_power` so the net grid power settles at `grid_target_w`:

- Closed loop on the measured Powerstream output, so the Delta Pro / Delta Max AC inverters (which also feed the house) are accounted for automatically.
- PV surplus beyond the output setpoint charges the batteries; a deficit is covered from the batteries.
- Output is split across online Powerstreams by capacity. A Powerstream whose battery is at the minimum level only delivers its current PV power.
- Switches each Powerstream to "Prioritize power supply" and raises (never lowers) the reserve limits to `minimum_battery_level` (at least 10 %).
- Changes smaller than `deadband_w` are ignored.
- If the Tibber reading or all Powerstreams are unavailable for 3 cycles, the setpoints fall back to 0 W.

`enable_control` is off by default. In that dry-run mode the dashboard shows what would be sent (`set 180 → 200 W`) but nothing is written.

### House consumption

`house = grid_net + Powerstream output + (Delta AC out − Delta AC in)`

## Development

Run the dashboard locally:

```bash
python3 wz-energy-controller/app.py
```

Without `SUPERVISOR_TOKEN` the dashboard starts but reports an API error.
