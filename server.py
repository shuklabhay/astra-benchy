import json
import math
import os
import re
import socket
import ssl
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "8000"))
MOCK = os.environ.get("BAMBU_MOCK") == "1"

LINE_W = 0.42
TRAVEL_F = 6000
Z_F = 1200
DEFAULT_SETTINGS = {"retract": 0.8, "hop": 0.4, "speed": 30.0}
SETTING_LIMITS = {"retract": (0.0, 5.0), "hop": (0.0, 2.0), "speed": (5.0, 60.0)}
RETRACT_F = 2400
EXTRUDE_MAX = 20.0
EXTRUDE_FEED = 150
PURGE_X = (18.0, 78.0)
PURGE_Y = 1.5
PURGE_Z = 0.3
PURGE_E = 15.0
PURGE_RETRACT = 0.8
TRIAL_TIMEOUT_S = 900
HEAT_GRACE_S = float(os.environ.get("BAMBU_HEAT_GRACE_S", "5"))
HEAT_KEEPALIVE_S = float(os.environ.get("BAMBU_HEAT_KEEPALIVE_S", "60"))
LIMITS = {"x": (0.0, 180.0), "y": (0.0, 180.0), "z": (0.1, 150.0)}
PARK = [90.0, 90.0, 10.0]
WIPE = (ROOT / "gcode" / "a1mini_wipe_nozzle.gcode").read_text().strip()
PURGE = "\n".join([
    "G90", "M83",
    f"G1 X{PURGE_X[1]:g} E{PURGE_E:g} F600",
    f"G1 E-{PURGE_RETRACT:g} F1800",
    f"G1 Z{PARK[2]:g} F{Z_F}",
    f"G1 X{PARK[0]:g} Y{PARK[1]:g} F{TRAVEL_F}",
])


def load_filaments():
    plate = os.environ.get("BAMBU_PLATE", "textured_pei")
    out = {}
    for path in sorted((ROOT / "profiles").glob("*.json")):
        d = json.loads(path.read_text())
        d["bed"] = d[f"bed_{plate}"]
        out[path.stem] = d
    return out


FILAMENTS = load_filaments()


def load_env():
    env = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if k.startswith("BAMBU_")})
    return env


ENV = load_env()
IP = ENV.get("BAMBU_PRINTER_IP", "")
SERIAL = ENV.get("BAMBU_SERIAL", "MOCK")
CODE = ENV.get("BAMBU_ACCESS_CODE", "")


def insecure_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class MockClient:
    def __init__(self):
        self.sent = []
        self.on_message = None
        self.targets = {"nozzle": 0.0, "bed": 0.0}
        self.heater = None

    def is_connected(self):
        return True

    def publish(self, topic, payload):
        self.sent.append((time.perf_counter(), topic, payload))
        if os.environ.get("BAMBU_MOCK_HEAT") == "1":
            param = json.loads(payload).get("print", {}).get("param") or ""
            for code, key in (("M104", "nozzle"), ("M140", "bed")):
                for m in re.finditer(code + r" S(\d+)", param):
                    self.targets[key] = float(m.group(1))
                    if not self.heater:
                        self.heater = threading.Thread(target=self.heat, daemon=True)
                        self.heater.start()

    def heat(self):
        temps = {"nozzle": 25.0, "bed": 25.0}
        while True:
            for k in temps:
                temps[k] += max(-8.0, min(8.0, self.targets[k] - temps[k]))
            self.inject({"nozzle_temper": temps["nozzle"], "nozzle_target_temper": self.targets["nozzle"],
                         "bed_temper": temps["bed"], "bed_target_temper": self.targets["bed"]})
            time.sleep(0.1)

    def inject(self, report):
        self.on_message(self, None, type("M", (), {"payload": json.dumps({"print": report}).encode()}))


def real_client(printer):
    import paho.mqtt.client as mqtt

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    c.username_pw_set("bblp", CODE)
    c.tls_set_context(insecure_ctx())
    c.tls_insecure_set(True)

    def on_connect(client, userdata, flags, rc, props=None):
        sock = client.socket()
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        client.subscribe(f"device/{SERIAL}/report")
        printer.publish({"pushing": {"command": "pushall", "version": 1, "push_target": 1}})

    c.on_connect = on_connect
    c.connect_async(IP, 8883, keepalive=30)
    c.loop_start()
    return c


class Printer:
    def __init__(self):
        self.state = {}
        self.cond = threading.Condition()
        self.version = 0
        self.seq = 0
        self.filament = next(iter(FILAMENTS))
        self.trial = "idle"
        self.trial_id = 0
        self.pos = None
        self.layers = []
        self.fan = 0
        self.retracted = 0.0
        self.hopped = False
        self.settings = dict(DEFAULT_SETTINGS)
        self.alock = threading.Lock()
        if MOCK:
            self.client = MockClient()
            self.state = {"nozzle_temper": 25.0, "nozzle_target_temper": 0, "bed_temper": 25.0,
                          "bed_target_temper": 0, "gcode_state": "IDLE"}
        else:
            self.client = real_client(self)
        self.client.on_message = self.on_message

    def bump(self):
        with self.cond:
            self.version += 1
            self.cond.notify_all()

    def on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        p = data.get("print")
        if isinstance(p, dict):
            with self.cond:
                self.state.update(p)
                self.version += 1
                self.cond.notify_all()

    def publish(self, payload):
        self.seq += 1
        for v in payload.values():
            if isinstance(v, dict):
                v["sequence_id"] = str(self.seq)
        self.client.publish(f"device/{SERIAL}/request", json.dumps(payload, separators=(",", ":")))

    def gcode(self, text):
        self.publish({"print": {"command": "gcode_line", "param": text + "\n"}})

    def profile(self):
        return FILAMENTS[self.filament]

    def status(self):
        with self.cond:
            s = self.state
            f = self.profile()
            return {
                "v": self.version,
                "connected": self.client.is_connected(),
                "nozzle": s.get("nozzle_temper"),
                "nozzle_target": s.get("nozzle_target_temper"),
                "bed": s.get("bed_temper"),
                "bed_target": s.get("bed_target_temper"),
                "state": s.get("gcode_state"),
                "trial": self.trial,
                "pos": [round(v, 2) for v in self.pos] if self.pos else None,
                "layer": len([z for z in self.layers if self.pos and z <= self.pos[2] + 1e-6]),
                "fan": self.fan,
                "filament": f["name"],
                "profile": {"nozzle": f["nozzle"], "bed": f["bed"]},
                "settings": self.settings,
            }

    def temps_ready(self):
        f = self.profile()
        n = self.state.get("nozzle_temper") or 0
        b = self.state.get("bed_temper") or 0
        return n >= f["nozzle"] - 5 and b >= f["bed"] - 2

    def hot_enough(self):
        return (self.state.get("nozzle_temper") or 0) >= self.profile()["nozzle_min"]

    def busy_printing(self):
        return self.state.get("gcode_state") in ("RUNNING", "PREPARE")

    def bed_ready(self):
        return (self.state.get("bed_temper") or 0) >= self.profile()["bed"] - 2

    def targets_held(self):
        f = self.profile()
        n = self.state.get("nozzle_target_temper")
        b = self.state.get("bed_target_temper")
        return (n is None or n >= f["nozzle"] - 1) and (b is None or b >= f["bed"] - 1)

    def set_trial(self, value):
        self.trial = value
        self.version += 1
        self.cond.notify_all()

    def run_trial(self, tid):
        f = self.profile()
        heat = f"M104 S{f['nozzle']}\nM140 S{f['bed']}"
        deadline = time.time() + TRIAL_TIMEOUT_S
        phase = "bed"
        last_heat = 0.0
        with self.cond:
            while self.trial_id == tid and self.trial in ("heating", "ready", "reheating"):
                now = time.time()
                if self.trial == "heating" and now > deadline:
                    self.set_trial("error")
                    return
                if phase == "bed" and self.bed_ready():
                    self.gcode(f"M104 S{f['nozzle']}")
                    last_heat = now
                    phase = "nozzle"
                elif phase == "nozzle" and self.temps_ready():
                    self.gcode(PURGE)
                    self.pos = list(PARK)
                    self.retracted = PURGE_RETRACT
                    self.hopped = False
                    phase = "held"
                    self.set_trial("ready")
                elif phase == "held" and now - last_heat > HEAT_GRACE_S and not self.targets_held():
                    self.gcode(heat)
                    last_heat = now
                    deadline = now + TRIAL_TIMEOUT_S
                    phase = "reheat"
                    self.set_trial("reheating")
                elif phase == "reheat" and now - last_heat > HEAT_GRACE_S and self.temps_ready():
                    phase = "held"
                    self.set_trial("ready")
                elif phase in ("held", "reheat") and now - last_heat > HEAT_KEEPALIVE_S:
                    self.gcode(heat)
                    last_heat = now
                self.cond.wait(0.25)

    def target(self, args):
        try:
            d = [float(args.get(k, 0) or 0) for k in ("dx", "dy", "dz")]
        except (TypeError, ValueError):
            raise ValueError("bad move")
        if any(not math.isfinite(v) or abs(v) > 180 for v in d):
            raise ValueError("bad move")
        lims = list(LIMITS.values())
        return [min(max(p + v, lo), hi) for p, v, (lo, hi) in zip(self.pos, d, lims)]

    def layer_height(self, z):
        below = [lz for lz in self.layers if lz < z - 1e-6]
        return min(max(z - (max(below) if below else 0.0), 0.04), 0.4)

    def fan_for(self, z):
        f = self.profile()
        idx = len({round(lz, 3) for lz in self.layers if lz <= z + 1e-6})
        return 0 if idx <= f["fan_off_first_layers"] else f["fan_max"]

    def move(self, args, draw):
        t = self.target(args)
        dx, dy, dz = (a - b for a, b in zip(t, self.pos))
        xy = math.hypot(dx, dy)
        if xy < 1e-4 and abs(dz) < 1e-4:
            return
        r, hop = self.settings["retract"], self.settings["hop"]
        zmax = LIMITS["z"][1]
        lines = ["G90", "M83"]
        if not draw or xy < 1e-4:
            if self.retracted < r:
                lines.append(f"G1 E-{r - self.retracted:g} F{RETRACT_F}")
                self.retracted = r
            z = min(t[2] + hop, zmax)
            feed = Z_F if xy < 1e-4 else TRAVEL_F
            lines.append(f"G1 X{t[0]:.3f} Y{t[1]:.3f} Z{z:.3f} F{feed}")
            self.hopped = hop > 0
            self.gcode("\n".join(lines))
            self.pos = t
            return
        f = self.profile()
        h = self.layer_height(t[2])
        area = math.pi * (f["diameter"] / 2) ** 2
        e = xy * LINE_W * h / area * f["flow_ratio"]
        v = min(self.settings["speed"], f["max_volumetric_speed"] / (LINE_W * h))
        if self.hopped:
            lines.append(f"G1 Z{self.pos[2]:.3f} F{Z_F}")
            self.hopped = False
        if self.retracted > 0:
            lines.append(f"G1 E{self.retracted:g} F{RETRACT_F}")
            self.retracted = 0.0
        if not any(abs(lz - t[2]) < 1e-6 for lz in self.layers):
            self.layers.append(t[2])
        fan = self.fan_for(t[2])
        if fan != self.fan:
            self.fan = fan
            lines.append(f"M106 P1 S{round(255 * fan / 100)}")
        lines.append(f"G1 X{t[0]:.3f} Y{t[1]:.3f} Z{t[2]:.3f} E{e:.5f} F{v * 60:.0f}")
        if r > 0:
            lines.append(f"G1 E-{r:g} F{RETRACT_F}")
            self.retracted = r
        if hop > 0:
            lines.append(f"G1 Z{min(t[2] + hop, zmax):.3f} F{Z_F}")
            self.hopped = True
        self.gcode("\n".join(lines))
        self.pos = t

    def set_settings(self, args):
        new = dict(self.settings)
        for k, (lo, hi) in SETTING_LIMITS.items():
            if k in args:
                try:
                    v = float(args[k])
                except (TypeError, ValueError):
                    raise ValueError(f"bad {k}")
                if not math.isfinite(v) or not lo <= v <= hi:
                    raise ValueError(f"{k} must be between {lo:g} and {hi:g}")
                new[k] = v
        self.settings = new

    def start_trial(self):
        if self.busy_printing():
            raise ValueError("printer busy")
        if self.trial in ("heating", "ready", "reheating"):
            return
        f = self.profile()
        self.trial_id += 1
        self.layers = []
        self.fan = 0
        self.hopped = False
        self.gcode(f"M140 S{f['bed']}\nM104 S170\nM106 P1 S0\nG28")
        self.gcode(WIPE)
        self.gcode(
            f"M104 S140\nG28\nG29.2 S1\nG90\nM83\nG1 Z5 F{Z_F}\n"
            f"G1 X{PURGE_X[0]:g} Y{PURGE_Y:g} F{TRAVEL_F}\nG1 Z{PURGE_Z:g} F{Z_F}"
        )
        self.pos = [PURGE_X[0], PURGE_Y, PURGE_Z]
        self.trial = "heating"
        threading.Thread(target=self.run_trial, args=(self.trial_id,), daemon=True).start()

    def end_trial(self):
        self.trial_id += 1
        lines = ["M104 S0", "M140 S0", "M106 P1 S0"]
        if self.pos:
            z = min(self.pos[2] + 10, LIMITS["z"][1])
            lines += ["G90", f"G1 Z{z:.3f} F{Z_F}", f"G1 Y{LIMITS['y'][1] - 10:g} F{TRAVEL_F}"]
            self.pos = [self.pos[0], LIMITS["y"][1] - 10, z]
        self.gcode("\n".join(lines))
        self.fan = 0
        self.trial = "idle"

    def action(self, name, args):
        with self.alock:
            self.dispatch(name, args)
        self.bump()

    def extrude(self, args):
        try:
            de = float(args.get("de", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError("bad extrude")
        if not math.isfinite(de) or abs(de) > EXTRUDE_MAX:
            raise ValueError(f"extrude must be between -{EXTRUDE_MAX:g} and {EXTRUDE_MAX:g} mm")
        if de == 0:
            return
        if not self.hot_enough():
            raise ValueError("nozzle cold")
        self.retracted = max(0.0, self.retracted - de)
        self.gcode(f"M83\nG1 E{de:g} F{EXTRUDE_FEED}")

    def dispatch(self, name, args):
        if name == "end_trial":
            self.end_trial()
        elif name == "start_trial":
            self.start_trial()
        elif name == "settings":
            self.set_settings(args)
        elif name == "filament":
            if self.trial != "idle":
                raise ValueError("end trial first")
            if args.get("id") not in FILAMENTS:
                raise ValueError("unknown filament")
            self.filament = args["id"]
        elif name not in ("move", "draw", "extrude"):
            raise ValueError("unknown action")
        elif self.trial != "ready":
            raise ValueError("start trial first" if self.trial == "idle" else f"trial {self.trial}")
        elif name == "extrude":
            self.extrude(args)
        else:
            self.move(args, name == "draw")


class Camera:
    def __init__(self):
        self.frame = None
        self.fid = 0
        self.pushed_at = 0.0
        self.cond = threading.Condition()
        target = self.run_mock if MOCK else self.run
        threading.Thread(target=target, daemon=True).start()

    def push(self, jpg):
        with self.cond:
            self.frame = jpg
            self.fid += 1
            self.pushed_at = time.perf_counter()
            self.cond.notify_all()

    def run_mock(self):
        path = Path(os.environ.get("BAMBU_MOCK_JPEG", ROOT / "tmp_skydive-benchy" / "frame.jpg"))
        if not path.exists():
            return
        jpg = path.read_bytes()
        while True:
            self.push(jpg)
            time.sleep(float(os.environ.get("BAMBU_MOCK_FRAME_S", "1")))

    def read_exact(self, sock, n):
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            k = sock.recv_into(view[got:])
            if not k:
                raise ConnectionError
            got += k
        return bytes(buf)

    def run(self):
        auth = struct.pack("<IIII", 0x40, 0x3000, 0, 0) + b"bblp".ljust(32, b"\0") + CODE.encode().ljust(32, b"\0")
        while True:
            try:
                raw = socket.create_connection((IP, 6000), timeout=10)
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with insecure_ctx().wrap_socket(raw, server_hostname=IP) as s:
                    s.sendall(auth)
                    while True:
                        size = struct.unpack("<I", self.read_exact(s, 16)[:4])[0]
                        jpg = self.read_exact(s, size)
                        if jpg[:2] == b"\xff\xd8":
                            self.push(jpg)
            except (OSError, ConnectionError, struct.error):
                time.sleep(1)


printer = Printer()
camera = Camera()
INDEX = (ROOT / "static" / "index.html").read_bytes()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def log_message(self, *a):
        pass

    def send_body(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_body(code, "application/json", json.dumps(obj, separators=(",", ":")).encode())

    def open_stream(self, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self.send_body(200, "text/html; charset=utf-8", INDEX)
        elif self.path == "/status":
            self.send_json(200, printer.status())
        elif self.path == "/filaments":
            self.send_json(200, {k: v["name"] for k, v in FILAMENTS.items()})
        elif self.path == "/events":
            self.events()
        elif self.path == "/printer.mjpg":
            self.stream()
        elif self.path.startswith("/frame"):
            self.one_frame()
        else:
            self.send_json(404, {"ok": False})

    def events(self):
        self.open_stream("text/event-stream")
        seen = -1
        try:
            while True:
                with printer.cond:
                    printer.cond.wait_for(lambda: printer.version != seen, timeout=15)
                s = printer.status()
                if s["v"] == seen:
                    self.wfile.write(b": k\n\n")
                else:
                    seen = s["v"]
                    self.wfile.write(b"data: " + json.dumps(s, separators=(",", ":")).encode() + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def one_frame(self):
        try:
            after = int(self.path.partition("after=")[2] or 0)
        except ValueError:
            after = 0
        with camera.cond:
            camera.cond.wait_for(lambda: camera.fid != after and camera.frame is not None, timeout=5)
            frame, fid = camera.frame, camera.fid
        if frame is None or fid == after:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(frame)))
        self.send_header("X-Frame", str(fid))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(frame)

    def stream(self):
        self.open_stream("multipart/x-mixed-replace; boundary=f")
        last = 0
        try:
            while True:
                with camera.cond:
                    camera.cond.wait_for(lambda: camera.fid != last, timeout=15)
                    frame, fid = camera.frame, camera.fid
                if frame is None or fid == last:
                    continue
                last = fid
                self.wfile.write(b"--f\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame) + frame + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not self.path.startswith("/action/"):
            self.send_json(404, {"ok": False})
            return
        try:
            args = json.loads(raw) if raw else {}
            if not isinstance(args, dict):
                raise ValueError("bad body")
            printer.action(self.path[8:], args)
            self.send_json(200, {"ok": True})
        except ValueError as e:
            self.send_json(400, {"ok": False, "error": str(e)})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


if __name__ == "__main__":
    print(f"http://{HOST}:{PORT}{' (mock)' if MOCK else ''}", flush=True)
    Server((HOST, PORT), Handler).serve_forever()
