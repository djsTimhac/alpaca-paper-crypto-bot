#!/usr/bin/env python3
"""Taktgeber: startet den Bot-Workflow jede Viertelstunde per workflow_dispatch.

GitHub Actions führt den eingebauten ``schedule``-Trigger auf öffentlichen
Repositories nur unzuverlässig aus: Läufe starten oft erst Stunden später oder
werden ganz ausgelassen (beobachtet: 2 Läufe in 12 Stunden bei ``*/15``).
Dieser Taktgeber läuft als einzelner Job, wartet bis zur nächsten Viertelstunde
(UTC) und startet dann ``bot.yml`` über die GitHub-API mit dem eingebauten
``GITHUB_TOKEN`` (Berechtigung ``actions: write``). Nach spätestens 5,5 Stunden
übergibt er an einen neuen Taktgeber-Lauf, weil ein Job höchstens 6 Stunden
laufen darf.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request

BOT_WORKFLOW = "bot.yml"
TICKER_WORKFLOW = "ticker.yml"
REF = "main"
API_VERSION = "2022-11-28"

# Der Start erfolgt 5 Sekunden nach der Viertelstunde: Die 15-Minuten-Kerze ist
# dann sicher abgeschlossen und Alpaca hat sie veröffentlicht.
OFFSET_SECONDS = 5
# Nach 5,5 Stunden wird an einen neuen Taktgeber übergeben (Job-Limit: 6 Stunden).
MAX_RUNTIME_SECONDS = 5 * 60 * 60 + 30 * 60
# Wartezeiten zwischen den Versuchen, falls ein API-Aufruf fehlschlägt.
RETRY_DELAYS = (2, 5, 10)
HTTP_TIMEOUT_SECONDS = 20


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_z(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def next_slot(now: dt.datetime) -> dt.datetime:
    """Nächste Viertelstunde (UTC, :00/:15/:30/:45) plus OFFSET_SECONDS."""
    now = now.astimezone(dt.timezone.utc)
    quarter_start = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    return quarter_start + dt.timedelta(minutes=15, seconds=OFFSET_SECONDS)


def dispatch_workflow(workflow: str, *, repo: str, token: str) -> None:
    """Startet ``workflow`` auf dem Branch ``REF`` über die GitHub-REST-API."""
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    request = urllib.request.Request(
        url,
        data=json.dumps({"ref": REF}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "alpaca-paper-crypto-bot-ticker",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(300).decode("utf-8", errors="replace").strip()
        except Exception:
            detail = ""
        raise RuntimeError(f"GitHub-API antwortete mit HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub-API nicht erreichbar: {exc.reason}") from exc
    if status not in (200, 201, 204):
        raise RuntimeError(f"GitHub-API antwortete mit HTTP {status}")


def dispatch_with_retry(dispatch, *, sleep_fn=time.sleep, log=print) -> bool:
    """Führt ``dispatch()`` aus und wiederholt es bei Fehlern mit kurzen Pausen."""
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            dispatch()
            return True
        except Exception as exc:  # noqa: BLE001 - jeder API-Fehler wird geloggt, nie still verschluckt
            if attempt >= len(RETRY_DELAYS):
                log(f"FEHLER: {exc}")
                return False
            delay = RETRY_DELAYS[attempt]
            log(f"WARNUNG: {exc} Neuer Versuch in {delay} s.")
            sleep_fn(delay)
    return False


def run_ticker(
    *,
    repo: str,
    token: str,
    now_fn=utc_now,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
    max_runtime: float = MAX_RUNTIME_SECONDS,
    log=print,
    dispatch_fn=dispatch_workflow,
) -> int:
    """Startet ``bot.yml`` zu jeder Viertelstunde und übergibt rechtzeitig an einen neuen Taktgeber."""

    def dispatch(workflow: str) -> None:
        dispatch_fn(workflow, repo=repo, token=token)

    started = monotonic_fn()
    log(f"Taktgeber gestartet: {repo}, Takt jede Viertelstunde (UTC), Übergabe nach {max_runtime / 3600:.2f} h.")
    while True:
        now = now_fn()
        slot = next_slot(now)
        wait = max(0.0, (slot - now).total_seconds())
        if monotonic_fn() - started + wait > max_runtime:
            log(f"{iso_z(now)} Übergabe an einen neuen Taktgeber-Lauf.")
            if dispatch_with_retry(lambda: dispatch(TICKER_WORKFLOW), sleep_fn=sleep_fn, log=log):
                return 0
            log("FEHLER: Übergabe fehlgeschlagen; der Notreserve-Zeitplan startet den Taktgeber neu.")
            return 1
        # Bis zum Slot warten; time.sleep kann minimal zu früh zurückkehren.
        while True:
            current = now_fn()
            if current >= slot:
                break
            sleep_fn(max(0.0, (slot - current).total_seconds()))
        log(f"{iso_z(now_fn())} Starte {BOT_WORKFLOW} (Takt {slot:%H:%M:%S} UTC).")
        if not dispatch_with_retry(lambda: dispatch(BOT_WORKFLOW), sleep_fn=sleep_fn, log=log):
            log("FEHLER: Bot-Lauf nicht gestartet; nächste Viertelstunde wird versucht.")
        # Nicht zweimal im selben Slot starten, falls die Uhr vor dem Slot stehen geblieben ist.
        slot_end = slot + dt.timedelta(seconds=1)
        while now_fn() < slot_end:
            sleep_fn(max(0.0, (slot_end - now_fn()).total_seconds()))


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    if not token or not repo:
        print("FEHLER: GH_TOKEN (GitHub-Token) oder GITHUB_REPOSITORY fehlt.", file=sys.stderr)
        return 1
    return run_ticker(repo=repo, token=token)


if __name__ == "__main__":
    sys.exit(main())
