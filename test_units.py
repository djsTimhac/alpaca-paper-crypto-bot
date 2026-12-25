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
    SYMBOLS,
    TAKER_FEE_RATE,
    clean_bars,
    compute_pause_state,
    compute_signal,
    display_symbol,
    evaluate_exit,
    iso_z,
    match_round_trips,
    net_trade_pnl,
    normalize_symbol,
    position_target_notional,
    quantity_for_notional,
    update_pause_with_trade,
)
from test_support import (
    API_KEY,
    NOW,
    SECRET_KEY,
    flat_bars,
    forming_bar,
    raw_series,
    rt,
    trend_bars,
)


# ---------------------------------------------------------------------------
# Reine Strategie-Tests
# ---------------------------------------------------------------------------
class StrategyUnitTests(unittest.TestCase):
    def test_signals_buy_sell_hold_and_too_few_bars(self):
        now = NOW
        up = clean_bars(trend_bars(50000.0, "up", end_time=now), now)
        down = clean_bars(trend_bars(2500.0, "down", end_time=now), now)
        flat = clean_bars(flat_bars(100.0, end_time=now), now)

        sig_up = compute_signal("BTC/USD", up)
        sig_down = compute_signal("ETH/USD", down)
        sig_flat = compute_signal("SOL/USD", flat)
        self.assertIsNotNone(sig_up)
        self.assertEqual(sig_up.signal, BUY)
        self.assertGreater(sig_up.sma_short, sig_up.sma_long)
        self.assertAlmostEqual(sig_up.price, 50000.0)
        self.assertEqual(sig_up.bars_used, 60)

        self.assertEqual(sig_down.signal, SELL)
        self.assertLess(sig_down.sma_short, sig_down.sma_long)
        self.assertEqual(sig_flat.signal, HOLD)

        self.assertIsNone(compute_signal("BTC/USD", up[:49]))
        self.assertIsNotNone(compute_signal("BTC/USD", up[:50]))

    def test_forming_bar_is_ignored(self):
        now = NOW
        raw = trend_bars(50000.0, "up", end_time=now) + [forming_bar(now, 1.0)]
        bars = clean_bars(raw, now)
        self.assertEqual(len(bars), 60)
        self.assertAlmostEqual(bars[-1].close, 50000.0)
        sig = compute_signal("BTC/USD", bars)
        self.assertEqual(sig.price, 50000.0)
        # Ohne now-Filter ist die laufende Kerze enthalten:
        self.assertEqual(len(clean_bars(raw)), 61)

    def test_position_sizing_caps_at_five_percent(self):
        self.assertEqual(position_target_notional("100000"), Decimal("5000.00"))
        self.assertEqual(position_target_notional("99817.99"), Decimal("4990.89"))
        self.assertEqual(position_target_notional("0"), Decimal("0.00"))
        self.assertEqual(position_target_notional("-5"), Decimal("0.00"))
        self.assertEqual(quantity_for_notional(Decimal("5000.00"), 50000), Decimal("0.1"))
        price = Decimal("46966.65")
        qty = quantity_for_notional(Decimal("5000.00"), price)
        self.assertLessEqual(qty * price, Decimal("5000.00"))
        self.assertGreater(qty * price, Decimal("4999.99"))
        self.assertLessEqual(len(str(qty).split(".")[1]), 9)
        self.assertEqual(quantity_for_notional(100, 0), Decimal("0"))
        self.assertEqual(quantity_for_notional(0, 100), Decimal("0"))

    def test_exit_rules_and_priority(self):
        reason, change = evaluate_exit(100, 96.0, None)
        self.assertIn("Stop-Loss", reason)
        self.assertEqual(change, Decimal("-0.04"))
        self.assertIsNone(evaluate_exit(100, 96.01, None)[0])
        self.assertIn("Gewinnmitnahme", evaluate_exit(100, 106.0, None)[0])
        self.assertIsNone(evaluate_exit(100, 105.99, None)[0])
        self.assertIsNone(evaluate_exit(100, 103, BUY)[0])
        self.assertIn("Verkaufssignal", evaluate_exit(100, 103, SELL)[0])
        # Stop-Loss hat Vorrang vor Verkaufssignal und Gewinnmitnahme
        self.assertIn("Stop-Loss", evaluate_exit(100, 95, SELL)[0])
        self.assertIn("Gewinnmitnahme", evaluate_exit(100, 107, SELL)[0])
        self.assertIsNone(evaluate_exit(0, 100, SELL)[0])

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
                {"id": "b1", "symbol": "BTC/USD", "side": "buy", "filled_qty": "50", "filled_avg_price": str(entry_price), "filled_at": iso_z(buy_time)},
                {"id": "s1", "symbol": "BTC/USD", "side": "sell", "filled_qty": "49.875", "filled_avg_price": str(exit_price), "filled_at": iso_z(sell_time)},
            ]

        # Gleiches Beispiel wie im Backtest: 5.000 $ Budget bei 100 $ = 50 Coins gekauft,
        # 0,25 % Kaufgebühr -> 49,875 Coins gutgeschrieben; Verkauf bei 100 $ mit 0,25 % Gebühr.
        trades = match_round_trips(orders_for("100", "100", t0, t0 + timedelta(hours=1)))
        self.assertEqual(len(trades), 1)
        trade = trades[0]
        self.assertEqual(trade.qty, Decimal("49.875"))
        self.assertEqual(trade.entry_price, Decimal("100"))
        self.assertEqual(trade.exit_price, Decimal("100"))
        self.assertEqual(trade.realized_pl, Decimal("-24.96875"))
        self.assertEqual(trade.pnl_pct, Decimal("-24.96875") / Decimal("5000.00"))
        self.assertEqual(
            trade.realized_pl,
            net_trade_pnl(Decimal("100"), Decimal("100"), Decimal("49.875")),
        )
        self.assertEqual(net_trade_pnl(Decimal("100"), Decimal("100"), Decimal("49.875"), fee_rate=Decimal("0")), Decimal("0"))

        # Kleiner Bruttogewinn (+0,30 %) wird nach beiden Gebühren zum Verlust (Break-even ab ~ +0,50 %).
        marginal_orders = []
        for i, start in enumerate((NOW - timedelta(hours=3), NOW - timedelta(hours=1))):
            marginal_orders += [
                {"id": f"mb{i}", "symbol": "BTC/USD", "side": "buy", "filled_qty": "50", "filled_avg_price": "100", "filled_at": iso_z(start)},
                {"id": f"ms{i}", "symbol": "BTC/USD", "side": "sell", "filled_qty": "49.875", "filled_avg_price": "100.30", "filled_at": iso_z(start + timedelta(hours=1))},
            ]
        with_fee = match_round_trips(marginal_orders)
        without_fee = match_round_trips(marginal_orders, fee_rate=Decimal("0"))
        self.assertEqual(len(with_fee), 2)
        self.assertEqual(len(without_fee), 2)
        expected_loss = Decimal("49.875") * Decimal("100.30") * (Decimal("1") - TAKER_FEE_RATE) - Decimal("5000")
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
            net_trade_pnl(Decimal("100"), Decimal("100"), Decimal("49.875"), fee_rate=Decimal("1"))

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
        start = datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)
        # Aufwärmphase flach (100), dann minimaler Aufwärtstrend -> Einstieg bei 100,2 (Index 60).
        # Kerze 65 rauscht mit dem Tief auf 95 (Stop-Loss) und schließt bei 100,8, sodass das
        # Kaufsignal bestehen bleibt. Nach dem Ausstieg ist ein Wiedereinstieg erst zur nächsten
        # Kerze möglich (wie im Live-Bot) – also bei Index 66 zu 100,8. Kerze 67 rauscht erneut
        # auf 95 (zweiter Stop-Loss). Danach flach bei 100,8.
        closes = ([100.0] * 60 + [100.2, 100.4, 100.6, 100.8, 101.0, 100.8] + [100.8] * 34)
        raw = raw_series(closes, start, lows={65: 95.0, 67: 95.0})
        window_end = start + timedelta(minutes=15 * len(closes))
        result = backtest.simulate(
            {"BTC/USD": raw},
            window_start=start,
            window_end=window_end,
            start_equity=Decimal("100000"),
        )
        trades = result.trades
        self.assertEqual(len(trades), 3, [(t.entry_time, t.exit_time, t.reason, t.entry_price, t.exit_price) for t in trades])
        first, second, third = trades[0], trades[1], trades[2]

        # Erster und zweiter Trade sind Stop-Loss-Verluste mit exakt -4 % (keine Lücke unter dem Stop)
        self.assertEqual(first.reason, "Stop-Loss")
        self.assertEqual(second.reason, "Stop-Loss")
        self.assertEqual(first.entry_price, Decimal("100.2"))
        self.assertEqual(first.exit_price, Decimal("100.2") * Decimal("0.96"))
        self.assertEqual(second.entry_price, Decimal("100.8"))
        self.assertEqual(second.exit_price, Decimal("100.8") * Decimal("0.96"))
        self.assertLess(first.realized_pl, 0)
        self.assertLess(second.realized_pl, 0)

        crash_time = start + timedelta(minutes=15 * 66)          # Schlusszeit von Kerze 65 (erster Stop-Loss)
        reentry_time = start + timedelta(minutes=15 * 67)        # Schlusszeit von Kerze 66 (Wiedereinstieg)
        second_crash_time = start + timedelta(minutes=15 * 68)   # Schlusszeit von Kerze 67 (zweiter Stop-Loss)
        self.assertEqual(first.entry_time, start + timedelta(minutes=15 * 61))
        self.assertEqual(first.exit_time, crash_time)
        # Kein Wiedereinstieg in derselben Kerze wie der Stop-Loss (der Live-Bot kauft im selben Lauf nicht nach)
        self.assertEqual(second.entry_time, reentry_time)
        self.assertGreater(second.entry_time, first.exit_time)
        self.assertEqual(second.exit_time, second_crash_time)

        # Nach Verlust 2: 4 Stunden Pause für neue Einstiege, danach genau zum Pausenende wieder Einstieg
        pause_until = second_crash_time + timedelta(hours=4)
        self.assertEqual(result.pause_count, 1)
        self.assertEqual(third.entry_time, pause_until)
        for trade in trades:
            self.assertFalse(second_crash_time < trade.entry_time < pause_until)
        self.assertEqual(third.reason, "Backtest-Ende")

        # Positionsgröße nie über 5 % des Startkontos (inkl. Kaufgebühr), Mindestgröße eingehalten
        for trade in trades:
            self.assertLessEqual(trade.cost_basis, Decimal("5000.00"))
            self.assertGreaterEqual(trade.cost_basis, Decimal("10"))
            self.assertLessEqual(trade.qty * trade.entry_price, trade.cost_basis)
            self.assertGreater(trade.fees, 0)
        self.assertLessEqual(first.cost_basis, Decimal("5000.00"))
        self.assertGreater(first.cost_basis, Decimal("4999.99"))

        # Endkapital = Startkapital + Summe der realisierten Ergebnisse
        self.assertEqual(result.end_equity, result.start_equity + sum(t.realized_pl for t in trades))
        self.assertLess(result.max_drawdown, 0)
        self.assertEqual(result.bars_per_symbol, {"BTC/USD": len(closes)})
        self.assertIsNotNone(result.first_bar)
        self.assertIsNotNone(result.last_bar)

        report = backtest.format_report(result, days=30)
        for needle in ("Gesamtergebnis", "Je Markt", "Abgeschlossene Trades", "BTC/USD", "Stop-Loss", "Pausen (4 h)", "Gezahlte Gebühren (0,25 % je Kauf/Verkauf)"):
            self.assertIn(needle, report)

    def test_three_symbols_get_capped_size_and_equal_weight_benchmark(self):
        start = datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)
        raw = {
            "BTC/USD": raw_series([float(40000 + i * 100) for i in range(60)], start),
            "ETH/USD": raw_series([float(2000 + i * 5) for i in range(60)], start),
            "SOL/USD": raw_series([float(80 + i * 0.2) for i in range(60)], start),
        }
        window_end = start + timedelta(minutes=15 * 60)
        result = backtest.simulate(raw, window_start=start, window_end=window_end, start_equity=Decimal("100000"))
        self.assertEqual(len(result.trades), 3)
        self.assertEqual({t.symbol for t in result.trades}, set(SYMBOLS))
        self.assertEqual(len({t.entry_time for t in result.trades}), 1)   # alle drei am selben Signal-Bar
        for trade in result.trades:
            self.assertEqual(trade.reason, "Backtest-Ende")
            self.assertLessEqual(trade.cost_basis, Decimal("5000.00"))
            self.assertGreater(trade.cost_basis, Decimal("4990.00"))
            # 0,25 % Kaufgebühr: netto kommen weniger Coins an als für das Budget gekauft wurden
            self.assertLess(trade.qty * trade.entry_price, trade.cost_basis)
        # Cash nach drei Käufen: 100.000 - 3 * ~5.000
        self.assertGreater(result.end_equity, Decimal("98500"))
        self.assertEqual(len(result.buy_hold), 3)
        self.assertIsNotNone(result.equal_weight_buy_hold)
        self.assertGreater(result.equal_weight_buy_hold, 0)
        self.assertEqual(result.pause_count, 0)

    def test_flat_market_produces_no_trades(self):
        start = datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)
        raw = {s: raw_series([100.0] * 80, start) for s in SYMBOLS}
        result = backtest.simulate(
            raw,
            window_start=start,
            window_end=start + timedelta(minutes=15 * 80),
            start_equity=Decimal("100000"),
        )
        self.assertEqual(result.trades, [])
        self.assertEqual(result.end_equity, Decimal("100000"))
        self.assertEqual(result.pause_count, 0)
        self.assertEqual(result.max_drawdown, 0.0)
        self.assertIn("Keine Trades im Zeitraum", backtest.format_report(result, days=30))

    def test_gap_below_stop_fills_at_open(self):
        start = datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)
        # Kauf beim ersten Aufwärtsbar bei 101 -> Stop 96,96. Die nächste Kerze bleibt knapp darunter
        # (kein Signal), danach öffnet die Kerze mit einer Lücke bei 90 (unter dem Stop).
        closes = [100.0] * 60 + [101.0, 100.9]
        bars = raw_series(closes, start)
        gap_index = len(closes)
        bars.append({"t": iso_z(start + timedelta(minutes=15 * gap_index)), "o": 90.0, "h": 92.0, "l": 89.0, "c": 91.0, "v": 1.0})
        bars += raw_series([91.0] * 10, start + timedelta(minutes=15 * (gap_index + 1)))
        result = backtest.simulate(
            {"BTC/USD": bars},
            window_start=start,
            window_end=start + timedelta(minutes=15 * (gap_index + 11)),
            start_equity=Decimal("100000"),
        )
        self.assertGreaterEqual(len(result.trades), 1)
        first = result.trades[0]
        self.assertEqual(first.reason, "Stop-Loss")
        self.assertEqual(first.entry_price, Decimal("101.0"))
        self.assertEqual(first.exit_price, Decimal("90.0"))   # Lücke: Eröffnungskurs, schlechter als Stop (96,96)
        self.assertLess(first.pnl_pct, Decimal("-0.04"))

    def test_fee_is_charged_on_buy_and_sell(self):
        start = datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)
        # 60 Kerzen flach bei 99,9, danach 10 Kerzen bei 100,0: Kaufsignal bei 100,0,
        # kein Ausstiegssignal, also ein Trade, der zum Backtest-Ende bei 100,0 geschlossen wird.
        closes = [99.9] * 60 + [100.0] * 10
        raw = {"BTC/USD": raw_series(closes, start)}
        window_end = start + timedelta(minutes=15 * len(closes))

        without_fee = backtest.simulate(
            raw, window_start=start, window_end=window_end, start_equity=Decimal("100000"), fee_rate=Decimal("0")
        )
        with_fee = backtest.simulate(raw, window_start=start, window_end=window_end, start_equity=Decimal("100000"))

        self.assertEqual(len(without_fee.trades), 1)
        self.assertEqual(len(with_fee.trades), 1)
        free_trade, trade = without_fee.trades[0], with_fee.trades[0]
        self.assertEqual(free_trade.fees, Decimal("0"))
        self.assertEqual(free_trade.cost_basis, Decimal("5000.00"))
        self.assertEqual(free_trade.qty, Decimal("50"))
        self.assertEqual(free_trade.realized_pl, Decimal("0"))
        self.assertEqual(without_fee.end_equity, Decimal("100000"))

        self.assertEqual(trade.reason, "Backtest-Ende")
        self.assertEqual(trade.entry_price, Decimal("100.0"))
        self.assertEqual(trade.exit_price, Decimal("100.0"))
        # Budget 5.000,00 $ -> 50 Coins gekauft; 0,25 % (12,50 $) wird von der Coin-Menge abgezogen
        self.assertEqual(trade.cost_basis, Decimal("5000.00"))
        self.assertEqual(trade.qty, Decimal("49.875"))
        # Verkauf: 49,875 Coins * 100,00 $ = 4.987,50 $, davon 0,25 % (12,46875 $) Gebühr
        self.assertEqual(trade.fees, Decimal("24.96875"))
        self.assertEqual(trade.realized_pl, Decimal("-24.96875"))
        self.assertEqual(trade.pnl_pct, Decimal("-24.96875") / Decimal("5000.00"))
        self.assertEqual(with_fee.end_equity, Decimal("99975.03125"))
        self.assertEqual(with_fee.end_equity, with_fee.start_equity + trade.realized_pl)
        self.assertEqual(with_fee.pause_count, 0)

        report = backtest.format_report(with_fee, days=30)
        self.assertIn("Gezahlte Gebühren (0,25 % je Kauf/Verkauf)", report)
        self.assertIn("0,25 % Gebühr je Kauf/Verkauf", report)
        self.assertIn("24,97 $", report)
        self.assertIn("0,25 % je Kauf und Verkauf", report)
        self.assertNotIn("Keine Gebühren", report)

        with self.assertRaises(ValueError):
            backtest.simulate(raw, window_start=start, window_end=window_end, fee_rate=Decimal("1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
