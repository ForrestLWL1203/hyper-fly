"""Saved CPI release pages, with synthetic data in the BLS Table A layout."""

import unittest
from datetime import UTC, datetime

from fly.news.sources.bls import parse_cpi_page


def page(month="November", published="Thursday, December 10, 2026"):
    label = month[:3] + ".<br>2026"
    months = (
        ["May", "Jun.", "Jul.", "Aug.", "Sep.", "Oct."]
        if month == "November"
        else ["Jan.", "Feb.", "Mar.", "Apr.", "May", "Jun."]
    )
    header = "".join(f"<th>{m}<br>2026</th>" for m in months)
    prior = "<td>1.0</td>" * 6
    return f"""
        <pre>Transmission of material in this release is embargoed until
        8:30 a.m. (ET) {published} USDL-26-0000
        CONSUMER PRICE INDEX – {month.upper()} 2026</pre>
        <table><caption>Table A. Percent changes in CPI for All Urban Consumers (CPI-U):
        U.S. city average</caption>
        <thead><tr><th rowspan="2"></th>
        <th colspan="7">Seasonally adjusted changes from preceding month</th>
        <th rowspan="2">Un-<br>adjusted<br>12-mos.<br>ended<br>{label}</th></tr>
        <tr>{header}<th>{label}</th></tr></thead>
        <tbody><tr><th>All items</th>{prior}<td>&minus;0.8</td><td>2.5</td></tr>
        <tr><th>Food</th>{prior}<td>0.4</td><td>4.4</td></tr>
        <tr><th>All items less food and energy</th>{prior}<td>0.0</td><td>2.2</td></tr></tbody>
        </table><table><tr><th>All items</th><td>42.0</td></tr></table>
    """.encode()


class CpiPageTests(unittest.TestCase):
    def test_release_date_is_distinct_from_reference_month(self):
        (row,) = parse_cpi_page(page())
        self.assertEqual((row["topic"], row["period"]), ("CPI", "2026-11"))
        self.assertEqual(row["values"], dict(mom="-0.8", yoy="2.5", core_mom="0.0", core_yoy="2.2"))
        self.assertEqual(
            row["published_ms"], int(datetime(2026, 12, 10, 13, 30, tzinfo=UTC).timestamp()) * 1000
        )
        (summer,) = parse_cpi_page(page("July", "Wednesday, August 12, 2026"))
        self.assertEqual(
            summer["published_ms"], int(datetime(2026, 8, 12, 12, 30, tzinfo=UTC).timestamp()) * 1000
        )

    def test_invalid_or_ambiguous_layout_never_yields_a_release(self):
        for old, new in [
            (b"(ET)", b"(CT)"),
            (b"Thursday", b"Friday"),
            (b"NOVEMBER", b"OCTOBER"),
            (b"Table A.", b"Table B."),
            (b"12-mos.", b"6-mos."),
            (b"Nov.", b"Sep."),
            (b"2.2", b"--"),
            (b"All items less food and energy", b"All items"),
            (b"<td>2.5</td>", b""),
            (b"embargoed until", b"released"),
        ]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                parse_cpi_page(page().replace(old, new, 1))
