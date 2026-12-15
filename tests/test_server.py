import http.client
import json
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
    p.extruding.clear()
    p.homed = False
    p.client.sent.clear()
    p.client.inject({"nozzle_temper": 25.0, "gcode_state": "IDLE"})
    yield
    p.extruding.clear()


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


def test_index_and_filaments(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/")
    r = c.getresponse()
    body = r.read().decode()
    assert r.status == 200 and "<button" in body
    assert "gradient" not in body and "shadow" not in body and "http" not in body.split("<script>")[0]
    c.request("GET", "/filaments")
    assert json.loads(c.getresponse().read()) == {"overture_petg": "Overture PETG"}


def test_jog_requires_home(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "jog", {"axis": "X", "dir": 1, "step": 1}) == (400, {"ok": False, "error": "home first"})
    assert server.printer.client.sent == []


def test_home_then_jog_gcode(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "home")[0] == 200
    assert post(c, "jog", {"axis": "x", "dir": -1, "step": 10})[0] == 200
    assert post(c, "jog", {"axis": "Z", "dir": 1, "step": 0.1})[0] == 200
    assert sent_params() == ["G28\n", "G91\nG1 X-10 F6000\nG90\n", "G91\nG1 Z0.1 F1200\nG90\n"]


@pytest.mark.parametrize("body", [
    {"axis": "E", "dir": 1, "step": 1},
    {"axis": "X", "dir": 1, "step": 50},
    {"axis": "X", "dir": 1, "step": "abc"},
    {"axis": "X", "dir": "x", "step": 1},
    {},
])
def test_jog_rejects_bad_input(port, body):
    c = http.client.HTTPConnection("127.0.0.1", port)
    post(c, "home")
    server.printer.client.sent.clear()
    assert post(c, "jog", body)[0] == 400
    assert server.printer.client.sent == []


def test_bad_json_and_unknown(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("POST", "/action/home", body=b"{not json")
    r = c.getresponse()
    assert r.status == 400 and not json.loads(r.read())["ok"]
    assert post(c, "set_temp", {"s": 300})[0] == 400
    assert post(c, "filament", {"id": "pla"})[0] == 400
    assert server.printer.client.sent == []


def test_heat_uses_profile_only(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "heat", {"nozzle": 300, "bed": 120})[0] == 200
    assert sent_params() == ["M104 S240\nM140 S70\n"]


def test_cold_extrude_blocked(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    for a in ("extrude", "retract", "start_extrude"):
        assert post(c, a) == (400, {"ok": False, "error": "nozzle cold"})
    assert server.printer.client.sent == []


def test_hot_extrude_and_retract(port):
    server.printer.client.inject({"nozzle_temper": 240.0})
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "extrude")[0] == 200
    assert post(c, "retract")[0] == 200
    assert sent_params() == ["M83\nG1 E5 F150\n", "M83\nG1 E-5 F150\n"]


def test_continuous_extrude_stops_fast(port):
    server.printer.client.inject({"nozzle_temper": 240.0})
    c = http.client.HTTPConnection("127.0.0.1", port)
    assert post(c, "start_extrude")[0] == 200
    time.sleep(0.9)
    t0 = time.perf_counter()
    assert post(c, "stop_extrude")[0] == 200
    stop_dt = time.perf_counter() - t0
    n = len(server.printer.client.sent)
    time.sleep(0.6)
    assert len(server.printer.client.sent) == n
    params = sent_params()
    assert params[0] == "M83\n" and all(p == "G1 E1 F150\n" for p in params[1:]) and 2 <= len(params) <= 4
    assert stop_dt < 0.05


def test_continuous_extrude_stops_when_cooling(port):
    server.printer.client.inject({"nozzle_temper": 240.0})
    c = http.client.HTTPConnection("127.0.0.1", port)
    post(c, "start_extrude")
    server.printer.client.inject({"nozzle_temper": 150.0})
    time.sleep(0.5)
    assert not server.printer.extruding.is_set()


def test_busy_printing_locks_motion(port):
    server.printer.client.inject({"gcode_state": "RUNNING"})
    c = http.client.HTTPConnection("127.0.0.1", port)
    for a in ("home", "heat", "cool", "extrude"):
        assert post(c, a) == (400, {"ok": False, "error": "printing"})
    assert post(c, "pause")[0] == 200
    assert json.loads(server.printer.client.sent[0][2])["print"]["command"] == "pause"


def test_action_latency(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    post(c, "home")
    rtt, to_mqtt = [], []
    for i in range(2000):
        t0 = time.perf_counter()
        post(c, "jog", {"axis": "XYZ"[i % 3], "dir": 1 if i % 2 else -1, "step": 1})
        t1 = time.perf_counter()
        rtt.append(t1 - t0)
        to_mqtt.append(server.printer.client.sent[-1][0] - t0)
    ms = report("click -> response (keep-alive)", rtt)
    m2 = report("click -> mqtt publish", to_mqtt)
    assert pct(ms, 0.99) < 5 and pct(m2, 0.99) < 5


def test_keepalive_reuses_socket(port):
    c = http.client.HTTPConnection("127.0.0.1", port)
    post(c, "home")
    s = c.sock
    for _ in range(20):
        post(c, "stop_extrude")
    assert c.sock is s


def test_concurrent_clicks(port):
    post(http.client.HTTPConnection("127.0.0.1", port), "home")
    server.printer.client.sent.clear()
    errs = []

    def worker():
        c = http.client.HTTPConnection("127.0.0.1", port)
        for _ in range(100):
            if post(c, "jog", {"axis": "X", "dir": 1, "step": 0.1})[0] != 200:
                errs.append(1)

    ts = [threading.Thread(target=worker) for _ in range(8)]
    t0 = time.perf_counter()
    [t.start() for t in ts]
    [t.join() for t in ts]
    dt = time.perf_counter() - t0
    print(f"\n800 concurrent jogs over 8 conns: {dt*1000:.1f}ms ({800/dt:.0f}/s)")
    assert not errs and len(server.printer.client.sent) == 800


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
