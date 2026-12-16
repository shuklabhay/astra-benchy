# skydive-benchy

Hand-steered printing on a Bambu Lab A1 mini over the LAN MQTT protocol, with a local control page (buttons + live camera) and a CLI.

## Printer setup

1. On the printer: enable **LAN Only** and **Developer Mode**.
2. Note the IP address, serial number and access code.
3. Run `scripts/setup_env.sh` and fill in the popups. Values go into `.env` (git-ignored).

## Protocol

- Control: MQTT over TLS, port 8883, user `bblp`, password = access code, topics `device/<serial>/request` and `device/<serial>/report`.
- Camera (A1/P1): TLS socket on port 6000 streaming JPEG frames.

## Run

```bash
uv run server.py
```

Open http://127.0.0.1:8000 in Chrome or Safari and allow the camera so the iPhone (Continuity Camera) is picked up.

Offline, with no printer:

```bash
BAMBU_MOCK=1 uv run server.py
```

## Tests

```bash
uv run pytest -q -s
```

Prints latency for each hop: click to response, click to MQTT publish, paho to socket, printer report to page, camera frame to page.

## Trial flow

1. **start trial**: heat bed to profile and nozzle to 170, home, run Bambu's own A1 mini nozzle wipe (`gcode/a1mini_wipe_nozzle.gcode`, taken from Bambu Studio's start G-code, no extrusion), re-home, turn on the stored bed mesh, park at X90 Y90 Z10, heat nozzle to profile. Controls unlock once nozzle and bed are within 5 / 2 degrees of the profile.
2. **move**: relative x/y/z travel by the slider/number values, all axes at once, clamped to the 180 x 180 bed.
3. **draw**: the same move while extruding the right amount for a 0.42 mm line at the current layer height, with the profile's flow ratio and max volumetric speed. Part fan stays off for the first 3 layers, then goes to the profile's max.
4. **end trial**: heaters and fan off, lift 10 mm, bring the bed forward.

## Guard rails

Temperatures come only from `profiles/overture_petg.json` (copied from the Bambu Studio preset: 270 nozzle, 75 textured PEI bed, set `BAMBU_PLATE=smooth_pei` for 70). Nothing moves or extrudes until the trial is ready, extruding needs at least 220, and a trial will not start while the printer is running a print job.
