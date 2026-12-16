import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from camera_filter import BAMBU_FILTER, ffmpeg_path


class Recording:
    def __init__(self, root, destination, camera, extension):
        self.destination = destination
        self.start = datetime.now()
        self.token = secrets.token_hex(16)
        self.public_id = secrets.token_hex(8)
        self.stop_requested = False
        self.folder = root / (self.start.strftime("%Y-%m-%d_%H-%M-%S") + "-" + self.token[:6])
        self.folder.mkdir(parents=True, mode=0o700)
        self.phone = self.folder / ("iphone." + extension)
        self.bambu = self.folder / "bambu.mp4"
        self.camera = camera
        self.stop = threading.Event()
        self.last_upload = time.monotonic()
        self.failed = False
        self.encoder = subprocess.Popen([
            ffmpeg_path(), "-loglevel", "error", "-probesize", "32", "-use_wallclock_as_timestamps", "1",
            "-f", "mjpeg", "-i", "pipe:0", "-an", "-vf", BAMBU_FILTER, "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-fps_mode", "vfr", "-movflags", "+frag_keyframe+empty_moov",
            "-bf", "0", "-g", "10", str(self.bambu)
        ], stdin=subprocess.PIPE)
        self.worker = threading.Thread(target=self.capture, daemon=True)
        self.worker.start()

    def capture(self):
        fid = 0
        try:
            while not self.stop.is_set() and time.monotonic() - self.last_upload < 45:
                with self.camera.cond:
                    self.camera.cond.wait_for(lambda: self.camera.fid != fid or self.stop.is_set(), timeout=1)
                    frame, fid = self.camera.frame, self.camera.fid
                    if not frame or time.perf_counter() - self.camera.pushed_at > 10:
                        self.failed = True
                        break
                self.encoder.stdin.write(frame)
                self.encoder.stdin.flush()
        except OSError:
            self.failed = True
        finally:
            if self.camera.temporary:
                self.camera.closed.set()
            try:
                self.encoder.stdin.close()
            except OSError:
                self.failed = True
            if self.encoder.wait() or not self.stop.is_set():
                self.failed = True

    def finish(self, end):
        self.stop.set()
        with self.camera.cond:
            self.camera.cond.notify_all()
        self.worker.join(10)
        if self.worker.is_alive():
            self.encoder.kill()
            self.failed = True
        if self.failed or not self.bambu.exists() or not self.phone.exists():
            raise ValueError("Incomplete recording. Check " + str(self.folder))
        fmt = "%Y-%m-%d %H-%M-%S"
        times = f"{self.start:{fmt}} to {end:{fmt}}"
        self.destination.mkdir(parents=True, exist_ok=True)
        files = {}
        for name, source in (("Bambu", self.bambu), ("iPhone", self.phone)):
            target = self.destination / f"llm-benchy {name} {times}{source.suffix}"
            if target.exists():
                target = self.destination / f"llm-benchy {name} {times} {self.token[:6]}{source.suffix}"
            shutil.move(source, target)
            files[name] = target
        self.folder.rmdir()
        return files


class Recorder:
    def __init__(self, root: Path, destination: Path):
        self.destination = destination
        self.root = root
        self.lock = threading.Lock()
        self.saved = {}
        self.active = None

    def status(self):
        session = self.active
        if not session or not session.worker.is_alive():
            return None
        return {"id": session.public_id, "stopping": session.stop_requested}

    def request(self, action, token, data, camera_factory):
        with self.lock:
            if action == "start":
                if self.active and self.active.worker.is_alive():
                    raise ValueError("Recording already in progress")
                if data not in (b"webm", b"mp4"):
                    raise ValueError("Unsupported video format")
                camera = camera_factory()
                try:
                    with camera.cond:
                        if not camera.cond.wait_for(lambda: camera.frame and time.perf_counter() - camera.pushed_at < 5, timeout=8):
                            raise ValueError("Printer camera unavailable")
                    self.active = Recording(self.root, self.destination, camera, data.decode())
                except Exception:
                    if camera.temporary:
                        camera.closed.set()
                    raise
                return {"token": self.active.token, "id": self.active.public_id}
            session = self.active
            if action == "request-stop" and session and data == session.public_id.encode():
                session.stop_requested = True
                return {}
            if not session or token != session.token:
                raise ValueError("Recording session expired")
            if action == "stop":
                try:
                    files = session.finish(datetime.now())
                    self.saved = {secrets.token_hex(16): path for path in files.values()}
                    return {"files": [{"camera": name, "name": path.name, "url": "/saved/" + key}
                                      for name, (key, path) in zip(files, self.saved.items())]}
                finally:
                    self.active = None
            if action != "chunk" or not data or not session.worker.is_alive() or session.failed:
                raise ValueError("Recording interrupted. Check " + str(session.folder))
            with session.phone.open("ab") as f:
                f.write(data)
            session.last_upload = time.monotonic()
            return {}
