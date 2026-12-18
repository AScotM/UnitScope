# SPDX-License-Identifier: GPL-3.0-or-later
"""UnitScope tests that run without a systemd manager."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main as app
from main import Tests


def service(state="active", time=1, invocation="first", restarts=0):
    props = {
        "Id": "example.service",
        "ActiveState": state,
        "InvocationID": invocation,
        "CPUUsageNSec": str(time * 100000000),
        "TasksCurrent": "7",
        "MemoryCurrent": "2048",
        "NRestarts": str(restarts),
    }
    return app.Unit(props["Id"], props, time)


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tracker = app.UnitTracker(4, 3, 10)

    def push(self, unit, complete=True):
        frame = app.Frame(units=[unit], complete=complete)
        self.tracker.update(frame, {unit.name})
        return frame

    def test_partial_frames(self):
        self.push(service())
        self.push(service("failed", 2), False)
        last = self.push(service("failed", 3), False)
        self.assertEqual(len(last.events), 1)
        self.assertEqual(last.units[0].cpu, 10)

    def test_invocation_boundary(self):
        self.push(service())
        last = self.push(service(time=2, invocation="next"))
        self.assertIsNone(last.units[0].cpu)
        self.assertEqual(self.tracker.history["example.service"][0], (None, 2048, 7))
        self.assertEqual(len(self.tracker.history["example.service"]), 1)

    def test_restart_window(self):
        self.push(service())
        self.push(service(time=3, restarts=1, invocation="second"))
        last = self.push(service(time=4, restarts=3, invocation="third"))
        self.assertEqual(last.storms, {"example.service": 3})
        self.assertFalse(self.push(service(time=15, restarts=3)).storms)

    def test_counter_reset(self):
        self.push(service(restarts=30))
        self.assertFalse(self.push(service(time=2, restarts=1)).storms)

    def test_disappearance(self):
        self.push(service())
        self.tracker.update(app.Frame(complete=False), set())
        self.assertTrue(self.tracker.history)
        self.tracker.update(app.Frame(complete=True), set())
        self.assertFalse(self.tracker.history)

    def test_history_bound(self):
        for i in range(10):
            self.push(service(time=i))
        history = self.tracker.history["example.service"]
        self.assertEqual(len(history), 4)
        self.assertIn("Tasks", app.history_lines(history)[2])


class CollectorTests(unittest.TestCase):
    def test_repeated_keys(self):
        result = app.blocks("Id=test.socket\nListen=/a\nListen=/b\nDescription=x=y")
        self.assertEqual(result[0]["Listen"].splitlines(), ["/a", "/b"])
        self.assertEqual(result[0]["Description"], "x=y")

    def test_device_churn(self):
        before = {"a": [10, 20], "removed": [3, 4], "reset": [20, 30]}
        after = {"a": [20, 40], "new": [5, 8], "reset": [1, 1]}
        self.assertEqual(app.rates(before, after, 2), [5, 10])

    def test_unavailable_manager(self):
        def host(n):
            return {
                "sampled": n,
                "cpu_ticks": [n, 0, 0, n, 0, 0, 0, 0],
                "cpus": {},
                "net": {"eth0": [n, 2 * n]},
                "disks": {},
            }

        collector = app.Collector()
        with patch.object(app, "command", return_value=("", "offline")), patch.object(
            app, "host_metrics", side_effect=[host(1), host(2)]
        ):
            collector.collect()
            result = collector.collect()
        self.assertEqual(result.host["cpu_percent"], 50)
        self.assertEqual(result.host["net_rate"], [1, 2])
        self.assertEqual(result.errors, ["offline"])
        self.assertFalse(result.complete)

    def test_partial_batch(self):
        def fake(args):
            self.assertIn("--user", args)
            if "list-units" in args:
                return (
                    "example.service loaded active running\nb.service loaded failed failed",
                    "",
                )
            if "--" in args:
                return "Id=example.service\nActiveState=active", ""
            return "SystemState=running", ""

        with patch.object(app, "command", side_effect=fake):
            result = app.Collector(user=True).collect()
        self.assertFalse(result.complete)
        self.assertIn("1 of 2", result.errors[0])

    def test_deadlines(self):
        self.assertEqual(app.next_deadline(10, 2, 10.5), 12)
        self.assertEqual(app.next_deadline(10, 2, 15), 16)

    def test_reverse_dependencies(self):
        parent = service()
        other = app.Unit("dependent.service", {"Requires": parent.name}, 0)
        self.assertIn(
            "dependent.service Requires example.service",
            app.dependencies(parent, [parent, other]),
        )


class ExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "before.json"

    def emit(self, frame, *options):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = app.emit_frame(frame, app.parse_args(list(options)), None)
        return status, json.loads(output.getvalue())

    def test_failure_status(self):
        failed = app.Frame(units=[service("failed")], complete=True)
        self.assertEqual(self.emit(failed, "--failed")[0], 2)
        self.assertEqual(self.emit(failed, "--json")[0], 0)
        self.assertEqual(self.emit(failed, "--check")[0], 2)
        failed.errors = ["partial"]
        self.assertEqual(self.emit(failed, "--check")[0], 1)

    def test_healthy(self):
        status, output = self.emit(
            app.Frame(units=[service()], complete=True), "--failed"
        )
        self.assertEqual(status, 0)
        self.assertEqual(output["units"], [])

    def test_snapshot_and_comparison(self):
        frame = app.Frame(units=[service()], complete=True)
        self.emit(frame, "--snapshot", str(self.path), "--failed")
        previous = app.load_snapshot(self.path, "system")
        self.assertIn("example.service", previous)
        result = app.compare_units(
            previous, app.Frame(units=[service("failed")], complete=True)
        )
        self.assertEqual(
            result["changed"]["example.service"]["ActiveState"]["after"], "failed"
        )
        self.assertIsNone(app.compare_units(previous, app.Frame())["removed"])
        with self.assertRaises(ValueError):
            app.load_snapshot(self.path, "user")

    def test_no_overwrite(self):
        self.path.write_text("original")
        with self.assertRaises(FileExistsError):
            app.save_snapshot(self.path, {"hello": 1})
        self.assertEqual(self.path.read_text(), "original")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_invalid_baselines(self):
        for payload in (
            [],
            {},
            {"schema": app.SCHEMA, "scope": "system", "complete": False},
        ):
            self.path.write_text(json.dumps(payload))
            with self.assertRaises(ValueError):
                app.load_snapshot(self.path, "system")

    def test_failed_stream(self):
        collector = app.Collector()
        frames = [
            app.Frame(complete=True),
            app.Frame(complete=True, units=[service("failed")]),
            app.Frame(complete=True),
        ]
        args = app.parse_args(["--headless", "--count", "2", "--check"])
        output = io.StringIO()
        with patch.object(collector, "collect", side_effect=frames), patch.object(
            app.time, "sleep"
        ), contextlib.redirect_stdout(output):
            self.assertEqual(app.headless(collector, args), 2)
        self.assertEqual(len(output.getvalue().splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
