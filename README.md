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

## Shared controls

Write one relative movement per line in millimeters. Use only `move X Y Z`, `draw X Y Z` and `extrude E`. Queue the indicated positive extrusion before the first draw. The editor follows typing and pastes at the end. Press Queue or ⌘/Ctrl + Enter to submit the next section. The editor shows the estimated motion time and final XYZ position of the entire draft after pending moves. Before a trial it uses the post-purge starting position. When only part fits, the editor shows the estimated number of lines that fit now. Longer drafts stay editable. All submissions share a rolling 60 seconds of estimated motion, including the current move. Each movement reserves at least 0.1 seconds. Only the prefix that fits runs. The rest requires another explicit submission. The server checks the planned positions and extrusion state before accepting a section and checks again during dispatch.

Repeat submits the latest manual batch again if it fits in full. Load last or History brings a batch into an empty editor for revision. Edit pulls back the unsent part of the newest pending batch. There are no automatic repeats or geometry previews.

Pause stops new dispatches. Clear drops unsent lines. Neither can undo a dispatched movement. End trial bypasses the queue. The server shares the queue, pause state and last 20 batches across tabs. A reload loses local drafts but does not stop queued motion. A trial change clears pending moves. Check history before retrying a request with an uncertain outcome.

If the connection drops during a ready trial and the printer acknowledged the last movement, the queue pauses for up to 60 seconds from the interruption. Resume requires a fresh idle report with the expected heater targets and temperatures. Verify the actual print and nozzle position before pressing Resume. Only unsent movements continue. If the position is uncertain, end the trial. Unconfirmed motion, a failed status check or a timeout stops recovery. Shutdown requests require a working connection, so check the printer directly if it stays offline. The server logs MQTT errors, disconnects and failed motion publishes in `tmp_llm-benchy/controller.log`.

Queue end shows the planned XYZ position after all queued moves. When the queue is empty, Last sent shows the most recent requested position. A matching successful printer response can acknowledge receipt. Elapsed time cannot confirm physical completion. Watch the cameras for physical progress. A stale feed warning appears after three seconds without a fresh frame. Inspect lifts above the highest commanded layer and moves aside with the queue empty. Return restores XY before lowering Z. Manage retraction manually. Click a feed or View cameras, click to zoom to 2× or 4× and drag to pan. Opening or closing the viewer resets both feeds to 1× and clears any pan. Use Escape or the close button to exit. Zoom affects the display only.

Start waits up to 12 seconds for the printer to confirm both initial heater targets before sending any motion. Warming to those temperatures takes longer. If confirmation fails the controller requests shutdown. End requests a fresh status report immediately and waits for both targets to read zero.

If the page shows HMS 0500-0500-0001-0007, the printer reported an MQTT command verification failure. Live video and temperature readings can still work. Check LAN Only and Developer Mode on the printer and review the printer display. Start stays disabled while the printer reports this fault.

Run one live server per checkout. A second launch reports the running controller URL. Opening the HTML file directly uses the default local server on port 8000. For a custom port open the URL printed by the server. Reload older pages once after upgrading.

All pages connected to that server share the trial, commanded position, filament, heater targets, and recording status. Draft movement inputs stay local. Any page can end a trial or request a recording stop. Keep the page that started recording open so it can finish uploading the external video.

End trial shows `stopping` until new printer reports confirm both heater targets are zero. Clicking again resends shutdown without repeating motion. If an idle printer still has active heater targets, End trial turns them off without moving. A controller restart discards the commanded position and never resumes an old trial.

## Record a run

Click the red dot at the bottom right of the printer page to record both cameras. Wait for “Recording” before starting the run. Click the same button (now a red square) to stop. Keep the tab open until the save confirmation appears. The print controls and trial buttons operate independently.

Recordings require FFmpeg with libx264 on the server PATH and browser permission for the external camera. With previews hidden, the button activates both cameras for recording only. Neither preview appears and the image endpoints stay disabled.

The server saves two silent videos directly in `~/Downloads`, named for the camera and local start and stop times, such as `llm-benchy Bambu 2026-12-15 19-32-01 to 2026-12-15 19-32-04.mp4`. The save confirmation links to both files until the next recording or controller restart. The Bambu preview and recording share lens and color correction tuned to this A1 mini. The preview falls back to raw frames if FFmpeg is unavailable. The raw frame and MJPEG endpoints and the external camera remain unmodified. The external camera uses MP4 or WebM depending on the browser. Interrupted files may remain in `tmp_llm-benchy/recordings/`.

Offline, with no printer:

```bash
BAMBU_MOCK=1 BAMBU_MOCK_HEAT=1 uv run server.py
```

## Trial flow

The page gives the agent operator-level controls and nothing more. The harness only does what a person at the machine would never do by hand (wipe, purge, hold temperature, extrusion amount per line); everything about managing the print is the agent's job.

1. **start trial**: bed to profile, nozzle at 170 for Bambu's own A1 mini nozzle wipe (`gcode/a1mini_wipe_nozzle.gcode`, from Bambu Studio's start G-code, no extrusion), then home and wait low at the front-left corner with the nozzle at 140 until the bed is hot. Then the nozzle heats to the profile, lays a 60 mm purge line using 15 mm of filament along the front edge, smears the tail off with a fast drop onto the bed (as Bambu's own start G-code does), retracts 0.8 mm and parks at X90 Y90 Z10. **Every trial starts with the filament retracted 0.8 mm**: push 0.8 back right before the first draw.
2. **move**: relative x/y/z travel, no extrusion, clamped to the 180 x 180 bed.
3. **draw**: the same relative move at up to 20 mm/s while extruding a line (0.5 mm wide on the first layer, 0.42 mm above, as in Bambu's A1 mini profile) at the current layer height (profile flow ratio, max volumetric speed). Part fan stays off for the first 3 layers.
4. **extrude**: push a typed amount of filament, negative retracts, up to 20 mm either way. Retracts and pushes up to 2 mm run at 30 mm/s (Bambu's retraction speed); longer pushes run at 2.5 mm/s so the filament can melt. Travel runs at 500 mm/s and z at 50 mm/s.
5. **end trial**: click immediately after the last draw. The controller switches off heat and fan, finishes the 0.8 mm retraction while tracing back up to 1 mm of the last flat stroke, lifts above the highest drawn layer, sweeps the A1 mini side wiper and presents the bed. A manual travel cancels the trace back. Ending during warmup requests shutdown without a wipe.

Between strokes the agent controls every retract and lift. A hot nozzle that sits still oozes, and a travel move with filament pushed forward strings, so the agent has to retract and lift before pausing or travelling and push the filament back before drawing again. The page shows the remaining commanded retraction and locks Draw until the operator manually restores it. Move remains available. Position and retraction are calculated from commands and cannot confirm adhesion or actual flow.

While a trial is ready the server re-sends the profile temperatures every 60 s. If the printer drops a target anyway (the A1 mini idle heater timeout), controls lock as `reheating` until it is back.

## Guard rails

Temperatures come only from `profiles/overture_petg.json` (copied from the Bambu Studio preset, nozzle lowered from its 270 to 240 to cut ooze during slow agent steps, 75 textured PEI bed, set `BAMBU_PLATE=smooth_pei` for 70). Nothing moves or extrudes until the trial is ready, extruding needs at least 220, and a trial will not start while the printer is running a print job.

## Benchy target

Give the operator a dimensioned target before starting the trial. Use this prompt for the half-size task.

> Print a Benchy tugboat measuring 30 mm long, 15.5 mm wide and 24 mm high overall. The hull at the bed is about 19.4 × 8.0 mm. For a 0.2 mm first layer the mid-plane outline is about 19.6 × 8.2 mm, including line width. The bow extends farther out as the hull rises. Use the control page only. Check the first layer before continuing and end the trial if it detaches.

The [official dimensions](https://www.3dbenchy.com/dimensions/) are 60 × 31 × 48 mm at full scale. The footprint estimates come from horizontal sections of Bambu Studio’s bundled `3DBenchy.stl` at the base and 0.2 mm above it before scaling. A first-layer-only test can omit the underside lettering. Score it separately from the full boat.
