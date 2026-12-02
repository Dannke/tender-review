from datetime import date, datetime, timezone
from decimal import Decimal
from unittest import TestCase

from procurement.domain import InputError, evaluate, local_moment, money, source_moment


class Rules(TestCase):
    def test_strict_deadline_and_last_day_in_london(self):
        now = source_moment("2026-07-20T09:00:00Z")
        deadline = source_moment("2026-07-23T12:00:00+01:00")
        price = date(2026, 7, 22)
        expectations = {
            "2026-07-22T23:59": "covered",
            "2026-07-23T00:00": "review",
            "2026-07-23T11:59": "review",
            "2026-07-23T12:00": "outside",
            "2026-07-23T12:01": "outside",
            "2026-07-20T10:00": "past",
        }
        for value, expected in expectations.items():
            with self.subTest(value=value):
                self.assertEqual(evaluate(local_moment(value), deadline, price, now).code, expected)
        self.assertEqual(evaluate(local_moment("2026-07-22T11:59"), deadline, None, now).code, "initial")
        self.assertEqual(evaluate(deadline, deadline, price, deadline).code, "expired")

    def test_london_clock_handles_gaps_folds_and_offsets(self):
        for value in ("2026-03-29T01:30", "2026-10-25T01:30", "2026-08-01T10:00+00:00"):
            with self.subTest(value=value), self.assertRaises(InputError):
                local_moment(value)
        self.assertEqual(local_moment("2026-10-25T01:30+01:00"), datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc))
        self.assertEqual(local_moment("2026-10-25T01:30+00:00"), datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            source_moment("2026-07-23T12:00:00")

    def test_currency_and_scale(self):
        self.assertEqual(money("100,00", "GBP"), Decimal("100.00"))
        self.assertEqual(money("101.50", "GBP"), Decimal("101.50"))
        for amount, currency in (("0", "GBP"), ("-1", "GBP"), ("1.555", "GBP"), ("2", "USD"), ("NaN", "GBP")):
            with self.subTest(amount=amount, currency=currency), self.assertRaises(InputError):
                money(amount, currency)
