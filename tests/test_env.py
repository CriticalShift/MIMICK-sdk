import unittest

from mimick import _env, run, testing

UNIT = run.Unit(id="u-1", part="Widget", revision="B", fields={"serial": "SN-1"})


class UnitFromEnviron(unittest.TestCase):
    def test_the_runner_variables_describe_the_unit(self):
        unit = _env.from_environ(
            {
                "MIMICK_UNIT_ID": "u-1",
                "MIMICK_PART": "Widget",
                "MIMICK_UNIT_REVISION": "B",
                "MIMICK_UNIT_SERIAL": "SN-1",
            }
        ).unit
        self.assertEqual(unit, UNIT)
        self.assertEqual(unit.serial, "SN-1")

    def test_the_unit_file_variable_is_not_a_field(self):
        e = _env.from_environ({"MIMICK_UNIT_ID": "u-1", "MIMICK_RUN_UNIT_FILE": "/run/mimick/unit.json"})
        self.assertEqual(e.unit.fields, {})

    def test_the_fake_bench_sets_what_a_runner_sets(self):
        with testing.FakeBench(unit={"id": "u-1", "part": "Widget", "revision": "B", "serial": "SN-1"}) as bench:
            self.assertEqual(_env.from_environ(bench.environ).unit, UNIT)


class Channel(unittest.TestCase):
    def setUp(self):
        _env.reset()
        self.addCleanup(_env.reset)

    def test_is_shared_within_a_run_and_not_between_runs(self):
        first = _env.Env(endpoint="127.0.0.1:1", run_id="1", run_token="one")
        second = _env.Env(endpoint="127.0.0.1:1", run_id="2", run_token="two")
        channel = _env.channel(first)
        self.assertIs(_env.channel(first), channel)
        self.assertIsNot(_env.channel(second), channel)


if __name__ == "__main__":
    unittest.main()
