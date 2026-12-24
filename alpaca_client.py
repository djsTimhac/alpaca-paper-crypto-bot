"""Alpaca-Client mit fester Papierkonto-Sperre.

Sicherheit:
- Der Handelsendpunkt ist fest auf https://paper-api.alpaca.markets verdrahtet und
  absichtlich NICHT über Umgebungsvariablen oder Parameter konfigurierbar.
- Jeder Handels-Request prüft den Endpunkt erneut (assert_paper_endpoint).
- Live-Endpunkte (api.alpaca.markets) lösen LiveTradingBlockedError aus, bevor ein
  Request rausgeht. Ein Live-Schlüssel wird vom Papierendpunkt abgelehnt (401/403).
- Schlüssel werden nur in HTTP-Headern an Alpaca gesendet und nie geloggt.
"""

from __future__ import annotations

import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from strategy import format_decimal, iso_z, parse_utc

PAPER_TRADING_HOST = "paper-api.alpaca.markets"
PAPER_TRADING_BASE_URL = f"https://{PAPER_TRADING_HOST}"
MARKET_DATA_BASE_URL = "https://data.alpaca.markets"
ORDER_SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD")


class AlpacaError(RuntimeError):
    """Allgemeiner Fehler bei der Kommunikation mit Alpaca."""


class AlpacaApiError(AlpacaError):
    def __init__(self, status_code: int, message: str, method: str = "", path: str = ""):
        self.status_code = status_code
        self.message = message
        self.method = method
        self.path = path
        hint = ""
        if status_code in (401, 403) and path.startswith("/v2/"):
            hint = " Bitte ALPACA_API_KEY und ALPACA_SECRET_KEY prüfen (Schlüssel des Papierkontos verwenden)."
        super().__init__(f"Alpaca-API-Fehler {status_code} bei {method} {path}: {message}{hint}")


class LiveTradingBlockedError(AlpacaError):
    """Wird ausgelöst, sobald ein Nicht-Papier-Endpunkt verwendet werden soll."""


class MissingCredentialsError(AlpacaError):
    """ALPACA_API_KEY oder ALPACA_SECRET_KEY fehlt."""


def assert_paper_endpoint(base_url: str) -> None:
    """Lässt ausschließlich https://paper-api.alpaca.markets zu."""
    parts = urlsplit(str(base_url))
    if (
        parts.scheme != "https"
        or parts.hostname != PAPER_TRADING_HOST
        or parts.port is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username is not None
        or parts.password is not None
    ):
        raise LiveTradingBlockedError(
            "Live-Orders sind gesperrt: "
            f"{base_url!r} ist nicht der Alpaca-Papierendpunkt {PAPER_TRADING_BASE_URL}."
        )


def _error_message(response: requests.Response) -> str:
    message = None
    try:
        payload = response.json()
        if isinstance(payload, dict):
            message = payload.get("message")
    except ValueError:
        message = None
    if not message:
        message = (response.text or "").strip()[:200] or response.reason or "Unbekannter Fehler"
    return str(message)


def _data_request_headers(api_key: str | None, secret_key: str | None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key and secret_key:
        headers["APCA-API-KEY-ID"] = api_key
        headers["APCA-API-SECRET-KEY"] = secret_key
    return headers


def fetch_crypto_bars(
    symbols: list[str] | tuple[str, ...],
    start: Any,
    end: Any,
    *,
    api_key: str | None = None,
    secret_key: str | None = None,
    session: requests.Session | None = None,
    timeout: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
    timeframe: str = "15Min",
    max_pages: int = 50,
) -> dict[str, list[dict[str, Any]]]:
    """15-Minuten-Kerzen von Alpaca laden (nur Lesen, mit Pagination)."""
    session = session or requests.Session()
    headers = _data_request_headers(api_key, secret_key)
    params: dict[str, Any] = {
        "symbols": ",".join(symbols),
        "timeframe": timeframe,
        "start": iso_z(parse_utc(start)),
        "end": iso_z(parse_utc(end)),
        "limit": 10000,
        "sort": "asc",
    }
    url = f"{MARKET_DATA_BASE_URL}/v1beta3/crypto/us/bars"
    collected: dict[str, dict[str, dict[str, Any]]] = {}
    token: str | None = None

    for _ in range(max_pages):
        query = dict(params)
        if token:
            query["page_token"] = token
        response: requests.Response | None = None
        for attempt in range(3):
            try:
                response = session.get(url, params=query, headers=headers, timeout=timeout)
            except requests.RequestException as exc:
                if attempt == 2:
                    raise AlpacaError(
                        f"Netzwerkfehler beim Laden der Kursdaten: {type(exc).__name__}"
                    ) from exc
                sleep(0.5 * (attempt + 1))
                continue
            if (response.status_code == 429 or response.status_code >= 500) and attempt < 2:
                sleep(0.5 * (attempt + 1))
                continue
            break
        if response is None:
            raise AlpacaError("Keine Antwort der Kursdaten-API.")
        if response.status_code >= 400:
            raise AlpacaApiError(
                response.status_code,
                _error_message(response),
                method="GET",
                path="/v1beta3/crypto/us/bars",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise AlpacaError("Ungültige Antwort der Kursdaten-API (kein JSON).") from exc
        for symbol, bars in (payload.get("bars") or {}).items():
            bucket = collected.setdefault(str(symbol), {})
            for bar in bars or []:
                if isinstance(bar, dict) and "t" in bar:
                    bucket[str(bar["t"])] = bar
        token = payload.get("next_page_token")
        if not token:
            break
    else:
        raise AlpacaError("Kursdaten-Paginierung hat das Seitenlimit erreicht.")

    result: dict[str, list[dict[str, Any]]] = {}
    for symbol, bucket in collected.items():
        try:
            ordered = sorted(bucket.values(), key=lambda b: parse_utc(b["t"]))
        except (KeyError, ValueError):
            ordered = list(bucket.values())
        result[symbol] = ordered
    return result


class AlpacaPaperClient:
    """Minimaler Alpaca-Client, der technisch nur das Papierkonto erreichen kann."""

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        session: requests.Session | None = None,
        timeout: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        api_key = (api_key or "").strip()
        secret_key = (secret_key or "").strip()
        if not api_key or not secret_key:
            raise MissingCredentialsError("ALPACA_API_KEY und ALPACA_SECRET_KEY müssen gesetzt sein.")
        self._api_key = api_key
        self._secret_key = secret_key
        # Fester Papierendpunkt – bewusst nicht über Env-Variablen oder Argumente änderbar.
        self.trading_base_url = PAPER_TRADING_BASE_URL
        assert_paper_endpoint(self.trading_base_url)
        self._session = session or requests.Session()
        self._timeout = timeout
        self._sleep = sleep

    def __repr__(self) -> str:  # verhindert versehentliches Loggen der Schlüssel
        return f"AlpacaPaperClient(base_url={self.trading_base_url!r}, credentials=****)"

    # -- interne HTTP-Schicht -------------------------------------------------
    def _headers(self, has_body: bool = False) -> dict[str, str]:
        headers = {
            "APCA-API-KEY-ID": self._api_key,
            "APCA-API-SECRET-KEY": self._secret_key,
            "Accept": "application/json",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retries: int = 0,
    ) -> Any:
        # POST-Orders werden nie automatisch wiederholt (sonst Doppelorders möglich).
        if method.upper() != "GET":
            retries = 0
        attempt = 0
        while True:
            try:
                response = self._session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=self._headers(has_body=json_body is not None),
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                if attempt < retries:
                    attempt += 1
                    self._sleep(0.5 * attempt)
                    continue
                raise AlpacaError(
                    f"Netzwerkfehler bei {method} {urlsplit(url).path}: {type(exc).__name__}"
                ) from exc
            if (response.status_code == 429 or response.status_code >= 500) and attempt < retries:
                attempt += 1
                self._sleep(0.5 * attempt)
                continue
            break
        if response.status_code >= 400:
            raise AlpacaApiError(
                response.status_code,
                _error_message(response),
                method=method.upper(),
                path=urlsplit(url).path,
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise AlpacaError(f"Ungültige JSON-Antwort von {urlsplit(url).path}.") from exc

    def _trading_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retries: int = 0,
    ) -> Any:
        # Sperre vor jedem einzelnen Handelsrequest.
        assert_paper_endpoint(self.trading_base_url)
        return self._send(
            method,
            f"{self.trading_base_url}{path}",
            params=params,
            json_body=json_body,
            retries=retries,
        )

    # -- Konto, Positionen, Orders -------------------------------------------
    def get_account(self) -> dict[str, Any]:
        data = self._trading_request("GET", "/v2/account", retries=2)
        if not isinstance(data, dict):
            raise AlpacaError("Unerwartete Konto-Antwort von Alpaca.")
        return data

    def get_positions(self) -> list[dict[str, Any]]:
        data = self._trading_request("GET", "/v2/positions", retries=2)
        return list(data or [])

    def get_open_orders(self) -> list[dict[str, Any]]:
        data = self._trading_request(
            "GET",
            "/v2/orders",
            params={"status": "open", "limit": 500, "direction": "desc"},
            retries=2,
        )
        return list(data or [])

    def get_closed_orders(self, after: Any) -> list[dict[str, Any]]:
        data = self._trading_request(
            "GET",
            "/v2/orders",
            params={
                "status": "closed",
                "after": iso_z(parse_utc(after)),
                "limit": 500,
                "direction": "asc",
            },
            retries=2,
        )
        orders = list(data or [])
        if len(orders) >= 500:
            # Reicht für einen 15-Minuten-Bot praktisch nie; Hinweis statt stillem Abschneiden.
            print("Hinweis: 500 geschlossene Orders geladen – Historie ggf. gekürzt.")
        return orders

    def get_bars(self, symbols: list[str] | tuple[str, ...], start: Any, end: Any) -> dict[str, list[dict[str, Any]]]:
        return fetch_crypto_bars(
            symbols,
            start,
            end,
            api_key=self._api_key,
            secret_key=self._secret_key,
            session=self._session,
            timeout=self._timeout,
            sleep=self._sleep,
        )

    # -- Orderaufgabe (nur Papierkonto, nur Market/GTC) -----------------------
    def submit_market_order(self, symbol: str, side: str, qty: Any) -> dict[str, Any]:
        if symbol not in ORDER_SYMBOLS:
            raise ValueError(f"Symbol {symbol!r} ist nicht Teil der Strategie.")
        if side not in ("buy", "sell"):
            raise ValueError(f"Ungültige Order-Seite: {side!r}")
        try:
            qty_dec = Decimal(str(qty))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Ungültige Menge: {qty!r}") from exc
        if not qty_dec.is_finite() or qty_dec <= 0:
            raise ValueError(f"Ungültige Menge: {qty!r}")

        assert_paper_endpoint(self.trading_base_url)
        url = f"{self.trading_base_url}/v2/orders"
        # Doppelte Absicherung: Der fertige Order-URL muss auf den Papier-Host zeigen.
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != PAPER_TRADING_HOST:
            raise LiveTradingBlockedError("Live-Orders sind gesperrt: Order-URL zeigt nicht auf das Papierkonto.")

        body = {
            "symbol": symbol,
            "qty": format_decimal(qty_dec),
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        data = self._trading_request("POST", "/v2/orders", json_body=body, retries=0)
        if not isinstance(data, dict):
            raise AlpacaError("Unerwartete Order-Antwort von Alpaca.")
        return data
