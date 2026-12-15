import socket
import statistics
import threading
import time

import paho.mqtt.client as mqtt


def read_packet(conn):
    h = conn.recv(1)
    if not h:
        return None, b""
    mult, length = 1, 0
    while True:
        b = conn.recv(1)[0]
        length += (b & 127) * mult
        mult *= 128
        if not b & 128:
            break
    body = b""
    while len(body) < length:
        body += conn.recv(length - len(body))
    return h[0] >> 4, body


def test_paho_publish_to_wire_latency():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    arrived = []

    def broker():
        conn, _ = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        read_packet(conn)
        conn.sendall(b"\x20\x02\x00\x00")
        while True:
            kind, body = read_packet(conn)
            if kind is None:
                return
            if kind == 3:
                arrived.append(time.perf_counter())

    threading.Thread(target=broker, daemon=True).start()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    ready = threading.Event()
    c.on_connect = lambda *a: (c.socket().setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), ready.set())
    c.connect("127.0.0.1", port)
    c.loop_start()
    assert ready.wait(2)
    lat = []
    for i in range(500):
        n = len(arrived)
        t0 = time.perf_counter()
        c.publish("device/X/request", '{"print":{"command":"gcode_line","param":"G91\\nG1 X1 F6000\\nG90\\n"}}')
        while len(arrived) == n:
            time.sleep(0)
        lat.append(arrived[-1] - t0)
    c.loop_stop()
    ms = sorted(x * 1000 for x in lat)
    print(f"\npaho publish -> broker socket: p50={statistics.median(ms):.3f}ms p99={ms[int(len(ms)*0.99)]:.3f}ms")
    assert ms[int(len(ms) * 0.99)] < 5
