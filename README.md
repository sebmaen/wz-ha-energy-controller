# wz-ha-energy-controller

Home Assistant add-on repository for linking Tibber Pulse, EcoFlow, and Akkudoktor EOS with a custom energy-control dashboard.

## Add-on

The `wz-energy-controller` app provides an Ingress dashboard and read-only discovery of matching Home Assistant entities. It exposes a Tibber/EcoFlow/EOS summary and entity tables.

Control is disabled by default. The `enable_control` add-on option must remain false until control logic and service safety checks are implemented.

## Control behavior

The controller links Tibber live power/export data with EcoFlow battery limits:

- Enforces a minimum battery reserve of 10% by default.
- Limits the maximum EcoFlow charge level to 100% by default.
- Uses measured export power to set an EcoFlow AC charging value when a matching number entity is available.
- Blocks control writes when battery SOC or Tibber live power cannot be read.
- Keeps `enable_control` disabled until the add-on is installed and configured.

The `minimum_battery_level` option cannot be lowered below 10%.

## Development

Run the dashboard locally:

```bash
python3 wz-energy-controller/app.py
```

Open `http://127.0.0.1:8099`. In a local shell, Home Assistant discovery is unavailable because `SUPERVISOR_TOKEN` is not set.
