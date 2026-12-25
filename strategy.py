"""Strategie- und Risikoregeln des Papierkonto-Bots (reine Logik, kein Netzwerk)."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Iterable, Mapping, Sequence

# --- Märkte und Signal -------------------------------------------------------
SYMBOLS: tuple[str, ...] = ("BTC/USD", "ETH/USD", "SOL/USD")
BAR_MINUTES = 15
BAR_INTERVAL = timedelta(minutes=BAR_MINUTES)
SIGNAL_BAR_MINUTES = 240                    # Signale auf 4-Stunden-Kerzen
SIGNAL_BAR_INTERVAL = timedelta(minutes=SIGNAL_BAR_MINUTES)
SIGNAL_LOOKBACK = timedelta(days=40)        # 200 4h-Kerzen + Puffer für SMA 200/Ausbruch
SMA_SHORT = 20
SMA_LONG = 50
TREND_SMA = 200                             # langer Trendfilter auf 4h-Kerzen (~33 Tage)
BREAKOUT_BARS = 20                          # Einstieg: Schluss über Hoch der letzten 20 4h-Kerzen
BREAKOUT_EXIT_BARS = 20                     # Ausstieg: Schluss unter Tief der letzten 20 4h-Kerzen

# --- Risiko ------------------------------------------------------------------
MAX_POSITION_PCT = Decimal("0.10")          # 10 % des Kontostands pro Position
MAX_OPEN_POSITIONS = 3                      # max. 3 offene Positionen
STOP_LOSS_PCT = Decimal("0.08")             # 8 % unter dem Einstieg (Startwert des Trailing-Stops)
TRAILING_STOP_PCT = Decimal("0.08")         # 8 % unter dem höchsten Kurs seit dem Einstieg
TAKE_PROFIT_PCT = Decimal("0.25")           # +25 % Gewinnmitnahme
LOSS_STREAK_LIMIT = 2                       # 2 Verlusttrades in Folge ...
PAUSE_DURATION = timedelta(hours=4)         # ... pausieren 4 Stunden
MIN_ORDER_NOTIONAL_USD = Decimal("10")      # Alpaca-Mindestgröße für USD-Kryptopaare
QTY_STEP = Decimal("0.000000001")           # max. 9 Nachkommastellen bei Krypto
HISTORY_LOOKBACK = timedelta(days=30)       # Order-Historie für Verlustserie/FIFO

# --- Gebühren (Alpaca Krypto) ------------------------------------------------
# Alpaca-Taker-Gebühr für Krypto in Stufe 1 (30-Tage-Volumen unter 100.000 $).
# Sie fällt auch im Papierkonto an: Beim Kauf wird sie von der erhaltenen Coin-Menge
# abgezogen, beim Verkauf vom USD-Erlös. Market-Orders sind Taker-Orders.
TAKER_FEE_RATE = Decimal("0.0025")

BUY, SELL, HOLD = "BUY", "SELL", "HOLD"

CLOSED_ORDER_STATUSES = frozenset(
    {"filled", "canceled", "cancelled", "expired", "rejected", "replaced", "done_for_day"}
)


# --- Symbole und Zeit --------------------------------------------------------
def normalize_symbol(symbol: Any) -> str:
    """'BTC/USD', 'BTCUSD' und 'btc-usd' ergeben denselben Schlüssel."""
    return str(symbol or "").replace("/", "").replace("-", "").strip().upper()


def display_symbol(symbol: Any) -> str:
    """Einheitliche Anzeige: bekannte Strategie-Symbole mit Slash, sonst 'XXX/USD'."""
    key = normalize_symbol(symbol)
    for known in SYMBOLS:
        if normalize_symbol(known) == key:
            return known
    if key.endswith("USD") and len(key) > 3:
        return f"{key[:-3]}/USD"
    return str(symbol or "")


def parse_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        # Python akzeptiert höchstens 6 Nachkommastellen; Alpaca liefert teils Nanosekunden.
        text = re.sub(r"(\.\d{6})\d+", r"\1", text)
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_open_order(order: Mapping[str, Any]) -> bool:
    return str(order.get("status") or "").strip().lower() not in CLOSED_ORDER_STATUSES


# --- Kerzen und Signal -------------------------------------------------------
@dataclass(frozen=True)
class Bar:
    t: datetime          # Beginn der 15-Minuten-Kerze (UTC)
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @property
    def close_time(self) -> datetime:
        return self.t + BAR_INTERVAL


def clean_bars(raw_bars: Iterable[Mapping[str, Any]], now: datetime | None = None) -> list[Bar]:
    """Rohe Alpaca-Kerzen in sortierte, eindeutige und (optional) abgeschlossene Bars umwandeln."""
    by_time: dict[datetime, Bar] = {}
    for raw in raw_bars or []:
        try:
            bar = Bar(
                t=parse_utc(raw["t"]),
                open=float(raw["o"]),
                high=float(raw["h"]),
                low=float(raw["l"]),
                close=float(raw["c"]),
                volume=float(raw.get("v") or 0.0),
            )
        except (KeyError, TypeError, ValueError):
            continue
        if min(bar.open, bar.high, bar.low, bar.close) <= 0:
            continue
        by_time[bar.t] = bar
    bars = [by_time[t] for t in sorted(by_time)]
    if now is not None:
        bars = [b for b in bars if b.close_time <= now]
    return bars


@dataclass(frozen=True)
class SignalResult:
    symbol: str
    price: float
    sma_short: float
    sma_long: float
    sma_trend: float
    breakout_high: float
    breakout_low: float
    signal: str
    bars_used: int
    last_bar: datetime


def aggregate_signal_bars(bars: Iterable[Bar], now: datetime | None = None) -> list[Bar]:
    """Abgeschlossene 15-Minuten-Kerzen zu 4-Stunden-Kerzen zusammenfassen.

    Die 4-Stunden-Kerzen beginnen um 00:00, 04:00, 08:00, 12:00, 16:00 und 20:00 UTC.
    Mit ``now`` werden unvollständige 4-Stunden-Kerzen verworfen.
    """
    step = int(SIGNAL_BAR_INTERVAL.total_seconds())
    buckets: dict[int, list[float]] = {}
    for bar in bars:
        key = int(bar.t.timestamp()) // step * step
        bucket = buckets.get(key)
        if bucket is None:
            buckets[key] = [bar.open, bar.high, bar.low, bar.close, bar.volume]
        else:
            bucket[1] = max(bucket[1], bar.high)
            bucket[2] = min(bucket[2], bar.low)
            bucket[3] = bar.close
            bucket[4] += bar.volume
    result: list[Bar] = []
    for key in sorted(buckets):
        o, h, l, c, v = buckets[key]
        bar = Bar(
            t=datetime.fromtimestamp(key, tz=timezone.utc),
            open=o,
            high=h,
            low=l,
            close=c,
            volume=v,
        )
        if now is not None and bar.close_time > now:
            continue
        result.append(bar)
    return result


def _rolling_sma(values: Sequence[float], period: int) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    total = 0.0
    for i, value in enumerate(values):
        total += value
        if i >= period:
            total -= values[i - period]
        if i >= period - 1:
            result[i] = total / period
    return result


def compute_signal_series(symbol: str, bars: Sequence[Bar]) -> list[SignalResult | None]:
    """Signal für jede 4-Stunden-Kerze aus 15-Minuten-Kerzen aggregiert (None bei zu wenig Kerzen).

    Einstieg (BUY): Schlusskurs über dem Hoch der letzten 20 Kerzen, SMA 20 über SMA 50
    und Schlusskurs über SMA 200. Ausstieg (SELL): Schlusskurs unter dem Tief der letzten
    20 Kerzen. Sonst HALTEN.
    """
    n = len(bars)
    results: list[SignalResult | None] = [None] * n
    closes = [b.close for b in bars]
    short_series = _rolling_sma(closes, SMA_SHORT)
    long_series = _rolling_sma(closes, SMA_LONG)
    trend_series = _rolling_sma(closes, TREND_SMA)
    for i in range(n):
        short = short_series[i]
        long = long_series[i]
        trend = trend_series[i]
        if short is None or long is None or trend is None or i < BREAKOUT_BARS:
            continue
        previous = bars[i - BREAKOUT_BARS:i]
        breakout_high = max(b.high for b in previous)
        breakout_low = min(b.low for b in previous[-BREAKOUT_EXIT_BARS:])
        close = closes[i]
        if close > breakout_high and short > long and close > trend:
            signal = BUY
        elif close < breakout_low:
            signal = SELL
        else:
            signal = HOLD
        results[i] = SignalResult(
            symbol=symbol,
            price=close,
            sma_short=short,
            sma_long=long,
            sma_trend=trend,
            breakout_high=breakout_high,
            breakout_low=breakout_low,
            signal=signal,
            bars_used=i + 1,
            last_bar=bars[i].t,
        )
    return results


def compute_signal(symbol: str, bars: Sequence[Bar]) -> SignalResult | None:
    """Signal der letzten 4-Stunden-Kerze. None bei zu wenig Daten (< 200 Kerzen)."""
    if not bars:
        return None
    return compute_signal_series(symbol, bars)[-1]


# --- Positionsgröße und Ausstiegsregeln --------------------------------------
def position_target_notional(equity: Any) -> Decimal:
    """10 % des Kontostands, auf Cent abgerundet."""
    try:
        eq = Decimal(str(equity))
    except (InvalidOperation, ValueError):
        return Decimal("0.00")
    if not eq.is_finite() or eq <= 0:
        return Decimal("0.00")
    return (eq * MAX_POSITION_PCT).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def quantity_for_notional(notional: Any, price: Any) -> Decimal:
    """Menge so, dass Menge * Preis das Notional nie überschreitet (9 Nachkommastellen, abgerundet)."""
    try:
        n = Decimal(str(notional))
        p = Decimal(str(price))
    except (InvalidOperation, ValueError):
        return Decimal("0")
    if not (n.is_finite() and p.is_finite()) or n <= 0 or p <= 0:
        return Decimal("0")
    return (n / p).quantize(QTY_STEP, rounding=ROUND_DOWN)


def format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def trailing_stop_price(entry_price: Any, peak_price: Any = None) -> Decimal:
    """Aktueller Stop: 8 % unter dem Einstieg oder 8 % unter dem höchsten Kurs seit Einstieg."""
    entry = Decimal(str(entry_price))
    hard_stop = entry * (Decimal("1") - STOP_LOSS_PCT)
    if peak_price is None:
        return hard_stop
    try:
        peak = Decimal(str(peak_price))
    except (InvalidOperation, ValueError):
        return hard_stop
    if peak <= entry:
        return hard_stop
    trail = peak * (Decimal("1") - TRAILING_STOP_PCT)
    return max(hard_stop, trail)


def evaluate_exit(
    entry_price: Any,
    current_price: Any,
    signal: str | None,
    peak_price: Any = None,
) -> tuple[str | None, Decimal]:
    """Ausstiegsgrund prüfen. Reihenfolge: Stop/Trailing, Gewinnmitnahme, Verkaufssignal."""
    try:
        entry = Decimal(str(entry_price))
        current = Decimal(str(current_price))
    except (InvalidOperation, ValueError):
        return None, Decimal("0")
    if entry <= 0 or current <= 0:
        return None, Decimal("0")
    change = (current - entry) / entry
    stop = trailing_stop_price(entry, peak_price)
    if current <= stop:
        try:
            peak = Decimal(str(peak_price)) if peak_price is not None else entry
        except (InvalidOperation, ValueError):
            peak = entry
        if peak > entry and stop > entry * (Decimal("1") - STOP_LOSS_PCT):
            return "Trailing-Stop (8 % unter Hoch)", change
        return "Stop-Loss (-8 %)", change
    if change >= TAKE_PROFIT_PCT:
        return "Gewinnmitnahme (+25 %)", change
    if signal == SELL:
        return "Verkaufssignal (4h-Tief gebrochen)", change
    return None, change


def peak_price_since(bars: Iterable[Bar], since: datetime | None) -> float | None:
    """Höchster Hochkurs der 15-Minuten-Kerzen, die nach ``since`` schließen (für den Trailing-Stop).

    ``since`` ist der Kaufzeitpunkt (Füllzeit der Kauforder). Eine Kerze zählt, sobald sie nach
    dem Kauf schließt; die Kerze, in der gekauft wurde, zählt also mit, die Kerze davor nicht.
    """
    if since is None:
        return None
    highs = [b.high for b in bars if b.close_time > since]
    return max(highs) if highs else None


def open_entry_times(orders: Iterable[Mapping[str, Any]], symbols: Sequence[str] = SYMBOLS) -> dict[str, datetime]:
    """Einstiegszeit des ältesten noch offenen Kauf-Lots je Symbol (FIFO), für den Trailing-Stop."""
    wanted = {normalize_symbol(s) for s in symbols}
    seen_ids: set[str] = set()
    fills: list[tuple[datetime, int, str, str, Decimal]] = []
    for order in orders or []:
        if not isinstance(order, Mapping):
            continue
        oid = str(order.get("id") or "")
        if oid:
            if oid in seen_ids:
                continue
            seen_ids.add(oid)
        key = normalize_symbol(order.get("symbol"))
        if key not in wanted:
            continue
        side = str(order.get("side") or "").strip().lower()
        if side not in ("buy", "sell"):
            continue
        try:
            qty = Decimal(str(order.get("filled_qty") or "0"))
        except (InvalidOperation, ValueError):
            continue
        if qty <= 0:
            continue
        stamp = order.get("filled_at") or order.get("updated_at") or order.get("submitted_at") or order.get("created_at")
        if not stamp:
            continue
        try:
            when = parse_utc(stamp)
        except ValueError:
            continue
        fills.append((when, 0 if side == "buy" else 1, key, side, qty))
    lots: dict[str, deque[list[Any]]] = defaultdict(deque)
    for when, _rank, key, side, qty in sorted(fills, key=lambda f: (f[0], f[1])):
        if side == "buy":
            lots[key].append([qty, when])
            continue
        remaining = qty
        queue = lots[key]
        while remaining > 0 and queue:
            take = min(remaining, queue[0][0])
            queue[0][0] -= take
            remaining -= take
            if queue[0][0] <= 0:
                queue.popleft()
    return {key: queue[0][1] for key, queue in lots.items() if queue}


# --- Abgeschlossene Trades (FIFO) und Verlustserie ---------------------------
@dataclass(frozen=True)
class RoundTrip:
    symbol: str
    qty: Decimal
    entry_price: Decimal
    exit_price: Decimal
    entry_time: datetime
    exit_time: datetime
    realized_pl: Decimal
    pnl_pct: Decimal


def net_buy_quantity(filled_qty: Any, fee_rate: Decimal = TAKER_FEE_RATE) -> Decimal:
    """Coin-Menge nach der Alpaca-Kaufgebühr (auf 9 Nachkommastellen abgerundet).

    Alpaca zieht die Gebühr beim Kauf von der erhaltenen Coin-Menge ab: ``filled_qty``
    der Order ist die Menge vor Gebühr, gutgeschrieben werden ``filled_qty * (1 - Gebühr)``.
    """
    qty = Decimal(str(filled_qty))
    return (qty * (Decimal("1") - fee_rate)).quantize(QTY_STEP, rounding=ROUND_DOWN)


def net_sell_proceeds(qty: Any, price: Any, fee_rate: Decimal = TAKER_FEE_RATE) -> Decimal:
    """USD-Erlös nach Abzug der Alpaca-Verkaufsgebühr."""
    gross = Decimal(str(qty)) * Decimal(str(price))
    return gross * (Decimal("1") - fee_rate)


def net_trade_pnl(entry_price: Any, exit_price: Any, qty: Any, fee_rate: Decimal = TAKER_FEE_RATE) -> Decimal:
    """Netto-Ergebnis in USD nach 0,25 % Gebühr je Kauf und Verkauf (wie im Backtest).

    ``entry_price`` ist der Füllpreis des Kaufs vor Gebühr (Alpacas ``avg_entry_price``),
    ``exit_price`` der Füllpreis des Verkaufs und ``qty`` die verkaufte Coin-Menge (netto
    nach Kaufgebühr). Der Kauf kostete ``qty * entry_price / (1 - fee_rate)``, der Verkauf
    bringt ``net_sell_proceeds(qty, exit_price, fee_rate)``.
    """
    if isinstance(fee_rate, float):
        fee_rate = Decimal(str(fee_rate))
    if not (Decimal("0") <= fee_rate < Decimal("1")):
        raise ValueError("fee_rate muss zwischen 0 und 1 liegen")
    entry = Decimal(str(entry_price))
    amount = Decimal(str(qty))
    cost_basis = amount * entry / (Decimal("1") - fee_rate)
    proceeds = net_sell_proceeds(amount, exit_price, fee_rate)
    return proceeds - cost_basis


def match_round_trips(
    orders: Iterable[Mapping[str, Any]],
    symbols: Sequence[str] = SYMBOLS,
    *,
    fee_rate: Decimal = TAKER_FEE_RATE,
) -> list[RoundTrip]:
    """Gefüllte Orders FIFO zu abgeschlossenen Trades (Buy -> Sell) verrechnen.

    Grundlage ist ausschließlich die Order-Historie aus Alpaca. Verkäufe ohne passenden
    Kauf im Zeitfenster (z. B. Position älter als 30 Tage) werden ignoriert.

    Gebühren wie im Backtest und im Papierkonto: ``filled_qty`` der Kauforder ist die
    Menge vor Gebühr, bezahlt wird ``filled_qty * filled_avg_price``, gutgeschrieben
    werden 0,25 % weniger Coins. Vom Verkaufs-Erlös werden 0,25 % abgezogen.
    ``realized_pl`` und ``pnl_pct`` sind daher netto nach beiden Gebühren.
    """
    if isinstance(fee_rate, float):
        fee_rate = Decimal(str(fee_rate))
    if not (Decimal("0") <= fee_rate < Decimal("1")):
        raise ValueError("fee_rate muss zwischen 0 und 1 liegen")
    wanted = {normalize_symbol(s) for s in symbols}
    seen_ids: set[str] = set()
    fills: list[tuple[datetime, int, str, str, str, Decimal, Decimal]] = []
    for order in orders or []:
        if not isinstance(order, Mapping):
            continue
        oid = str(order.get("id") or "")
        if oid:
            if oid in seen_ids:
                continue
            seen_ids.add(oid)
        key = normalize_symbol(order.get("symbol"))
        if key not in wanted:
            continue
        side = str(order.get("side") or "").strip().lower()
        if side not in ("buy", "sell"):
            continue
        try:
            qty = Decimal(str(order.get("filled_qty") or "0"))
            price = Decimal(str(order.get("filled_avg_price") or "0"))
        except (InvalidOperation, ValueError):
            continue
        if qty <= 0 or price <= 0:
            continue
        stamp = order.get("filled_at") or order.get("updated_at") or order.get("submitted_at") or order.get("created_at")
        if not stamp:
            continue
        try:
            when = parse_utc(stamp)
        except ValueError:
            continue
        fills.append((when, 0 if side == "buy" else 1, key, display_symbol(order.get("symbol")), side, qty, price))

    lots: dict[str, deque[list[Any]]] = defaultdict(deque)
    trades: list[RoundTrip] = []
    for when, _rank, key, sym, side, qty, price in sorted(fills, key=lambda f: (f[0], f[1])):
        if side == "buy":
            net_qty = net_buy_quantity(qty, fee_rate)
            if net_qty <= 0:
                continue
            # [netto Coins übrig, Kostenbasis in USD übrig, Einstiegszeit, Füllpreis vor Gebühr]
            lots[key].append([net_qty, qty * price, when, price])
            continue
        remaining = qty
        matched_qty = Decimal("0")
        cost = Decimal("0")
        entry_value = Decimal("0")
        entry_time: datetime | None = None
        queue = lots[key]
        while remaining > 0 and queue:
            lot = queue[0]
            take = min(remaining, lot[0])
            if take <= 0:
                queue.popleft()
                continue
            if take == lot[0]:
                part_cost = lot[1]
                part_entry_value = lot[0] * lot[3]
            else:
                part_cost = lot[1] * take / lot[0]
                part_entry_value = take * lot[3]
            cost += part_cost
            entry_value += part_entry_value
            matched_qty += take
            if entry_time is None:
                entry_time = lot[2]
            lot[0] -= take
            lot[1] -= part_cost
            remaining -= take
            if lot[0] <= 0:
                queue.popleft()
        if matched_qty <= 0 or entry_time is None or cost <= 0:
            continue
        net_proceeds = net_sell_proceeds(qty, price, fee_rate)
        # Bei Verkäufen ohne vollständige Deckung nur den passenden Anteil zurechnen.
        matched_share = matched_qty / qty
        proceeds = net_proceeds * matched_share
        pnl = proceeds - cost
        trades.append(
            RoundTrip(
                symbol=sym,
                qty=matched_qty,
                entry_price=entry_value / matched_qty,
                exit_price=price,
                entry_time=entry_time,
                exit_time=when,
                realized_pl=pnl,
                pnl_pct=pnl / cost,
            )
        )
    trades.sort(key=lambda t: t.exit_time)
    return trades


@dataclass(frozen=True)
class PauseState:
    consecutive_losses: int
    pause_until: datetime | None
    active: bool


def compute_pause_state(trades: Sequence[RoundTrip], now: datetime) -> PauseState:
    """Pausenzustand aus der Trade-Historie ableiten.

    Regel: Zwei Verlusttrades in Folge (Netto-Ergebnis nach Gebühren < 0) lösen eine
    Pause aus, die 4 Stunden nach dem zweiten Verlust endet. Ein weiterer Verlust in
    Folge verlängert sie entsprechend.
    Ein Gewinntrade setzt die Verlustserie zurück, beendet eine bereits ausgelöste
    Pause aber nicht vorzeitig (einmal ausgelöste Pause läuft ihre 4 Stunden).
    """
    streak = 0
    trailing = 0
    pause_until: datetime | None = None
    for trade in sorted(trades, key=lambda t: t.exit_time):
        if trade.realized_pl < 0:
            streak += 1
            trailing = streak
            if streak >= LOSS_STREAK_LIMIT:
                candidate = trade.exit_time + PAUSE_DURATION
                if pause_until is None or candidate > pause_until:
                    pause_until = candidate
        else:
            streak = 0
            trailing = 0
    return PauseState(
        consecutive_losses=trailing,
        pause_until=pause_until,
        active=bool(pause_until is not None and now < pause_until),
    )


def update_pause_with_trade(pause: PauseState, realized_pl: Decimal, exit_time: datetime) -> PauseState:
    """Pausenzustand nach einem gerade ausgeführten Verkauf im selben Lauf fortschreiben.

    ``realized_pl`` ist das Netto-Ergebnis nach Gebühren (wie in der Trade-Historie).
    """
    pause_until = pause.pause_until
    if realized_pl < 0:
        streak = pause.consecutive_losses + 1
        if streak >= LOSS_STREAK_LIMIT:
            candidate = exit_time + PAUSE_DURATION
            if pause_until is None or candidate > pause_until:
                pause_until = candidate
    else:
        streak = 0
    return PauseState(
        consecutive_losses=streak,
        pause_until=pause_until,
        active=bool(pause_until is not None and exit_time < pause_until),
    )
