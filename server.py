import fcntl
import html
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import ssl
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

from paho.mqtt.client import MQTT_ERR_NO_CONN

from camera_filter import preview
from recording import Recorder
from motion import MotionQueue

ROOT = Path(__file__).parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "8000"))
MOCK = os.environ.get("BAMBU_MOCK") == "1"
DEBUG_CONTINUE = os.environ.get("BAMBU_DEBUG_CONTINUE") == "1"

LINE_W = 0.42
FIRST_LINE_W = 0.5
TRAVEL_F = 30000
Z_F = 3000
DRAW_V = 20.0
EXTRUDE_MAX = 20.0
EXTRUDE_FEED = 150
FAST_E_MAX = 2.0
FAST_E_F = 1800
START_RETRACT = 0.8
END_WIPE_MM = 1.0
PURGE_X = (18.0, 78.0)
PURGE_Y = 1.5
PURGE_Z = 0.3
PURGE_E = 15.0
TRIAL_TIMEOUT_S = 900
TARGET_TIMEOUT_S = 12
ACK_GRACE_S = 2
CONTROL_ERROR = "HMS 0500-0500-0001-0007 · MQTT command verification failed. Check LAN Only and Developer Mode on the printer."
HEAT_GRACE_S = float(os.environ.get("BAMBU_HEAT_GRACE_S", "5"))
HEAT_KEEPALIVE_S = float(os.environ.get("BAMBU_HEAT_KEEPALIVE_S", "60"))
LIMITS = {"x": (0.0, 180.0), "y": (0.0, 180.0), "z": (0.1, 150.0)}
PARK = [90.0, 90.0, 10.0]
WIPE = (ROOT / "gcode" / "a1mini_wipe_nozzle.gcode").read_text().strip()
PURGE = "\n".join([
    "G90", "M83",
    f"G1 X{PURGE_X[1]:g} E{PURGE_E:g} F600",
    f"G1 Y{PURGE_Y + 4:g} Z0 F20000",
    f"G1 E-{START_RETRACT:g} F{FAST_E_F}",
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


def real_client(printer, observer=False):
    import paho.mqtt.client as mqtt

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    mqtt_log = logging.getLogger("printer.mqtt")
    mqtt_log.setLevel(logging.WARNING)
    c.enable_logger(mqtt_log)
    c.username_pw_set("bblp", CODE)
    c.tls_set_context(insecure_ctx())
    c.tls_insecure_set(True)
    role = "observer" if observer else "controller"

    def on_log(client, userdata, level, message):
        if message.startswith("Received malformed packet:"):
            logging.warning("MQTT %s: %.200s", role, message)

    def on_connect(client, userdata, flags, rc, props=None):
        logging.info("MQTT %s connect: %s", role, rc)
        if rc.is_failure:
            return
        sock = client.socket()
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        client.subscribe(f"device/{SERIAL}/report")
        if not observer:
            with printer.cond:
                printer.request_status()

    def on_disconnect(client, userdata, flags, rc, props=None):
        if observer:
            logging.warning("MQTT observer disconnected: %s", rc)
            return
        age = time.monotonic() - printer.last_report if printer.last_report is not None else None
        logging.warning("MQTT disconnected: %s (broker disconnect=%s, sequence=%s, motion=%s, ack=%s, last report age=%s s)",
                        rc, flags.is_disconnect_packet_from_server, printer.seq, printer.motion_seq,
                        printer.motion_ack, age)
        with printer.cond:
            printer.connection_lost()
            printer.bump()

    c.on_log = on_log
    c.on_connect = on_connect
    c.on_disconnect = on_disconnect
    c.on_message = printer.on_observation if observer else printer.on_message
    return c


class Printer:
    def __init__(self):
        self.state = {}
        self.cond = threading.Condition()
        self.version = 0
        self.seq = 0
        self.motion_seq = None
        self.last_report = None
        self.motion_ack = False
        self.ack_deadline = None
        self.observer = None
        self.observer_seen = False
        self.reconnect_until = None
        self.fresh_status = False
        self.filament = next(iter(FILAMENTS))
        self.trial = "idle"
        self.progress = ""
        self.trial_error = ""
        self.trial_id = 0
        self.trial_token = None
        self.pos = None
        self.retracted = START_RETRACT
        self.wipe_point = None
        self.layers = []
        self.layer_offset = 0
        self.restore = None
        self.fan = 0
        self.alock = threading.Lock()
        self.queue = MotionQueue(self, PARK)
        self.shutdown_reports = set()
        if MOCK:
            self.client = MockClient()
            self.client.on_message = self.on_message
            self.state = {"nozzle_temper": 25.0, "nozzle_target_temper": 0, "bed_temper": 25.0,
                          "bed_target_temper": 0, "gcode_state": "IDLE"}
        else:
            self.client = real_client(self)
            self.observer = real_client(self, observer=True)
            for client in (self.client, self.observer):
                client.connect_async(IP, 8883, keepalive=30)
                client.loop_start()

    def request_status(self):
        self.publish({"pushing": {"command": "pushall", "version": 1, "push_target": 1}})

    def connection_lost(self):
        self.fresh_status = False
        if self.restore:
            self.unconfirmed_motion()
            return
        if self.trial != "ready" or self.trial_error:
            if self.queue.running:
                self.queue.abort("Disconnected · verify printer")
            return
        now = time.monotonic()
        if not self.motion_ack and self.ack_deadline is None:
            if not self.motion_seq or not self.observer or not self.observer.is_connected():
                self.unconfirmed_motion()
                return
            self.ack_deadline = now + ACK_GRACE_S
        if self.reconnect_until is None:
            self.reconnect_until = now + 60
        self.queue.paused = True
        self.progress = ("Connection interrupted · waiting for fresh printer status" if self.motion_ack
                         else "Connection interrupted · checking movement acknowledgement")
        self.bump()

    def unconfirmed_motion(self):
        self.ack_deadline = None
        self.trial_error = "Disconnected with motion unconfirmed · verify printer"
        self.queue.abort(self.trial_error)

    def recovery_ready(self):
        return (self.reconnect_until is not None and time.monotonic() < self.reconnect_until
                and self.client.is_connected() and self.motion_ack and not self.trial_error
                and self.fresh_status and self.state.get("gcode_state") == "IDLE"
                and self.temps_ready() and self.targets_held() and not self.control_blocked()
                and not self.state.get("print_error"))

    def control_blocked(self):
        return any(isinstance(h, dict) and h.get("attr") == 0x05000500 and h.get("code") == 0x00010007
                   for h in self.state.get("hms") or [])

    def bump(self):
        with self.cond:
            self.version += 1
            self.cond.notify_all()

    def on_observation(self, client, userdata, msg):
        self.on_message(client, userdata, msg, observer=True)

    def on_message(self, client, userdata, msg, observer=False):
        if getattr(msg, "retain", False):
            return
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        p = data.get("print") if isinstance(data, dict) else None
        if isinstance(p, dict):
            if observer and not self.observer_seen:
                self.observer_seen = True
                logging.info("MQTT observer receiving printer reports")
            if observer and p.get("command") != "gcode_line":
                return
            with self.cond:
                now = time.monotonic()
                if not observer:
                    if "gcode_state" in p and "gcode_state" not in self.state:
                        fields = sorted(k for k in p if "pos" in k or "axis" in k or k in ("x", "y", "z", "xyz"))
                        logging.info("Printer position field candidates: %s", ", ".join(fields) or "none")
                    self.last_report = now
                current = self.queue.current
                if self.motion_seq and p.get("command") == "gcode_line" and str(p.get("sequence_id")) == str(self.motion_seq):
                    result = str(p.get("result", "")).lower()
                    if self.ack_deadline is not None and now >= self.ack_deadline:
                        self.unconfirmed_motion()
                    elif result == "success" and not self.trial_error:
                        if self.ack_deadline is not None:
                            logging.info("Recovered motion acknowledgement: sequence=%s, observer=%s", self.motion_seq, observer)
                            self.ack_deadline = None
                            self.progress = "Connection interrupted · waiting for fresh printer status"
                            if self.fresh_status:
                                self.fresh_status = False
                                self.request_status()
                        self.motion_ack = True
                        if current and current["seq"] == self.motion_seq:
                            current["acknowledged"] = True
                    elif result in ("fail", "failed", "error"):
                        self.trial_error = "Printer rejected movement · verify position"
                        self.queue.abort(self.trial_error)
                elif observer:
                    return
                if not observer:
                    self.state.update(p)
                if self.reconnect_until is not None:
                    if not observer and {"gcode_state", "nozzle_temper", "bed_temper", "nozzle_target_temper", "bed_target_temper"} <= p.keys():
                        self.fresh_status = True
                    if self.fresh_status and self.motion_ack and not self.trial_error:
                        if self.recovery_ready():
                            self.progress = "Reconnected · verify position and print before Resume within 60 s"
                        else:
                            self.trial_error = "Printer state changed during disconnect · verify printer"
                if self.control_blocked() and self.trial in ("heating", "ready", "reheating"):
                    self.trial_error = CONTROL_ERROR
                if not observer and self.trial == "stopping":
                    self.shutdown_reports.update({"nozzle_target_temper", "bed_target_temper"}.intersection(p))
                    if len(self.shutdown_reports) == 2 and self.targets_off():
                        self.trial = "idle"
                        self.progress = ""
                if self.trial == "idle" and self.trial_error == CONTROL_ERROR and not self.control_blocked():
                    self.trial_error = ""
                self.version += 1
                self.cond.notify_all()

    def publish(self, payload):
        self.seq += 1
        for v in payload.values():
            if isinstance(v, dict):
                v["sequence_id"] = str(self.seq)
        return self.client.publish(f"device/{SERIAL}/request", json.dumps(payload, separators=(",", ":")))

    def motion_command(self, text):
        info = self.gcode(text)
        if info is not None and info.rc:
            reason = getattr(info.rc, "name", str(info.rc))
            logging.error("Motion publish failed: %s (rc=%d, sequence=%s, last commanded=%s)",
                          reason, info.rc, self.seq, self.pos)
            if info.rc == MQTT_ERR_NO_CONN and self.motion_ack:
                self.connection_lost()
                raise ConnectionError(reason)
            self.trial_error = f"Dispatch failed · {reason} · verify printer"
            raise ValueError(self.trial_error)
        self.motion_seq = self.seq
        self.motion_ack = False

    def gcode(self, text):
        return self.publish({"print": {"command": "gcode_line", "param": text + "\n"}})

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
                "trial_token": self.trial_token,
                "recovering": self.reconnect_until is not None,
                "can_resume": self.reconnect_until is not None and self.recovery_ready(),
                "progress": self.progress,
                "control_blocked": self.control_blocked(),
                "trial_error": CONTROL_ERROR if self.control_blocked() else self.trial_error,
                "heaters_active": self.heaters_active(),
                "busy": self.busy_printing(),
                "filament_id": self.filament,
                "recording": recorder.status(),
                "queue": self.queue.status(),
                "pos": [round(v, 2) for v in self.pos] if self.pos else None,
                "layer": self.layer_offset + len([z for z in self.layers if self.pos and z <= self.pos[2] + 1e-6]),
                "debug_continue": DEBUG_CONTINUE,
                "restore_step": self.restore["step"] if self.restore else None,
                "fan": self.fan,
                "retracted_mm": self.retracted if self.trial in ("ready", "reheating") else None,
                "filament": f["name"],
                "profile": {"nozzle": f["nozzle"], "bed": f["bed"]},
            }

    def temps_ready(self):
        f = self.profile()
        n = self.state.get("nozzle_temper") or 0
        b = self.state.get("bed_temper") or 0
        return n >= f["nozzle"] - 5 and b >= f["bed"] - 2

    def hot_enough(self):
        return (self.state.get("nozzle_temper") or 0) >= self.profile()["nozzle_min"]

    def heaters_active(self):
        return any((self.state.get(k) or 0) > 0 for k in ("bed_target_temper", "nozzle_target_temper"))

    def targets_off(self):
        return all(self.state.get(k) == 0 for k in ("bed_target_temper", "nozzle_target_temper"))

    def busy_printing(self):
        return self.state.get("gcode_state") not in ("IDLE", "FINISH", "FAILED")

    def bed_ready(self):
        return (self.state.get("bed_temper") or 0) >= self.profile()["bed"] - 2

    def targets_held(self):
        f = self.profile()
        n = self.state.get("nozzle_target_temper")
        b = self.state.get("bed_target_temper")
        return n == f["nozzle"] and b == f["bed"]

    def set_trial(self, value, progress=""):
        self.trial = value
        self.progress = progress
        self.version += 1
        self.cond.notify_all()

    def run_trial(self, tid, continuing=False):
        f = self.profile()
        heat = f"M104 S{f['nozzle']}\nM140 S{f['bed']}"
        started = time.monotonic()
        deadline = started + TRIAL_TIMEOUT_S
        phase = "restore" if continuing else "confirm"
        requested = False
        last_heat = 0.0
        with self.cond:
            while self.trial_id == tid and self.trial in ("heating", "ready", "reheating"):
                now = time.monotonic()
                if self.ack_deadline is not None and now >= self.ack_deadline:
                    self.unconfirmed_motion()
                if self.reconnect_until is not None and not self.trial_error:
                    if now < self.reconnect_until:
                        self.cond.wait(.25)
                        continue
                    self.trial_error = "Reconnect timed out · verify printer"
                    self.queue.abort(self.trial_error)
                if phase == "confirm" and now - started >= TARGET_TIMEOUT_S and not self.trial_error:
                    self.trial_error = "Heater targets unconfirmed. Check the printer display and LAN controls."
                if self.trial in ("heating", "reheating") and now > deadline and not self.trial_error:
                    self.trial_error = "Heating timed out. Check the printer display."
                if self.busy_printing() or not self.client.is_connected():
                    self.cond.wait(0.5)
                    continue
                if self.trial_error:
                    self.end_trial()
                    return
                if phase == "restore":
                    if self.state.get("bed_target_temper") == f["bed"] and self.bed_ready():
                        self.gcode(heat)
                        phase = "release"
                        self.set_trial("heating", "Heating nozzle in place")
                    elif now - started > TARGET_TIMEOUT_S and self.state.get("bed_target_temper") != f["bed"]:
                        self.trial_error = "Bed target unconfirmed"
                elif phase == "release":
                    if self.targets_held() and self.temps_ready():
                        self.restore["step"] = "lift"
                        self.set_trial("heating", "Ready for vertical lift only")
                        phase = "verify"
                        deadline = now + 90
                elif phase == "verify":
                    if not self.targets_held() or not self.temps_ready():
                        self.trial_error = "Lost recovery temperature"
                    elif not self.restore:
                        phase = "held"
                        last_heat = now
                        self.set_trial("ready")
                    elif self.restore["step"] in ("lifting", "aligning"):
                        elapsed = now - self.restore["sent"]
                        if elapsed > 10 and not self.motion_ack:
                            self.unconfirmed_motion()
                        elif self.motion_ack and elapsed > 4:
                            if self.restore["step"] == "lifting":
                                self.restore["step"] = "align"
                                self.set_trial("heating", "Check both cameras for clearance and bed adhesion")
                            else:
                                self.restore["step"] = "confirm"
                                self.set_trial("heating", "Verify XY alignment above the bed")
                elif phase == "confirm":
                    if self.state.get("bed_target_temper") == f["bed"] and self.state.get("nozzle_target_temper") == 170:
                        self.prepare_trial()
                        phase = "bed"
                        self.set_trial("heating", "Homing and wiping · waiting for bed temperature")
                        continue
                    if not requested and now - started >= 2:
                        self.request_status()
                        requested = True
                elif phase == "bed" and self.bed_ready():
                    self.gcode(f"M104 S{f['nozzle']}")
                    last_heat = now
                    phase = "nozzle"
                    self.set_trial("heating", "Waiting for nozzle temperature")
                elif phase == "nozzle" and self.temps_ready() and self.targets_held():
                    self.gcode(PURGE)
                    self.pos = list(PARK)
                    phase = "held"
                    self.set_trial("ready")
                elif phase == "held" and now - last_heat > HEAT_GRACE_S and not self.targets_held():
                    self.gcode(heat)
                    last_heat = now
                    deadline = now + TRIAL_TIMEOUT_S
                    phase = "reheat"
                    self.set_trial("reheating")
                elif phase == "reheat" and now - last_heat > HEAT_GRACE_S and self.temps_ready() and self.targets_held():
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
        idx = self.layer_offset + len({round(lz, 3) for lz in self.layers if lz <= z + 1e-6})
        return 0 if idx <= f["fan_off_first_layers"] else f["fan_max"]

    def move(self, args, draw):
        t = self.target(args)
        dx, dy, dz = (a - b for a, b in zip(t, self.pos))
        xy = math.hypot(dx, dy)
        if xy < 1e-4 and abs(dz) < 1e-4:
            return
        coords = f"X{t[0]:.3f} Y{t[1]:.3f} Z{t[2]:.3f}"
        if not draw or xy < 1e-4:
            feed = Z_F if xy < 1e-4 else TRAVEL_F
            self.motion_command(f"G90\nG1 {coords} F{feed}")
            self.wipe_point = None
            self.pos = t
            return math.hypot(xy, dz) * 60 / feed
        if self.retracted > 0:
            raise ValueError(f"Extrude +{self.retracted:g} mm before drawing")
        if not self.hot_enough():
            raise ValueError("nozzle cold")
        f = self.profile()
        h = self.layer_height(t[2])
        area = math.pi * (f["diameter"] / 2) ** 2
        first = not self.layers or abs(t[2] - min(self.layers)) < 1e-6 or t[2] < min(self.layers)
        w = FIRST_LINE_W if first else LINE_W
        e = xy * w * h / area * f["flow_ratio"]
        v = min(DRAW_V, f["max_volumetric_speed"] / (w * h))
        lines = ["G90", "M83"]
        new_layer = not any(abs(lz - t[2]) < 1e-6 for lz in self.layers)
        if new_layer:
            self.layers.append(t[2])
        fan = self.fan_for(t[2])
        if fan != self.fan:
            lines.append(f"M106 P1 S{round(255 * fan / 100)}")
        lines.append(f"G1 {coords} E{e:.5f} F{v * 60:.0f}")
        try:
            self.motion_command("\n".join(lines))
        except (ValueError, OSError):
            if new_layer:
                self.layers.pop()
            raise
        self.fan = fan
        self.wipe_point = None
        if abs(t[2] - self.pos[2]) < 1e-6:
            fraction = min(1.0, END_WIPE_MM / xy)
            self.wipe_point = (t[0] - dx * fraction, t[1] - dy * fraction)
        self.pos = t
        return math.hypot(xy, dz) / v

    def continue_trial(self, args):
        if (not DEBUG_CONTINUE or self.trial != "idle" or not self.targets_off()
                or self.state.get("gcode_state") != "IDLE" or self.state.get("print_error")
                or self.control_blocked() or self.last_report is None or time.monotonic() - self.last_report > 5):
            raise ValueError("Need fresh idle printer status with heaters off")
        try:
            x, y, z, previous, lift, layer = map(float, str(args.get("checkpoint")).split())
        except ValueError:
            raise ValueError("Enter X Y Z previous-Z lift-Z layer")
        if not (0 <= x <= 180 and 0 <= y <= 180 and 0.1 <= previous < z
                and 0.0399 <= z - previous <= 0.4001 and z + 5 <= lift <= min(z + 25, 150)
                and layer.is_integer() and 2 <= layer <= 3750):
            raise ValueError("Check bounds, layer height and 5–25 mm clearance")
        self.queue.reset()
        self.trial_id += 1
        self.trial_token = secrets.token_hex(16)
        self.trial_error = ""
        self.pos = None
        self.motion_seq = None
        self.motion_ack = False
        self.wipe_point = None
        self.retracted = 0
        self.layers = [previous, z]
        self.layer_offset = int(layer) - 2
        self.restore = dict(step="heating", x=x, y=y, lift=lift)
        self.gcode(f"M140 S{self.profile()['bed']}\nM104 S150")
        self.set_trial("heating", "Reheating bed in place · no homing")
        threading.Thread(target=self.run_trial, args=(self.trial_id, True), daemon=True).start()

    def recovery_step(self, args):
        r = self.restore
        if (not r or self.trial_error or self.trial != "heating" or self.state.get("gcode_state") != "IDLE"
                or self.state.get("print_error") or self.control_blocked() or not self.targets_held()
                or not self.temps_ready() or time.monotonic() - self.last_report > 5
                or args.get("trial_token") != self.trial_token or args.get("step") != r["step"]):
            raise ValueError("Recovery unavailable")
        if r["step"] == "lift":
            self.motion_command(f"G90\nG1 Z{r['lift']:.3f} F300")
            r.update(step="lifting", sent=time.monotonic())
            self.set_trial("heating", "Lifting vertically · check cameras")
        elif r["step"] == "align" and self.motion_ack:
            self.motion_command(f"G90\nG1 X{r['x']:.3f} Y{r['y']:.3f} F1800")
            r.update(step="aligning", sent=time.monotonic())
            self.set_trial("heating", "Aligning at clearance height")
        elif r["step"] == "confirm" and self.motion_ack:
            self.pos = [r["x"], r["y"], r["lift"]]
            self.restore = None
            self.bump()
        else:
            raise ValueError("Wait for recovery check")

    def start_trial(self):
        if self.trial in ("heating", "ready", "reheating"):
            return
        if self.trial == "stopping" or self.heaters_active():
            raise ValueError("end trial and wait for heaters to switch off")
        if self.control_blocked():
            raise ValueError(CONTROL_ERROR)
        f = self.profile()
        self.trial_error = ""
        self.pos = None
        self.motion_seq = None
        self.motion_ack = False
        self.trial_id += 1
        self.queue.reset()
        self.trial_token = secrets.token_hex(16)
        self.retracted = START_RETRACT
        self.wipe_point = None
        self.layers = []
        self.layer_offset = 0
        self.fan = 0
        self.gcode(f"M140 S{f['bed']}\nM104 S170\nM106 P1 S0")
        self.set_trial("heating", "Waiting for printer to confirm heater targets")
        threading.Thread(target=self.run_trial, args=(self.trial_id,), daemon=True).start()

    def prepare_trial(self):
        self.gcode("G28")
        self.gcode(WIPE)
        self.gcode(
            f"M104 S140\nG28\nG29.2 S1\nG90\nM83\nG1 Z5 F{Z_F}\n"
            f"G1 X{PURGE_X[0]:g} Y{PURGE_Y:g} F{TRAVEL_F}\nG1 Z{PURGE_Z:g} F{Z_F}"
        )
        self.pos = [PURGE_X[0], PURGE_Y, PURGE_Z]

    def end_trial(self):
        with self.cond:
            if self.trial == "idle" and not self.heaters_active():
                return
            if self.busy_printing() or not self.client.is_connected():
                raise ValueError("printer busy or offline")
            if self.trial == "stopping":
                self.gcode("M104 S0\nM140 S0\nM106 P1 S0")
                self.request_status()
                return
            self.trial_id += 1
            self.queue.reset()
            self.trial_token = None
            self.restore = None
            recovering = self.reconnect_until is not None
            self.reconnect_until = None
            self.ack_deadline = None
            self.motion_seq = None
            lines = ["M104 S0", "M140 S0", "M106 P1 S0"]
            if self.trial in ("ready", "reheating") and self.pos and not self.trial_error and not recovering:
                x, y, z = self.pos
                lines.append("G90")
                clean = self.trial == "ready" and self.hot_enough()
                remaining = START_RETRACT - self.retracted
                if clean and remaining >= 0.001:
                    lines.append("M83")
                    if self.wipe_point and z >= max(self.layers):
                        distance = math.dist((x, y), self.wipe_point)
                        feed = max(1, int(FAST_E_F * min(1.0, distance / remaining)))
                        x, y = self.wipe_point
                        lines.append(f"G1 X{x:.3f} Y{y:.3f} E-{remaining:.3f} F{feed}")
                    else:
                        lines.append(f"G1 E-{remaining:.3f} F{FAST_E_F}")
                top = max([z, *self.layers])
                z = min(top + 10, LIMITS["z"][1])
                lines.append(f"G1 Z{z:.3f} F{Z_F}")
                if z > top:
                    if clean:
                        lines.extend(["G1 X0 F18000", "G1 X-13.0 F3000", "G1 X0 F18000"])
                        x = 0.0
                    y = LIMITS["y"][1] - 10
                    lines.append(f"G1 Y{y:g} F{TRAVEL_F}")
                self.pos = [x, y, z]
            self.gcode("\n".join(lines))
            self.fan = 0
            self.shutdown_reports.clear()
            self.set_trial("stopping", "Waiting for both heater targets to read zero")
            self.request_status()
            threading.Thread(target=self.verify_shutdown, args=(self.trial_id,), daemon=True).start()

    def verify_shutdown(self, tid):
        with self.cond:
            for _ in range(6):
                if self.cond.wait_for(lambda: self.trial_id != tid or self.trial != "stopping", timeout=5):
                    return
                if self.client.is_connected() and not self.busy_printing():
                    if self.heaters_active():
                        self.gcode("M104 S0\nM140 S0\nM106 P1 S0")
                    self.request_status()

    def action(self, name, args):
        with self.alock, self.cond:
            if not self.client.is_connected():
                raise ValueError("printer offline")
            if name != "end_trial" and self.busy_printing():
                raise ValueError("printer busy")
            if "trial_token" in args and args["trial_token"] != self.trial_token:
                raise ValueError("trial changed")
            if name in ("batch", "pause", "edit", "clear", "inspect", "return"):
                if self.restore:
                    raise ValueError("Complete recovery first")
                if self.reconnect_until is not None:
                    if name != "pause" or args.get("paused") is not False:
                        raise ValueError("Verify printer before resuming")
                    if time.monotonic() >= self.reconnect_until or not self.recovery_ready():
                        raise ValueError("Printer not ready to resume")
                result = self.queue.control(name, args)
                if self.reconnect_until is not None:
                    self.reconnect_until = None
                    self.progress = ""
                self.bump()
                return result
            duration = self.dispatch(name, args)
            self.bump()
            return duration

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
        feed = FAST_E_F if de < 0 or de <= FAST_E_MAX else EXTRUDE_FEED
        self.motion_command(f"M83\nG1 E{de:g} F{feed}")
        self.retracted = max(0.0, round(self.retracted - de, 5))
        return abs(de) * 60 / feed

    def dispatch(self, name, args):
        if name == "end_trial":
            self.end_trial()
        elif name == "start_trial":
            self.start_trial()
        elif name == "continue_trial":
            self.continue_trial(args)
        elif name == "recovery_step":
            self.recovery_step(args)
        elif name == "filament":
            if self.trial != "idle":
                raise ValueError("end trial first")
            if args.get("id") not in FILAMENTS:
                raise ValueError("unknown filament")
            self.filament = args["id"]
        else:
            raise ValueError("Use a movement batch")

    def dispatch_motion(self, name, args):
        if name == "extrude":
            return self.extrude(args)
        else:
            return self.move(args, name == "draw")


class Camera:
    def __init__(self, temporary=False):
        self.temporary = temporary
        self.preview_lock = threading.Lock()
        self.preview_fid = -1
        self.preview_frame = None
        self.closed = threading.Event()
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

    def corrected(self, fid, frame):
        with self.preview_lock:
            if self.preview_fid != fid:
                self.preview_frame = preview(frame)
                self.preview_fid = fid
            return self.preview_frame

    def run_mock(self):
        path = Path(os.environ.get("BAMBU_MOCK_JPEG", ROOT / "tmp_llm-benchy" / "frame.jpg"))
        if not path.exists():
            return
        jpg = path.read_bytes()
        while not self.closed.is_set():
            self.push(jpg)
            self.closed.wait(float(os.environ.get("BAMBU_MOCK_FRAME_S", "1")))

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
        while not self.closed.is_set():
            try:
                raw = socket.create_connection((IP, 6000), timeout=10)
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with insecure_ctx().wrap_socket(raw, server_hostname=IP) as s:
                    s.sendall(auth)
                    while not self.closed.is_set():
                        size = struct.unpack("<I", self.read_exact(s, 16)[:4])[0]
                        jpg = self.read_exact(s, size)
                        if jpg[:2] == b"\xff\xd8":
                            self.push(jpg)
            except (OSError, ConnectionError, struct.error):
                time.sleep(1)


def claim_controller():
    folder = ROOT / "tmp_llm-benchy"
    folder.mkdir(exist_ok=True)
    lock = (folder / "controller.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        raise SystemExit(f"Controller already running at {lock.read().strip()}")
    lock.truncate(0)
    lock.write(f"http://{HOST}:{PORT}/")
    lock.flush()
    return lock


if __name__ == "__main__" and not MOCK:
    controller_lock = claim_controller()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), RotatingFileHandler(
                            ROOT / "tmp_llm-benchy" / "controller.log", maxBytes=1_000_000, backupCount=2)])


printer = Printer()
SHOW_CAMERA_FEED = ENV.get("BAMBU_SHOW_CAMERA_FEED", "true").lower() in ("true", "1")
camera = Camera() if SHOW_CAMERA_FEED else None
recorder = Recorder(ROOT / "tmp_llm-benchy" / "recordings", Path.home() / "Downloads")


def render_index(camera_name, show_camera=SHOW_CAMERA_FEED):
    template = (ROOT / "static" / "index.html").read_text()
    template = template.replace("__QUEUE__", (ROOT / "static" / "queue.js").read_text())
    cameras = "<p>camera intentionally hidden</p>"
    if show_camera:
        cameras = (ROOT / "static" / "cameras.html").read_text().strip()
        cameras = cameras.replace("__CAMERA_NAME__", html.escape(camera_name))
    return template.replace("__PORT__", str(PORT)).replace("__CAMERAS__", cameras).encode()


INDEX = render_index(ENV.get("BAMBU_CAMERA_NAME", ""))


RECORDER_JS = (ROOT / "static" / "recorder.js").read_text().replace(
    "__CAMERA_NAME__", json.dumps(ENV.get("BAMBU_CAMERA_NAME", ""))
).encode()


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
        if self.path.partition("?")[0] in ("/", "/index.html"):
            self.send_body(200, "text/html; charset=utf-8", INDEX)
        elif self.path == "/recorder.js":
            self.send_body(200, "text/javascript", RECORDER_JS)
        elif self.path.startswith("/saved/") and self.path[7:] in recorder.saved:
            path = recorder.saved.get(self.path[7:])
            if not path or not path.is_file():
                self.send_json(404, {"error": "Recording moved"})
                return
            with path.open("rb") as video:
                self.send_response(200)
                self.send_header("Content-Type", "video/" + path.suffix[1:])
                self.send_header("Content-Length", str(os.fstat(video.fileno()).st_size))
                self.send_header("Content-Disposition", f'inline; filename="{path.name}"')
                self.end_headers()
                shutil.copyfileobj(video, self.wfile)
        elif self.path == "/status":
            self.send_json(200, printer.status())
        elif self.path == "/filaments":
            self.send_json(200, {k: v["name"] for k, v in FILAMENTS.items()})
        elif self.path == "/events":
            self.events()
        elif camera is not None and self.path == "/printer.mjpg":
            self.stream()
        elif camera is not None and self.path.partition("?")[0] == "/preview":
            self.one_frame(correct=True)
        elif camera is not None and self.path.startswith("/frame"):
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

    def one_frame(self, correct=False):
        try:
            after = int(self.path.partition("after=")[2] or 0)
        except ValueError:
            after = 0
        with camera.cond:
            camera.cond.wait_for(lambda: camera.fid != after and camera.frame is not None, timeout=5)
            frame, fid = camera.frame, camera.fid
            captured = camera.pushed_at
        if frame is None or fid == after:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        if correct:
            frame = camera.corrected(fid, frame)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(frame)))
        self.send_header("X-Frame", str(fid))
        self.send_header("X-Age", str(round((time.perf_counter()-captured)*1000)))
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
        if self.path.startswith("/record/"):
            origins = {f"http://{host}:{self.server.server_port}" for host in ("localhost", "127.0.0.1")}
            if self.headers.get("Origin") not in origins or not 0 <= length <= 32 * 1024 * 1024:
                self.close_connection = True
                self.send_json(403, {"error": "Recording request rejected"})
                return
            try:
                result = recorder.request(self.path[8:], self.headers.get("X-Session"), self.rfile.read(length),
                                          lambda: camera or Camera(temporary=True))
                if self.path != "/record/chunk":
                    printer.bump()
                self.send_json(200, result)
            except (OSError, ValueError) as exc:
                self.send_json(400, {"error": str(exc)})
            return
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{host}:{self.server.server_port}" for host in ("localhost", "127.0.0.1")}:
            self.close_connection = True
            self.send_json(403, {"ok": False, "error": "open the local printer page"})
            return
        raw = self.rfile.read(length) if length else b""
        if not self.path.startswith("/action/"):
            self.send_json(404, {"ok": False})
            return
        try:
            args = json.loads(raw) if raw else {}
            if not isinstance(args, dict):
                raise ValueError("bad body")
            result = printer.action(self.path[8:], args)
            self.send_json(200, {"ok": True, **(result or {}), "snapshot": printer.status()})
        except ValueError as e:
            self.send_json(400, {"ok": False, "error": str(e)})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


if __name__ == "__main__":
    print(f"http://{HOST}:{PORT}{' (mock)' if MOCK else ''}", flush=True)
    Server((HOST, PORT), Handler).serve_forever()
