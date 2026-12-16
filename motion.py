import copy
import math
import threading
import time
from collections import deque

MAX_SECONDS = 20
MIN_SECONDS = 0.1


def movement(line):
    fields = line.split()
    name = fields[0].lower() if fields else ""
    keys = {"move": ("dx", "dy", "dz"), "draw": ("dx", "dy", "dz"), "extrude": ("de",)}.get(name)
    if not keys or len(fields) != len(keys) + 1:
        raise ValueError("Use move X Y Z, draw X Y Z or extrude E")
    values = [float(v) for v in fields[1:]]
    if any(not math.isfinite(v) or abs(v) > (20 if name == "extrude" else 180) for v in values):
        raise ValueError("Distance out of range")
    return name, dict(zip(keys, values))


class MotionQueue:
    def __init__(self, printer, park):
        self.printer = printer
        self.park = park
        self.pending = deque()
        self.history = deque(maxlen=20)
        self.serial = 0
        self.previous_trial = 0
        self.running = False
        self.paused = False
        self.current = None
        self.bookmark = None
        self.error = ""

    def active(self):
        p = self.printer
        return (p.trial_token and p.trial in ("heating", "ready", "reheating")
                and p.client.is_connected() and not p.busy_printing() and not p.trial_error)

    def clear(self, reason="Cancelled"):
        while self.pending:
            if reason == "Cancelled" and self.pending[0]["index"] == len(self.pending[0]["lines"]):
                self.finish("Dispatched")
            else:
                self.finish(reason)

    def reset(self):
        self.previous_trial = self.serial
        self.clear()
        self.current = self.bookmark = None
        self.paused = False
        self.error = ""

    def finish(self, state):
        batch = self.pending.popleft()
        batch["state"] = state
        if batch["kind"] == "Return" and state == "Elapsed · estimated":
            self.bookmark = None
        self.history.appendleft(batch)

    def remaining(self):
        return max(0, self.current["until"] - time.monotonic()) if self.current else 0

    def seconds(self):
        return self.remaining() + sum(sum(b["times"][b["index"]:]) for b in self.pending)

    @staticmethod
    def summary(batch):
        return {key: batch[key] for key in ("id", "kind", "lines", "index", "state")}

    def status(self):
        p = self.printer
        estimate = p.pos
        if self.current and p.pos:
            fraction = self.remaining() / self.current["duration"]
            estimate = [round(x + (y - x) * fraction, 2) for x, y in zip(p.pos, self.current["start"])]
        return {
            "paused": self.paused, "error": self.error, "inspecting": bool(self.bookmark),
            "seconds": round(self.seconds(), 3), "remaining": round(self.remaining(), 3),
            "estimated": estimate if p.trial in ("ready", "reheating") else None,
            "endpoint": self.pending[-1]["end"] if self.pending else p.pos,
            "current": dict(self.current) if self.current else None,
            "pending": [self.summary(b) for b in self.pending],
            "history": [self.summary(b) for b in self.history],
            "previousTrial": self.previous_trial, "maxSeconds": MAX_SECONDS, "minSeconds": MIN_SECONDS
        }

    def plan(self, lines, partial):
        p = self.printer
        model = copy.copy(p)
        model.pos = list(self.park if p.trial == "heating" else p.pos)
        model.layers = p.layers.copy()
        model.gcode = lambda text: None
        model.hot_enough = lambda: True
        for batch in self.pending:
            for line in batch["lines"][batch["index"]:]:
                model.dispatch_motion(*movement(line))
        times = []
        budget = MAX_SECONDS - self.seconds()
        for i, line in enumerate(lines):
            before = model.pos
            try:
                duration = max(MIN_SECONDS, model.dispatch_motion(*movement(line)) or 0)
            except ValueError as exc:
                raise ValueError(f"Line {i+1} · {exc}") from exc
            if duration > budget + 1e-8:
                if not partial or not times:
                    raise ValueError("Exceeds remaining motion time")
                model.pos = before
                break
            times.append(duration)
            budget -= duration
        return times, model.pos

    def submit(self, lines, partial=False, kind="Batch"):
        if not self.active():
            raise ValueError("Trial unavailable")
        if not isinstance(lines, list) or not lines or any(
                not isinstance(line, str) or len(line) > 128 for line in lines):
            raise ValueError("Invalid batch")
        times, end = self.plan(lines, partial)
        self.serial += 1
        self.pending.append(dict(id=self.serial, kind=kind, lines=lines[:len(times)], times=times,
                                 index=0, end=end, state="Queued"))
        self.error = ""
        if not self.running:
            self.running = True
            threading.Thread(target=self.run, daemon=True).start()
        return {"accepted": len(times), "id": self.serial}

    def control(self, name, args):
        p = self.printer
        if not self.active() or args.get("trial_token") != p.trial_token:
            raise ValueError("Trial unavailable or changed")
        if name == "clear":
            while len(self.pending) > 1:
                tail = self.pending.pop()
                tail["state"] = "Cancelled"
                self.history.appendleft(tail)
            if self.pending and self.pending[0]["index"] < len(self.pending[0]["lines"]):
                self.finish("Cancelled")
            return {}
        if name == "pause":
            if not isinstance(args.get("paused"), bool):
                raise ValueError("Specify pause or resume")
            self.paused = args["paused"]
            return {}
        if name == "edit":
            if not self.pending or self.pending[-1]["id"] != args.get("id"):
                raise ValueError("Batch already left queue")
            batch = self.pending[-1]
            lines = batch["lines"][batch["index"]:]
            if batch["kind"] != "Batch":
                raise ValueError("Only manual batches can be edited")
            if not lines:
                raise ValueError("Already dispatched")
            if batch["index"]:
                batch["lines"] = batch["lines"][:batch["index"]]
                batch["times"] = batch["times"][:batch["index"]]
                batch["end"] = p.pos
                if not self.current:
                    self.finish("Elapsed · estimated")
            else:
                self.pending.pop()
            return {"lines": lines}
        if name in ("inspect", "return"):
            if self.pending or self.current or self.paused or p.trial != "ready":
                raise ValueError("Wait for an empty, unpaused queue")
            if self.bookmark is not None:
                if name != "return":
                    raise ValueError("Already inspecting")
                x, y, z = self.bookmark
                lines = [f"move {x-p.pos[0]} {y-p.pos[1]} 0", f"move 0 0 {z-p.pos[2]}"]
                return self.submit(lines, kind="Return")
            top = max([p.pos[2], *p.layers])
            if name != "inspect" or top + 12 > 150:
                raise ValueError("No inspection position available")
            x, y, z = p.pos
            lines = [f"move 0 0 {top+12-z}", f"move {(165 if x < 90 else 15)-x} {155-y} 0"]
            result = self.submit(lines, kind="Inspect")
            self.bookmark = p.pos.copy()
            return result
        if name != "batch" or self.bookmark:
            raise ValueError("Return from inspection before printing")
        return self.submit(args.get("lines"), args.get("partial") is True)

    def abort(self, reason):
        self.error = reason
        self.current = None
        self.clear("Unconfirmed")
        self.printer.bump()

    def run(self):
        p = self.printer
        with p.cond:
            try:
                while self.pending or self.current:
                    if p.trial == "ready" and not p.trial_error and p.reconnect_until is None and not p.client.is_connected():
                        p.connection_lost()
                    if p.reconnect_until is not None and not p.trial_error:
                        p.cond.wait(.25)
                        continue
                    if not self.active():
                        self.abort("Trial interrupted · verify printer")
                        break
                    if self.remaining():
                        p.cond.wait(min(.2, self.remaining()))
                        continue
                    if self.current:
                        self.current = None
                        if self.pending and self.pending[0]["index"] == len(self.pending[0]["lines"]):
                            self.finish("Elapsed · estimated")
                        p.bump()
                    if not self.pending:
                        break
                    if self.paused or p.trial != "ready":
                        p.cond.wait(.25)
                        continue
                    batch = self.pending[0]
                    i = batch["index"]
                    start = p.pos
                    seq = p.seq
                    try:
                        duration = max(MIN_SECONDS, p.dispatch_motion(*movement(batch["lines"][i])) or 0)
                    except ConnectionError:
                        if p.reconnect_until is None:
                            raise
                        continue
                    batch["index"] += 1
                    batch["state"] = "Dispatched"
                    self.current = dict(id=batch["id"], number=i+1, start=start, duration=duration,
                                        until=time.monotonic()+duration, seq=p.seq if p.seq != seq else None,
                                        total=len(batch["lines"]), acknowledged=False, line=batch["lines"][i])
                    p.bump()
            except (ValueError, OSError) as exc:
                self.abort(str(exc))
            finally:
                self.running = False
