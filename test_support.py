#!/usr/bin/env python3
"""Fake-Alpaca-Server und Testhilfen für die Tests des Papierkonto-Bots.

Kein echtes Konto nötig: Der lokale Server imitiert Papierkonto, Positionen,
Orders und Kursdaten. Der Produktivcode spricht weiterhin nur mit
https://paper-api.alpaca.markets; der Test-Adapter leitet die Requests auf localhost um.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import HTTPAdapter

from alpaca_client import AlpacaPaperClient
from strategy import (
    SYMBOLS,
    Bar,
    RoundTrip,
    display_symbol,
    format_decimal,
    iso_z,
    normalize_symbol,
    parse_utc,
)

API_KEY = "PKTESTKEY1234567890"
SECRET_KEY = "SUPERSECRETVALUE9876543210"
NOW = datetime(2026, 12, 24, 20, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Lokaler Fake-Alpaca-Server
# ---------------------------------------------------------------------------
class LocalRewriteAdapter(HTTPAdapter):
    """Leitet nur die beiden Alpaca-Hosts auf den lokalen Testserver um."""

    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url.rstrip("/")
        self.seen: list[str] = []

    def send(self, request, **kwargs):
        self.seen.append(request.url)
        url = request.url
        paper = "https://paper-api.alpaca.markets"
        data = "https://data.alpaca.markets"
        if url.startswith(paper):
            request.url = self.base_url + url[len(paper):]
        elif url.startswith(data):
            request.url = self.base_url + url[len(data):]
        else:
            raise AssertionError(f"Unerwarteter externer Aufruf im Test: {url}")
        return super().send(request, **kwargs)


class FakeAlpaca:
    def __init__(self, api_key: str = API_KEY, secret_key: str = SECRET_KEY, now: datetime = NOW):
        self.api_key = api_key
        self.secret_key = secret_key
        self.now = now
        self.cash = Decimal("100000")
        self.positions: dict[str, dict] = {}
        self.prices = {"BTC/USD": 50000.0, "ETH/USD": 2500.0, "SOL/USD": 100.0}
        self.bars: dict[str, list[dict]] = {s: [] for s in SYMBOLS}
        self.open_orders: list[dict] = []
        self.closed_orders: list[dict] = []
        self.reject_next_order = False
        self.fail_bars = False
        self.account_overrides: dict = {}
        self.requests_log: list[tuple[str, str]] = []
        self.adapter: LocalRewriteAdapter | None = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def session(self) -> requests.Session:
        session = requests.Session()
        session.trust_env = False
        self.adapter = LocalRewriteAdapter(self.base_url)
        session.mount("https://", self.adapter)
        return session

    def client(self, api_key: str = API_KEY, secret_key: str = SECRET_KEY) -> AlpacaPaperClient:
        return AlpacaPaperClient(api_key, secret_key, session=self.session(), sleep=lambda _s: None)

    # -- Testdaten setzen ----------------------------------------------------
    def set_price(self, symbol: str, price) -> None:
        self.prices[symbol] = float(price)

    def set_position(self, symbol: str, qty, avg_entry_price) -> None:
        key = normalize_symbol(symbol)
        self.positions[key] = {
            "symbol": display_symbol(symbol),
            "qty": Decimal(str(qty)),
            "avg_entry_price": Decimal(str(avg_entry_price)),
        }

    def add_open_order(self, symbol: str, side: str, qty, order_type: str = "limit", limit_price="999999", status: str = "new") -> None:
        self.open_orders.append(
            {
                "id": str(uuid.uuid4()),
                "symbol": symbol,
                "side": side,
                "type": order_type,
                "qty": str(qty),
                "notional": None,
                "limit_price": limit_price,
                "stop_price": None,
                "status": status,
                "asset_class": "crypto",
                "time_in_force": "gtc",
                "submitted_at": iso_z(self.now),
                "created_at": iso_z(self.now),
                "filled_qty": "0",
                "filled_avg_price": None,
            }
        )

    def seed_filled_order(self, symbol: str, side: str, qty, price, when: datetime) -> None:
        self.closed_orders.append(
            {
                "id": str(uuid.uuid4()),
                "symbol": symbol,
                "side": side,
                "type": "market",
                "qty": str(qty),
                "filled_qty": str(qty),
                "filled_avg_price": str(price),
                "status": "filled",
                "asset_class": "crypto",
                "time_in_force": "gtc",
                "filled_at": iso_z(when),
                "submitted_at": iso_z(when),
                "created_at": iso_z(when),
            }
        )

    def seed_round_trip(self, symbol: str, qty, buy_price, sell_price, buy_time: datetime, sell_time: datetime) -> None:
        self.seed_filled_order(symbol, "buy", qty, buy_price, buy_time)
        self.seed_filled_order(symbol, "sell", qty, sell_price, sell_time)

    def equity(self) -> Decimal:
        total = self.cash
        for pos in self.positions.values():
            price = Decimal(str(self.prices.get(pos["symbol"], pos["avg_entry_price"])))
            total += pos["qty"] * price
        return total

    def post_count(self) -> int:
        return sum(1 for method, _ in self.requests_log if method == "POST")

    # -- Orderlogik ----------------------------------------------------------
    def place_order(self, payload: dict) -> tuple[int, dict]:
        symbol = payload.get("symbol")
        side = payload.get("side")
        qty_text = str(payload.get("qty"))
        if symbol not in self.prices:
            return 422, {"message": "unknown symbol"}
        if payload.get("type") != "market" or payload.get("time_in_force") != "gtc":
            return 422, {"message": "only market/gtc supported"}
        if payload.get("notional") is not None:
            return 422, {"message": "fake expects qty orders"}
        if "." in qty_text and len(qty_text.split(".")[1]) > 9:
            return 422, {"message": "too many decimal places"}
        try:
            qty = Decimal(qty_text)
        except Exception:
            return 422, {"message": "invalid qty"}
        if qty <= 0:
            return 422, {"message": "qty must be positive"}
        if self.reject_next_order:
            self.reject_next_order = False
            return 422, {"message": "simulated rejection"}
        price = Decimal(str(self.prices[symbol]))
        key = normalize_symbol(symbol)
        if side == "buy":
            cost = qty * price
            if cost > self.cash:
                return 422, {"message": "insufficient buying power"}
            self.cash -= cost
            if key in self.positions:
                old = self.positions[key]
                total_qty = old["qty"] + qty
                old["avg_entry_price"] = (old["qty"] * old["avg_entry_price"] + qty * price) / total_qty
                old["qty"] = total_qty
            else:
                self.positions[key] = {"symbol": symbol, "qty": qty, "avg_entry_price": price}
        elif side == "sell":
            pos = self.positions.get(key)
            if pos is None or qty > pos["qty"]:
                return 422, {"message": "insufficient qty available for order"}
            pos["qty"] -= qty
            if pos["qty"] <= 0:
                del self.positions[key]
            self.cash += qty * price
        else:
            return 422, {"message": "invalid side"}

        order = {
            "id": str(uuid.uuid4()),
            "symbol": symbol,
            "side": side,
            "type": "market",
            "qty": qty_text,
            "notional": None,
            "filled_qty": format_decimal(qty),
            "filled_avg_price": format_decimal(price),
            "status": "filled",
            "asset_class": "crypto",
            "time_in_force": "gtc",
            "order_class": "",
            "limit_price": None,
            "stop_price": None,
            "filled_at": iso_z(self.now),
            "submitted_at": iso_z(self.now),
            "created_at": iso_z(self.now),
            "updated_at": iso_z(self.now),
        }
        self.closed_orders.append(order)
        return 200, order

    # -- HTTP-Handler --------------------------------------------------------
    def _make_handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # Testausgabe ruhig halten
                pass

            def _send(self, status: int, payload) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self) -> bool:
                return (
                    self.headers.get("APCA-API-KEY-ID") == fake.api_key
                    and self.headers.get("APCA-API-SECRET-KEY") == fake.secret_key
                )

            def do_GET(self):
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                fake.requests_log.append(("GET", path))
                if not self._authorized():
                    return self._send(401, {"message": "unauthorized"})
                if path == "/v2/account":
                    account = {
                        "status": "ACTIVE",
                        "crypto_status": "ACTIVE",
                        "currency": "USD",
                        "equity": format_decimal(fake.equity()),
                        "cash": format_decimal(fake.cash),
                        "buying_power": format_decimal(fake.cash),
                        "trading_blocked": False,
                        "account_blocked": False,
                        "trade_suspended_by_user": False,
                        # Diese Felder dürfen nicht im Log oder in status.json landen:
                        "account_number": "PA-FAKE-0001",
                        "id": "fake-account-id-secret",
                    }
                    account.update(fake.account_overrides)
                    return self._send(200, account)
                if path == "/v2/positions":
                    out = []
                    for pos in fake.positions.values():
                        sym = pos["symbol"]
                        price = Decimal(str(fake.prices.get(sym, pos["avg_entry_price"])))
                        qty = pos["qty"]
                        entry = pos["avg_entry_price"]
                        out.append(
                            {
                                "symbol": sym.replace("/", ""),  # wie Alpaca: Positionen ohne Slash
                                "asset_class": "crypto",
                                "side": "long",
                                "qty": format_decimal(qty),
                                "avg_entry_price": format_decimal(entry),
                                "current_price": format_decimal(price),
                                "market_value": format_decimal(qty * price),
                                "cost_basis": format_decimal(qty * entry),
                                "unrealized_pl": format_decimal((price - entry) * qty),
                                "unrealized_plpc": format_decimal((price - entry) / entry) if entry > 0 else "0",
                                "qty_available": "0",
                            }
                        )
                    return self._send(200, out)
                if path == "/v2/orders":
                    status = (query.get("status") or ["open"])[0]
                    if status == "open":
                        return self._send(200, fake.open_orders)
                    orders = list(fake.closed_orders)
                    if "after" in query:
                        after = parse_utc(query["after"][0])
                        orders = [
                            o for o in orders
                            if parse_utc(o.get("filled_at") or o.get("submitted_at")) > after
                        ]
                    orders.sort(key=lambda o: parse_utc(o.get("filled_at") or o.get("submitted_at")))
                    return self._send(200, orders)
                if path == "/v1beta3/crypto/us/bars":
                    if fake.fail_bars:
                        return self._send(503, {"message": "bars unavailable"})
                    symbols = (query.get("symbols") or [""])[0].split(",")
                    start = parse_utc(query["start"][0]) if "start" in query else None
                    end = parse_utc(query["end"][0]) if "end" in query else None
                    bars_out = {}
                    for sym in symbols:
                        bars = []
                        for bar in fake.bars.get(sym, []):
                            t = parse_utc(bar["t"])
                            if start is not None and t < start:
                                continue
                            if end is not None and t > end:
                                continue
                            bars.append(bar)
                        bars_out[sym] = bars
                    return self._send(200, {"bars": bars_out, "next_page_token": None})
                return self._send(404, {"message": "not found"})

            def do_POST(self):
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                fake.requests_log.append(("POST", parsed.path))
                if not self._authorized():
                    return self._send(401, {"message": "unauthorized"})
                if parsed.path == "/v2/orders":
                    try:
                        payload = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        return self._send(400, {"message": "invalid json"})
                    status, body = fake.place_order(payload)
                    return self._send(status, body)
                return self._send(404, {"message": "not found"})

        return Handler


# ---------------------------------------------------------------------------
# Hilfsfunktionen für Kerzen
# ---------------------------------------------------------------------------
def trend_bars(end_price: float, direction: str = "up", n: int = 60, step_pct: float = 0.002, end_time: datetime = NOW) -> list[dict]:
    """60 Kerzen mit klarem Auf- oder Abwärtstrend; letzter Schlusskurs = end_price."""
    closes = []
    for i in range(n):
        factor = 1.0 - step_pct * (n - 1 - i) if direction == "up" else 1.0 + step_pct * (n - 1 - i)
        closes.append(round(end_price * factor, 6))
    bars = []
    prev = closes[0]
    for i, close in enumerate(closes):
        close_time = end_time - timedelta(minutes=15 * (n - 1 - i))
        start = close_time - timedelta(minutes=15)
        open_ = prev if i > 0 else close
        bars.append(
            {
                "t": iso_z(start),
                "o": open_,
                "h": max(open_, close) + 0.5,
                "l": min(open_, close) - 0.5,
                "c": close,
                "v": 1.0,
            }
        )
        prev = close
    return bars


def flat_bars(price: float, n: int = 60, end_time: datetime = NOW) -> list[dict]:
    bars = []
    for i in range(n):
        close_time = end_time - timedelta(minutes=15 * (n - 1 - i))
        start = close_time - timedelta(minutes=15)
        bars.append({"t": iso_z(start), "o": price, "h": price, "l": price, "c": price, "v": 1.0})
    return bars


def forming_bar(start: datetime, price: float = 1.0) -> dict:
    return {"t": iso_z(start), "o": price, "h": price, "l": price, "c": price, "v": 1.0}


FOUR_HOURS = timedelta(hours=4)


def closes_buy(end_price: float, n: int = 220, jump: float = 1.08) -> list[float]:
    """4h-Schlusskurse: flache Basis, letzte Kerze springt über das Hoch der letzten 20 Kerzen (BUY)."""
    base = round(end_price / jump, 6)
    return [base] * (n - 1) + [round(end_price, 6)]


def closes_sell(end_price: float, n: int = 220, drop: float = 0.98) -> list[float]:
    """4h-Schlusskurse: flache Basis, letzte Kerze fällt unter das Tief der letzten 20 Kerzen (SELL)."""
    base = round(end_price / drop, 6)
    return [base] * (n - 1) + [round(end_price, 6)]


def closes_rise(end_price: float, n: int = 220, step_pct: float = 0.002) -> list[float]:
    """4h-Schlusskurse in gleichmäßigem Aufwärtstrend: jede Kerze ist ein Ausbruch (BUY), solange genug Kerzen da sind."""
    return [round(end_price * (1.0 - step_pct * (n - 1 - i)), 6) for i in range(n)]


def signal_bars(closes: list[float], end_time: datetime = NOW, highs: dict[int, float] | None = None, lows: dict[int, float] | None = None) -> list[Bar]:
    """4-Stunden-Kerzen für Signal-Tests; die letzte Kerze schließt genau bei end_time."""
    n = len(closes)
    bars: list[Bar] = []
    prev = closes[0]
    for i, close in enumerate(closes):
        close_t = end_time - FOUR_HOURS * (n - 1 - i)
        open_ = prev if i > 0 else close
        high = max(open_, close)
        low = min(open_, close)
        if highs and i in highs:
            high = max(high, float(highs[i]))
        if lows and i in lows:
            low = min(low, float(lows[i]))
        bars.append(Bar(t=close_t - FOUR_HOURS, open=open_, high=high, low=low, close=close, volume=1.0))
        prev = close
    return bars


def bars_from_4h(closes: list[float], end_time: datetime = NOW, highs: dict[int, float] | None = None, lows: dict[int, float] | None = None) -> list[dict]:
    """15-Minuten-Kerzen zu einer 4-Stunden-Reihe; die letzte Kerze schließt genau bei end_time.

    Jede 4-Stunden-Kerze besteht aus 16 15-Minuten-Kerzen: die ersten 15 bleiben flach auf dem
    Eröffnungskurs, die letzte läuft zum Schlusskurs (mit optionalem Hoch/Tief). Aggregiert
    ergeben sie dieselben 4-Stunden-Kerzen wie ``signal_bars``.
    """
    out: list[dict] = []
    n = len(closes)
    prev = closes[0]
    for i, close in enumerate(closes):
        close_t = end_time - FOUR_HOURS * (n - 1 - i)
        bucket_start = close_t - FOUR_HOURS
        open_ = prev if i > 0 else close
        high = max(open_, close)
        low = min(open_, close)
        if highs and i in highs:
            high = max(high, float(highs[i]))
        if lows and i in lows:
            low = min(low, float(lows[i]))
        for k in range(16):
            t = bucket_start + timedelta(minutes=15 * k)
            if k < 15:
                o = c = h = l = open_
            else:
                o, c, h, l = open_, close, high, low
            out.append({"t": iso_z(t), "o": o, "h": h, "l": l, "c": c, "v": 1.0})
        prev = close
    return out


def raw_series(closes: list[float], start: datetime, lows: dict[int, float] | None = None, highs: dict[int, float] | None = None) -> list[dict]:
    bars = []
    prev = closes[0]
    for i, close in enumerate(closes):
        t = start + timedelta(minutes=15 * i)
        open_ = prev if i > 0 else close
        high = max(open_, close) + 0.5
        low = min(open_, close) - 0.5
        if lows and i in lows:
            low = min(low, lows[i])
        if highs and i in highs:
            high = max(high, highs[i])
        bars.append({"t": iso_z(t), "o": open_, "h": high, "l": low, "c": close, "v": 1.0})
        prev = close
    return bars


def rt(symbol: str, qty, entry, exit_, entry_time: datetime, exit_time: datetime) -> RoundTrip:
    qty_d, entry_d, exit_d = Decimal(str(qty)), Decimal(str(entry)), Decimal(str(exit_))
    pnl = (exit_d - entry_d) * qty_d
    return RoundTrip(
        symbol=symbol,
        qty=qty_d,
        entry_price=entry_d,
        exit_price=exit_d,
        entry_time=entry_time,
        exit_time=exit_time,
        realized_pl=pnl,
        pnl_pct=pnl / (entry_d * qty_d),
    )
