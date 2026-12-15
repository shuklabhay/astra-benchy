import json
import os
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

FILAMENTS = {
    "overture_petg": {"name": "Overture PETG", "nozzle": 240, "bed": 70, "min_extrude": 220},
}

STEPS = {0.1, 1.0, 10.0}
JOG_FEED = {"X": 6000, "Y": 6000, "Z": 1200}
EXTRUDE_MM = 5.0
EXTRUDE_FEED = 150
CONT_CHUNK_MM = 1.0
CONT_MAX_S = 60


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

    def is_connected(self):
        return True

    def publish(self, topic, payload):
        self.sent.append((time.perf_counter(), topic, payload))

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
        self.homed = False
        self.filament = "overture_petg"
        self.extruding = threading.Event()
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

    def status(self):
        with self.cond:
            s = self.state
            return {
                "v": self.version,
                "connected": self.client.is_connected(),
                "nozzle": s.get("nozzle_temper"),
                "nozzle_target": s.get("nozzle_target_temper"),
                "bed": s.get("bed_temper"),
                "bed_target": s.get("bed_target_temper"),
                "state": s.get("gcode_state"),
                "homed": self.homed,
                "extruding": self.extruding.is_set(),
                "filament": FILAMENTS[self.filament]["name"],
            }

    def hot_enough(self):
        return (self.state.get("nozzle_temper") or 0) >= FILAMENTS[self.filament]["min_extrude"]

    def busy_printing(self):
        return self.state.get("gcode_state") in ("RUNNING", "PREPARE")

    def continuous(self):
        start = time.time()
        self.gcode("M83")
        period = CONT_CHUNK_MM / (EXTRUDE_FEED / 60)
        while self.extruding.is_set() and time.time() - start < CONT_MAX_S and self.hot_enough():
            self.gcode(f"G1 E{CONT_CHUNK_MM:g} F{EXTRUDE_FEED}")
            end = time.perf_counter() + period
            while self.extruding.is_set() and time.perf_counter() < end:
                time.sleep(0.01)
        self.extruding.clear()
        self.bump()

    def action(self, name, args):
        f = FILAMENTS[self.filament]
        if name in ("pause", "resume", "stop"):
            self.extruding.clear()
            self.publish({"print": {"command": name, "param": ""}})
        elif name == "stop_extrude":
            self.extruding.clear()
        elif self.busy_printing():
            raise ValueError("printing")
        elif name == "filament":
            if args.get("id") not in FILAMENTS:
                raise ValueError("unknown filament")
            self.filament = args["id"]
        elif name == "heat":
            self.gcode(f"M104 S{f['nozzle']}\nM140 S{f['bed']}")
        elif name == "cool":
            self.extruding.clear()
            self.gcode("M104 S0\nM140 S0")
        elif name == "home":
            self.gcode("G28")
            self.homed = True
        elif name == "jog":
            axis = str(args.get("axis", "")).upper()
            try:
                step = float(args.get("step", 0))
                direction = 1 if int(args.get("dir", 0)) > 0 else -1
            except (TypeError, ValueError):
                raise ValueError("bad jog")
            if axis not in JOG_FEED or step not in STEPS:
                raise ValueError("bad jog")
            if not self.homed:
                raise ValueError("home first")
            self.gcode(f"G91\nG1 {axis}{direction * step:g} F{JOG_FEED[axis]}\nG90")
        elif name in ("extrude", "retract"):
            if not self.hot_enough():
                raise ValueError("nozzle cold")
            e = EXTRUDE_MM if name == "extrude" else -EXTRUDE_MM
            self.gcode(f"M83\nG1 E{e:g} F{EXTRUDE_FEED}")
        elif name == "start_extrude":
            if not self.hot_enough():
                raise ValueError("nozzle cold")
            if not self.extruding.is_set():
                self.extruding.set()
                threading.Thread(target=self.continuous, daemon=True).start()
        else:
            raise ValueError("unknown action")
        self.bump()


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
