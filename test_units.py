#!/usr/bin/env python3
"""Unit-Tests für Strategie, Papierendpunkt-Sperre, Client-Schutz und Backtest."""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

import backtest
import bot
from alpaca_client import (
    AlpacaPaperClient,
    LiveTradingBlockedError,
    MissingCredentialsError,
    PAPER_TRADING_BASE_URL,
    assert_paper_endpoint,
)
from strategy import (
    BUY,
    HOLD,
    SELL,
    SIGNAL_BAR_INTERVAL,
    SYMBOLS,
    TAKER_FEE_RATE,
    aggregate_signal_bars,
    clean_bars,
    compute_pause_state,
    compute_signal,
    display_symbol,
    evaluate_exit,
    iso_z,
    match_round_trips,
    net_trade_pnl,
    normalize_symbol,
    open_entry_times,
    peak_price_since,
    position_target_notional,
    quantity_for_notional,
    trailing_stop_price,
    update_pause_with_trade,
)
from test_support import (
    API_KEY,
    NOW,
    SECRET_KEY,
    FOUR_HOURS,
    bars_from_4h,
    closes_buy,
    closes_rise,
    closes_sell,
    forming_bar,
    raw_series,
    rt,
    signal_bars,
)


# ---------------------------------------------------------------------------
# Reine Strategie-Tests
# ---------------------------------------------------------------------------
class StrategyUnitTests(unittest.TestCase):
    def test_signals_buy_sell_hold_and_too_few_bars(self):
        now = NOW
        buy = signal_bars(closes_buy(50000.0), end_time=now)
        sell = signal_bars(closes_sell(2500.0), end_time=now)
        flat = signal_bars([100.0] * 220, end_time=now)

        sig_buy = compute_signal("BTC/USD", buy)
        sig_sell = compute_signal("ETH/USD", sell)
        sig_flat = compute_signal("SOL/USD", flat)
        self.assertIsNotNone(sig_buy)
        self.assertEqual(sig_buy.signal, BUY)
        self.assertGreater(sig_buy.price, sig_buy.breakout_high)
        self.assertGreater(sig_buy.sma_short, sig_buy.sma_long)
        self.assertGreater(sig_buy.price, sig_buy.sma_trend)
        self.assertAlmostEqual(sig_buy.price, 50000.0)
        self.assertEqual(sig_buy.bars_used, 220)
        self.assertEqual(sig_buy.last_bar + SIGNAL_BAR_INTERVAL, now)

        self.assertEqual(sig_sell.signal, SELL)
        self.assertLess(sig_sell.price, sig_sell.breakout_low)
        self.assertEqual(sig_flat.signal, HOLD)

        self.assertIsNone(compute_signal("BTC/USD", buy[:199]))
        self.assertIsNotNone(compute_signal("BTC/USD", buy[:200]))
        self.assertIsNone(compute_signal("BTC/USD", []))

    def test_forming_bar_is_ignored(self):
        raw = bars_from_4h(closes_buy(50000.0), end_time=NOW) + [forming_bar(NOW, 1.0)]
        bars = clean_bars(raw, NOW)
        self.assertEqual(len(bars), 220 * 16)
        sig_bars = aggregate_signal_bars(bars, NOW)
        self.assertEqual(len(sig_bars), 220)
        sig = compute_signal("BTC/USD", sig_bars)
        self.assertEqual(sig.price, 50000.0)
        # Ohne now-Filter enthält die Aggregation die laufende 4-Stunden-Kerze:
        unfinished = aggregate_signal_bars(clean_bars(raw))
        self.assertEqual(len(unfinished), 221)
        self.assertAlmostEqual(unfinished[-1].close, 1.0)

    def test_position_sizing_caps_at_ten_percent(self):
        self.assertEqual(position_target_notional("100000"), Decimal("10000.00"))
        self.assertEqual(position_target_notional("99817.99"), Decimal("9981.79"))
        self.assertEqual(position_target_notional("0"), Decimal("0.00"))
        self.assertEqual(position_target_notional("-5"), Decimal("0.00"))
        self.assertEqual(quantity_for_notional(Decimal("10000.00"), 50000), Decimal("0.2"))
        price = Decimal("46966.65")
        qty = quantity_for_notional(Decimal("10000.00"), price)
        self.assertLessEqual(qty * price, Decimal("10000.00"))
        self.assertGreater(qty * price, Decimal("9999.99"))
        self.assertLessEqual(len(str(qty).split(".")[1]), 9)
        self.assertEqual(quantity_for_notional(100, 0), Decimal("0"))
        self.assertEqual(quantity_for_notional(0, 100), Decimal("0"))

    def test_exit_rules_and_priority(self):
        reason, change = evaluate_exit(100, 92.0, None)
        self.assertEqual(reason, "Stop-Loss (-8 %)")
        self.assertEqual(change, Decimal("-0.08"))
        self.assertIsNone(evaluate_exit(100, 92.01, None)[0])
        self.assertEqual(evaluate_exit(100, 125.0, None)[0], "Gewinnmitnahme (+25 %)")
        self.assertIsNone(evaluate_exit(100, 124.99, None)[0])
        self.assertIsNone(evaluate_exit(100, 103, BUY)[0])
        self.assertEqual(evaluate_exit(100, 103, SELL)[0], "Verkaufssignal (4h-Tief gebrochen)")
        # Stop-Loss hat Vorrang vor Verkaufssignal und Gewinnmitnahme
        self.assertIn("Stop-Loss", evaluate_exit(100, 91, SELL)[0])
        self.assertIn("Gewinnmitnahme", evaluate_exit(100, 126, SELL)[0])
        # Trailing-Stop: 8 % unter dem höchsten Hoch seit Einstieg, nie unter den harten Stop
        self.assertEqual(trailing_stop_price(100), Decimal("92.00"))
        self.assertEqual(trailing_stop_price(100, 100), Decimal("92.00"))
        self.assertEqual(trailing_stop_price(100, 95), Decimal("92.00"))
        self.assertEqual(trailing_stop_price(100, 110), Decimal("101.20"))
        self.assertEqual(evaluate_exit(100, 101.2, None, peak_price=110)[0], "Trailing-Stop (8 % unter Hoch)")
        self.assertIsNone(evaluate_exit(100, 101.21, None, peak_price=110)[0])
        # Auch ein Verkaufssignal schlägt den Trailing-Stop nicht
        self.assertEqual(evaluate_exit(100, 101.2, SELL, peak_price=110)[0], "Trailing-Stop (8 % unter Hoch)")
        self.assertIsNone(evaluate_exit(0, 100, SELL)[0])

    def test_peak_price_since_and_trailing_high(self):
        start = NOW - timedelta(hours=2)
        raw = raw_series([100.0] * 8, start, highs={4: 110.0})
        bars = clean_bars(raw, NOW)
        # Kerzen 18:00 … 19:45 UTC; die Kerze 19:00–19:15 (Index 4) hat das Hoch 110
        since = NOW - timedelta(hours=1)
        self.assertEqual(peak_price_since(bars, since), 110.0)
        self.assertEqual(peak_price_since(bars, start), 110.0)
        self.assertIsNone(peak_price_since(bars, NOW))
        self.assertIsNone(peak_price_since(bars, None))
        # Kauf mitten in der Kerze 19:00–19:15: die Kerze zählt mit, sobald sie nach dem Kauf schließt
        mid_bar_fill = datetime(2026, 12, 24, 19, 0, 5, tzinfo=timezone.utc)
        self.assertEqual(peak_price_since(bars, mid_bar_fill), 110.0)
        # Kauf genau am Schluss der Kerze 19:00–19:15 (19:15:00): diese Kerze zählt nicht mehr
        self.assertEqual(peak_price_since(bars, datetime(2026, 12, 24, 19, 15, 0, tzinfo=timezone.utc)), 100.5)

    def test_open_entry_times_fifo(self):
        t0 = NOW - timedelta(hours=6)
        orders = [
            {"id": "b1", "symbol": "BTC/USD", "side": "buy", "filled_qty": "1", "filled_avg_price": "100", "filled_at": iso_z(t0)},
            {"id": "b2", "symbol": "BTC/USD", "side": "buy", "filled_qty": "1", "filled_avg_price": "110", "filled_at": iso_z(t0 + timedelta(hours=1))},
            {"id": "s1", "symbol": "BTC/USD", "side": "sell", "filled_qty": "1", "filled_avg_price": "120", "filled_at": iso_z(t0 + timedelta(hours=2))},
            {"id": "e1", "symbol": "ETH/USD", "side": "buy", "filled_qty": "2", "filled_avg_price": "50", "filled_at": iso_z(t0)},
            {"id": "es1", "symbol": "ETH/USD", "side": "sell", "filled_qty": "2", "filled_avg_price": "60", "filled_at": iso_z(t0 + timedelta(hours=1))},
        ]
        times = open_entry_times(orders, SYMBOLS)
        # Ältestes noch offenes Lot (FIFO): der erste BTC-Kauf ist verkauft, der zweite noch offen; ETH komplett geschlossen
        self.assertEqual(times, {"BTCUSD": t0 + timedelta(hours=1)})
        self.assertEqual(open_entry_times([], SYMBOLS), {})

    def test_round_trips_fifo(self):
        # Reine FIFO-Logik ohne Gebühren (fee_rate=0), damit die Zuordnung der Lots exakt prüfbar ist.
        t0 = NOW - timedelta(hours=5)
        orders = [
            {"id": "b1", "symbol": "BTCUSD", "side": "buy", "filled_qty": "1", "filled_avg_price": "100", "filled_at": iso_z(t0)},
            {"id": "b2", "symbol": "BTC/USD", "side": "buy", "filled_qty": "1", "filled_avg_price": "120", "filled_at": iso_z(t0 + timedelta(minutes=15))},
            {"id": "b2", "symbol": "BTC/USD", "side": "buy", "filled_qty": "1", "filled_avg_price": "120", "filled_at": iso_z(t0 + timedelta(minutes=15))},  # Duplikat
            {"id": "s1", "symbol": "BTC/USD", "side": "sell", "filled_qty": "1.5", "filled_avg_price": "130", "filled_at": iso_z(t0 + timedelta(hours=1))},
            {"id": "s2", "symbol": "BTCUSD", "side": "sell", "filled_qty": "0.5", "filled_avg_price": "110", "filled_at": iso_z(t0 + timedelta(hours=2))},
            # Fremdes Symbol und stornierte Order ohne Fill werden ignoriert:
            {"id": "x1", "symbol": "DOGE/USD", "side": "buy", "filled_qty": "100", "filled_avg_price": "1", "filled_at": iso_z(t0)},
            {"id": "x2", "symbol": "ETH/USD", "side": "sell", "filled_qty": "0", "filled_avg_price": "0", "status": "canceled", "filled_at": iso_z(t0)},
        ]
        trades = match_round_trips(orders, fee_rate=Decimal("0"))
        self.assertEqual(len(trades), 2)
        first, second = trades
        self.assertEqual(first.symbol, "BTC/USD")
        self.assertEqual(first.qty, Decimal("1.5"))
        self.assertEqual(first.entry_price, (Decimal("100") + Decimal("60")) / Decimal("1.5"))  # FIFO: (100 + 0,5*120) / 1,5
        self.assertEqual(first.realized_pl, Decimal("35"))
        self.assertEqual(first.exit_price, Decimal("130"))
        self.assertEqual(second.qty, Decimal("0.5"))
        self.assertEqual(second.entry_price, Decimal("120"))
        self.assertEqual(second.realized_pl, Decimal("-5"))
        self.assertEqual(second.pnl_pct, Decimal("-5") / Decimal("60"))

    def test_round_trips_deduct_buy_and_sell_fee_like_backtest(self):
        t0 = NOW - timedelta(hours=5)

        def orders_for(entry_price, exit_price, buy_time, sell_time):
            return [
                {"id": "b1", "symbol": "BTC/USD", "side": "buy", "filled_qty": "100", "filled_avg_price": str(entry_price), "filled_at": iso_z(buy_time)},
                {"id": "s1", "symbol": "BTC/USD", "side": "sell", "filled_qty": "99.75", "filled_avg_price": str(exit_price), "filled_at": iso_z(sell_time)},
            ]

        # Gleiches Beispiel wie im Backtest: 10.000 $ Budget bei 100 $ = 100 Coins gekauft,
        # 0,25 % Kaufgebühr -> 99,75 Coins gutgeschrieben; Verkauf bei 100 $ mit 0,25 % Gebühr.
        trades = match_round_trips(orders_for("100", "100", t0, t0 + timedelta(hours=1)))
        self.assertEqual(len(trades), 1)
        trade = trades[0]
        self.assertEqual(trade.qty, Decimal("99.75"))
        self.assertEqual(trade.entry_price, Decimal("100"))
        self.assertEqual(trade.exit_price, Decimal("100"))
        self.assertEqual(trade.realized_pl, Decimal("-49.9375"))
        self.assertEqual(trade.pnl_pct, Decimal("-49.9375") / Decimal("10000.00"))
        self.assertEqual(
            trade.realized_pl,
            net_trade_pnl(Decimal("100"), Decimal("100"), Decimal("99.75")),
        )
        self.assertEqual(net_trade_pnl(Decimal("100"), Decimal("100"), Decimal("99.75"), fee_rate=Decimal("0")), Decimal("0"))

        # Kleiner Bruttogewinn (+0,30 %) wird nach beiden Gebühren zum Verlust (Break-even ab ~ +0,50 %).
        marginal_orders = []
        for i, start in enumerate((NOW - timedelta(hours=3), NOW - timedelta(hours=1))):
            marginal_orders += [
                {"id": f"mb{i}", "symbol": "BTC/USD", "side": "buy", "filled_qty": "100", "filled_avg_price": "100", "filled_at": iso_z(start)},
                {"id": f"ms{i}", "symbol": "BTC/USD", "side": "sell", "filled_qty": "99.75", "filled_avg_price": "100.30", "filled_at": iso_z(start + timedelta(hours=1))},
            ]
        with_fee = match_round_trips(marginal_orders)
        without_fee = match_round_trips(marginal_orders, fee_rate=Decimal("0"))
        self.assertEqual(len(with_fee), 2)
        self.assertEqual(len(without_fee), 2)
        expected_loss = Decimal("99.75") * Decimal("100.30") * (Decimal("1") - TAKER_FEE_RATE) - Decimal("10000")
        self.assertEqual(with_fee[0].realized_pl, expected_loss)
        self.assertLess(with_fee[0].realized_pl, 0)
        self.assertGreater(without_fee[0].realized_pl, 0)
        self.assertEqual(with_fee[1].realized_pl, expected_loss)
        # Zwei solche Bruttogewinne sind netto zwei Verluste -> Pause (wie im Backtest).
        state = compute_pause_state(with_fee, NOW)
        self.assertEqual(state.consecutive_losses, 2)
        self.assertTrue(state.active)
        self.assertEqual(state.pause_until, NOW + timedelta(hours=4))
        self.assertFalse(compute_pause_state(without_fee, NOW).active)

        with self.assertRaises(ValueError):
            match_round_trips(marginal_orders, fee_rate=Decimal("1"))
        with self.assertRaises(ValueError):
            net_trade_pnl(Decimal("100"), Decimal("100"), Decimal("99.75"), fee_rate=Decimal("1"))

    def test_pause_state_and_incremental_update(self):
        t = NOW
        win = rt("BTC/USD", 1, 100, 110, t - timedelta(hours=6), t - timedelta(hours=5))
        loss1 = rt("BTC/USD", 1, 100, 96, t - timedelta(hours=4), t - timedelta(hours=3))
        loss2 = rt("ETH/USD", 1, 100, 95, t - timedelta(hours=2), t - timedelta(hours=1))

        state = compute_pause_state([win, loss1, loss2], t)
        self.assertEqual(state.consecutive_losses, 2)
        self.assertTrue(state.active)
        self.assertEqual(state.pause_until, t - timedelta(hours=1) + timedelta(hours=4))

        # genau am Ende der Pause ist sie beendet
        self.assertFalse(compute_pause_state([win, loss1, loss2], state.pause_until).active)
        # Gewinn setzt die Serie zurück, beendet eine bereits ausgelöste Pause aber nicht vorzeitig
        win2 = rt("SOL/USD", 1, 100, 101, t - timedelta(minutes=40), t - timedelta(minutes=30))
        state_win = compute_pause_state([loss1, loss2, win2], t)
        self.assertEqual(state_win.consecutive_losses, 0)
        self.assertEqual(state_win.pause_until, t - timedelta(hours=1) + timedelta(hours=4))
        self.assertTrue(state_win.active)
        self.assertFalse(compute_pause_state([loss1, loss2, win2], state_win.pause_until).active)
        # Zwei neue Verluste nach dem Gewinn lösen eine neue Pause ab dem zweiten neuen Verlust aus
        new_loss1 = rt("BTC/USD", 1, 100, 99, t - timedelta(minutes=50), t - timedelta(minutes=20))
        new_loss2 = rt("BTC/USD", 1, 100, 99, t - timedelta(minutes=15), t - timedelta(minutes=5))
        renewed = compute_pause_state([loss1, loss2, win2, new_loss1, new_loss2], t)
        self.assertEqual(renewed.consecutive_losses, 2)
        self.assertEqual(renewed.pause_until, t - timedelta(minutes=5) + timedelta(hours=4))
        self.assertTrue(renewed.active)
        # einzelner Verlust pausiert nicht
        only_one = compute_pause_state([win, loss2], t)
        self.assertEqual(only_one.consecutive_losses, 1)
        self.assertFalse(only_one.active)
        # dritter Verlust verlängert die Pause ab dem letzten Verlust
        loss3 = rt("SOL/USD", 1, 100, 99, t - timedelta(minutes=20), t)
        three = compute_pause_state([loss1, loss2, loss3], t)
        self.assertEqual(three.consecutive_losses, 3)
        self.assertEqual(three.pause_until, t + timedelta(hours=4))

        # inkrementelle Fortschreibung wie im Bot-Lauf
        s1 = update_pause_with_trade(compute_pause_state([win], t), Decimal("-5"), t)
        self.assertEqual((s1.consecutive_losses, s1.active), (1, False))
        s2 = update_pause_with_trade(s1, Decimal("-5"), t)
        self.assertEqual((s2.consecutive_losses, s2.active), (2, True))
        self.assertEqual(s2.pause_until, t + timedelta(hours=4))
        s3 = update_pause_with_trade(s2, Decimal("12"), t + timedelta(minutes=15))
        self.assertEqual(s3.consecutive_losses, 0)
        self.assertTrue(s3.active)                       # ausgelöste Pause läuft weiter
        self.assertEqual(s3.pause_until, t + timedelta(hours=4))
        s4 = update_pause_with_trade(s2, Decimal("12"), t + timedelta(hours=5))
        self.assertFalse(s4.active)                      # nach Ablauf inaktiv

    def test_symbol_normalization(self):
        self.assertEqual(normalize_symbol("BTC/USD"), "BTCUSD")
        self.assertEqual(normalize_symbol("btc-usd"), "BTCUSD")
        self.assertEqual(display_symbol("BTCUSD"), "BTC/USD")
        self.assertEqual(display_symbol("LINKUSD"), "LINK/USD")
        self.assertEqual(display_symbol("BTC/USD"), "BTC/USD")


# ---------------------------------------------------------------------------
# Sperre gegen Live-Orders
# ---------------------------------------------------------------------------
class ClientGuardTests(unittest.TestCase):
    def test_assert_paper_endpoint(self):
        assert_paper_endpoint("https://paper-api.alpaca.markets")
        assert_paper_endpoint("https://paper-api.alpaca.markets/")
        for bad in (
            "https://api.alpaca.markets",
            "http://paper-api.alpaca.markets",
            "https://paper-api.alpaca.markets:443",
            "https://paper-api.alpaca.markets/v2",
            "https://paper-api.alpaca.markets.evil.example",
            "https://paper-api.alpaca.markets@evil.example",
            "https://user:pw@paper-api.alpaca.markets",
            "https://paper-api.alpaca.markets?x=1",
            "",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(LiveTradingBlockedError):
                    assert_paper_endpoint(bad)

    def test_client_uses_fixed_paper_endpoint_and_blocks_tampering(self):
        env = {
            "ALPACA_BASE_URL": "https://api.alpaca.markets",
            "APCA_API_BASE_URL": "https://api.alpaca.markets",
            "ALPACA_ENDPOINT": "https://api.alpaca.markets",
            "ALPACA_API_URL": "https://api.alpaca.markets",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            client = AlpacaPaperClient(API_KEY, SECRET_KEY, sleep=lambda _s: None)
        self.assertEqual(client.trading_base_url, PAPER_TRADING_BASE_URL)
        self.assertEqual(client.trading_base_url, "https://paper-api.alpaca.markets")

        # Selbst wenn der Endpunkt im Objekt manipuliert wird, greift die Sperre vor jedem Request.
        client.trading_base_url = "https://api.alpaca.markets"
        with self.assertRaises(LiveTradingBlockedError):
            client.get_account()
        with self.assertRaises(LiveTradingBlockedError):
            client.submit_market_order("BTC/USD", "buy", "0.001")

    def test_missing_credentials_and_safe_repr(self):
        with self.assertRaises(MissingCredentialsError):
            AlpacaPaperClient("", SECRET_KEY)
        with self.assertRaises(MissingCredentialsError):
            AlpacaPaperClient(API_KEY, "   ")
        client = AlpacaPaperClient(API_KEY, SECRET_KEY, sleep=lambda _s: None)
        text = repr(client)
        self.assertNotIn(API_KEY, text)
        self.assertNotIn(SECRET_KEY, text)
        self.assertIn("****", text)
        self.assertIn("paper-api.alpaca.markets", text)

    def test_secret_scrubber(self):
        scrubber = bot.SecretScrubber(API_KEY, SECRET_KEY, "")
        line = scrubber.scrub(f"key={API_KEY} secret={SECRET_KEY} ok")
        self.assertEqual(line, "key=**** secret=**** ok")


# ---------------------------------------------------------------------------
# Backtest
# ---------------------------------------------------------------------------
class BacktestTests(unittest.TestCase):
    def test_pause_after_two_losses_blocks_entries_for_four_hours(self):
        # Gleichmäßig steigende 4h-Kerzen: jede Kerze ist ein Ausbruch (BUY), solange genug Kerzen da sind.
        # Einstieg bei Kerze 199 (Schluss 93,6). Kerze 200 und 201 rauschen mit dem Tief unter den
        # Stop-Loss (-8 %), schließen aber höher -> zwei Stop-Loss-Verluste in Folge.
        # Danach 4 Stunden Pause für neue Käufe, Wiedereinstieg genau zum Pausenende.
        closes = closes_rise(100.0, n=232, step_pct=0.002)
        raw = bars_from_4h(closes, end_time=NOW, lows={200: 85.0, 201: 80.0})
        window_start = NOW - FOUR_HOURS * len(closes)
        result = backtest.simulate(
            {"BTC/USD": raw},
            window_start=window_start,
            window_end=NOW,
            start_equity=Decimal("100000"),
        )
        trades = result.trades
        self.assertEqual(len(trades), 3, [(t.entry_time, t.exit_time, t.reason, t.entry_price, t.exit_price) for t in trades])
        first, second, third = trades[0], trades[1], trades[2]

        def bucket_close(idx: int) -> datetime:
            return NOW - FOUR_HOURS * (len(closes) - 1 - idx)

        # Erster und zweiter Trade sind Stop-Loss-Verluste mit exakt -8 % (keine Lücke unter dem Stop)
        self.assertEqual(first.reason, "Stop-Loss (-8 %)")
        self.assertEqual(second.reason, "Stop-Loss (-8 %)")
        self.assertEqual(first.entry_price, Decimal("93.6"))
        self.assertEqual(first.exit_price, Decimal("93.6") * Decimal("0.92"))
        self.assertEqual(second.entry_price, Decimal("93.8"))
        self.assertEqual(second.exit_price, Decimal("93.8") * Decimal("0.92"))
        self.assertLess(first.realized_pl, 0)
        self.assertLess(second.realized_pl, 0)

        self.assertEqual(first.entry_time, bucket_close(199))
        self.assertEqual(first.exit_time, bucket_close(200))
        # Kein Wiedereinstieg in derselben Kerze wie der Stop-Loss (der Live-Bot kauft im selben Lauf nicht nach)
        self.assertEqual(second.entry_time, bucket_close(200) + timedelta(minutes=15))
        self.assertGreater(second.entry_time, first.exit_time)
        self.assertEqual(second.exit_time, bucket_close(201))

        # Nach Verlust 2: 4 Stunden Pause für neue Einstiege, danach genau zum Pausenende wieder Einstieg
        pause_until = second.exit_time + timedelta(hours=4)
        self.assertEqual(result.pause_count, 1)
        self.assertEqual(third.entry_time, pause_until)
        for trade in trades:
            self.assertFalse(second.exit_time < trade.entry_time < pause_until)
        self.assertEqual(third.reason, "Backtest-Ende")
        self.assertEqual(third.entry_price, Decimal("94.2"))
        self.assertEqual(third.exit_price, Decimal("100.0"))

        # Positionsgröße nie über 10 % des Kontos, Mindestgröße eingehalten
        for trade in trades:
            self.assertLessEqual(trade.cost_basis, Decimal("10000.00"))
            self.assertGreaterEqual(trade.cost_basis, Decimal("10"))
            self.assertLessEqual(trade.qty * trade.entry_price, trade.cost_basis)
            self.assertGreater(trade.fees, 0)
        self.assertGreater(first.cost_basis, Decimal("9999.99"))
        self.assertLessEqual(first.cost_basis, Decimal("10000.00"))

        # Endkapital = Startkapital + Summe der realisierten Ergebnisse
        self.assertEqual(result.end_equity, result.start_equity + sum(t.realized_pl for t in trades))
        self.assertLess(result.max_drawdown, 0)
        self.assertEqual(result.bars_per_symbol, {"BTC/USD": len(raw)})
        self.assertIsNotNone(result.first_bar)
        self.assertIsNotNone(result.last_bar)

        report = backtest.format_report(result, days=38)
        for needle in (
            "Gesamtergebnis",
            "Je Markt",
            "Abgeschlossene Trades",
            "BTC/USD",
            "Stop-Loss",
            "Trailing",
            "10 % pro Position",
            "4-Stunden-Ausbruch",
            "Pausen (4 h)",
            "Gezahlte Gebühren (0,25 % je Kauf/Verkauf)",
        ):
            self.assertIn(needle, report)

    def test_three_symbols_get_capped_size_and_equal_weight_benchmark(self):
        raw = {
            "BTC/USD": bars_from_4h(closes_buy(50000.0), end_time=NOW),
            "ETH/USD": bars_from_4h(closes_buy(2500.0), end_time=NOW),
            "SOL/USD": bars_from_4h(closes_buy(100.0), end_time=NOW),
        }
        window_start = NOW - FOUR_HOURS * 220
        result = backtest.simulate(raw, window_start=window_start, window_end=NOW, start_equity=Decimal("100000"))
        self.assertEqual(len(result.trades), 3)
        self.assertEqual({t.symbol for t in result.trades}, set(SYMBOLS))
        self.assertEqual(len({t.entry_time for t in result.trades}), 1)   # alle drei am selben Signal-Bar
        for trade in result.trades:
            self.assertEqual(trade.reason, "Backtest-Ende")
            self.assertLessEqual(trade.cost_basis, Decimal("10000.00"))
            self.assertGreater(trade.cost_basis, Decimal("9990.00"))
            # 0,25 % Kaufgebühr: netto kommen weniger Coins an als für das Budget gekauft wurden
            self.assertLess(trade.qty * trade.entry_price, trade.cost_basis)
        self.assertEqual(result.trades[0].cost_basis, Decimal("10000.00"))
        # Cash nach drei Käufen: 100.000 - 3 * ~10.000; Endwert nach Verkaufsgebühr etwas darunter
        self.assertLess(result.end_equity, Decimal("100000"))
        self.assertGreater(result.end_equity, Decimal("99600"))
        self.assertEqual(len(result.buy_hold), 3)
        self.assertIsNotNone(result.equal_weight_buy_hold)
        self.assertGreater(result.equal_weight_buy_hold, 0)
        self.assertEqual(result.pause_count, 0)

    def test_flat_market_produces_no_trades(self):
        raw = {s: bars_from_4h([100.0] * 220, end_time=NOW) for s in SYMBOLS}
        result = backtest.simulate(
            raw,
            window_start=NOW - FOUR_HOURS * 220,
            window_end=NOW,
            start_equity=Decimal("100000"),
        )
        self.assertEqual(result.trades, [])
        self.assertEqual(result.end_equity, Decimal("100000"))
        self.assertEqual(result.pause_count, 0)
        self.assertEqual(result.max_drawdown, 0.0)
        self.assertIn("Keine Trades im Zeitraum", backtest.format_report(result, days=30))

    def test_gap_below_stop_fills_at_open(self):
        # Einstieg bei 101,0 -> Stop 92,92. Danach Lücke: die nächste Kerze eröffnet bei 90 (unter dem Stop).
        closes = closes_buy(101.0) + [100.9, 100.9]
        bars = bars_from_4h(closes, end_time=NOW)
        gap_index = len(bars)
        bars.append({"t": iso_z(NOW), "o": 90.0, "h": 92.0, "l": 89.0, "c": 91.0, "v": 1.0})
        bars += raw_series([91.0] * 4, NOW + timedelta(minutes=15))
        window_start = NOW - FOUR_HOURS * len(closes)
        window_end = NOW + timedelta(minutes=15 * 5)
        result = backtest.simulate(
            {"BTC/USD": bars},
            window_start=window_start,
            window_end=window_end,
            start_equity=Decimal("100000"),
        )
        self.assertGreaterEqual(len(result.trades), 1)
        first = result.trades[0]
        self.assertEqual(first.reason, "Stop-Loss (-8 %)")
        self.assertEqual(first.entry_price, Decimal("101.0"))
        self.assertEqual(first.exit_price, Decimal("90.0"))   # Lücke: Eröffnungskurs, schlechter als Stop (92,92)
        self.assertLess(first.pnl_pct, Decimal("-0.08"))
        self.assertEqual(len(bars), gap_index + 1 + 4)

    def test_take_profit_trailing_stop_and_sell_signal(self):
        # BTC: Gewinnmitnahme (+25 %), ETH: Trailing-Stop nach Hoch bei 115, SOL: Verkaufssignal (4h-Tief gebrochen)
        btc = bars_from_4h(closes_buy(100.0) + [100.0], end_time=NOW)
        btc.append({"t": iso_z(NOW), "o": 100.0, "h": 126.0, "l": 99.0, "c": 120.0, "v": 1.0})
        btc += raw_series([120.0] * 4, NOW + timedelta(minutes=15))

        eth = bars_from_4h(closes_buy(100.0) + [100.0], end_time=NOW)
        eth.append({"t": iso_z(NOW), "o": 100.0, "h": 115.0, "l": 100.0, "c": 114.0, "v": 1.0})
        eth.append({"t": iso_z(NOW + timedelta(minutes=15)), "o": 114.0, "h": 114.0, "l": 105.0, "c": 106.0, "v": 1.0})
        eth += raw_series([106.0] * 3, NOW + timedelta(minutes=30))

        sol = bars_from_4h(closes_rise(100.0, n=220) + [95.0], end_time=NOW)

        result = backtest.simulate(
            {"BTC/USD": btc, "ETH/USD": eth, "SOL/USD": sol},
            window_start=NOW - FOUR_HOURS * 222,
            window_end=NOW + timedelta(minutes=15 * 5),
            start_equity=Decimal("100000"),
        )
        trades = {t.symbol: t for t in result.trades}
        self.assertEqual(len(result.trades), 3, [(t.symbol, t.reason, t.entry_price, t.exit_price) for t in result.trades])

        tp = trades["BTC/USD"]
        self.assertEqual(tp.reason, "Gewinnmitnahme (+25 %)")
        self.assertEqual(tp.entry_price, Decimal("100.0"))
        self.assertEqual(tp.exit_price, Decimal("125.0"))
        self.assertEqual(tp.exit_time, NOW + timedelta(minutes=15))
        self.assertGreater(tp.realized_pl, 0)

        trail = trades["ETH/USD"]
        self.assertEqual(trail.reason, "Trailing-Stop (8 % unter Hoch)")
        self.assertEqual(trail.entry_price, Decimal("100.0"))
        self.assertEqual(trail.exit_price, Decimal("105.8"))   # 8 % unter dem Hoch 115,0
        self.assertEqual(trail.exit_time, NOW + timedelta(minutes=30))
        self.assertGreater(trail.realized_pl, 0)

        sell = trades["SOL/USD"]
        self.assertEqual(sell.reason, "Verkaufssignal (4h-Tief gebrochen)")
        self.assertEqual(sell.entry_price, Decimal("96.0"))
        self.assertEqual(sell.exit_price, Decimal("95.0"))
        self.assertEqual(sell.exit_time, NOW)
        self.assertEqual(sell.entry_time, NOW - FOUR_HOURS * 21)
        self.assertLess(sell.realized_pl, 0)
        self.assertEqual(result.pause_count, 0)

    def test_fee_is_charged_on_buy_and_sell(self):
        # Aufwärtstrend mit Ausbruch bei 100,0, danach zwei flache 4h-Kerzen: ein Trade, der zum
        # Backtest-Ende bei 100,0 geschlossen wird.
        closes = closes_buy(100.0) + [100.0, 100.0]
        raw = {"BTC/USD": bars_from_4h(closes, end_time=NOW)}
        window_start = NOW - FOUR_HOURS * len(closes)

        without_fee = backtest.simulate(
            raw, window_start=window_start, window_end=NOW, start_equity=Decimal("100000"), fee_rate=Decimal("0")
        )
        with_fee = backtest.simulate(raw, window_start=window_start, window_end=NOW, start_equity=Decimal("100000"))

        self.assertEqual(len(without_fee.trades), 1)
        self.assertEqual(len(with_fee.trades), 1)
        free_trade, trade = without_fee.trades[0], with_fee.trades[0]
        self.assertEqual(free_trade.fees, Decimal("0"))
        self.assertEqual(free_trade.cost_basis, Decimal("10000.00"))
        self.assertEqual(free_trade.qty, Decimal("100"))
        self.assertEqual(free_trade.realized_pl, Decimal("0"))
        self.assertEqual(without_fee.end_equity, Decimal("100000"))

        self.assertEqual(trade.reason, "Backtest-Ende")
        self.assertEqual(trade.entry_price, Decimal("100.0"))
        self.assertEqual(trade.exit_price, Decimal("100.0"))
        # Budget 10.000,00 $ -> 100 Coins gekauft; 0,25 % (25,00 $) wird von der Coin-Menge abgezogen
        self.assertEqual(trade.cost_basis, Decimal("10000.00"))
        self.assertEqual(trade.qty, Decimal("99.75"))
        # Verkauf: 99,75 Coins * 100,00 $ = 9.975,00 $, davon 0,25 % (24,9375 $) Gebühr
        self.assertEqual(trade.fees, Decimal("49.9375"))
        self.assertEqual(trade.realized_pl, Decimal("-49.9375"))
        self.assertEqual(trade.pnl_pct, Decimal("-49.9375") / Decimal("10000.00"))
        self.assertEqual(with_fee.end_equity, Decimal("99950.0625"))
        self.assertEqual(with_fee.end_equity, with_fee.start_equity + trade.realized_pl)
        self.assertEqual(with_fee.pause_count, 0)

        report = backtest.format_report(with_fee, days=30)
        self.assertIn("Gezahlte Gebühren (0,25 % je Kauf/Verkauf)", report)
        self.assertIn("0,25 % Gebühr je Kauf/Verkauf", report)
        self.assertIn("49,94 $", report)
        self.assertIn("0,25 % je Kauf und Verkauf", report)
        self.assertNotIn("Keine Gebühren", report)

        with self.assertRaises(ValueError):
            backtest.simulate(raw, window_start=window_start, window_end=NOW, fee_rate=Decimal("1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
