"""How the client reads Retry-After."""

import calendar
import math
import unittest

from lexq import _retry

# 2026-11-10 00:00:00 UTC, in seconds since 1970.
NOW = float(calendar.timegm((2026, 11, 10, 0, 0, 0)))


class RetryAfterTest(unittest.TestCase):
    def test_reads_a_whole_number_of_seconds(self) -> None:
        for value, seconds in (("0", 0.0), ("5", 5.0), ("  7\t", 7.0), ("007", 7.0), ("1" + "0" * 18, math.inf),
                               ("9" * 5000, math.inf)):
            with self.subTest(value=value[:20]):
                self.assertEqual(_retry.seconds_asked(value, NOW), seconds)

    def test_reads_the_three_date_forms_rfc_9110_has_a_recipient_accept(self) -> None:
        for value in ("Tue, 10 Nov 2026 00:00:05 GMT", "Tuesday, 10-Nov-26 00:00:05 GMT", "Tue Nov 10 00:00:05 2026"):
            with self.subTest(value=value):
                self.assertEqual(_retry.seconds_asked(value, NOW), 5.0)
        self.assertEqual(_retry.seconds_asked("Tue Nov  1 00:00:05 2026", NOW), 0.0)

    def test_a_date_in_the_past_asks_for_no_wait(self) -> None:
        self.assertEqual(_retry.seconds_asked("Thu, 01 Jan 1970 00:00:00 GMT", NOW), 0.0)

    def test_a_leap_second_is_read_and_an_impossible_time_or_date_is_not(self) -> None:
        self.assertEqual(_retry.seconds_asked("Tue, 10 Nov 2026 00:00:60 GMT", NOW), 60.0)
        for value in ("Tue, 10 Nov 2026 24:00:00 GMT", "Tue, 10 Nov 2026 00:60:00 GMT", "Tue, 10 Nov 2026 00:00:61 GMT",
                      "Tue, 31 Nov 2026 00:00:00 GMT", "Tue, 29 Feb 2026 00:00:00 GMT", "Tue, 00 Nov 2026 00:00:00 GMT"):
            with self.subTest(value=value):
                self.assertIsNone(_retry.seconds_asked(value, NOW))

    def test_a_two_digit_year_more_than_50_years_ahead_is_read_in_the_past(self) -> None:
        # From 2026, 76 is 2076, 50 years ahead, and 77 is 1977, since 2077 is more than 50 ahead.
        in_2076 = calendar.timegm((2076, 11, 10, 0, 0, 5)) - NOW
        self.assertEqual(_retry.seconds_asked("Sunday, 10-Nov-76 00:00:05 GMT", NOW), in_2076)
        self.assertEqual(_retry.seconds_asked("Sunday, 10-Nov-77 00:00:05 GMT", NOW), 0.0)

    def test_a_value_in_no_such_form_is_no_retry_after(self) -> None:
        for value in ("", "-1", "+1", "1.5", "5s", "soon", "\N{ARABIC-INDIC DIGIT FIVE}", "Tue, 10 Nov 2026 00:00:05 UTC",
                      "tue, 10 Nov 2026 00:00:05 GMT", "Tue, 10 Nov 2026 00:00:05 +0000", "Tue, 10 Nov 26 00:00:05 GMT",
                      "10 Nov 2026 00:00:05 GMT"):
            with self.subTest(value=value):
                self.assertIsNone(_retry.seconds_asked(value, NOW))


if __name__ == "__main__":
    unittest.main()
