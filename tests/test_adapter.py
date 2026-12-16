import threading
import unittest

from mimick import peripherals, run, testing
from mimick.appliance.v1 import gpio_pb2


class Adapter(unittest.TestCase):
    """What a test framework's adapter does, with the public API alone: the
    framework runs the test on its own thread and settles each outcome."""

    def test_a_framework_reports_steps_it_runs_on_its_own_thread(self):
        with testing.FakeBench() as bench:
            with run.start(environ=bench.environ) as r:
                self.assertTrue(r.in_runbook)
                step = r.step("boot", kind="phase").begin()
                r.set_current_step(step)
                self.addCleanup(r.set_current_step, None)

                def body():
                    r.log("from the test")
                    peripherals.gpio().ReadPin(gpio_pb2.GpioReadPinRequest(pin=3))

                t = threading.Thread(target=body)
                t.start()
                t.join()
                r.set_current_step(None)
                r.log("between steps")
                file_id = step.attach_bytes("console.log", b"booted\n")
                step.observe("boot_s", 9, upper=5)
                # The framework's outcome stands, whatever the observation says.
                step.end(run.PASS)
                r.end(run.PASS)
                self.assertTrue(r.closed)
                r.flush()
                records = list(bench.collector.records)

            def of(event):
                return [x for x in records if x.event_name == "mimick.task." + event]

            messages = {m.body: m.attrs.get("mimick.task.id") for m in of("message")}
            self.assertEqual(messages, {"from the test": step.id, "between steps": None})
            self.assertEqual(bench.gpio_calls[-1].task_id, step.id)
            self.assertEqual(bench.files[file_id].data, b"booted\n")
            self.assertEqual(of("attach")[0].attrs["mimick.task.id"], step.id)
            self.assertEqual([s.attrs["mimick.task.result"] for s in of("stop")], ["pass", "pass"])

    def test_outside_a_runbook(self):
        self.assertFalse(run.start(environ={"MIMICK_OTLP_ENDPOINT": "http://127.0.0.1:1"}).in_runbook)


if __name__ == "__main__":
    unittest.main()
