#!/usr/bin/env python3
"""Backtest der Papierkonto-Strategie über die letzten N Tage (Standard: 30).

Verwendet dieselben Regeln wie bot.py:
- SMA 20 gegen SMA 50 auf 15-Minuten-Kerzen (nur abgeschlossene Kerzen)
- Kauf bei SMA 20 > SMA 50, Verkauf bei SMA 20 < SMA 50
- 5 % des Kontostands pro Position, max. 3 offene Positionen, kein Hebel
- Stop-Loss -4 %, Gewinnmitnahme +6 % (im Backtest über High/Low der Kerze)
- 4 Stunden Pause für neue Käufe nach 2 Verlusttrades in Folge
- 0,25 % Alpaca-Gebühr je Kauf und Verkauf (Taker-Gebühr, auch im Papierkonto)
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any, Iterable, Sequence

from alpaca_client import AlpacaError, fetch_crypto_bars
from formatting import (
    fmt_dt,
    fmt_dt_short,
    fmt_number,
    fmt_pct,
    fmt_price,
    fmt_qty,
    fmt_usd,
    render_table,
)
from strategy import (
    BAR_INTERVAL,
    LOSS_STREAK_LIMIT,
    MAX_OPEN_POSITIONS,
    MAX_POSITION_PCT,
    MIN_ORDER_NOTIONAL_USD,
    PAUSE_DURATION,
    QTY_STEP,
    SMA_LONG,
    SMA_SHORT,
    STOP_LOSS_PCT,
    SYMBOLS,
    TAKE_PROFIT_PCT,
    Bar,
    clean_bars,
)

# Alpaca-Taker-Gebühr für Krypto in Stufe 1 (30-Tage-Volumen unter 100.000 $).
# Sie fällt auch im Papierkonto an: Beim Kauf wird sie von der erhaltenen Coin-Menge
# abgezogen, beim Verkauf vom USD-Erlös.
TAKER_FEE_RATE = Decimal("0.0025")


@dataclass
class BacktestTrade:
    symbol: str
    qty: Decimal
    entry_price: Decimal
    exit_price: Decimal
    entry_time: datetime
    exit_time: datetime
    realized_pl: Decimal
    pnl_pct: Decimal
    reason: str
    cost_basis: Decimal = Decimal("0")
    fees: Decimal = Decimal("0")


@dataclass
class OpenPosition:
    symbol: str
    qty: Decimal
    entry_price: Decimal
    entry_time: datetime
    stop_price: Decimal
    take_profit_price: Decimal
    cost_basis: Decimal
    buy_fee: Decimal


@dataclass
class BacktestResult:
    start_equity: Decimal
    end_equity: Decimal
    trades: list[BacktestTrade] = field(default_factory=list)
    pause_count: int = 0
    max_drawdown: float = 0.0
    window_start: datetime | None = None
    window_end: datetime | None = None
    first_bar: datetime | None = None
    last_bar: datetime | None = None
    bars_per_symbol: dict[str, int] = field(default_factory=dict)
    buy_hold: dict[str, float | None] = field(default_factory=dict)
    equal_weight_buy_hold: float | None = None
    fee_rate: Decimal = Decimal("0")


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def _sma(closes: Sequence[float], period: int) -> float:
    return sum(closes[-period:]) / period


def simulate(
    raw_bars: dict[str, Iterable[dict[str, Any]]],
    *,
    window_start: datetime,
    window_end: datetime,
    start_equity: Decimal = Decimal("100000"),
    symbols: Sequence[str] = SYMBOLS,
    fee_rate: Decimal = TAKER_FEE_RATE,
) -> BacktestResult:
    """Backtest-Logik ohne Netzwerk. Handelsfenster: [window_start, window_end] nach Kerzenschluss.

    ``fee_rate`` ist die Gebühr je Kauf und Verkauf (Standard: Alpaca-Taker-Gebühr 0,25 %).
    """
    if isinstance(fee_rate, float):
        fee_rate = Decimal(str(fee_rate))
    if not (Decimal("0") <= fee_rate < Decimal("1")):
        raise ValueError("fee_rate muss zwischen 0 und 1 liegen")
    syms = [s for s in symbols if s in raw_bars]
    bars_by_sym: dict[str, list[Bar]] = {
        s: clean_bars(raw_bars.get(s) or [], window_end) for s in syms
    }
    bars_at: dict[str, dict[datetime, tuple[int, Bar]]] = {
        s: {bar.t: (i, bar) for i, bar in enumerate(bars_by_sym[s])} for s in syms
    }
    events = sorted(
        {
            bar.t
            for s in syms
            for bar in bars_by_sym[s]
            if window_start <= bar.close_time <= window_end
        }
    )

    cash = start_equity
    positions: dict[str, OpenPosition] = {}
    trades: list[BacktestTrade] = []
    last_close: dict[str, Decimal] = {}
    loss_streak = 0
    pause_until: datetime | None = None
    pause_count = 0
    peak_equity = start_equity
    max_drawdown = 0.0

    def equity_now() -> Decimal:
        total = cash
        for s, pos in positions.items():
            total += pos.qty * last_close.get(s, pos.entry_price)
        return total

    def close_position(sym: str, exit_price: Decimal, exit_time: datetime, reason: str, *, affects_pause: bool = True) -> None:
        nonlocal cash, loss_streak, pause_until, pause_count
        pos = positions.pop(sym)
        gross = pos.qty * exit_price
        sell_fee = gross * fee_rate
        proceeds = gross - sell_fee
        cash += proceeds
        pnl = proceeds - pos.cost_basis
        trades.append(
            BacktestTrade(
                symbol=sym,
                qty=pos.qty,
                entry_price=pos.entry_price,
                exit_price=exit_price,
                entry_time=pos.entry_time,
                exit_time=exit_time,
                realized_pl=pnl,
                pnl_pct=pnl / pos.cost_basis if pos.cost_basis > 0 else Decimal("0"),
                reason=reason,
                cost_basis=pos.cost_basis,
                fees=pos.buy_fee + sell_fee,
            )
        )
        if not affects_pause:
            return
        if pnl < 0:
            loss_streak += 1
            if loss_streak >= LOSS_STREAK_LIMIT:
                was_active = pause_until is not None and exit_time < pause_until
                new_until = exit_time + PAUSE_DURATION
                if not was_active:
                    pause_count += 1
                pause_until = new_until if pause_until is None else max(pause_until, new_until)
        else:
            # Gewinn setzt die Verlustserie zurück; eine bereits ausgelöste Pause läuft aber weiter.
            loss_streak = 0

    for t in events:
        close_time = t + BAR_INTERVAL
        held_at_start = set(positions)
        for s in syms:
            hit = bars_at[s].get(t)
            if hit is not None:
                last_close[s] = _dec(hit[1].close)

        # 1) Ausstiege: Stop-Loss, Gewinnmitnahme, Verkaufssignal
        for s in syms:
            if s not in positions:
                continue
            hit = bars_at[s].get(t)
            if hit is None:
                continue
            idx, bar = hit
            pos = positions[s]
            o, h, l, c = _dec(bar.open), _dec(bar.high), _dec(bar.low), _dec(bar.close)
            exit_price: Decimal | None = None
            reason: str | None = None
            if l <= pos.stop_price:
                # Bei einer Lücke unter den Stop wird zum Eröffnungskurs gefüllt (schlechter).
                exit_price = min(pos.stop_price, o) if o < pos.stop_price else pos.stop_price
                reason = "Stop-Loss"
            elif h >= pos.take_profit_price:
                # Bei einer Lücke über das Ziel wird zum Eröffnungskurs gefüllt (besser).
                exit_price = max(pos.take_profit_price, o) if o > pos.take_profit_price else pos.take_profit_price
                reason = "Gewinnmitnahme"
            else:
                closes = [b.close for b in bars_by_sym[s][: idx + 1]]
                if len(closes) >= SMA_LONG and _sma(closes, SMA_SHORT) < _sma(closes, SMA_LONG):
                    exit_price = c
                    reason = "Verkaufssignal"
            if exit_price is not None and reason is not None:
                close_position(s, exit_price, close_time, reason)

        # 2) Einstiege: nur bei Kaufsignal, ohne Pause, mit freiem Platz und Cash.
        # Kein Wiedereinstieg in derselben Kerze, wenn das Symbol zu Kerzenbeginn gehalten
        # wurde (ein Ausstieg im selben Lauf schließt einen erneuten Kauf aus, wie im Live-Bot).
        for s in syms:
            if s in positions or s in held_at_start:
                continue
            hit = bars_at[s].get(t)
            if hit is None:
                continue
            idx, bar = hit
            closes = [b.close for b in bars_by_sym[s][: idx + 1]]
            if len(closes) < SMA_LONG:
                continue
            if not (_sma(closes, SMA_SHORT) > _sma(closes, SMA_LONG)):
                continue
            if pause_until is not None and close_time < pause_until:
                continue
            if len(positions) >= MAX_OPEN_POSITIONS:
                continue
            price = _dec(bar.close)
            if price <= 0:
                continue
            equity = equity_now()
            target = (equity * MAX_POSITION_PCT).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            budget = min(target, cash)
            if budget < MIN_ORDER_NOTIONAL_USD:
                continue
            # Wie im Live-Bot: Ordermenge aus dem Budget; Alpaca zieht die Gebühr von der
            # erhaltenen Coin-Menge ab, deshalb kommt netto weniger Coin an.
            qty_ordered = (budget / price).quantize(QTY_STEP, rounding=ROUND_DOWN)
            cost = qty_ordered * price
            if qty_ordered <= 0 or cost < MIN_ORDER_NOTIONAL_USD:
                continue
            qty = (qty_ordered * (Decimal("1") - fee_rate)).quantize(QTY_STEP, rounding=ROUND_DOWN)
            if qty <= 0:
                continue
            cash -= cost
            positions[s] = OpenPosition(
                symbol=s,
                qty=qty,
                entry_price=price,
                entry_time=close_time,
                stop_price=price * (Decimal("1") - STOP_LOSS_PCT),
                take_profit_price=price * (Decimal("1") + TAKE_PROFIT_PCT),
                cost_basis=cost,
                buy_fee=cost - qty * price,
            )

        # 3) Kontostand am Kerzenschluss und Drawdown fortschreiben
        equity = equity_now()
        if equity > peak_equity:
            peak_equity = equity
        drawdown = float((equity - peak_equity) / peak_equity) if peak_equity > 0 else 0.0
        max_drawdown = min(max_drawdown, drawdown)

    # Offene Positionen zum letzten Schlusskurs schließen (ohne Pausenwirkung)
    last_event_close = events[-1] + BAR_INTERVAL if events else window_end
    for s in list(positions.keys()):
        pos = positions[s]
        close_position(
            s,
            last_close.get(s, pos.entry_price),
            last_event_close,
            "Backtest-Ende",
            affects_pause=False,
        )

    window_bars = {
        s: [b for b in bars_by_sym[s] if window_start <= b.close_time <= window_end] for s in syms
    }
    buy_hold: dict[str, float | None] = {}
    for s in syms:
        wb = window_bars[s]
        buy_hold[s] = (wb[-1].close / wb[0].close - 1.0) if len(wb) >= 2 and wb[0].close > 0 else None
    valid = [v for v in buy_hold.values() if v is not None]
    first_bars = [wb[0].t for wb in window_bars.values() if wb]
    last_bars = [wb[-1].t for wb in window_bars.values() if wb]

    return BacktestResult(
        start_equity=start_equity,
        end_equity=cash,
        trades=trades,
        pause_count=pause_count,
        max_drawdown=max_drawdown,
        window_start=window_start,
        window_end=window_end,
        first_bar=min(first_bars) if first_bars else None,
        last_bar=max(last_bars) if last_bars else None,
        bars_per_symbol={s: len(window_bars[s]) for s in syms},
        buy_hold=buy_hold,
        equal_weight_buy_hold=(sum(valid) / len(valid)) if valid else None,
        fee_rate=fee_rate,
    )


def _trade_stats(trades: Sequence[BacktestTrade]) -> dict[str, Any]:
    wins = [t for t in trades if t.realized_pl > 0]
    losses = [t for t in trades if t.realized_pl < 0]
    decided = len(wins) + len(losses)
    gross_profit = sum((t.realized_pl for t in wins), Decimal("0"))
    gross_loss = sum((-t.realized_pl for t in losses), Decimal("0"))
    return {
        "count": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / decided) if decided else None,
        "pnl": sum((t.realized_pl for t in trades), Decimal("0")),
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": (float(gross_profit / gross_loss) if gross_loss > 0 else None),
        "avg_pct": (
            float(sum((t.pnl_pct for t in trades), Decimal("0")) / len(trades)) if trades else None
        ),
        "fees": sum((t.fees for t in trades), Decimal("0")),
    }


def format_report(result: BacktestResult, days: int = 30) -> str:
    lines: list[str] = []
    sep = "=" * 78
    stats = _trade_stats(result.trades)
    start = result.start_equity
    end = result.end_equity
    total_return = float((end - start) / start) if start > 0 else 0.0

    lines.append(sep)
    lines.append("BACKTEST · SMA 20/50 auf 15-Minuten-Kerzen · Papierkonto-Regeln")
    lines.append(sep)
    data_range = (
        f"{fmt_dt(result.first_bar)} – {fmt_dt(result.last_bar)}"
        if result.first_bar and result.last_bar
        else "keine Daten"
    )
    lines.append(f"Zeitraum     : {data_range} ({days} Tage)")
    bars_text = " · ".join(
        f"{sym} {fmt_number(count, 0)} Kerzen" for sym, count in result.bars_per_symbol.items()
    )
    lines.append(f"Daten        : {bars_text}")
    lines.append(f"Startkapital : {fmt_usd(start)}")
    fee_text = fmt_pct(float(result.fee_rate), sign=False)
    lines.append(
        "Regeln       : 5 % pro Position · max. 3 Positionen · kein Hebel · "
        f"Stop-Loss -4 % · Gewinnmitnahme +6 % · {fee_text} Gebühr je Kauf/Verkauf · 4 h Pause nach 2 Verlusten"
    )
    lines.append("")

    lines.append("Gesamtergebnis")
    summary_rows = [
        ["Endkapital", fmt_usd(end)],
        ["Gesamtrendite", fmt_pct(total_return)],
        ["Realisierter Gewinn/Verlust", fmt_usd(end - start, sign=True)],
        ["Abgeschlossene Trades", str(stats["count"])],
        ["Gewinne / Verluste", f"{stats['wins']} / {stats['losses']}"],
        ["Trefferquote", fmt_pct(stats["win_rate"], sign=False) if stats["win_rate"] is not None else "–"],
        ["Ø Ergebnis je Trade", fmt_pct(stats["avg_pct"]) if stats["avg_pct"] is not None else "–"],
        ["Profitfaktor", fmt_number(stats["profit_factor"]) if stats["profit_factor"] is not None else "–"],
        ["Max. Drawdown (Kerzenschluss)", fmt_pct(result.max_drawdown) if result.max_drawdown else "0,00 %"],
        [f"Pausen ({int(PAUSE_DURATION.total_seconds() // 3600)} h)", str(result.pause_count)],
        [f"Gezahlte Gebühren ({fee_text} je Kauf/Verkauf)", fmt_usd(stats["fees"])],
        ["Slippage", "nicht modelliert"],
    ]
    lines.append(render_table(["Kennzahl", "Wert"], summary_rows, ["l", "r"]))
    lines.append("")

    lines.append("Buy & Hold im Vergleich (gleicher Zeitraum, ohne Gebühren)")
    benchmark_rows = []
    for sym in result.bars_per_symbol:
        value = result.buy_hold.get(sym)
        benchmark_rows.append([sym, fmt_pct(value) if value is not None else "–"])
    if result.equal_weight_buy_hold is not None:
        benchmark_rows.append(["Gleichgewichtet (je 1/3)", fmt_pct(result.equal_weight_buy_hold)])
    benchmark_rows.append(["Strategie (dieser Backtest)", fmt_pct(total_return)])
    lines.append(render_table(["Anlage", "Rendite"], benchmark_rows, ["l", "r"]))
    lines.append("")

    lines.append("Je Markt")
    per_symbol_rows = []
    for sym in result.bars_per_symbol:
        subset = [t for t in result.trades if t.symbol == sym]
        sub = _trade_stats(subset)
        per_symbol_rows.append(
            [
                sym,
                str(sub["count"]),
                str(sub["wins"]),
                str(sub["losses"]),
                fmt_pct(sub["win_rate"], sign=False) if sub["win_rate"] is not None else "–",
                fmt_usd(sub["pnl"], sign=bool(subset)),
                fmt_pct(sub["avg_pct"]) if sub["avg_pct"] is not None else "–",
            ]
        )
    lines.append(
        render_table(
            ["Symbol", "Trades", "Gewinne", "Verluste", "Trefferquote", "P&L", "Ø P&L je Trade"],
            per_symbol_rows,
            ["l", "r", "r", "r", "r", "r", "r"],
        )
    )
    lines.append("")

    lines.append(f"Abgeschlossene Trades ({len(result.trades)})")
    if not result.trades:
        lines.append("  Keine Trades im Zeitraum – die Signale haben nie zu einem Einstieg geführt.")
    else:
        trade_rows = []
        for i, trade in enumerate(result.trades, start=1):
            trade_rows.append(
                [
                    str(i),
                    trade.symbol,
                    fmt_dt_short(trade.entry_time),
                    fmt_dt_short(trade.exit_time),
                    fmt_qty(trade.qty),
                    fmt_price(trade.entry_price),
                    fmt_price(trade.exit_price),
                    fmt_usd(trade.realized_pl, sign=True),
                    fmt_pct(trade.pnl_pct),
                    trade.reason,
                ]
            )
        lines.append(
            render_table(
                ["#", "Symbol", "Kauf (UTC)", "Verkauf (UTC)", "Menge", "Kaufkurs", "Verkaufskurs", "P&L", "P&L %", "Grund"],
                trade_rows,
                ["r", "l", "l", "l", "r", "r", "r", "r", "r", "l"],
            )
        )
    lines.append("")
    lines.append("Annahmen:")
    lines.append("- Signale und Ausstiege per Signal werden zum Schlusskurs der 15-Minuten-Kerze ausgeführt.")
    lines.append("- Stop-Loss und Gewinnmitnahme werden über Hoch/Tief der Kerze geprüft; trifft beides zu,")
    lines.append("  hat der Stop-Loss Vorrang (pessimistisch). Lücken werden zum Eröffnungskurs gefüllt.")
    lines.append(f"- Gebühr: {fee_text} je Kauf und Verkauf (Alpaca-Taker-Gebühr, auch im Papierkonto). Beim Kauf")
    lines.append("  wird sie von der erhaltenen Coin-Menge abgezogen, beim Verkauf vom USD-Erlös. Kein Slippage.")
    lines.append("- Offene Positionen werden am Ende zum letzten Schlusskurs geschlossen (mit Verkaufsgebühr).")
    lines.append("- Während einer Pause sind nur neue Käufe gesperrt; Stop-Loss, Gewinnmitnahme und")
    lines.append("  Verkaufssignale laufen weiter. Die Verlustserie kommt aus den abgeschlossenen Trades (netto nach Gebühren).")
    lines.append("- Nach einem Ausstieg ist ein Wiedereinstieg im selben Symbol erst zur nächsten Kerze möglich")
    lines.append("  (wie im Live-Bot, der ein Symbol nach einem Verkauf im selben Lauf nicht erneut kauft).")
    lines.append("- Vergangene Ergebnisse sind keine Garantie für zukünftige Entwicklungen. Nur Spielgeld.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backtest der Papierkonto-Strategie (SMA 20/50, 15-Minuten-Kerzen, Alpaca-Kursdaten)."
    )
    parser.add_argument("--days", type=int, default=30, help="Anzahl Tage (Standard: 30)")
    parser.add_argument("--equity", type=float, default=100000.0, help="Startkapital in USD (Standard: 100000)")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days muss mindestens 1 sein.")
    if args.equity <= 0:
        parser.error("--equity muss größer als 0 sein.")

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    window_end = now
    window_start = now - timedelta(days=args.days)
    fetch_start = window_start - timedelta(days=2)  # Aufwärmphase für SMA 50

    print(
        f"Lade 15-Minuten-Kerzen für {', '.join(SYMBOLS)} von Alpaca "
        f"({args.days + 2} Tage inkl. Aufwärmphase) …",
        flush=True,
    )
    try:
        raw = fetch_crypto_bars(
            list(SYMBOLS),
            fetch_start,
            window_end,
            api_key=(os.environ.get("ALPACA_API_KEY") or "").strip() or None,
            secret_key=(os.environ.get("ALPACA_SECRET_KEY") or "").strip() or None,
        )
    except AlpacaError as exc:
        print(f"FEHLER: {exc}")
        return 1

    result = simulate(
        raw,
        window_start=window_start,
        window_end=window_end,
        start_equity=Decimal(str(args.equity)),
    )
    if not any(result.bars_per_symbol.values()):
        print("FEHLER: Keine Kursdaten im Zeitraum erhalten.")
        return 1
    print()
    print(format_report(result, days=args.days))
    return 0


if __name__ == "__main__":
    sys.exit(main())
