#!/usr/bin/env python3
"""End-to-End- und CLI-Tests für den Papierkonto-Bot.

Kein echtes Konto nötig: Ein lokaler Fake-Alpaca-Server imitiert Papierkonto,
Positionen, Orders und Kursdaten. Der Produktivcode spricht weiterhin nur mit
https://paper-api.alpaca.markets; ein Test-Adapter leitet die Requests auf localhost um.

`python test_bot.py` startet die gesamte Testsuite (dieses Modul und test_units.py).
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

import bot
from alpaca_client import AlpacaPaperClient
from strategy import BUY, HOLD, SELL, iso_z
from test_support import (
    API_KEY,
    NOW,
    SECRET_KEY,
    FakeAlpaca,
    bars_from_4h,
    closes_buy,
    closes_sell,
    forming_bar,
)


def buy_bars(price: float, end_time: datetime = NOW) -> list[dict]:
    """15-Minuten-Kerzen, deren letzte abgeschlossene 4-Stunden-Kerze ein Kaufsignal (Ausbruch) gibt."""
    return bars_from_4h(closes_buy(price), end_time=end_time)


def sell_bars(price: float, end_time: datetime = NOW) -> list[dict]:
    """15-Minuten-Kerzen, deren letzte abgeschlossene 4-Stunden-Kerze ein Verkaufssignal gibt."""
    return bars_from_4h(closes_sell(price), end_time=end_time)


def hold_bars(price: float, end_time: datetime = NOW) -> list[dict]:
    """15-Minuten-Kerzen ohne Signal (flache 4-Stunden-Kerzen)."""
    return bars_from_4h([price] * 220, end_time=end_time)


# ---------------------------------------------------------------------------
# End-to-End-Läufe gegen den Fake-Alpaca-Server
# ---------------------------------------------------------------------------
class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self._fakes: list[FakeAlpaca] = []
        self.fake = self.new_fake()

    def tearDown(self):
        for fake in self._fakes:
            fake.close()

    def new_fake(self, **kwargs) -> FakeAlpaca:
        fake = FakeAlpaca(**kwargs)
        self._fakes.append(fake)
        return fake

    def run_bot(self, fake: FakeAlpaca | None = None, now: datetime = NOW, client: AlpacaPaperClient | None = None):
        fake = fake or self.fake
        lines: list[str] = []
        client = client or fake.client()
        with tempfile.TemporaryDirectory() as tmp:
            status_path = os.path.join(tmp, "docs", "status.json")
            code = bot.run_once(client, now=now, status_path=status_path, log=lines.append)
            doc = None
            if os.path.exists(status_path):
                with open(status_path, "r", encoding="utf-8") as handle:
                    doc = json.load(handle)
                raw_text = json.dumps(doc, ensure_ascii=False)
            else:
                raw_text = ""
        return code, lines, doc, raw_text

    # -- Tests ---------------------------------------------------------------
    def test_buy_signal_places_order_and_writes_status(self):
        fake = self.fake
        fake.bars["BTC/USD"] = buy_bars(50000.0) + [forming_bar(NOW, 1.0)]
        fake.bars["ETH/USD"] = sell_bars(2500.0)
        fake.bars["SOL/USD"] = hold_bars(100.0)

        code, lines, doc, raw_text = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 1)
        self.assertEqual(set(fake.positions.keys()), {"BTCUSD"})
        self.assertEqual(fake.positions["BTCUSD"]["qty"], Decimal("0.2"))   # 10 % von 100.000 = 10.000 / 50.000
        self.assertEqual(fake.cash, Decimal("90000.0"))

        order = fake.closed_orders[0]
        self.assertEqual(order["symbol"], "BTC/USD")
        self.assertEqual(order["side"], "buy")
        self.assertEqual(order["type"], "market")
        self.assertEqual(order["time_in_force"], "gtc")
        self.assertEqual(order["qty"], "0.2")
        self.assertEqual(order["status"], "filled")

        # Log: nachvollziehbar, maskiert, ohne Secrets und ohne Kontonummer
        self.assertIn("Signale (4-Stunden-Kerzen, nur abgeschlossene Kerzen)", log_text)
        self.assertIn("KAUF (4h-Ausbruch)", log_text)
        self.assertIn("ALPACA_API_KEY=****", log_text)
        self.assertIn("KAUFEN", log_text)
        self.assertIn("VERKAUFEN", log_text)
        self.assertIn("Pause: nicht aktiv", log_text)
        self.assertIn("(10 % des Kontostands)", log_text)
        for forbidden in (API_KEY, SECRET_KEY, "PA-FAKE-0001", "fake-account-id-secret"):
            self.assertNotIn(forbidden, log_text)
            self.assertNotIn(forbidden, raw_text)

        # Statusdatei
        self.assertIsNotNone(doc)
        self.assertEqual(doc["mode"], "paper")
        self.assertTrue(doc["paper_only"])
        self.assertEqual(doc["endpoint"], "paper-api.alpaca.markets")
        self.assertEqual(doc["account"]["equity"], 100000.0)
        self.assertEqual(doc["account"]["cash"], 90000.0)
        self.assertEqual(doc["account"]["positions_count"], 10)
        self.assertFalse(doc["pause"]["active"])
        self.assertTrue(doc["last_run"]["ok"])
        self.assertEqual(len(doc["orders_this_run"]), 1)
        self.assertEqual(doc["orders_this_run"][0]["side"], "buy")
        self.assertEqual(doc["orders_this_run"][0]["status"], "filled")
        self.assertEqual(doc["orders_this_run"][0]["symbol"], "BTC/USD")
        self.assertEqual(doc["orders_this_run"][0]["reason"], "Kaufsignal (4h-Ausbruch)")

        signals = {s["symbol"]: s for s in doc["signals"]}
        self.assertEqual(signals["BTC/USD"]["signal"], BUY)
        self.assertEqual(signals["BTC/USD"]["price"], 50000.0)   # laufende Kerze (1.0) ignoriert
        self.assertEqual(signals["BTC/USD"]["bars_used"], 220)
        self.assertEqual(signals["BTC/USD"]["last_bar_close"], iso_z(NOW))
        self.assertGreater(signals["BTC/USD"]["price"], signals["BTC/USD"]["breakout_high"])
        self.assertGreater(signals["BTC/USD"]["sma20"], signals["BTC/USD"]["sma50"])
        self.assertLess(signals["BTC/USD"]["price"], signals["BTC/USD"]["sma200"] * 1.20)
        self.assertGreater(signals["BTC/USD"]["price"], signals["BTC/USD"]["sma200"])
        self.assertEqual(signals["ETH/USD"]["signal"], SELL)
        self.assertEqual(signals["SOL/USD"]["signal"], HOLD)

        rules = doc["rules"]
        self.assertEqual(rules["max_position_pct"], 10.0)
        self.assertEqual(rules["stop_loss_pct"], 8.0)
        self.assertEqual(rules["trailing_stop_pct"], 8.0)
        self.assertEqual(rules["take_profit_pct"], 25.0)
        self.assertEqual(rules["signal_bar_minutes"], 240)
        self.assertEqual(rules["bar_minutes"], 15)
        self.assertEqual(rules["trend_sma"], 200)
        self.assertEqual(rules["breakout_bars"], 20)
        self.assertEqual(rules["breakout_exit_bars"], 20)

        positions = {p["symbol"]: p for p in doc["positions"]}
        self.assertEqual(positions["BTC/USD"]["managed"], True)
        self.assertEqual(positions["BTC/USD"]["qty"], 0.2)
        self.assertEqual(positions["BTC/USD"]["stop_loss_price"], 46000.0)    # Einstieg 50.000 - 8 %
        self.assertEqual(positions["BTC/USD"]["take_profit_price"], 62500.0)  # Einstieg 50.000 + 25 %
        self.assertEqual(doc["recent_trades"], [])
        self.assertEqual(len(doc["open_orders"]), 0)

    def test_stop_loss_take_profit_and_sell_signal(self):
        fake = self.fake
        fake.set_price("BTC/USD", 50500.0)
        fake.set_price("ETH/USD", 2300.0)
        fake.set_price("SOL/USD", 125.0)
        fake.set_position("BTC/USD", "0.1", "50000")   # +1 % -> Verkaufssignal
        fake.set_position("ETH/USD", "2", "2500")      # exakt -8 % -> Stop-Loss
        fake.set_position("SOL/USD", "50", "100")      # exakt +25 % -> Gewinnmitnahme
        # Zugehörige Käufe in der Order-Historie, damit die Round-Trips rekonstruierbar sind
        fake.seed_filled_order("BTC/USD", "buy", "0.1", "50000", NOW - timedelta(hours=3))
        fake.seed_filled_order("ETH/USD", "buy", "2", "2500", NOW - timedelta(hours=3))
        fake.seed_filled_order("SOL/USD", "buy", "50", "100", NOW - timedelta(hours=3))
        fake.bars["BTC/USD"] = sell_bars(50500.0)                           # SELL-Signal, Hoch seit Einstieg ~51.010
        fake.bars["ETH/USD"] = bars_from_4h([2500.0] * 219 + [2300.0])      # kein Hoch über dem Einstieg
        fake.bars["SOL/USD"] = bars_from_4h([100.0] * 219 + [125.0])        # Hoch 125 -> Trailing-Stop 115

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 3)
        self.assertEqual(fake.positions, {})
        self.assertEqual(fake.cash, Decimal("115900.0"))   # 100.000 + 5.050 + 4.600 + 6.250

        reasons = {a["symbol"]: a["reason"] for a in doc["orders_this_run"]}
        self.assertEqual(reasons["BTC/USD"], "Verkaufssignal (4h-Tief gebrochen)")
        self.assertEqual(reasons["ETH/USD"], "Stop-Loss (-8 %)")
        self.assertEqual(reasons["SOL/USD"], "Gewinnmitnahme (+25 %)")
        self.assertTrue(all(a["side"] == "sell" and a["status"] == "filled" for a in doc["orders_this_run"]))
        self.assertEqual(len(doc["positions"]), 0)
        self.assertEqual(doc["account"]["positions_count"], 0)
        self.assertEqual(doc["last_run"]["orders_placed"], 3)
        # Abgeschlossene Trades werden aus der Order-Historie rekonstruiert
        self.assertEqual(len(doc["recent_trades"]), 3)
        trades = {t["symbol"]: t for t in doc["recent_trades"]}
        # Netto nach 0,25 % Gebühr je Kauf und Verkauf (FIFO aus der Order-Historie):
        # BTC: 0,1 * 50.500 * 0,9975 * 0,9975 - 5.000 = +24,78 $ (+0,50 %)
        # ETH: 2 * 2.300 * 0,9975 * 0,9975 - 5.000 = -422,97 $ (-8,46 %)
        # SOL: 50 * 125 * 0,9975 * 0,9975 - 5.000 = +1.218,79 $ (+24,38 %)
        self.assertAlmostEqual(trades["BTC/USD"]["realized_pl"], 24.78, places=2)
        self.assertAlmostEqual(trades["BTC/USD"]["pnl_pct"], 0.004956, places=6)
        self.assertAlmostEqual(trades["ETH/USD"]["realized_pl"], -422.97, places=2)
        self.assertAlmostEqual(trades["ETH/USD"]["pnl_pct"], -0.084594, places=6)
        self.assertAlmostEqual(trades["SOL/USD"]["realized_pl"], 1218.79, places=2)
        self.assertAlmostEqual(trades["SOL/USD"]["pnl_pct"], 0.243758, places=6)
        self.assertIn("VERKAUF (Stop-Loss (-8 %))", log_text)
        self.assertIn("VERKAUF (Gewinnmitnahme (+25 %))", log_text)
        self.assertIn("VERKAUF (Verkaufssignal (4h-Tief gebrochen))", log_text)

    def test_max_three_positions_and_non_strategy_position(self):
        fake = self.fake
        fake.set_position("BTC/USD", "0.05", "50000")   # +0 %, Wert 2.500
        fake.set_position("LINK/USD", "10", "10")       # fremdes Symbol, +0 %, Wert 100
        fake.prices["LINK/USD"] = 10.0
        fake.cash = Decimal("97400")                       # Equity = 100.000 -> 10 % = 10.000
        fake.bars["BTC/USD"] = buy_bars(50000.0)
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = buy_bars(100.0)

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 1)
        self.assertEqual(fake.closed_orders[0]["symbol"], "ETH/USD")
        self.assertEqual(fake.closed_orders[0]["qty"], "4")   # 10.000 / 2.500
        self.assertEqual(set(fake.positions.keys()), {"BTCUSD", "LINKUSD", "ETHUSD"})
        self.assertIn("maximal 3 offene Positionen erreicht", log_text)
        self.assertIn("nicht Teil der Strategie", log_text)
        self.assertIn("BTC/USD: HALTEN", log_text)
        positions = {p["symbol"]: p for p in doc["positions"]}
        self.assertEqual(len(doc["positions"]), 3)
        self.assertFalse(positions["LINK/USD"]["managed"])
        self.assertIsNone(positions["LINK/USD"]["stop_loss_price"])
        self.assertTrue(positions["ETH/USD"]["managed"])
        self.assertEqual([p["symbol"] for p in doc["positions"]], ["BTC/USD", "ETH/USD", "LINK/USD"])

    def test_pause_after_two_losses_blocks_buys_but_allows_exits_then_expires(self):
        fake = self.fake
        # Zwei Verlusttrades in Folge; letzter Verlust vor 30 Minuten -> Pause bis NOW + 3:30 h
        fake.seed_round_trip("BTC/USD", "0.1", "50000", "48000", NOW - timedelta(hours=3), NOW - timedelta(hours=2))
        fake.seed_round_trip("ETH/USD", "1", "2600", "2500", NOW - timedelta(minutes=90), NOW - timedelta(minutes=30))
        # Offene SOL-Position mit Stop-Loss; der Kauf liegt in der Historie (realistischer Fall)
        fake.seed_filled_order("SOL/USD", "buy", "10", "100", NOW - timedelta(hours=2))
        fake.set_position("SOL/USD", "10", "100")
        fake.set_price("SOL/USD", 90.0)
        fake.bars["BTC/USD"] = buy_bars(50000.0)
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = buy_bars(90.0)

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 1)
        self.assertEqual(fake.closed_orders[-1]["symbol"], "SOL/USD")
        self.assertEqual(fake.closed_orders[-1]["side"], "sell")
        self.assertIn("Pause: AKTIV bis", log_text)
        self.assertIn("Kaufsignal, aber Pause aktiv bis", log_text)
        self.assertNotIn("BTC/USD: KAUF", log_text)
        self.assertIn("SOL/USD: VERKAUF (Stop-Loss (-8 %))", log_text)
        self.assertEqual(len(doc["orders_this_run"]), 1)
        self.assertEqual(doc["orders_this_run"][0]["symbol"], "SOL/USD")
        self.assertTrue(doc["pause"]["active"])
        self.assertEqual(doc["pause"]["consecutive_losses"], 3)   # BTC, ETH, SOL alle Verluste
        self.assertEqual(doc["pause"]["until"], iso_z(NOW + timedelta(hours=4)))

        # Vier Stunden und eine Minute später ist die Pause vorbei -> alle drei Kaufsignale werden gekauft
        now2 = NOW + timedelta(hours=4, minutes=1)
        fake.now = now2
        fake.bars["BTC/USD"] = buy_bars(50000.0, now2)
        fake.bars["ETH/USD"] = buy_bars(2500.0, now2)
        fake.bars["SOL/USD"] = buy_bars(90.0, now2)
        before_posts = fake.post_count()
        code2, lines2, doc2, _ = self.run_bot(now=now2)
        log_text2 = "\n".join(lines2)
        self.assertEqual(code2, 0, log_text2)
        self.assertEqual(fake.post_count() - before_posts, 3)
        self.assertFalse(doc2["pause"]["active"])
        self.assertEqual(sorted(p["symbol"] for p in doc2["positions"]), ["BTC/USD", "ETH/USD", "SOL/USD"])
        self.assertIn("Pause beendet um", log_text2)

    def test_open_orders_protect_symbols_from_duplicate_orders(self):
        fake = self.fake
        fake.set_position("BTC/USD", "0.1", "50000")   # wäre Stop-Loss bei 40000 ... (Stop 46.000)
        fake.set_price("BTC/USD", 40000.0)
        fake.set_position("LINK/USD", "10", "10")
        fake.prices["LINK/USD"] = 10.0
        fake.cash = Decimal("50000")
        fake.add_open_order("BTC/USD", "sell", "0.1", limit_price="55000")   # ... aber offene Order vorhanden
        fake.add_open_order("ETH/USD", "buy", "1", limit_price="2000")        # offene Kauforder
        fake.bars["BTC/USD"] = buy_bars(40000.0)
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = buy_bars(100.0)

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 0)
        self.assertIn("BTC/USD: offene Order vorhanden – Position bleibt in diesem Lauf unangetastet.", log_text)
        self.assertIn("ETH/USD: Kaufsignal, aber offene Order vorhanden – übersprungen.", log_text)
        # 2 Positionen + 1 offene Kauforder = 3 Plätze belegt -> SOL wird nicht gekauft
        self.assertIn("SOL/USD: Kaufsignal, aber maximal 3 offene Positionen erreicht – übersprungen.", log_text)
        self.assertEqual(len(doc["open_orders"]), 2)
        self.assertEqual(doc["orders_this_run"], [])
        symbols_open = {o["symbol"] for o in doc["open_orders"]}
        self.assertEqual(symbols_open, {"BTC/USD", "ETH/USD"})

    def test_cash_limit_prevents_leverage_and_minimum_order_is_respected(self):
        fake = self.fake
        fake.cash = Decimal("40")
        fake.set_position("BTC/USD", "1.9992", "50000")   # Wert 99.960 + Cash 40 = Equity 100.000
        fake.bars["BTC/USD"] = buy_bars(50000.0)          # gehalten -> kein Kauf
        fake.bars["ETH/USD"] = buy_bars(2500.0)           # Kauf, aber nur mit 40 $ Cash (Ziel wäre 10.000)
        fake.bars["SOL/USD"] = hold_bars(100.0)

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 1)
        order = fake.closed_orders[0]
        self.assertEqual(order["symbol"], "ETH/USD")
        self.assertEqual(order["qty"], "0.016")            # 40 / 2500
        self.assertGreaterEqual(fake.cash, Decimal("0"))
        self.assertEqual(fake.cash, Decimal("0.0"))
        self.assertLessEqual(float(order["qty"]) * 2500.0, 40.0)

        # Zweiter Fall: weniger als 10 $ Cash -> unter Alpaca-Mindestordersumme, kein Kauf
        fake2 = self.new_fake()
        fake2.cash = Decimal("5")
        fake2.account_overrides = {"equity": "100000", "cash": "5", "buying_power": "5"}
        fake2.bars["BTC/USD"] = buy_bars(50000.0)
        fake2.bars["ETH/USD"] = buy_bars(2500.0)
        fake2.bars["SOL/USD"] = buy_bars(100.0)
        code2, lines2, doc2, _ = self.run_bot(fake=fake2)
        self.assertEqual(code2, 0)
        self.assertEqual(fake2.post_count(), 0)
        self.assertIn("Mindestordersumme", "\n".join(lines2))
        self.assertEqual(doc2["orders_this_run"], [])

    def test_rejected_order_is_reported_and_other_symbols_continue(self):
        fake = self.fake
        fake.reject_next_order = True
        fake.bars["BTC/USD"] = buy_bars(50000.0)
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = buy_bars(100.0)

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 1)
        self.assertEqual(fake.post_count(), 3)
        self.assertIn("BTC/USD: Kauf fehlgeschlagen", log_text)
        self.assertIn("422", log_text)
        self.assertFalse(doc["last_run"]["ok"])
        self.assertEqual(len(doc["last_run"]["errors"]), 1)
        self.assertIn("BTC/USD", doc["last_run"]["errors"][0])
        self.assertEqual([a["symbol"] for a in doc["orders_this_run"]], ["ETH/USD", "SOL/USD"])
        self.assertEqual(set(fake.positions.keys()), {"ETHUSD", "SOLUSD"})

    def test_blocked_account_places_no_orders(self):
        fake = self.fake
        fake.account_overrides = {"trading_blocked": True}
        fake.bars["BTC/USD"] = buy_bars(50000.0)
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = buy_bars(100.0)
        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 1)
        self.assertEqual(fake.post_count(), 0)
        self.assertIn("nicht handelsbereit", log_text)
        self.assertIn("trading_blocked", log_text)
        self.assertIsNone(doc)

        fake2 = self.new_fake()
        fake2.account_overrides = {"crypto_status": "INACTIVE"}
        code2, lines2, _, _ = self.run_bot(fake=fake2)
        self.assertEqual(code2, 1)
        self.assertEqual(fake2.post_count(), 0)
        self.assertIn("crypto_status=INACTIVE", "\n".join(lines2))

    def test_wrong_api_key_fails_safely_without_leaking(self):
        fake = self.fake
        wrong_key = "PKWRONGKEY000000000"
        wrong_secret = "WRONGSECRET000000000"
        client = fake.client(api_key=wrong_key, secret_key=wrong_secret)
        code, lines, doc, _ = self.run_bot(client=client)
        log_text = "\n".join(lines)
        self.assertEqual(code, 1)
        self.assertEqual(fake.post_count(), 0)
        self.assertIn("Alpaca-API-Fehler 401", log_text)
        self.assertIn("ALPACA_API_KEY", log_text)
        self.assertNotIn(wrong_key, log_text)
        self.assertNotIn(wrong_secret, log_text)
        self.assertIsNone(doc)

    def test_bars_failure_aborts_without_orders(self):
        fake = self.fake
        fake.fail_bars = True
        fake.bars["BTC/USD"] = buy_bars(50000.0)
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = buy_bars(100.0)
        code, lines, _, _ = self.run_bot()
        self.assertEqual(code, 1)
        self.assertEqual(fake.post_count(), 0)
        self.assertIn("Alpaca-API-Fehler 503", "\n".join(lines))

    def test_incomplete_history_yields_no_data_signal(self):
        fake = self.fake
        fake.bars["BTC/USD"] = bars_from_4h(closes_buy(50000.0, n=20))   # nur 20 4h-Kerzen -> NO_DATA
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = buy_bars(100.0)
        code, lines, doc, _ = self.run_bot()
        self.assertEqual(code, 0)
        signals = {s["symbol"]: s for s in doc["signals"]}
        self.assertEqual(signals["BTC/USD"]["signal"], "NO_DATA")
        self.assertIsNone(signals["BTC/USD"]["price"])
        self.assertEqual(signals["BTC/USD"]["bars_used"], 20)
        self.assertIn("zu wenig Daten (20/200 Kerzen)", "\n".join(lines))
        # ETH und SOL werden gekauft, BTC nicht
        self.assertEqual({a["symbol"] for a in doc["orders_this_run"]}, {"ETH/USD", "SOL/USD"})

    def test_sell_signal_during_pause_still_exits(self):
        fake = self.fake
        fake.seed_round_trip("BTC/USD", "0.1", "50000", "48000", NOW - timedelta(hours=3), NOW - timedelta(hours=2))
        fake.seed_round_trip("ETH/USD", "1", "2600", "2500", NOW - timedelta(minutes=90), NOW - timedelta(minutes=30))
        fake.seed_filled_order("BTC/USD", "buy", "0.1", "50000", NOW - timedelta(hours=1))
        fake.set_position("BTC/USD", "0.1", "50000")
        fake.set_price("BTC/USD", 50500.0)
        fake.bars["BTC/USD"] = sell_bars(50500.0)    # Verkaufssignal
        fake.bars["ETH/USD"] = buy_bars(2500.0)
        fake.bars["SOL/USD"] = sell_bars(100.0)

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 1)
        self.assertEqual(fake.closed_orders[-1]["symbol"], "BTC/USD")
        self.assertEqual(fake.closed_orders[-1]["side"], "sell")
        self.assertEqual(doc["orders_this_run"][0]["symbol"], "BTC/USD")
        self.assertIn("Verkaufssignal", doc["orders_this_run"][0]["reason"])
        self.assertTrue(doc["pause"]["active"])
        self.assertEqual(fake.positions, {})

    def test_small_gross_winner_is_net_loss_and_triggers_pause_in_same_run(self):
        fake = self.fake
        # Erster Verlust in der Historie -> Verlustserie 1, noch keine Pause.
        fake.seed_round_trip("BTC/USD", "0.1", "50000", "48000", NOW - timedelta(hours=2), NOW - timedelta(hours=1))
        # Offene ETH-Position: +0,2 % Kursgewinn (brutto +9,98 $), nach 0,25 % Gebühr je Kauf und
        # Verkauf aber ein Verlust -> zweiter Verlust in Folge löst die Pause noch im selben Lauf aus.
        # Wie im Papierkonto: Die Kauforder über 2 ETH bringt nur 1,995 ETH (Kaufgebühr).
        fake.seed_filled_order("ETH/USD", "buy", "2", "2500", NOW - timedelta(hours=2))
        fake.set_position("ETH/USD", "1.995", "2500")
        fake.set_price("ETH/USD", 2505.0)
        fake.bars["BTC/USD"] = buy_bars(50000.0)
        fake.bars["ETH/USD"] = sell_bars(2505.0)    # Verkaufssignal
        fake.bars["SOL/USD"] = buy_bars(100.0)      # Kaufsignal, aber Pause

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 1)                 # nur der ETH-Verkauf, kein neuer Kauf
        self.assertEqual(fake.closed_orders[-1]["symbol"], "ETH/USD")
        self.assertEqual(fake.closed_orders[-1]["side"], "sell")
        self.assertIn("ETH/USD: VERKAUF (Verkaufssignal (4h-Tief gebrochen))", log_text)
        self.assertIn("→ Verlustserie 2/2: Pause bis", log_text)
        self.assertIn("SOL/USD: Kaufsignal, aber Pause aktiv bis", log_text)
        self.assertIn("BTC/USD: Kaufsignal, aber Pause aktiv bis", log_text)
        self.assertNotIn("SOL/USD: KAUF", log_text)
        self.assertTrue(doc["pause"]["active"])
        self.assertEqual(doc["pause"]["consecutive_losses"], 2)
        self.assertEqual(doc["pause"]["until"], iso_z(NOW + timedelta(hours=4)))
        self.assertEqual([a["symbol"] for a in doc["orders_this_run"]], ["ETH/USD"])
        # Historie und Sofort-Update rechnen gleich: 1,995 Coins * 2.505 $ * 0,9975 - 5.000 $ = -15,02 $.
        eth = {t["symbol"]: t for t in doc["recent_trades"]}["ETH/USD"]
        self.assertAlmostEqual(eth["realized_pl"], -15.02, places=2)
        self.assertAlmostEqual(eth["pnl_pct"], -0.003004, places=6)

    def test_trailing_stop_exits_after_high_since_entry(self):
        fake = self.fake
        # Kauf vor 3 Stunden zu 50.000 $; seitdem war das Hoch bei 56.000 $.
        # Trailing-Stop = 56.000 * 0,92 = 51.520 $; Kurs 51.000 $ liegt darunter -> Ausstieg mit +2 %.
        fake.seed_filled_order("BTC/USD", "buy", "0.1", "50000", NOW - timedelta(hours=3))
        fake.set_position("BTC/USD", "0.1", "50000")
        fake.set_price("BTC/USD", 51000.0)
        fake.bars["BTC/USD"] = bars_from_4h([50000.0] * 219 + [51000.0], highs={219: 56000.0})
        fake.bars["ETH/USD"] = hold_bars(2500.0)
        fake.bars["SOL/USD"] = hold_bars(100.0)

        code, lines, doc, _ = self.run_bot()
        log_text = "\n".join(lines)
        self.assertEqual(code, 0, log_text)
        self.assertEqual(fake.post_count(), 1)
        self.assertEqual(fake.closed_orders[-1]["symbol"], "BTC/USD")
        self.assertEqual(fake.closed_orders[-1]["side"], "sell")
        self.assertIn("BTC/USD: VERKAUF (Trailing-Stop (8 % unter Hoch))", log_text)
        self.assertEqual(doc["orders_this_run"][0]["reason"], "Trailing-Stop (8 % unter Hoch)")
        self.assertEqual(fake.positions, {})
        # Gewinn: 0,1 * 51.000 $ * 0,9975 - 0,1 * 50.000 $ / 0,9975 = +74,53 $.
        btc = {t["symbol"]: t for t in doc["recent_trades"]}["BTC/USD"]
        self.assertAlmostEqual(btc["realized_pl"], 74.53, places=2)
        self.assertAlmostEqual(btc["pnl_pct"], 0.014906, places=6)
        self.assertFalse(doc["pause"]["active"])


# ---------------------------------------------------------------------------
# CLI / main()
# ---------------------------------------------------------------------------
class CliTests(unittest.TestCase):
    def test_main_without_secrets_reports_clear_error(self):
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(stdout):
            code = bot.main([])
        output = stdout.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("Fehlende Secrets: ALPACA_API_KEY, ALPACA_SECRET_KEY", output)
        self.assertIn("Settings → Secrets and variables → Actions", output)
        self.assertIn("keine Orders", output)

    def test_main_reads_env_masks_secrets_and_writes_status(self):
        fake = FakeAlpaca()
        try:
            real_now = datetime.now(timezone.utc).replace(microsecond=0)
            fake.now = real_now
            fake.bars["BTC/USD"] = buy_bars(50000.0, real_now)
            fake.bars["ETH/USD"] = sell_bars(2500.0, real_now)
            fake.bars["SOL/USD"] = hold_bars(100.0, real_now)
            with tempfile.TemporaryDirectory() as tmp:
                status_path = os.path.join(tmp, "status.json")
                env = {
                    "ALPACA_API_KEY": API_KEY,
                    "ALPACA_SECRET_KEY": SECRET_KEY,
                    "BOT_STATUS_FILE": status_path,
                }
                stdout = io.StringIO()
                with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch("bot.AlpacaPaperClient", return_value=fake.client()), \
                        redirect_stdout(stdout):
                    code = bot.main([])
                output = stdout.getvalue()
                self.assertEqual(code, 0, output)
                self.assertNotIn(API_KEY, output)
                self.assertNotIn(SECRET_KEY, output)
                self.assertIn("ALPACA_API_KEY=****", output)
                self.assertTrue(os.path.exists(status_path))
                with open(status_path, "r", encoding="utf-8") as handle:
                    doc = json.load(handle)
                self.assertEqual(doc["mode"], "paper")
                self.assertEqual(fake.post_count(), 1)
                self.assertNotIn(API_KEY, json.dumps(doc))
        finally:
            fake.close()


if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite = loader.discover(os.path.dirname(os.path.abspath(__file__)), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    sys.exit(0 if runner.run(suite).wasSuccessful() else 1)
