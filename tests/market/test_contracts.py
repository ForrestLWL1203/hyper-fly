"""Public metadata only. All responses are synthetic and network-free."""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from fly.market.sources import contracts


def tier(low, maximum):
    return dict(lowerBound=low, maxLeverage=maximum)


BTC = dict(name="BTC", maxLeverage=40, marginTableId=56)
BTC_TABLE = [56, dict(marginTiers=[tier("0.0", 40), tier("150000000.0", 20)])]


class PublicContracts(IsolatedAsyncioTestCase):
    async def test_meta_post_and_exact_coin_table_selection(self):
        data = dict(
            universe=[dict(name="ETH", maxLeverage=25, marginTableId=58), BTC],
            marginTables=[[58, dict(marginTiers=[tier("0.0", 25), tier("10000.010", 10)])], BTC_TABLE],
        )
        response = SimpleNamespace(returncode=0, stdout=json.dumps(data).encode() + b"200")
        with patch.object(contracts.wire.subprocess, "run", return_value=response) as run:
            self.assertEqual(await contracts.fetch_tiers(), [tier("0", "40"), tier("150000000", "20")])
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[-1], "https://api.hyperliquid.xyz/info")
            self.assertEqual(json.loads(cmd[cmd.index("--data") + 1]), {"type": "meta"})
            self.assertEqual(await contracts.fetch_tiers("ETH"), [tier("0", "25"), tier("10000.01", "10")])
            with self.assertRaises(ValueError):
                contracts.wire.fetch(contracts.ENDPOINT, dict(type="meta", user="private"))
            self.assertEqual(run.call_count, 2)

    async def test_network_error_propagates_without_guessing_a_leverage(self):
        with patch.object(contracts.wire, "fetch", side_effect=OSError("HTTP_429")) as fetch:
            with self.assertRaises(ValueError):
                await contracts.fetch_tiers("")
            fetch.assert_not_called()
            with self.assertRaisesRegex(OSError, "HTTP_429"):
                await contracts.fetch_tiers()
            fetch.assert_called_once_with(contracts.ENDPOINT, dict(type="meta"))


class ContractValidation(TestCase):
    def test_implicit_default_and_legacy_missing_id(self):
        for fields in ({}, dict(marginTableId=7)):
            meta = dict(universe=[dict(name="ZEC", maxLeverage=7, **fields)], marginTables=[BTC_TABLE])
            self.assertEqual(contracts._tiers(meta, "ZEC"), [tier("0", "7")])

    def test_ambiguous_and_unavailable_contracts(self):
        for universe in (
            [], [BTC, BTC], [dict(BTC, isDelisted=True)], [dict(BTC, onlyIsolated=True)],
            [dict(BTC, marginMode="noCross")], [dict(BTC, marginMode="strictIsolated")],
            [dict(BTC, marginTableId=False)], [dict(BTC, maxLeverage="40")],
        ):
            with self.subTest(universe=universe), self.assertRaises(ValueError):
                contracts._tiers(dict(universe=universe, marginTables=[BTC_TABLE]), "BTC")

    def test_unknown_or_duplicate_table_must_not_become_single_tier(self):
        for tables in (None, [], [BTC_TABLE, BTC_TABLE], [[56, {}]], [["56", BTC_TABLE[1]]]):
            with self.subTest(tables=tables), self.assertRaises(ValueError):
                contracts._tiers(dict(universe=[BTC], marginTables=tables), "BTC")
        with self.assertRaises(ValueError):
            contracts._tiers(dict(universe=[dict(BTC, marginTableId=25)]), "BTC")

    def test_bad_tier_invalidates_entire_schedule(self):
        for rows in (
            [], [tier("1", 40)], [tier("0", 25)], [tier("0", 40), tier("0.0", 20)],
            [tier("0", 40), tier("10", 20), tier("9", 10)], [tier("0", 40), tier("1", 45)],
            [tier("0", 40), tier("1", False)], [tier("0", 40), tier("1", 0)],
            [tier("0", 40), tier("1e5", 10)],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                contracts._tiers(dict(universe=[BTC], marginTables=[[56, dict(marginTiers=rows)]]), "BTC")
