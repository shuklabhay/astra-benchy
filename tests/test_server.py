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
    p.end_trial()
    p.pos = None
    p.settings = {"retract": 0.0, "hop": 0.0, "speed": 30.0}
    p.hopped = False
    p.client.sent.clear()
    p.client.inject({"nozzle_temper": 25.0, "bed_temper": 25.0, "gcode_state": "IDLE",
                     "nozzle_target_temper": 245, "bed_target_temper": 75})
    yield
    p.end_trial()


def post(conn, name, body=None):
    conn.request("POST", f"/action/{name}", body=json.dumps(body or {}), headers={"Content-Type": "application/json"})
    r = conn.getresponse()
    return r.status, json.loads(r.read())


def sent_params():
    return [json.loads(p)["print"].get("param") for _, _, p in server.printer.client.sent]


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


def report(name, xs):
    ms = [x * 1000 for x in xs]
    print(f"\n{name}: n={len(ms)} p50={statistics.median(ms):.3f}ms p99={pct(ms, 0.99):.3f}ms max={max(ms):.3f}ms")
    return ms


def make_ready(c):
    assert post(c, "start_trial")[0] == 200
    server.printer.client.inject({"bed_temper": 75.0})
    time.sleep(0.02)
    server.printer.client.inject({"nozzle_temper": 245.0})
    for _ in range(100):
        if server.printer.trial == "ready":
            break
        time.sleep(0.01)
    assert server.printer.trial == "ready"
    server.printer.retracted = 0.0
    server.printer.client.sent.clear()


def test_index_and_filaments(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/")
    r = c.getresponse()
    body = r.read().decode()
    assert r.status == 200 and "<button" in body
    assert "gradient" not in body and "shadow" not in body and "border" not in body and "<hr" not in body
    assert 'type="range"' not in body and 'type="number"' not in body
    c.request("GET", "/filaments")
    assert json.loads(c.getresponse().read()) == {"overture_petg": "Overture PETG"}


def test_profile_matches_bambu_preset():
    f = server.FILAMENTS["overture_petg"]
    assert (f["nozzle"], f["bed"], f["flow_ratio"], f["max_volumetric_speed"]) == (245, 75, 0.95, 9)


def test_controls_locked_until_trial_ready(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    for a in ("move", "draw", "extrude"):
        assert post(c, a, {"dx": 1, "de": 1}) == (400, {"ok": False, "error": "start trial first"})
    assert server.printer.client.sent == []


def test_start_trial_wipes_heats_bed_then_nozzle_purges_then_unlocks(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "start_trial")[0] == 200
    params = sent_params()
    assert params[0] == "M140 S75\nM104 S170\nM106 P1 S0\nG28\n"
    assert params[1] == server.WIPE + "\n"
    assert params[2] == "M104 S140\nG28\nG29.2 S1\nG90\nM83\nG1 Z5 F1200\nG1 X18 Y1.5 F6000\nG1 Z0.3 F1200\n"
    assert not any(" E" in l and "E-" not in l for p in params for l in p.splitlines())
    assert server.printer.trial == "heating"
    assert post(c, "move", {"dx": 1}) == (400, {"ok": False, "error": "trial heating"})
    server.printer.client.inject({"bed_temper": 70.0})
    time.sleep(0.05)
    assert len(server.printer.client.sent) == 3
    server.printer.client.inject({"bed_temper": 74.0})
    time.sleep(0.05)
    assert sent_params()[3] == "M104 S245\n"
    server.printer.client.inject({"nozzle_temper": 237.0})
    time.sleep(0.05)
    assert server.printer.trial == "heating" and len(server.printer.client.sent) == 4
    t0 = time.perf_counter()
    server.printer.client.inject({"nozzle_temper": 241.0})
    while server.printer.trial != "ready":
        time.sleep(0.0005)
    print(f"\nheated -> unlocked: {(time.perf_counter() - t0) * 1000:.3f}ms")
    assert time.perf_counter() - t0 < 0.05
    assert sent_params()[4] == server.PURGE + "\n"
    assert server.printer.pos == [90.0, 90.0, 10.0] and server.printer.retracted == 0.8
    assert post(c, "start_trial")[0] == 200
    assert len(server.printer.client.sent) == 5


def test_heater_drop_locks_reheats_and_unlocks(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    server.printer.client.inject({"nozzle_target_temper": 245, "bed_target_temper": 75})
    time.sleep(0.1)
    server.printer.client.sent.clear()
    server.printer.client.inject({"nozzle_target_temper": 38, "nozzle_temper": 230.0})
    time.sleep(0.1)
    assert server.printer.trial == "reheating"
    assert sent_params()[0] == "M104 S245\nM140 S75\n"
    assert post(c, "draw", {"dx": 1}) == (400, {"ok": False, "error": "trial reheating"})
    server.printer.client.inject({"nozzle_target_temper": 245, "nozzle_temper": 244.0})
    time.sleep(0.15)
    assert server.printer.trial == "ready"
    assert post(c, "move", {"dx": 1})[0] == 200


def test_heat_keepalive_while_ready(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    server.printer.client.inject({"nozzle_target_temper": 245, "bed_target_temper": 75})
    time.sleep(0.7)
    assert sent_params().count("M104 S245\nM140 S75\n") >= 1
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
    assert sent_params() == ["M104 S0\nM140 S0\nM106 P1 S0\nG90\nG1 Z20.000 F1200\nG1 Y170 F6000\n"]
    assert server.printer.trial == "idle"


def test_move_combines_axes_and_tracks_position(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "move", {"dx": 10, "dy": -5.5, "dz": -9.8})[0] == 200
    assert post(c, "move", {"dz": 1})[0] == 200
    assert sent_params() == ["G90\nM83\nG1 X100.000 Y84.500 Z0.200 F6000\n", "G90\nM83\nG1 X100.000 Y84.500 Z1.200 F1200\n"]
    assert server.printer.status()["pos"] == [100.0, 84.5, 1.2]


def test_draw_retracts_and_hops_at_end_then_restores(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    assert post(c, "settings", {"retract": 0.8, "hop": 0.4, "speed": 25})[0] == 200
    post(c, "move", {"dz": -9.8})
    post(c, "draw", {"dx": 10})
    post(c, "draw", {"dy": 10})
    post(c, "move", {"dx": 20})
    post(c, "draw", {"dx": 5})
    move1, draw1, draw2, travel, draw3 = [p.splitlines() for p in sent_params()]
    e = 10 * 0.42 * 0.2 / (math.pi * 0.875 ** 2) * 0.95
    assert move1 == ["G90", "M83", "G1 E-0.8 F2400", "G1 X90.000 Y90.000 Z0.600 F1200"]
    assert draw1 == ["G90", "M83", "G1 Z0.200 F1200", "G1 E0.8 F2400",
                     f"G1 X100.000 Y90.000 Z0.200 E{e:.5f} F1500", "G1 E-0.8 F2400", "G1 Z0.600 F1200"]
    assert draw2[2:4] == ["G1 Z0.200 F1200", "G1 E0.8 F2400"] and draw2[-2:] == ["G1 E-0.8 F2400", "G1 Z0.600 F1200"]
    assert travel == ["G90", "M83", "G1 X120.000 Y100.000 Z0.600 F6000"]
    assert draw3[2:4] == ["G1 Z0.200 F1200", "G1 E0.8 F2400"]
    assert server.printer.status()["pos"] == [125.0, 100.0, 0.2]
    assert server.printer.status()["settings"] == {"retract": 0.8, "hop": 0.4, "speed": 25.0}


def test_settings_validated(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    for bad in ({"retract": 9}, {"hop": -1}, {"speed": 0}, {"speed": "fast"}, {"hop": float("nan")}):
        assert post(c, "settings", bad)[0] == 400
    assert server.printer.settings == {"retract": 0.0, "hop": 0.0, "speed": 30.0}
    assert server.printer.client.sent == []


def test_move_clamped_to_bed(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    post(c, "move", {"dx": 150, "dy": -150, "dz": -50})
    assert server.printer.pos == [180.0, 0.0, 0.1]


def test_draw_extrudes_for_line_length(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    post(c, "move", {"dz": -9.8})
    server.printer.client.sent.clear()
    assert post(c, "draw", {"dx": 20})[0] == 200
    e = 20 * 0.42 * 0.2 / (math.pi * 0.875 ** 2) * 0.95
    assert sent_params() == [f"G90\nM83\nG1 X110.000 Y90.000 Z0.200 E{e:.5f} F1800\n"]


def test_draw_layer_height_and_fan(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    post(c, "move", {"dz": -9.8})
    fans = []
    for layer in range(5):
        server.printer.client.sent.clear()
        post(c, "draw", {"dx": 10 if layer % 2 == 0 else -10})
        fans.append(server.printer.fan)
        p = [l for l in sent_params()[0].splitlines() if l.startswith("G1 X")][0]
        e = float(p.split(" E")[1].split()[0])
        assert abs(e - 10 * 0.42 * 0.2 / (math.pi * 0.875 ** 2) * 0.95) < 1e-4
        post(c, "move", {"dz": 0.2})
    assert fans == [0, 0, 0, 40, 40]
    assert server.printer.status()["layer"] == 5


def test_draw_speed_capped_by_volumetric(port, monkeypatch):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    server.printer.settings["speed"] = 60.0
    post(c, "move", {"dz": -9.6})
    server.printer.client.sent.clear()
    post(c, "draw", {"dx": 10})
    assert sent_params()[0].endswith("F3214\n")
    server.printer.settings["speed"] = 60.0
    post(c, "move", {"dz": -0.2})
    server.printer.client.sent.clear()
    post(c, "draw", {"dx": 5})
    assert sent_params()[0].endswith("F3600\n")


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
    assert sent_params() == ["M83\nG1 E3.5 F150\n", "M83\nG1 E-0.8 F150\n"]
    for bad in (25, -25, "x", float("inf")):
        assert post(c, "extrude", {"de": bad})[0] == 400
    assert len(server.printer.client.sent) == 2


def test_first_draw_after_wipe_unretracts(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    server.printer.retracted = 1.0
    post(c, "move", {"dz": -9.8})
    post(c, "draw", {"dx": 5})
    post(c, "draw", {"dx": 5})
    p = sent_params()
    assert "G1 E1 F2400" in p[1].splitlines() and not any(l.startswith("G1 E1 ") for l in p[2].splitlines())


def test_removed_actions_rejected(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    make_ready(c)
    for a in ("start_extrude", "stop_extrude", "retract", "home", "jog"):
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
