#!/usr/bin/env python3
"""Ein Lauf des Alpaca-Papierkonto-Bots: Daten holen, Regeln prüfen, Orders setzen, Status schreiben.

Der Bot speichert keinen eigenen Zustand. Positionen, offene Orders und die
Order-Historie (für Verlustserie/Pause) kommen bei jedem Lauf direkt aus dem
Alpaca-Papierkonto.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from alpaca_client import (
    AlpacaError,
    AlpacaPaperClient,
    PAPER_TRADING_BASE_URL,
    PAPER_TRADING_HOST,
    assert_paper_endpoint,
)
from formatting import fmt_dt, fmt_pct, fmt_price, fmt_qty, fmt_usd, render_table
from strategy import (
    BAR_MINUTES,
    BREAKOUT_BARS,
    BREAKOUT_EXIT_BARS,
    BUY,
    HISTORY_LOOKBACK,
    HOLD,
    LOSS_STREAK_LIMIT,
    MAX_OPEN_POSITIONS,
    MAX_POSITION_PCT,
    MIN_ORDER_NOTIONAL_USD,
    PAUSE_DURATION,
    SELL,
    SIGNAL_BAR_INTERVAL,
    SIGNAL_BAR_MINUTES,
    SIGNAL_LOOKBACK,
    SMA_LONG,
    SMA_SHORT,
    STOP_LOSS_PCT,
    SYMBOLS,
    TAKE_PROFIT_PCT,
    TRAILING_STOP_PCT,
    TREND_SMA,
    PauseState,
    RoundTrip,
    SignalResult,
    aggregate_signal_bars,
    clean_bars,
    compute_pause_state,
    compute_signal,
    display_symbol,
    evaluate_exit,
    format_decimal,
    is_open_order,
    iso_z,
    match_round_trips,
    net_trade_pnl,
    normalize_symbol,
    open_entry_times,
    parse_utc,
    peak_price_since,
    position_target_notional,
    quantity_for_notional,
    trailing_stop_price,
    update_pause_with_trade,
)

STATUS_FILE = Path(__file__).resolve().parent / "docs" / "status.json"
SIGNAL_WORDS = {BUY: "KAUFEN", SELL: "VERKAUFEN", HOLD: "HALTEN"}


class SecretScrubber:
    """Ersetzt bekannte Geheimnisse in jeder Logzeile durch '****'."""

    def __init__(self, *secrets: str | None):
        self._secrets = [s.strip() for s in secrets if s and s.strip()]

    def scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "****")
        return text


def _dec(value: Any, default: str = "0") -> Decimal:
    if value is None or value == "":
        return Decimal(default)
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(default)
    return result if result.is_finite() else Decimal(default)


def _flt(value: Any, ndigits: int = 2) -> float | None:
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return round(result, ndigits)


def _signal_word(sig: SignalResult | None) -> str:
    if sig is None:
        return "keine Daten"
    return SIGNAL_WORDS.get(sig.signal, sig.signal)


def _action_record(now: datetime, symbol: str, side: str, qty: Decimal, reason: str, estimated_notional: Decimal, order: dict[str, Any]) -> dict[str, Any]:
    filled_qty = _dec(order.get("filled_qty"))
    filled_price = _dec(order.get("filled_avg_price"))
    return {
        "time": iso_z(now),
        "symbol": symbol,
        "side": side,
        "qty": _flt(qty, 9),
        "reason": reason,
        "estimated_notional_usd": _flt(estimated_notional, 2),
        "status": str(order.get("status") or "unbekannt"),
        "filled_qty": _flt(filled_qty, 9),
        "filled_avg_price": _flt(filled_price, 6) if filled_price > 0 else None,
    }


def run_once(
    client: AlpacaPaperClient,
    now: datetime | None = None,
    status_path: str | os.PathLike | None = None,
    log: Callable[[str], None] = print,
) -> int:
    """Einen vollständigen Bot-Lauf ausführen. Rückgabe: 0 = ok, 1 = Fehler."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    log("")
    log(f"=== Alpaca-Papierkonto-Bot · Lauf {fmt_dt(now)} ===")
    log(f"Modus: PAPER ({PAPER_TRADING_BASE_URL}) – Live-Orders sind im Code gesperrt.")
    log("Zugang: ALPACA_API_KEY=****, ALPACA_SECRET_KEY=**** (maskiert)")
    try:
        assert_paper_endpoint(client.trading_base_url)
        return _run(client, now, status_path, log)
    except AlpacaError as exc:
        log(f"FEHLER: {exc}")
        return 1


def _run(
    client: AlpacaPaperClient,
    now: datetime,
    status_path: str | os.PathLike | None,
    log: Callable[[str], None],
) -> int:
    # 1) Kontodaten lesen und Handelsbereitschaft prüfen
    account = client.get_account()
    status = str(account.get("status") or "").upper()
    crypto_status = str(account.get("crypto_status") or "").upper()
    equity = _dec(account.get("equity"))
    cash = _dec(account.get("cash"))
    buying_power = _dec(account.get("buying_power"))
    currency = str(account.get("currency") or "USD")
    log(
        f"Konto: Status {status or '?'} · Krypto {crypto_status or '?'} · Kontostand {fmt_usd(equity)}"
        f" · Cash {fmt_usd(cash)} · Kaufkraft {fmt_usd(buying_power)}"
    )
    blockers = []
    if status != "ACTIVE":
        blockers.append(f"Kontostatus {status or 'unbekannt'}")
    if account.get("trading_blocked"):
        blockers.append("trading_blocked")
    if account.get("account_blocked"):
        blockers.append("account_blocked")
    if account.get("trade_suspended_by_user"):
        blockers.append("trade_suspended_by_user")
    if crypto_status != "ACTIVE":
        blockers.append(f"crypto_status={crypto_status or 'unbekannt'}")
    if blockers:
        log("FEHLER: Konto ist nicht handelsbereit (" + ", ".join(blockers) + "). Es werden keine Orders gesetzt.")
        return 1

    # 2) Zustand vollständig aus dem Alpaca-Konto lesen (kein lokaler Zustand)
    positions_by_key: dict[str, dict[str, Any]] = {}
    for pos in client.get_positions():
        if _dec(pos.get("qty")) <= 0:
            continue
        positions_by_key[normalize_symbol(pos.get("symbol"))] = pos
    open_orders = [o for o in client.get_open_orders() if is_open_order(o)]
    closed_orders = client.get_closed_orders(after=now - HISTORY_LOOKBACK)

    open_keys = {normalize_symbol(o.get("symbol")) for o in open_orders if o.get("symbol")}
    pending_buy_keys = {
        normalize_symbol(o.get("symbol"))
        for o in open_orders
        if str(o.get("side") or "").lower() == "buy"
        and normalize_symbol(o.get("symbol")) not in positions_by_key
    }
    strategy_keys = {normalize_symbol(s) for s in SYMBOLS}

    trades: list[RoundTrip] = match_round_trips(closed_orders, SYMBOLS)
    pause: PauseState = compute_pause_state(trades, now)
    entry_times = open_entry_times(closed_orders, SYMBOLS)

    # 3) Kursdaten und Signale (4-Stunden-Kerzen aus 15-Minuten-Kerzen)
    raw_bars = client.get_bars(list(SYMBOLS), now - SIGNAL_LOOKBACK, now)
    raw_by_key = {normalize_symbol(k): v for k, v in raw_bars.items()}
    bars_by_symbol = {
        sym: clean_bars(raw_by_key.get(normalize_symbol(sym), []), now) for sym in SYMBOLS
    }
    signal_bars_by_symbol = {
        sym: aggregate_signal_bars(bars_by_symbol[sym], now) for sym in SYMBOLS
    }
    signals: dict[str, SignalResult | None] = {
        sym: compute_signal(sym, signal_bars_by_symbol[sym]) for sym in SYMBOLS
    }

    log("Signale (4-Stunden-Kerzen, nur abgeschlossene Kerzen):")
    signal_rows = []
    for sym in SYMBOLS:
        sig = signals[sym]
        if sig is None:
            signal_rows.append(
                [
                    sym,
                    "–",
                    "–",
                    "–",
                    f"zu wenig Daten ({len(signal_bars_by_symbol[sym])}/{TREND_SMA} Kerzen) – kein Trade",
                ]
            )
        else:
            detail = f"{_signal_word(sig)} · Kerze bis {fmt_dt(sig.last_bar + SIGNAL_BAR_INTERVAL, with_date=False)}"
            signal_rows.append(
                [sym, fmt_price(sig.price), fmt_price(sig.sma_short), fmt_price(sig.sma_long), detail]
            )
    log(render_table(["Symbol", "Kurs", "SMA 20", "SMA 50", "Signal"], signal_rows, ["l", "r", "r", "r", "l"]))

    if pause.active:
        if pause.consecutive_losses >= LOSS_STREAK_LIMIT:
            pause_detail = f"{pause.consecutive_losses} Verlusttrades in Folge"
        else:
            pause_detail = "ausgelöst durch 2 Verlusttrades in Folge"
        log(
            f"Pause: AKTIV bis {fmt_dt(pause.pause_until)} ({pause_detail})"
            " – keine neuen Käufe. Stop-Loss, Trailing-Stop, Gewinnmitnahme und Verkaufssignale bleiben aktiv."
        )
    else:
        note = ""
        if pause.pause_until is not None and pause.pause_until <= now:
            note = f" (Pause beendet um {fmt_dt(pause.pause_until, with_date=False)})"
        log(f"Pause: nicht aktiv · Verlustserie {pause.consecutive_losses}/{LOSS_STREAK_LIMIT}{note}.")

    # 4) Positionen und offene Orders protokollieren
    log(f"Positionen ({len(positions_by_key)}/{MAX_OPEN_POSITIONS}):")
    if not positions_by_key:
        log("  keine")
    else:
        for key, pos in positions_by_key.items():
            sym = display_symbol(pos.get("symbol"))
            entry = _dec(pos.get("avg_entry_price"))
            current = _dec(pos.get("current_price"))
            change = (current - entry) / entry if entry > 0 and current > 0 else Decimal("0")
            notes = []
            if key not in strategy_keys:
                notes.append("nicht Teil der Strategie, wird nicht verwaltet")
            if key in open_keys:
                notes.append("offene Order vorhanden")
            suffix = (" – " + "; ".join(notes)) if notes else ""
            log(
                f"  {sym}: Menge {fmt_qty(pos.get('qty'))} · Einstieg {fmt_usd(entry)}"
                f" · Aktuell {fmt_usd(current)} · P&L {fmt_pct(change)}{suffix}"
            )

    if open_orders:
        log(f"Offene Orders ({len(open_orders)}):")
        rows = []
        for order in open_orders:
            rows.append(
                [
                    display_symbol(order.get("symbol")),
                    str(order.get("side") or "").upper(),
                    str(order.get("type") or "–"),
                    fmt_qty(order.get("qty")) if order.get("qty") not in (None, "") else "–",
                    fmt_price(order.get("limit_price")) if order.get("limit_price") not in (None, "") else "–",
                    fmt_price(order.get("stop_price")) if order.get("stop_price") not in (None, "") else "–",
                    str(order.get("status") or "–"),
                    fmt_dt(order.get("submitted_at") or order.get("created_at"), with_date=False),
                ]
            )
        log(render_table(["Symbol", "Seite", "Typ", "Menge", "Limit", "Stop", "Status", "Seit"], rows, ["l", "l", "l", "r", "r", "r", "l", "l"]))

    target_notional = position_target_notional(equity)
    log(
        f"Risiko: Ziel max. {fmt_usd(target_notional)} pro Position ({int(MAX_POSITION_PCT * 100)} % des Kontostands)"
        f" · max. {MAX_OPEN_POSITIONS} offene Positionen · kein Hebel."
    )

    # 5) Entscheidungen ausführen
    errors: list[str] = []
    actions: list[dict[str, Any]] = []
    slots_in_use = len(positions_by_key) + len(pending_buy_keys)
    available_cash = cash
    decision_logged = False
    log("Entscheidungen:")

    # 5a) Ausstiege zuerst: Stop-Loss/Trailing-Stop, Gewinnmitnahme, Verkaufssignal
    for sym in SYMBOLS:
        key = normalize_symbol(sym)
        pos = positions_by_key.get(key)
        if pos is None:
            continue
        sig = signals[sym]
        decision_logged = True
        if key in open_keys:
            log(f"  {sym}: offene Order vorhanden – Position bleibt in diesem Lauf unangetastet.")
            continue
        entry = _dec(pos.get("avg_entry_price"))
        current = _dec(pos.get("current_price"))
        if current <= 0 and sig is not None:
            current = Decimal(str(sig.price))
        entry_time = entry_times.get(key)
        peak = peak_price_since(bars_by_symbol[sym], entry_time)
        reason, change = evaluate_exit(entry, current, sig.signal if sig is not None else None, peak_price=peak)
        if reason is None:
            log(f"  {sym}: HALTEN (P&L {fmt_pct(change)}, Signal {_signal_word(sig)}).")
            continue
        qty = _dec(pos.get("qty"))
        if qty <= 0:
            continue
        try:
            order = client.submit_market_order(sym, "sell", format_decimal(qty))
        except AlpacaError as exc:
            message = f"{sym}: Verkauf fehlgeschlagen: {exc}"
            log(f"  FEHLER {message}")
            errors.append(message)
            continue
        order_status = str(order.get("status") or "unbekannt")
        filled_qty = _dec(order.get("filled_qty"))
        filled_price = _dec(order.get("filled_avg_price"))
        is_filled = order_status == "filled" and filled_qty > 0
        estimated = qty * current if current > 0 else Decimal("0")
        actions.append(_action_record(now, sym, "sell", qty, reason, estimated, order))
        log(
            f"  {sym}: VERKAUF ({reason}) · {fmt_qty(qty)} Stück · Market/GTC → {order_status}"
            + (f" zu {fmt_usd(filled_price)}" if filled_price > 0 else "")
        )
        if is_filled:
            slots_in_use = max(0, slots_in_use - 1)
            available_cash += filled_qty * filled_price
            if entry > 0 and filled_price > 0:
                # Netto nach Gebühren wie im Backtest: 0,25 % Verkaufsgebühr vom Erlös,
                # Kaufgebühr steckt in der kleineren Coin-Menge (avg_entry_price = Preis vor Gebühr).
                realized = net_trade_pnl(entry, filled_price, filled_qty)
                pause = update_pause_with_trade(pause, realized, now)
                if pause.active and pause.consecutive_losses >= LOSS_STREAK_LIMIT:
                    log(
                        f"    → Verlustserie {pause.consecutive_losses}/{LOSS_STREAK_LIMIT}:"
                        f" Pause bis {fmt_dt(pause.pause_until)} (keine neuen Käufe)."
                    )
                elif pause.active:
                    log(
                        "    → Verlustserie zurückgesetzt (Gewinntrade);"
                        f" bereits ausgelöste Pause läuft bis {fmt_dt(pause.pause_until)} weiter."
                    )
                elif realized < 0:
                    log(f"    → Verlustserie {pause.consecutive_losses}/{LOSS_STREAK_LIMIT} (Pause ab {LOSS_STREAK_LIMIT} Verlusttrades in Folge).")
                else:
                    log("    → Verlustserie zurückgesetzt (Gewinntrade).")

    # 5b) Einstiege: nur bei Kaufsignal, ohne Pause, mit freiem Platz und ohne Hebel
    for sym in SYMBOLS:
        key = normalize_symbol(sym)
        if key in positions_by_key:
            continue
        sig = signals[sym]
        if sig is None or sig.signal != BUY:
            continue
        decision_logged = True
        if key in open_keys:
            log(f"  {sym}: Kaufsignal, aber offene Order vorhanden – übersprungen.")
            continue
        if pause.active:
            log(f"  {sym}: Kaufsignal, aber Pause aktiv bis {fmt_dt(pause.pause_until)} – übersprungen.")
            continue
        if slots_in_use >= MAX_OPEN_POSITIONS:
            log(f"  {sym}: Kaufsignal, aber maximal {MAX_OPEN_POSITIONS} offene Positionen erreicht – übersprungen.")
            continue
        budget = min(target_notional, available_cash)
        if budget < MIN_ORDER_NOTIONAL_USD:
            log(
                f"  {sym}: Kaufsignal, aber verfügbarer Cash {fmt_usd(available_cash)}"
                " liegt unter der Mindestordersumme von 10 $ – übersprungen."
            )
            continue
        price = Decimal(str(bars_by_symbol[sym][-1].close)) if bars_by_symbol[sym] else Decimal(str(sig.price))
        qty = quantity_for_notional(budget, price)
        estimated = qty * price
        if qty <= 0 or estimated < MIN_ORDER_NOTIONAL_USD:
            log(f"  {sym}: Kaufsignal, aber Ordervolumen {fmt_usd(estimated)} unter 10 $ – übersprungen.")
            continue
        try:
            order = client.submit_market_order(sym, "buy", format_decimal(qty))
        except AlpacaError as exc:
            message = f"{sym}: Kauf fehlgeschlagen: {exc}"
            log(f"  FEHLER {message}")
            errors.append(message)
            continue
        order_status = str(order.get("status") or "unbekannt")
        filled_qty = _dec(order.get("filled_qty"))
        filled_price = _dec(order.get("filled_avg_price"))
        is_filled = order_status == "filled" and filled_qty > 0
        actions.append(_action_record(now, sym, "buy", qty, "Kaufsignal (4h-Ausbruch)", estimated, order))
        share_text = fmt_pct(estimated / equity, sign=False) if equity > 0 else "–"
        log(
            f"  {sym}: KAUF (4h-Ausbruch) · {fmt_qty(qty)} Stück ≈ {fmt_usd(estimated)}"
            f" ({share_text} des Kontos) · Market/GTC → {order_status}"
            + (f" zu {fmt_usd(filled_price)}" if filled_price > 0 else "")
        )
        slots_in_use += 1
        available_cash -= filled_qty * filled_price if is_filled else estimated

    if not decision_logged:
        log("  keine Orders – keine offenen Positionen und keine Kaufsignale.")

    # 6) Nach Orders: Zustand frisch aus Alpaca lesen (für Log und Statusseite)
    final_account = account
    final_positions = positions_by_key
    final_open_orders = open_orders
    final_trades = trades
    final_pause = pause
    final_entry_times = entry_times
    if actions:
        try:
            final_account = client.get_account()
            final_positions = {}
            for pos in client.get_positions():
                if _dec(pos.get("qty")) > 0:
                    final_positions[normalize_symbol(pos.get("symbol"))] = pos
            final_open_orders = [o for o in client.get_open_orders() if is_open_order(o)]
            closed_final = client.get_closed_orders(after=now - HISTORY_LOOKBACK)
            final_trades = match_round_trips(closed_final, SYMBOLS)
            final_entry_times = open_entry_times(closed_final, SYMBOLS)
            final_pause = compute_pause_state(final_trades, now)
        except AlpacaError as exc:
            log(f"Hinweis: Status konnte nach den Orders nicht neu geladen werden ({exc}). Nutze Stand vom Laufbeginn.")
            final_account, final_positions, final_open_orders, final_trades, final_pause = (
                account, positions_by_key, open_orders, trades, pause
            )

    stop_prices: dict[str, Decimal] = {}
    for key, pos in final_positions.items():
        if key not in strategy_keys:
            continue
        entry = _dec(pos.get("avg_entry_price"))
        if entry <= 0:
            continue
        sym = display_symbol(pos.get("symbol"))
        peak = peak_price_since(bars_by_symbol.get(sym, []), final_entry_times.get(key))
        stop_prices[key] = trailing_stop_price(entry, peak)

    final_equity = _dec(final_account.get("equity"))
    final_cash = _dec(final_account.get("cash"))
    final_buying_power = _dec(final_account.get("buying_power"))

    log(
        f"Ergebnis: {len(actions)} Order(s) gesetzt, {len(errors)} Fehler."
        f" Kontostand {fmt_usd(final_equity)} · Cash {fmt_usd(final_cash)} · Positionen {len(final_positions)}/{MAX_OPEN_POSITIONS}."
    )
    if final_pause.active:
        log(f"Pause aktiv bis {fmt_dt(final_pause.pause_until)} – im nächsten Lauf werden keine neuen Käufe gesetzt.")

    # 7) Statusdatei für die GitHub-Pages-Seite schreiben (nie Secrets oder Kontonummern)
    doc = _build_status_doc(
        now=now,
        account=final_account,
        equity=final_equity,
        cash=final_cash,
        buying_power=final_buying_power,
        currency=currency,
        positions_by_key=final_positions,
        open_orders=final_open_orders,
        trades=final_trades,
        pause=final_pause,
        signals=signals,
        signal_bars_by_symbol=signal_bars_by_symbol,
        actions=actions,
        errors=errors,
        stop_prices=stop_prices,
    )
    if status_path is not None:
        try:
            path = Path(status_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            log(f"Status geschrieben: {path}")
        except OSError as exc:
            log(f"FEHLER: Statusdatei konnte nicht geschrieben werden: {exc}")
            return 1
    return 0 if not errors else 1


def _build_status_doc(
    *,
    now: datetime,
    account: dict[str, Any],
    equity: Decimal,
    cash: Decimal,
    buying_power: Decimal,
    currency: str,
    positions_by_key: dict[str, dict[str, Any]],
    open_orders: list[dict[str, Any]],
    trades: list[RoundTrip],
    pause: PauseState,
    signals: dict[str, SignalResult | None],
    signal_bars_by_symbol: dict[str, list[Any]],
    actions: list[dict[str, Any]],
    errors: list[str],
    stop_prices: dict[str, Decimal] | None = None,
) -> dict[str, Any]:
    strategy_keys = {normalize_symbol(s) for s in SYMBOLS}

    signals_out = []
    for sym in SYMBOLS:
        sig = signals[sym]
        if sig is None:
            signals_out.append(
                {
                    "symbol": sym,
                    "price": None,
                    "sma20": None,
                    "sma50": None,
                    "sma200": None,
                    "breakout_high": None,
                    "breakout_low": None,
                    "spread_pct": None,
                    "signal": "NO_DATA",
                    "bars_used": len(signal_bars_by_symbol[sym]),
                    "last_bar": None,
                    "last_bar_close": None,
                }
            )
        else:
            spread = (sig.sma_short - sig.sma_long) / sig.sma_long if sig.sma_long else None
            signals_out.append(
                {
                    "symbol": sym,
                    "price": round(sig.price, 6),
                    "sma20": round(sig.sma_short, 6),
                    "sma50": round(sig.sma_long, 6),
                    "sma200": round(sig.sma_trend, 6),
                    "breakout_high": round(sig.breakout_high, 6),
                    "breakout_low": round(sig.breakout_low, 6),
                    "spread_pct": round(spread * 100.0, 4) if spread is not None else None,
                    "signal": sig.signal,
                    "bars_used": sig.bars_used,
                    "last_bar": iso_z(sig.last_bar),
                    "last_bar_close": iso_z(sig.last_bar + SIGNAL_BAR_INTERVAL),
                }
            )

    positions_out = []
    ordered_keys = [normalize_symbol(s) for s in SYMBOLS] + [
        k for k in positions_by_key if k not in strategy_keys
    ]
    for key in ordered_keys:
        pos = positions_by_key.get(key)
        if pos is None:
            continue
        sym = display_symbol(pos.get("symbol"))
        qty = _dec(pos.get("qty"))
        entry = _dec(pos.get("avg_entry_price"))
        current = _dec(pos.get("current_price"))
        if current <= 0:
            sig = signals.get(sym)
            if sig is not None:
                current = Decimal(str(sig.price))
        market_value = _dec(pos.get("market_value"))
        if market_value <= 0 and qty > 0 and current > 0:
            market_value = qty * current
        upl = _dec(pos.get("unrealized_pl"))
        uplpc = _dec(pos.get("unrealized_plpc"))
        if entry > 0 and current > 0:
            if "unrealized_pl" not in pos:
                upl = (current - entry) * qty
            if "unrealized_plpc" not in pos:
                uplpc = (current - entry) / entry
        managed = key in strategy_keys
        stop_price = None
        target_price = None
        if managed and entry > 0:
            stop_value = None
            if stop_prices is not None:
                stop_value = stop_prices.get(key)
            if stop_value is None or stop_value <= 0:
                stop_value = entry * (Decimal("1") - STOP_LOSS_PCT)
            stop_price = _flt(stop_value.quantize(Decimal("0.0001")), 4)
            target_price = _flt((entry * (Decimal("1") + TAKE_PROFIT_PCT)).quantize(Decimal("0.0001")), 4)
        positions_out.append(
            {
                "symbol": sym,
                "managed": managed,
                "qty": _flt(qty, 9),
                "avg_entry_price": _flt(entry, 6),
                "current_price": _flt(current, 6),
                "market_value": _flt(market_value, 2),
                "unrealized_pl": _flt(upl, 2),
                "unrealized_plpc": _flt(uplpc, 6),
                "pnl_pct": _flt((current - entry) / entry, 6) if entry > 0 and current > 0 else None,
                "stop_loss_price": stop_price,
                "take_profit_price": target_price,
            }
        )

    open_orders_out = []
    for order in open_orders:
        submitted = order.get("submitted_at") or order.get("created_at")
        submitted_iso = None
        if submitted:
            try:
                submitted_iso = iso_z(parse_utc(submitted))
            except ValueError:
                submitted_iso = None
        open_orders_out.append(
            {
                "symbol": display_symbol(order.get("symbol")),
                "side": str(order.get("side") or "").lower(),
                "type": str(order.get("type") or ""),
                "qty": _flt(order.get("qty"), 9) if order.get("qty") not in (None, "") else None,
                "notional": _flt(order.get("notional"), 2) if order.get("notional") not in (None, "") else None,
                "limit_price": _flt(order.get("limit_price"), 6) if order.get("limit_price") not in (None, "") else None,
                "stop_price": _flt(order.get("stop_price"), 6) if order.get("stop_price") not in (None, "") else None,
                "status": str(order.get("status") or ""),
                "submitted_at": submitted_iso,
            }
        )

    recent_trades = []
    for trade in sorted(trades, key=lambda t: t.exit_time, reverse=True)[:12]:
        recent_trades.append(
            {
                "symbol": trade.symbol,
                "qty": _flt(trade.qty, 9),
                "entry_price": _flt(trade.entry_price, 6),
                "exit_price": _flt(trade.exit_price, 6),
                "entry_time": iso_z(trade.entry_time),
                "exit_time": iso_z(trade.exit_time),
                "realized_pl": _flt(trade.realized_pl, 2),
                "pnl_pct": _flt(trade.pnl_pct, 6),
            }
        )

    return {
        "generated_at": iso_z(now),
        "mode": "paper",
        "paper_only": True,
        "endpoint": PAPER_TRADING_HOST,
        "account": {
            "equity": _flt(equity, 2),
            "cash": _flt(cash, 2),
            "buying_power": _flt(buying_power, 2),
            "currency": currency,
            "positions_count": len(positions_by_key),
            "max_positions": MAX_OPEN_POSITIONS,
        },
        "pause": {
            "active": pause.active,
            "until": iso_z(pause.pause_until) if pause.pause_until is not None else None,
            "consecutive_losses": pause.consecutive_losses,
            "loss_streak_limit": LOSS_STREAK_LIMIT,
            "duration_hours": int(PAUSE_DURATION.total_seconds() // 3600),
        },
        "signals": signals_out,
        "positions": positions_out,
        "open_orders": open_orders_out,
        "orders_this_run": actions,
        "recent_trades": recent_trades,
        "last_run": {
            "at": iso_z(now),
            "ok": not errors,
            "errors": errors,
            "orders_placed": len(actions),
        },
        "rules": {
            "symbols": list(SYMBOLS),
            "sma_short": SMA_SHORT,
            "sma_long": SMA_LONG,
            "trend_sma": TREND_SMA,
            "breakout_bars": BREAKOUT_BARS,
            "breakout_exit_bars": BREAKOUT_EXIT_BARS,
            "signal_bar_minutes": SIGNAL_BAR_MINUTES,
            "bar_minutes": BAR_MINUTES,
            "max_position_pct": float(MAX_POSITION_PCT * 100),
            "max_positions": MAX_OPEN_POSITIONS,
            "stop_loss_pct": float(STOP_LOSS_PCT * 100),
            "trailing_stop_pct": float(TRAILING_STOP_PCT * 100),
            "take_profit_pct": float(TAKE_PROFIT_PCT * 100),
            "loss_streak_limit": LOSS_STREAK_LIMIT,
            "pause_hours": int(PAUSE_DURATION.total_seconds() // 3600),
            "min_order_usd": float(MIN_ORDER_NOTIONAL_USD),
        },
    }


def main(argv: list[str] | None = None) -> int:
    api_key = (os.environ.get("ALPACA_API_KEY") or "").strip()
    secret_key = (os.environ.get("ALPACA_SECRET_KEY") or "").strip()
    scrubber = SecretScrubber(api_key, secret_key)

    def log(message: str = "") -> None:
        print(scrubber.scrub(str(message)), flush=True)

    missing = [
        name
        for name, value in (("ALPACA_API_KEY", api_key), ("ALPACA_SECRET_KEY", secret_key))
        if not value
    ]
    if missing:
        log("FEHLER: Fehlende Secrets: " + ", ".join(missing))
        log(
            "Bitte im GitHub-Repository unter Settings → Secrets and variables → Actions"
            " als Repository-Secret eintragen (Namen: ALPACA_API_KEY, ALPACA_SECRET_KEY)."
        )
        log("Hinweis: Es wurden keine Orders gesetzt.")
        return 1

    try:
        client = AlpacaPaperClient(api_key, secret_key)
    except AlpacaError as exc:
        log(f"FEHLER: {exc}")
        return 1

    status_path = os.environ.get("BOT_STATUS_FILE") or str(STATUS_FILE)
    return run_once(client, status_path=status_path, log=log)


if __name__ == "__main__":
    sys.exit(main())
