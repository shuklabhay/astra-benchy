import os
import unittest
from unittest.mock import Mock

from paho.mqtt.client import MQTT_ERR_NO_CONN

os.environ.update(BAMBU_MOCK="1", BAMBU_MOCK_HEAT="0", BAMBU_SHOW_CAMERA_FEED="false")

from server import PARK, Printer


class MotionTests(unittest.TestCase):
    def setUp(self):
        self.p = Printer()
        self.p.trial = "ready"
        self.p.trial_token = "test"
        self.p.pos = PARK.copy()
        self.p.state["nozzle_temper"] = 240
        self.q = self.p.queue
        self.send("pause", paused=True)

    def tearDown(self):
        with self.p.cond:
            self.q.reset()
            self.p.bump()

    def send(self, name, **args):
        return self.p.action(name, {"trial_token":"test", **args})

    def wait(self, check):
        with self.p.cond:
            self.assertTrue(self.p.cond.wait_for(check, timeout=3))

    def test_limits_and_projection(self):
        with self.assertRaises(ValueError):
            self.send("batch", lines=["draw 1 0 0"])
        self.send("batch", lines=["extrude .8", "draw 10 0 0"])
        self.send("batch", lines=["draw 0 2 0"])
        self.assertEqual(self.p.status()["queue"]["endpoint"], [100, 92, 10])
        self.assertEqual(self.p.pos, PARK)
        self.assertEqual(self.p.client.sent, [])
        self.assertEqual(self.send("edit", id=2)["lines"], ["draw 0 2 0"])
        self.send("clear")
        self.assertFalse(self.q.pending)

    def test_shared_time_window(self):
        for size in (85, 75, 40):
            self.assertEqual(self.send("batch", lines=["move .1 0 0"] * size)["accepted"], size)
        self.assertAlmostEqual(self.q.seconds(), 20)
        with self.assertRaises(ValueError):
            self.send("batch", lines=["move 1 0 0"])
        self.send("clear")
        self.assertFalse(self.q.pending)
        self.assertEqual(self.send("batch", lines=["move .1 0 0"] * 220, partial=True)["accepted"], 200)

    def test_budget(self):
        lines = ["extrude 20"] * 3
        with self.assertRaises(ValueError):
            self.send("batch", lines=lines)
        self.assertEqual(self.send("batch", lines=lines, partial=True)["accepted"], 2)
        self.assertEqual(self.q.seconds(), 16)
        with self.assertRaises(ValueError):
            self.send("batch", lines=["extrude 20"])

    def test_pause_edit_resume(self):
        self.send("batch", lines=["move 1 0 0", "move 2 0 0"])
        self.send("pause", paused=False)
        self.wait(lambda: self.q.current)
        self.send("pause", paused=True)
        self.wait(lambda: not self.q.current)
        self.assertEqual(self.send("edit", id=1)["lines"], ["move 2 0 0"])
        self.send("pause", paused=False)
        self.assertEqual(self.p.pos, [91,90,10])
        self.assertFalse(self.q.pending)

    def test_ack_is_not_completion(self):
        self.send("batch", lines=["extrude .8", "draw 2 0 0"])
        self.send("pause", paused=False)
        self.wait(lambda: self.q.current)
        self.p.client.inject({"command":"gcode_line", "sequence_id":str(self.p.seq), "result":"success"})
        self.assertTrue(self.q.current["acknowledged"])
        self.send("clear")
        self.wait(lambda: not self.q.current)
        self.assertEqual(self.p.pos, PARK)
        self.assertEqual(self.q.history[0]["state"], "Cancelled")

    def test_inspection(self):
        self.send("pause", paused=False)
        self.send("inspect")
        self.wait(lambda: not self.q.pending)
        self.assertEqual(self.p.pos, [15,155,22])
        with self.assertRaises(ValueError):
            self.send("batch", lines=["move 0 0 1"])
        self.send("return")
        self.wait(lambda: not self.q.pending)
        self.assertEqual(self.p.pos, PARK)
        self.assertIsNone(self.q.bookmark)

    def test_trial_change_and_end(self):
        self.send("batch", lines=["move 0 0 1"])
        with self.assertRaises(ValueError):
            self.send("pause", trial_token="stale", paused=False)
        self.send("end_trial")
        self.assertFalse(self.q.pending)
        self.assertIsNone(self.p.trial_token)
        self.assertIn("M104 S0", self.p.client.sent[0][2])

    def test_disconnected_publish(self):
        self.p.client.publish = Mock(return_value=Mock(rc=MQTT_ERR_NO_CONN))
        self.send("batch", lines=["move 1 0 0", "move 2 0 0"])
        with self.assertLogs(level="ERROR") as logs:
            self.send("pause", paused=False)
            self.wait(lambda: not self.q.pending)
        self.assertIn("MQTT_ERR_NO_CONN", self.p.status()["trial_error"])
        self.assertIn("sequence=1", logs.output[0])
        self.assertEqual(self.p.pos, PARK)
        self.p.client.publish.assert_called_once()

    def ready_report(self):
        f = self.p.profile()
        return dict(gcode_state="IDLE", nozzle_temper=f["nozzle"], bed_temper=f["bed"],
                    nozzle_target_temper=f["nozzle"], bed_target_temper=f["bed"])

    def test_reconnect_preserves_only_unsent_motion(self):
        self.send("batch", lines=["extrude .8", "draw 1 0 0"])
        self.p.client.publish = Mock(side_effect=[None, Mock(rc=MQTT_ERR_NO_CONN), None])
        with self.assertLogs(level="ERROR"):
            self.send("pause", paused=False)
            self.wait(lambda: self.q.current)
            self.p.client.inject(dict(command="gcode_line", sequence_id="1", result="success"))
            self.wait(lambda: self.q.paused)
        self.assertEqual(self.q.pending[0]["index"], 1)
        self.assertEqual(self.p.layers, [])
        self.assertEqual(self.p.pos, PARK)
        self.p.client.inject(dict(nozzle_temper=240))
        with self.assertRaises(ValueError):
            self.send("pause", paused=False)
        self.p.client.inject(self.ready_report())
        self.assertTrue(self.p.status()["can_resume"])
        self.assertEqual(self.p.client.publish.call_count, 2)
        self.send("pause", paused=False)
        self.wait(lambda: not self.q.pending)
        self.assertEqual(self.p.pos, [91, 90, 10])
        self.assertEqual(self.p.client.publish.call_count, 3)

    def test_disconnect_after_ack_never_replays_sent_line(self):
        self.send("batch", lines=["move 1 0 0", "move 2 0 0"])
        self.send("pause", paused=False)
        self.wait(lambda: self.q.current)
        with self.p.cond:
            self.p.client.inject(dict(command="gcode_line", sequence_id="1", result="success"))
            self.p.connection_lost()
            self.p.client.inject(self.ready_report())
        self.assertTrue(self.q.paused)
        self.assertEqual(self.q.pending[0]["index"], 1)
        self.send("pause", paused=False)
        self.wait(lambda: not self.q.pending)
        self.assertEqual(len(self.p.client.sent), 2)
        self.assertEqual(self.p.pos, [93, 90, 10])

    def test_disconnect_during_unacknowledged_motion(self):
        self.send("batch", lines=["move 1 0 0", "move 2 0 0"])
        self.send("pause", paused=False)
        self.wait(lambda: self.q.current)
        with self.p.cond:
            self.p.connection_lost()
        self.assertFalse(self.q.pending)
        self.assertIn("unconfirmed", self.p.trial_error)

    def test_changed_targets_block_resume(self):
        with self.p.cond:
            self.p.motion_ack = True
            self.p.connection_lost()
        self.p.client.inject(self.ready_report() | {"bed_target_temper": 0})
        self.assertFalse(self.p.status()["can_resume"])
        self.assertTrue(self.p.trial_error)
        with self.assertRaises(ValueError):
            self.send("pause", paused=False)

    def test_reconnect_timeout_stops_without_parking(self):
        with self.p.cond:
            self.p.motion_ack = True
            self.p.connection_lost()
            self.p.reconnect_until = 0
        self.p.run_trial(self.p.trial_id)
        self.assertEqual(self.p.trial, "stopping")
        self.assertIn("timed out", self.p.trial_error)
        self.assertNotIn("G1", self.p.client.sent[0][2])

    def test_cold_dispatch(self):
        self.send("batch", lines=["extrude .8"])
        self.p.state["nozzle_temper"] = 25
        self.send("pause", paused=False)
        self.wait(lambda: not self.q.pending)
        self.assertIn("cold", self.q.error)
        self.assertFalse(self.p.client.sent)
