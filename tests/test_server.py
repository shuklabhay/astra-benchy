import http.client
import json
import math
import os
import socket
import statistics
import sys
import threading
import time
from pathlib import Path

import pytest

os.environ["BAMBU_SHOW_CAMERA_FEED"] = "true"
os.environ["BAMBU_MOCK"] = "1"
os.environ["BAMBU_MOCK_FRAME_S"] = "0.02"
os.environ["BAMBU_HEAT_GRACE_S"] = "0.05"
os.environ["BAMBU_HEAT_KEEPALIVE_S"] = "0.3"
FRAME = Path(__file__).parent / "frame.jpg"
if not FRAME.exists():
    FRAME.write_bytes(b"\xff\xd8" + os.urandom(150_000) + b"\xff\xd9")
os.environ["BAMBU_MOCK_JPEG"] = str(FRAME)
sys.path.insert(0, str(Path(__file__).parent.parent))

import server  # noqa: E402


@pytest.fixture(scope="module")
def port():
    srv = server.Server(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture(autouse=True)
def reset():
    p = server.printer
    p.trial_error = ""
    p.state["hms"] = []
    p.pos = None
    p.client.sent.clear()
    p.client.inject({"nozzle_temper": 25.0, "bed_temper": 25.0, "gcode_state": "IDLE",
                     "nozzle_target_temper": 0, "bed_target_temper": 0})
    yield
    p.client.inject({"gcode_state": "IDLE"})
    p.end_trial()
    p.client.inject({"nozzle_target_temper": 0, "bed_target_temper": 0})


def post(conn, name, body=None):
    conn.request("POST", f"/action/{name}", body=json.dumps(body or {}), headers={"Content-Type": "application/json"})
    r = conn.getresponse()
    return r.status, json.loads(r.read())


def sent_params():
    return [json.loads(p)["print"].get("param") for _, _, p in server.printer.client.sent if "print" in json.loads(p)]


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


def report(name, xs):
    ms = [x * 1000 for x in xs]
    print(f"\n{name}: n={len(ms)} p50={statistics.median(ms):.3f}ms p99={pct(ms, 0.99):.3f}ms max={max(ms):.3f}ms")
    return ms


def make_ready(c):
    assert post(c, "start_trial")[0] == 200
    server.printer.client.inject({"bed_temper": 75.0, "nozzle_target_temper": 170, "bed_target_temper": 75})
    with server.printer.cond:
        assert server.printer.cond.wait_for(lambda: "M104 S240\n" in sent_params(), 1)
    server.printer.client.inject({"nozzle_temper": 240.0, "nozzle_target_temper": 240})
    for _ in range(100):
        if server.printer.trial == "ready":
            break
        time.sleep(0.01)
    assert server.printer.trial == "ready"
    server.printer.client.sent.clear()


def test_index_and_filaments(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/")
    r = c.getresponse()
    body = r.read().decode()
    assert r.status == 200 and "<button" in body
    assert 'id="view-cameras"' in body and 'id="close-cameras"' in body
    assert "gradient" not in body and "shadow" not in body and "<hr" not in body
    assert all(line.startswith(("#record", ".viewer-control")) for line in body.splitlines() if "border" in line)
    assert 'aria-label="Start recording both cameras"' in body
    assert 'type="range"' not in body and 'type="number"' not in body
    c.request("GET", "/filaments")
    assert json.loads(c.getresponse().read()) == {"overture_petg": "Overture PETG"}


def test_camera_label_is_escaped():
    body = server.render_index('Phone "A" & <B>').decode()
    assert 'data-camera-name="Phone &quot;A&quot; &amp; &lt;B&gt;"' in body
    assert b'data-camera-name=""' in server.render_index("")


def test_hidden_cameras(port, monkeypatch):
    monkeypatch.setattr(server, "camera", None)
    monkeypatch.setattr(server, "INDEX", server.render_index("Phone", show_camera=False))
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/")
    body = c.getresponse().read().decode()
    assert "camera intentionally hidden" in body
    assert 'id="zoom-control"' not in body
    assert "getUserMedia" not in body and "/frame" not in body and "Phone" not in body
    assert "start trial" in body and "/events" in body
    for path in ("/frame?after=0", "/preview?after=0", "/printer.mjpg"):
        c.request("GET", path)
        response = c.getresponse()
        assert response.status == 404
        response.read()
    c.close()


def test_overture_trial_profile():
    f = server.FILAMENTS["overture_petg"]
    assert (f["nozzle"], f["bed"], f["flow_ratio"], f["max_volumetric_speed"]) == (240, 75, 0.95, 9)


def test_controls_locked_until_trial_ready(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    for a in ("move", "draw", "extrude"):
        assert post(c, a, {"dx": 1, "de": 1}) == (400, {"ok": False, "error": "start trial first"})
    assert server.printer.client.sent == []


def test_start_trial_wipes_heats_bed_then_nozzle_purges_then_unlocks(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "start_trial")[0] == 200
    assert sent_params() == ["M140 S75\nM104 S170\nM106 P1 S0\n"]
    server.printer.client.inject({"bed_target_temper": 75})
    assert server.printer.pos is None
    server.printer.client.inject({"nozzle_target_temper": 170})
    with server.printer.cond:
        assert server.printer.cond.wait_for(lambda: server.printer.pos is not None, 1)
    params = sent_params()
    assert params[1] == "G28\n"
    assert params[2] == server.WIPE + "\n"
    assert params[3] == "M104 S140\nG28\nG29.2 S1\nG90\nM83\nG1 Z5 F3000\nG1 X18 Y1.5 F30000\nG1 Z0.3 F3000\n"
    assert not any(" E" in l and "E-" not in l for p in params for l in p.splitlines())
    assert server.printer.trial == "heating"
    assert post(c, "move", {"dx": 1}) == (400, {"ok": False, "error": "trial heating"})
    server.printer.client.inject({"bed_temper": 70.0})
    time.sleep(0.05)
    assert len(server.printer.client.sent) == 4
    server.printer.client.inject({"bed_temper": 74.0})
    time.sleep(0.05)
    assert sent_params()[4] == "M104 S240\n"
    server.printer.client.inject({"nozzle_temper": 234.0})
    time.sleep(0.05)
    assert server.printer.trial == "heating" and len(server.printer.client.sent) == 5
    t0 = time.perf_counter()
    server.printer.client.inject({"nozzle_temper": 236.0, "nozzle_target_temper": 240, "bed_target_temper": 75})
    while server.printer.trial != "ready":
        time.sleep(0.0005)
    print(f"\nheated -> unlocked: {(time.perf_counter() - t0) * 1000:.3f}ms")
    assert time.perf_counter() - t0 < 0.05
    assert sent_params()[5] == server.PURGE + "\n"
    assert server.printer.pos == [90.0, 90.0, 10.0]
    purge = server.PURGE.splitlines()
    assert purge[3:5] == ["G1 Y5.5 Z0 F20000", "G1 E-0.8 F1800"]
    assert [l for l in purge if " E" in l] == ["G1 X78 E15 F600", "G1 E-0.8 F1800"]
    assert post(c, "start_trial")[0] == 200
    assert len(server.printer.client.sent) == 6


def test_heater_drop_locks_reheats_and_unlocks(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    server.printer.client.inject({"nozzle_target_temper": 240, "bed_target_temper": 75})
    time.sleep(0.1)
    server.printer.client.sent.clear()
    server.printer.client.inject({"nozzle_target_temper": 38, "nozzle_temper": 230.0})
    time.sleep(0.1)
    assert server.printer.trial == "reheating"
    assert sent_params()[0] == "M104 S240\nM140 S75\n"
    assert post(c, "draw", {"dx": 1}) == (400, {"ok": False, "error": "trial reheating"})
    server.printer.client.inject({"nozzle_target_temper": 240, "nozzle_temper": 239.0})
    time.sleep(0.15)
    assert server.printer.trial == "ready"
    assert post(c, "move", {"dx": 1})[0] == 200


def test_heat_keepalive_while_ready(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    server.printer.client.inject({"nozzle_target_temper": 240, "bed_target_temper": 75})
    time.sleep(0.7)
    assert sent_params().count("M104 S240\nM140 S75\n") >= 1
    assert server.printer.trial == "ready"


def test_single_frame_endpoint(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/frame?after=0")
    r = c.getresponse()
    body = r.read()
    fid = int(r.getheader("X-Frame"))
    assert r.status == 200 and body[:2] == b"\xff\xd8" and fid > 0
    t0 = time.perf_counter()
    c.request("GET", f"/frame?after={fid}")
    r = c.getresponse()
    r.read()
    assert r.status == 200 and int(r.getheader("X-Frame")) > fid
    assert time.perf_counter() - t0 < 0.2


def test_end_trial_cools_lifts_presents(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "end_trial")[0] == 200
    assert sent_params() == ["M104 S0\nM140 S0\nM106 P1 S0\nG90\nG1 Z20.000 F3000\nG1 X0 F18000\nG1 X-13.0 F3000\nG1 X0 F18000\nG1 Y170 F30000\n"]
    assert server.printer.trial == "stopping"
    server.printer.client.inject({"nozzle_target_temper": 0, "bed_target_temper": 0})
    assert server.printer.trial == "idle"


def test_move_combines_axes_and_tracks_position(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "move", {"dx": 10, "dy": -5.5, "dz": -9.8})[0] == 200
    assert post(c, "move", {"dz": 1})[0] == 200
    assert sent_params() == ["G90\nG1 X100.000 Y84.500 Z0.200 F30000\n", "G90\nG1 X100.000 Y84.500 Z1.200 F3000\n"]
    assert server.printer.status()["pos"] == [100.0, 84.5, 1.2]


def test_move_clamped_to_bed(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    post(c, "move", {"dx": 150, "dy": -150, "dz": -50})
    assert server.printer.pos == [180.0, 0.0, 0.1]


def test_draw_extrudes_for_line_length(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    post(c, "move", {"dz": -9.8})
    server.printer.client.sent.clear()
    assert post(c, "draw", {"dx": 20})[0] == 200
    e = 20 * 0.5 * 0.2 / (math.pi * 0.875 ** 2) * 0.95
    assert sent_params() == [f"G90\nM83\nG1 X110.000 Y90.000 Z0.200 E{e:.5f} F1200\n"]


def test_draw_layer_height_and_fan(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    post(c, "move", {"dz": -9.8})
    fans = []
    for layer in range(5):
        server.printer.client.sent.clear()
        post(c, "draw", {"dx": 10 if layer % 2 == 0 else -10})
        fans.append(server.printer.fan)
        p = [l for l in sent_params()[0].splitlines() if l.startswith("G1 X")][0]
        e = float(p.split(" E")[1].split()[0])
        w = 0.5 if layer == 0 else 0.42
        assert abs(e - 10 * w * 0.2 / (math.pi * 0.875 ** 2) * 0.95) < 1e-4
        post(c, "move", {"dz": 0.2})
    assert fans == [0, 0, 0, 40, 40]
    assert server.printer.status()["layer"] == 5


def test_draw_speed_capped_by_volumetric(port, monkeypatch):
    monkeypatch.setattr(server, "DRAW_V", 100.0)
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    post(c, "move", {"dz": -9.6})
    server.printer.client.sent.clear()
    post(c, "draw", {"dx": 10})
    assert sent_params()[0].endswith("F2700\n")
    post(c, "move", {"dz": 0.4})
    server.printer.client.sent.clear()
    post(c, "draw", {"dx": 10})
    assert sent_params()[0].endswith("F3214\n")


@pytest.mark.parametrize("body", [{"dx": "abc"}, {"dx": float("nan")}, {"dy": 1e9}, {"dz": [1]}])
def test_move_rejects_bad_input(port, body):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    c.request("POST", "/action/move", body=json.dumps(body))
    r = c.getresponse()
    assert r.status == 400 and not json.loads(r.read())["ok"]
    assert server.printer.client.sent == []


def test_zero_move_sends_nothing(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "move", {})[0] == 200
    assert server.printer.client.sent == []


def test_bad_json_and_unknown(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("POST", "/action/start_trial", body=b"{not json")
    r = c.getresponse()
    assert r.status == 400 and not json.loads(r.read())["ok"]
    assert post(c, "set_temp", {"s": 300})[0] == 400
    assert post(c, "home")[0] == 400
    assert post(c, "filament", {"id": "pla"})[0] == 400
    assert server.printer.client.sent == []


def test_extrude_typed_amount(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 3.5})[0] == 200
    assert post(c, "extrude", {"de": -0.8})[0] == 200
    assert post(c, "extrude", {"de": 0})[0] == 200
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    assert sent_params() == ["M83\nG1 E3.5 F150\n", "M83\nG1 E-0.8 F1800\n", "M83\nG1 E0.8 F1800\n"]
    for bad in (25, -25, "x", float("inf")):
        assert post(c, "extrude", {"de": bad})[0] == 400
    assert len(server.printer.client.sent) == 3


def test_removed_actions_rejected(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    for a in ("start_extrude", "stop_extrude", "retract", "home", "jog", "settings"):
        assert post(c, a)[0] == 400
    assert server.printer.client.sent == []


def test_trial_refused_while_printing_file(port):
    server.printer.client.inject({"gcode_state": "RUNNING"})
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "start_trial") == (400, {"ok": False, "error": "printer busy"})
    assert server.printer.client.sent == []


def test_action_latency(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    rtt, to_mqtt = [], []
    for i in range(2000):
        t0 = time.perf_counter()
        post(c, "draw" if i % 2 else "move", {"dx": 1 if i % 4 < 2 else -1, "dy": 0.5 if i % 4 < 2 else -0.5})
        t1 = time.perf_counter()
        rtt.append(t1 - t0)
        to_mqtt.append(server.printer.client.sent[-1][0] - t0)
    ms = report("click -> response (keep-alive)", rtt)
    m2 = report("click -> mqtt publish", to_mqtt)
    assert pct(ms, 0.99) < 5 and pct(m2, 0.99) < 5


def test_keepalive_reuses_socket(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    post(c, "end_trial")
    s = c.sock
    for _ in range(20):
        post(c, "move")
    assert c.sock is s


def test_concurrent_clicks(port):
    make_ready(http.client.HTTPConnection("127.0.0.1", port))
    errs = []

    def worker():
        c = http.client.HTTPConnection("127.0.0.1", port)
        for _ in range(100):
            if post(c, "move", {"dx": 0.1})[0] != 200:
                errs.append(1)

    x0 = server.printer.pos[0]
    ts = [threading.Thread(target=worker) for _ in range(8)]
    t0 = time.perf_counter()
    [t.start() for t in ts]
    [t.join() for t in ts]
    dt = time.perf_counter() - t0
    print(f"\n800 concurrent jogs over 8 conns: {dt*1000:.1f}ms ({800/dt:.0f}/s)")
    assert not errs and len(server.printer.client.sent) == 800
    assert abs(server.printer.pos[0] - x0 - 80) < 1e-6


def read_sse(sock_file):
    while True:
        line = sock_file.readline()
        if line.startswith(b"data: "):
            return json.loads(line[6:])
        if not line:
            raise EOFError


def test_status_push_latency(port):
    s = socket.create_connection(("127.0.0.1", port))
    s.sendall(b"GET /events HTTP/1.1\r\nHost: x\r\n\r\n")
    f = s.makefile("rb")
    while f.readline() not in (b"\r\n", b""):
        pass
    read_sse(f)
    lat = []
    for i in range(300):
        t0 = time.perf_counter()
        server.printer.client.inject({"nozzle_temper": 100.0 + i})
        ev = read_sse(f)
        while ev["nozzle"] != 100.0 + i:
            ev = read_sse(f)
        lat.append(time.perf_counter() - t0)
    s.close()
    ms = report("printer report -> page status (SSE)", lat)
    assert pct(ms, 0.99) < 5


def test_camera_frame_latency(port):
    s = socket.create_connection(("127.0.0.1", port))
    s.sendall(b"GET /printer.mjpg HTTP/1.1\r\nHost: x\r\n\r\n")
    f = s.makefile("rb")
    assert b"200" in f.readline()
    while f.readline() not in (b"\r\n", b""):
        pass
    lat, sizes = [], []
    for i in range(41):
        assert f.readline() == b"--f\r\n"
        hdrs = {}
        while (line := f.readline()) != b"\r\n":
            k, v = line.decode().split(":", 1)
            hdrs[k.lower()] = v.strip()
        n = int(hdrs["content-length"])
        jpg = f.read(n)
        t1 = time.perf_counter()
        f.readline()
        assert jpg[:2] == b"\xff\xd8"
        sizes.append(n)
        with server.camera.cond:
            pushed = server.camera.pushed_at
        if i:
            lat.append(t1 - pushed)
    s.close()
    ms = report(f"camera frame in -> browser ({sizes[0]//1000}KB)", lat)
    assert pct(ms, 0.95) < 10


@pytest.mark.parametrize("dx,dy,expected", [
    (3, 4, "G1 X92.400 Y93.200 E-0.800 F1800"),
    (-0.4, 0, "G1 X90.000 Y90.000 E-0.800 F900"),
])
def test_end_wipes_last_stroke_then_side_wiper(port, dx, dy, expected):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    post(c, "move", {"dz": -9.8})
    post(c, "extrude", {"de": 0.8})
    post(c, "draw", {"dx": dx, "dy": dy})
    assert post(c, "end_trial")[0] == 200
    assert sent_params()[-1].splitlines() == [
        "M104 S0", "M140 S0", "M106 P1 S0", "G90", "M83", expected,
        "G1 Z10.200 F3000", "G1 X0 F18000", "G1 X-13.0 F3000",
        "G1 X0 F18000", "G1 Y170 F30000",
    ]
    assert server.printer.pos == pytest.approx([0, 170, 10.2])
    count = len(sent_params())
    server.printer.client.inject({"nozzle_target_temper": 0, "bed_target_temper": 0})
    post(c, "end_trial")
    assert len(sent_params()) == count


@pytest.mark.parametrize("amount", [0.3, 0.8, 1.2])
def test_end_respects_manual_retract_and_travel(port, amount):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    post(c, "draw", {"dx": 3})
    post(c, "extrude", {"de": -amount})
    post(c, "move", {"dz": 1})
    post(c, "end_trial")
    lines = sent_params()[-1].splitlines()
    assert [line for line in lines if " E-" in line] == (["G1 E-0.500 F1800"] if amount < 0.8 else [])
    assert "G1 X-13.0 F3000" in lines


def test_cancel_heating_only_shuts_down(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    post(c, "start_trial")
    post(c, "end_trial")
    assert sent_params()[-1].splitlines() == ["M104 S0", "M140 S0", "M106 P1 S0"]


def test_end_at_z_limit_avoids_side_travel(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    post(c, "move", {"dz": 140})
    post(c, "draw", {"dx": 3})
    post(c, "end_trial")
    assert "X-13" not in sent_params()[-1] and "Y170" not in sent_params()[-1]


def test_recording_requires_local_origin(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("POST", "/record/start", b"mp4", {"Origin": "https://example.org"})
    assert c.getresponse().status == 403
    c.close()


def test_hidden_recording(port, monkeypatch):
    import shutil
    import subprocess
    from tempfile import TemporaryDirectory

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Requires ffmpeg and ffprobe")
    tmp = server.ROOT / "tmp_astra-benchy"
    tmp.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=tmp) as folder:
        root = Path(folder)
        frame = root / "sample.jpg"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=blue:s=128x96",
                        "-frames:v", "1", str(frame)], check=True)
        monkeypatch.setenv("BAMBU_MOCK_JPEG", str(frame))
        monkeypatch.setattr(server, "camera", None)
        monkeypatch.setattr(server, "recorder", server.Recorder(root / "work", root / "downloads"))
        c = http.client.HTTPConnection("127.0.0.1", port)

        def record(action, data=b"", token=""):
            headers = {"Origin": f"http://127.0.0.1:{port}", "X-Session": token}
            c.request("POST", "/record/" + action, data, headers)
            r = c.getresponse()
            return r.status, json.loads(r.read())

        code, result = record("start", b"mp4")
        assert code == 200
        token = result["token"]
        session = server.recorder.active
        other = http.client.HTTPConnection("127.0.0.1", port)
        other.request("GET", "/status")
        shared = json.loads(other.getresponse().read())["recording"]
        assert shared == {"id": result["id"], "stopping": False}
        other.request("POST", "/record/request-stop", shared["id"], {"Origin": f"http://localhost:{port}"})
        assert json.loads(other.getresponse().read()) == {}
        assert server.recorder.status()["stopping"]
        other.close()
        assert record("start", b"mp4")[0] == 400
        assert record("stop", token="wrong")[0] == 400
        c.request("GET", "/frame")
        r = c.getresponse()
        assert r.status == 404
        r.read()
        assert record("chunk", b"one", token)[0] == 200
        assert record("chunk", b"two", token)[0] == 200
        time.sleep(.25)
        code, result = record("stop", token=token)
        assert code == 200
        assert session.camera.closed.is_set()
        assert record("stop", token=token)[0] == 400
        times = result["range"]
        assert (root / "downloads" / f"iPhone {times}.mp4").read_bytes() == b"onetwo"
        movie = root / "downloads" / f"Bambu {times}.mp4"
        assert b"h264" in subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", str(movie)])
        c.close()


def test_preview_keeps_raw_frame_and_caches_correction(port, monkeypatch):
    calls = []

    def correct(frame):
        calls.append(frame)
        return b"corrected"

    monkeypatch.setattr(server, "preview", correct)
    camera = server.camera
    with camera.cond:
        fid, frame = camera.fid, camera.frame
    assert camera.corrected(fid, frame) == camera.corrected(fid, frame) == b"corrected"
    assert calls == [frame]
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/preview?after=0")
    assert c.getresponse().read() == b"corrected"
    c.request("GET", "/frame?after=0")
    assert c.getresponse().read() == frame
    c.close()


def test_two_pages_share_shutdown_and_position(port):
    first = http.client.HTTPConnection("127.0.0.1", port)
    second = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(first)
    assert post(second, "move", {"dx": 5})[0] == 200
    first.request("GET", "/status")
    assert json.loads(first.getresponse().read())["pos"] == [95, 90, 10]
    assert post(second, "end_trial")[0] == 200
    server.printer.client.inject({"bed_target_temper": 0})
    first.request("GET", "/status")
    assert json.loads(first.getresponse().read())["trial"] == "stopping"
    assert post(first, "start_trial")[0] == 400
    assert post(first, "end_trial")[0] == 200
    assert sent_params()[-1] == "M104 S0\nM140 S0\nM106 P1 S0\n"
    server.printer.client.inject({"nozzle_target_temper": 0})
    second.request("GET", "/status")
    assert json.loads(second.getresponse().read())["trial"] == "idle"
    first.close()
    second.close()


def test_idle_heater_recovery_does_not_move(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    server.printer.client.inject({"bed_target_temper": 75})
    assert server.printer.status()["heaters_active"]
    assert post(c, "start_trial")[0] == 400
    assert post(c, "end_trial")[0] == 200
    assert sent_params() == ["M104 S0\nM140 S0\nM106 P1 S0\n"]
    server.printer.client.inject({"bed_target_temper": 0})
    assert server.printer.trial == "stopping"
    server.printer.client.inject({"nozzle_target_temper": 0})
    assert server.printer.trial == "idle"
    c.close()


@pytest.mark.parametrize("primary,brew,expected", [
    ("/custom/ffmpeg", "/opt/homebrew/bin/ffmpeg", "/custom/ffmpeg"),
    (None, "/opt/homebrew/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"),
    (None, None, "ffmpeg"),
])
def test_camera_ffmpeg_lookup(monkeypatch, primary, brew, expected):
    import camera_filter

    def which(name, path=None):
        assert name == "ffmpeg"
        if path is None:
            return primary
        assert path == "/opt/homebrew/bin:/usr/local/bin"
        return brew

    monkeypatch.setattr(camera_filter.shutil, "which", which)
    assert camera_filter.ffmpeg_path() == expected


def test_recorded_benchy_start_requires_manual_prime(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "move", {"dx": -41, "dy": -34})[0] == 200
    assert post(c, "move", {"dz": -9.8})[0] == 200
    for remaining in (0.8, 0.5):
        before = sent_params()
        assert server.printer.status()["retracted_mm"] == remaining
        code, body = post(c, "draw", {"dx": 16})
        assert code == 400 and f"+{remaining} mm" in body["error"]
        assert sent_params() == before
        assert server.printer.status()["pos"] == [49, 56, 0.2]
        assert server.printer.status()["layer"] == 0
        assert post(c, "extrude", {"de": 0.3 if remaining == 0.8 else 0.5})[0] == 200
    assert server.printer.status()["retracted_mm"] == 0
    assert post(c, "draw", {"dx": 16})[0] == 200
    assert server.printer.status()["pos"] == [65, 56, 0.2]
    assert post(c, "extrude", {"de": -0.8})[0] == 200
    assert post(c, "move", {"dz": 5})[0] == 200
    assert post(c, "draw", {"dx": 1})[0] == 400
    assert server.printer.status()["layer"] == 1
    c.close()


def test_cold_draw_does_not_change_layer_or_position(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "extrude", {"de": 0.8})[0] == 200
    server.printer.client.inject({"nozzle_temper": 100})
    before = sent_params()
    assert post(c, "draw", {"dx": 1})[0] == 400
    assert sent_params() == before
    assert server.printer.status()["pos"] == [90, 90, 10]
    assert server.printer.status()["layer"] == 0
    c.close()


def test_verification_failure_stops_before_motion(port):
    p = server.printer
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "start_trial")[0] == 200
    p.client.inject({"hms": [{"attr": 83887360, "code": 65543}]})
    with p.cond:
        assert p.cond.wait_for(lambda: p.trial == "stopping", 1)
    assert "0500-0500-0001-0007" in p.status()["trial_error"]
    assert p.status()["control_blocked"]
    assert p.pos is None
    assert sent_params() == ["M140 S75\nM104 S170\nM106 P1 S0\n", "M104 S0\nM140 S0\nM106 P1 S0\n"]
    assert json.loads(p.client.sent[-1][2])["pushing"]["command"] == "pushall"
    p.client.inject({"bed_target_temper": 0, "nozzle_target_temper": 0})
    assert p.trial == "idle"
    assert post(c, "start_trial")[0] == 400
    p.client.inject({"hms": []})
    assert post(c, "start_trial")[0] == 200
    assert not p.status()["trial_error"]


def test_missing_target_confirmation_cancels_warmup(monkeypatch):
    monkeypatch.setattr(server, "TARGET_TIMEOUT_S", 0.05)
    p = server.printer
    p.action("start_trial", {})
    p.client.inject({"bed_temper": 75, "nozzle_temper": 240, "bed_target_temper": 75})
    with p.cond:
        assert p.cond.wait_for(lambda: p.trial == "stopping", 1)
    assert "unconfirmed" in p.status()["trial_error"]
    assert p.pos is None
    assert sent_params()[-1].startswith("M104 S0")
    p.client.inject({"bed_target_temper": 0})
    assert p.trial == "stopping"
    p.client.inject({"nozzle_target_temper": 0})
    assert p.trial == "idle"


def test_manual_queue_timing_and_stale_trial(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    token = server.printer.status()["trial_token"]
    assert token
    assert post(c, "move", {"dx": 10, "trial_token": token})[1]["seconds"] == pytest.approx(0.02)
    assert post(c, "extrude", {"de": 0.8, "trial_token": token})[1]["seconds"] == pytest.approx(0.8 / 30)
    assert post(c, "draw", {"dy": 20, "trial_token": token})[1]["seconds"] == pytest.approx(1)
    post(c, "end_trial")
    server.printer.client.inject({"nozzle_target_temper": 0, "bed_target_temper": 0})
    assert server.printer.status()["trial_token"] is None
    make_ready(c)
    assert server.printer.status()["trial_token"] != token
    assert post(c, "move", {"dx": 10, "trial_token": token})[0] == 400
    assert sent_params() == []
    c.close()
