import unittest

from deadline import deadline_utc


class DeadlineTests(unittest.TestCase):
    def test_western_deadline_crosses_midnight(self):
        result = deadline_utc("2026-12-31T20:00:00-09:00")
        self.assertEqual(result.isoformat(), "2027-01-01T05:00:00+00:00")

    def test_utc_stays_put(self):
        result = deadline_utc("2027-01-01T05:00:00+00:00")
        self.assertEqual(result.isoformat(), "2027-01-01T05:00:00+00:00")

    def test_half_hour_offset(self):
        result = deadline_utc("2027-01-01T10:30:00+05:30")
        self.assertEqual(result.isoformat(), "2027-01-01T05:00:00+00:00")

    def test_missing_offset(self):
        with self.assertRaises(ValueError):
            deadline_utc("2027-01-01T05:00:00")


if __name__ == "__main__":
    unittest.main()
