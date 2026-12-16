import http.client
import unittest
import urllib.error
import urllib.request
from unittest import mock

from mimick import _attrs, _events, testing

URLOPEN = urllib.request.urlopen


def http_error(code):
    return urllib.error.HTTPError("http://collector", code, "no", {}, None)


class Sending(unittest.TestCase):
    def setUp(self):
        self.collector = testing.FakeCollector()
        self.addCleanup(self.collector.close)
        self.failures = []
        for patch in (
            mock.patch.object(urllib.request, "urlopen", self.urlopen),
            mock.patch.object(_events, "_RETRY_MIN", 0.01),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.emitter = _events.Emitter(self.collector.endpoint, "run-1")

    def urlopen(self, *args, **kwargs):
        if self.failures:
            raise self.failures.pop(0)
        return URLOPEN(*args, **kwargs)

    def emit(self, *bodies):
        self.emitter.emit(*(_events.Event("e", b) for b in bodies))

    def received(self):
        return [(r.body, r.attrs[_attrs.EVENT_COUNT]) for r in self.collector.records]

    def test_a_failed_batch_is_sent_again_in_order(self):
        self.failures = [http_error(503), urllib.error.URLError("refused"), http.client.BadStatusLine("")]
        with self.assertLogs("mimick", "WARNING") as logs:
            self.emit("one", "two")
            self.emitter.flush()
            self.emit("three")
            self.emitter.flush()
        self.assertEqual(self.received(), [("one", "1"), ("two", "2"), ("three", "3")])
        self.assertEqual(len(logs.records), 1)

    def test_a_refused_batch_is_not_sent_again(self):
        self.failures = [http_error(400)]
        with self.assertLogs("mimick", "WARNING"):
            self.emit("one")
            self.emitter.flush()
        self.emit("two")
        self.emitter.flush()
        self.assertEqual(self.received(), [("two", "2")])

    def test_flush_gives_up_at_its_timeout_and_keeps_the_events(self):
        self.failures = [http_error(503)] * 1000
        with self.assertLogs("mimick", "WARNING") as logs:
            self.emit("one")
            self.emitter.flush(0.1)
        self.assertIn("mimick: 1 run events were not sent", [r.getMessage() for r in logs.records])
        self.failures = []
        self.emitter.flush()
        self.assertEqual(self.received(), [("one", "1")])

    def test_a_backlog_goes_in_batches_and_only_samples_are_dropped(self):
        self.failures = [http_error(503)] * 1000
        with (
            mock.patch.object(_events, "_MAX_PENDING", 3),
            mock.patch.object(_events, "_MAX_BATCH", 2),
            self.assertLogs("mimick", "WARNING"),
        ):
            self.emit("1", "2", "3")
            self.emitter.emit_sample(_events.Event("e", "sample"))
            self.emit("4", "5")
            self.failures = []
            self.emitter.flush()
        self.assertEqual([body for body, _ in self.received()], ["1", "2", "3", "4", "5"])


if __name__ == "__main__":
    unittest.main()
