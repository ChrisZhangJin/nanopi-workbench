import unittest

from durafmt import humanize, parse_duration, short_clock


class HoldoutLimitTests(unittest.TestCase):
    def test_zero_and_negative_durations(self):
        self.assertEqual(humanize(0), "0s")
        with self.assertRaises(ValueError):
            humanize(-1)
        with self.assertRaises(ValueError):
            short_clock(-30)

    def test_parse_rejects_malformed_text(self):
        for bad in ("", "   ", "5", "h", "5x", "1h oops", "1.5h"):
            with self.subTest(text=bad):
                with self.assertRaises(ValueError):
                    parse_duration(bad)

    def test_parse_units_are_case_insensitive(self):
        self.assertEqual(parse_duration("  1H  30M "), 5400)
        self.assertEqual(parse_duration("4s3m2h1D"), 93784)

    def test_clock_hours_are_not_wrapped(self):
        self.assertEqual(short_clock(360000), "100:00:00")
        self.assertEqual(short_clock(0), "00:00")
        self.assertEqual(short_clock(3600), "1:00:00")


if __name__ == "__main__":
    unittest.main()
