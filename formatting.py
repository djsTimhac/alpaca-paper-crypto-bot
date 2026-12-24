"""Einheitliche Text- und Tabellenausgabe (deutsches Zahlenformat) für Logs und Backtest."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Sequence

DASH = "–"


def _to_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def fmt_number(value: Any, decimals: int = 2) -> str:
    """1234.5 -> '1.234,50' (deutsches Format, Tausenderpunkt, Dezimalkomma)."""
    number = _to_float(value)
    if number is None:
        return DASH
    text = f"{number:,.{decimals}f}"
    return text.replace(",", "_").replace(".", ",").replace("_", ".")


def fmt_usd(value: Any, decimals: int = 2, sign: bool = False) -> str:
    number = _to_float(value)
    if number is None:
        return DASH
    prefix = "+" if sign and number > 0 else ""
    return f"{prefix}{fmt_number(number, decimals)} $"


def fmt_pct(fraction: Any, decimals: int = 2, sign: bool = True) -> str:
    """Anteil (0.05) -> '+5,00 %'."""
    number = _to_float(fraction)
    if number is None:
        return DASH
    percent = number * 100.0
    prefix = "+" if sign and percent > 0 else ""
    return f"{prefix}{fmt_number(percent, decimals)} %"


def fmt_price(value: Any) -> str:
    number = _to_float(value)
    if number is None:
        return DASH
    magnitude = abs(number)
    if magnitude >= 100:
        decimals = 2
    elif magnitude >= 1:
        decimals = 4
    else:
        decimals = 6
    return fmt_number(number, decimals)


def fmt_qty(value: Any, max_decimals: int = 8) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return DASH
    if not number.is_finite():
        return DASH
    text = f"{number:.{max_decimals}f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        text = "0"
    return text.replace(".", ",")


def _as_utc(dt: datetime | str | None) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        from strategy import parse_utc

        try:
            dt = parse_utc(dt)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_dt(dt: datetime | str | None, with_date: bool = True) -> str:
    value = _as_utc(dt)
    if value is None:
        return DASH
    if with_date:
        return value.strftime("%d.%m.%Y %H:%M UTC")
    return value.strftime("%H:%M UTC")


def fmt_dt_short(dt: datetime | str | None) -> str:
    value = _as_utc(dt)
    if value is None:
        return DASH
    return value.strftime("%d.%m. %H:%M")


def render_table(headers: Sequence[str], rows: Sequence[Sequence[str]], aligns: Sequence[str] | None = None) -> str:
    """Einfache ASCII-Tabelle. aligns: 'l', 'r' oder 'c' je Spalte."""
    if aligns is None:
        aligns = ["l"] + ["r"] * (len(headers) - 1)
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(str(cell)))

    def fmt_row(cells: Sequence[str]) -> str:
        parts = []
        for i, width in enumerate(widths):
            text = str(cells[i]) if i < len(cells) else ""
            if aligns[i] == "r":
                parts.append(text.rjust(width))
            elif aligns[i] == "c":
                parts.append(text.center(width))
            else:
                parts.append(text.ljust(width))
        return "| " + " | ".join(parts) + " |"

    rule = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [rule, fmt_row(headers), rule]
    for row in rows:
        lines.append(fmt_row(row))
    lines.append(rule)
    return "\n".join(lines)
