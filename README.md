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

## Guard rails

The page can only jog (0.1 / 1 / 10 mm), home, extrude/retract 5 mm, run a continuous extrude (stops after 60 s or when the nozzle cools), heat or cool to the filament profile, and pause/resume/stop. Temperatures come only from the profile in `server.py` (Overture PETG: 240 / 70). Jogging needs a home first, extruding needs the nozzle at 220 or hotter, and motion is refused while a print is running.
