# llm-benchy

Hand-steered printing on a Bambu Lab A1 mini over the LAN MQTT protocol, with a local control page and two live cameras.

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

The external preview and recording request 1920 × 1080. The browser can choose a lower resolution if needed. Hover over the external preview to check its resolution. Both cameras are enabled by default. Set `BAMBU_SHOW_CAMERA_FEED=false` in `.env` to display “camera intentionally hidden” and disable live previews and image endpoints. Set it to `true` to restore them. Restart the server and reload the page after changing this setting.

Optionally set `BAMBU_CAMERA_NAME` in `.env` to the full external camera label without surrounding quotes. Restart the server and reload the page. If the name is blank or unavailable, the page tries the saved camera, an iPhone, then the first external camera.

## Guard rails

Temperatures come only from `profiles/overture_petg.json` (copied from the Bambu Studio preset, nozzle lowered from its 270 to 240 to cut ooze during slow agent steps, 75 textured PEI bed, set `BAMBU_PLATE=smooth_pei` for 70). Nothing moves or extrudes until the trial is ready, extruding needs at least 220, and a trial will not start while the printer is running a print job.

## Benchy target

Give the operator a dimensioned target before starting the trial. Use this prompt for the half-size task.

> Print a Benchy tugboat measuring 30 mm long, 15.5 mm wide and 24 mm high overall. The hull at the bed is about 19.4 × 8.0 mm. For a 0.2 mm first layer the mid-plane outline is about 19.6 × 8.2 mm, including line width. The bow extends farther out as the hull rises. Use the control page only. Check the first layer before continuing and end the trial if it detaches.

The [official dimensions](https://www.3dbenchy.com/dimensions/) are 60 × 31 × 48 mm at full scale. The footprint estimates come from horizontal sections of Bambu Studio’s bundled `3DBenchy.stl` at the base and 0.2 mm above it before scaling. A first-layer-only test can omit the underside lettering. Score it separately from the full boat.
