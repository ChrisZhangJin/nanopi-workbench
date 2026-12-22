import unittest

from durafmt import humanize, parse_duration, short_clock


class PublicBasicTests(unittest.TestCase):
    def test_humanize_skips_zero_units(self):
        self.assertEqual(humanize(3661), "1h 1m 1s")
        self.assertEqual(humanize(90000), "1d 1h")
        self.assertEqual(humanize(120), "2m")

    def test_parse_with_and_without_spaces(self):
        self.assertEqual(parse_duration("1h30m"), 5400)
        self.assertEqual(parse_duration("2d 5s"), 172805)

    def test_short_clock_padding(self):
        self.assertEqual(short_clock(3725), "1:02:05")
        self.assertEqual(short_clock(65), "01:05")


if __name__ == "__main__":
    unittest.main()
