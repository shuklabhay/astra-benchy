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

1. **start trial**: bed to profile, nozzle at 170 for Bambu's own A1 mini nozzle wipe (`gcode/a1mini_wipe_nozzle.gcode`, from Bambu Studio's start G-code, no extrusion), then home and wait low at the front-left corner with the nozzle at 140 until the bed is hot. Only then does the nozzle heat to the profile, so it does not ooze for minutes. Once hot it lays a 15 mm purge line along the front edge, retracts, parks at X90 Y90 Z10 and unlocks.
2. **move**: relative x/y/z travel, no extrusion, clamped to the 180 x 180 bed.
3. **draw**: the same relative move while extruding a 0.42 mm line at the current layer height (profile flow ratio, max volumetric speed). The first draw undoes the purge retract. Part fan stays off for the first 3 layers.
4. **settings** (retract, hop, speed): every draw ends by pulling the filament back by `retract` mm and lifting the nozzle by `hop` mm, so it does not ooze blobs while the agent decides the next step; the next draw lowers and pushes it back first. A move retracts first if needed and travels lifted by `hop`. `speed` is the draw speed (still capped by the profile's max volumetric speed). Defaults 0.8 mm, 0.4 mm, 30 mm/s.
5. **extrude**: push (or pull, if negative) a typed amount of filament, up to 20 mm.
6. **end trial**: heaters and fan off, lift 10 mm, bed forward.

While a trial is ready the server re-sends the profile temperatures every 60 s. If the printer drops a target anyway (the A1 mini idle heater timeout), controls lock as `reheating` until it is back.

## Guard rails

Temperatures come only from `profiles/overture_petg.json` (copied from the Bambu Studio preset, nozzle lowered from its 270 to 245 to cut ooze during slow agent steps, 75 textured PEI bed, set `BAMBU_PLATE=smooth_pei` for 70). Nothing moves or extrudes until the trial is ready, extruding needs at least 220, and a trial will not start while the printer is running a print job.
