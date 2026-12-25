# Alpaca Papierkonto-Bot · BTC/USD, ETH/USD, SOL/USD

Ein einfacher, nachvollziehbarer Krypto-Trading-Bot für ein **Alpaca-Papierkonto**.
Er läuft kostenlos über **GitHub Actions** (öffentliches Repository), alle 15 Minuten und auf Knopfdruck.
Es gibt keinen eigenen Server, keine Datenbank und keinen gespeicherten Zustand im Repository.

> **Nur Spielgeld.** Der Bot handelt ausschließlich auf `paper-api.alpaca.markets`. Live-Orders sind im Code gesperrt. Keine Anlageberatung.

- **Statusseite:** <https://djstimhac.github.io/alpaca-paper-crypto-bot/>
- **Actions-Läufe:** <https://github.com/djsTimhac/alpaca-paper-crypto-bot/actions>

## Regeln

| Regel | Wert |
| --- | --- |
| Märkte | BTC/USD, ETH/USD, SOL/USD |
| Signal | 4-Stunden-Ausbruch (aus 15-Minuten-Kerzen): Schluss über dem Hoch der letzten 20 Kerzen, SMA 20 über SMA 50 und Schluss über SMA 200 |
| Kauf | Ausbruch bei intaktem Aufwärtstrend und keine Position im Symbol |
| Verkauf | Verkaufssignal: Schluss unter dem Tief der letzten 20 4-Stunden-Kerzen (zusätzlich Stop-Loss, Trailing-Stop und Gewinnmitnahme) |
| Größe | höchstens 10 % des Kontostands pro Position (ohne Hebel, nur mit Cash) |
| Offene Positionen | maximal 3 |
| Stop-Loss | 8 % unter dem Einstieg; danach Trailing-Stop 8 % unter dem höchsten Hoch seit Einstieg |
| Gewinnmitnahme | +25 % ab Einstieg |
| Pause | 4 Stunden keine neuen Käufe nach 2 Verlusttrades in Folge |

### Ablauf eines Laufs (`bot.py`)

1. **Zustand lesen:** Konto, Positionen, offene Orders und die Order-Historie der letzten 30 Tage kommen bei jedem Lauf direkt aus dem Alpaca-Papierkonto.
2. **Kurzdaten holen:** 40 Tage 15-Minuten-Kerzen für BTC/USD, ETH/USD und SOL/USD. Der Bot fasst sie zu 4-Stunden-Kerzen zusammen (00, 04, 08, 12, 16 und 20 UTC) und ignoriert die laufende 15-Minuten- und 4-Stunden-Kerze. Bei weniger als 200 abgeschlossenen 4-Stunden-Kerzen (Trendfilter SMA 200) gibt es für das Symbol kein Signal.
3. **Ausstiege zuerst:** Für jede Position im Strategie-Universum wird geprüft: Stop-Loss (−8 % unter dem Einstieg), Trailing-Stop (8 % unter dem höchsten Hoch seit Einstieg, beginnt beim Stop-Loss), Gewinnmitnahme (+25 %) und Verkaufssignal (Schluss unter dem Tief der letzten 20 4-Stunden-Kerzen). Der aktuelle Positionspreis aus Alpaca wird dabei mit dem Einstiegspreis verglichen. Ein `market`-Verkauf mit `time_in_force=gtc` schließt die ganze Position.
4. **Einstiege danach:** Symbole mit Kaufsignal (Ausbruch über das Hoch der letzten 20 4-Stunden-Kerzen, SMA 20 über SMA 50, Schluss über SMA 200) werden nur gekauft, wenn keine Pause aktiv ist, ein Platz frei ist, keine offene Order im Symbol existiert und genug Cash vorhanden ist. Das Ordervolumen ist auf 10 % des Kontostands begrenzt (Menge auf 9 Nachkommastellen abgerundet, Mindestgröße 10 $).
5. **Ergebnis:** Nach dem Handel wird der Zustand frisch aus Alpaca gelesen. Der Lauf schreibt `docs/status.json` für die Statusseite (ohne Secrets, ohne Kontonummer) und beendet sich mit Code 1, wenn eine Order abgelehnt wurde oder ein Fehler auftrat. Auch bei einem Lauf mit Fehlern wird die Statusdatei geschrieben (mit `last_run.ok = false`); der Workflow veröffentlicht sie dann samt Fehlerhinweis und markiert den Actions-Lauf am Ende trotzdem rot.

### Verhalten in Sonderfällen

- **Pause:** Zwei Verlusttrades in Folge lösen eine Pause aus, die 4 Stunden nach dem auslösenden Verlust endet. Ein weiterer Verlust in Folge verlängert sie. Ein Gewinntrade setzt die Verlustserie zurück, beendet eine bereits ausgelöste Pause aber nicht vorzeitig. Während der Pause sind nur **neue Käufe** gesperrt; Stop-Loss, Trailing-Stop, Gewinnmitnahme und Verkaufssignale laufen weiter, damit offene Positionen nicht ungeschützt bleiben.
- **Woher kommt die Verlustserie?** Aus den gefüllten Orders der letzten 30 Tage (Käufe und Verkäufe werden je Symbol FIFO zu Round-Trips verrechnet), nicht aus einer lokalen Datei. Auch manuelle Trades des Kontos in BTC/USD, ETH/USD und SOL/USD zählen mit. Verkäufe ohne passenden Kauf im 30-Tage-Fenster werden ignoriert. Alpaca zieht auch im Papierkonto 0,25 % Gebühr je Krypto-Market-Order ab (Taker-Gebühr bei 30-Tage-Volumen unter 100.000 $): beim Kauf von der erhaltenen Coin-Menge, beim Verkauf vom USD-Erlös. Die Verlustserie rechnet deshalb netto wie der Backtest: Bezahlt wird die Ordermenge vor Gebühr × Füllpreis, gutgeschrieben werden 0,25 % weniger Coins; vom Verkaufs-Erlös gehen 0,25 % ab. Ein Trade zählt nur dann als Gewinn, wenn nach beiden Gebühren etwas übrig bleibt; sonst zählt er als Verlust. Für manuelle Limit-Orders (Maker 0,15 %) rechnet der Bot ebenfalls mit 0,25 %. Dieselben Netto-Ergebnisse zeigt die Statusseite unter „Letzte Trades“.
- **Offene Orders:** Hat ein Symbol bereits eine offene Order (z. B. ein manueller Limit-Verkauf), lässt der Bot dieses Symbol in diesem Lauf unangetastet, um keine Doppelorders zu erzeugen. Offene Kauforders auf Symbole ohne Position belegen einen der drei Plätze.
- **Fremde Positionen:** Positionen außerhalb der drei Märkte (z. B. LINK/USD) werden nicht verwaltet, zählen aber zum Limit von drei offenen Positionen. Die Statusseite kennzeichnet sie als „extern“.
- **Stop-Loss-Takt:** Der Bot prüft die Regeln bei jedem Lauf, also alle 15 Minuten. Der Taktgeber startet ihn jede Viertelstunde; GitHub kann den Start um Sekunden bis wenige Minuten verzögern. Stop-Loss, Trailing-Stop und Gewinnmitnahme sind keine beim Broker hinterlegten Orders; zwischen zwei Läufen kann der Kurs über die 8 % hinausfallen. Den Höchstkurs für den Trailing-Stop nimmt der Bot aus den abgeschlossenen 15-Minuten-Kerzen seit dem Kauf. Im Backtest werden Stop, Trailing-Stop und Ziel dagegen an jeder 15-Minuten-Kerze über Hoch/Tief geprüft.
- **Konto nicht bereit:** Ist das Konto gesperrt (`trading_blocked`, `account_blocked`, `trade_suspended_by_user`), nicht `ACTIVE` oder ist `crypto_status` nicht `ACTIVE`, setzt der Bot keine Orders und beendet den Lauf mit Fehler.

## Sicherheit: nur Papierkonto

- **Fester Endpunkt:** `alpaca_client.py` verdrahtet `https://paper-api.alpaca.markets` als Konstante. Der Endpunkt lässt sich weder über Umgebungsvariablen noch über Argumente ändern.
- **Sperre vor jedem Request:** `assert_paper_endpoint()` prüft vor jedem Handelsrequest und vor jeder Order, dass Schema, Host und Port exakt dem Papierendpunkt entsprechen. Jeder andere Host (z. B. `api.alpaca.markets`) löst `LiveTradingBlockedError` aus, bevor ein Request gesendet wird.
- **Live-Schlüssel nutzlos:** Ein Live-Schlüssel wird vom Papierendpunkt mit 401/403 abgelehnt; der Bot setzt dann keine Orders.
- **Secrets nur in GitHub:** Der Code liest ausschließlich `ALPACA_API_KEY` und `ALPACA_SECRET_KEY` aus der Umgebung. Im Repository, in `status.json` und in den Logs stehen keine Schlüssel. Der Client gibt Schlüssel nicht über `repr` aus und wiederholt POST-Orders nie automatisch (keine Doppelorders bei Zeitüberschreitung).
- **Maskierte Logs:** Das Protokoll zeigt `ALPACA_API_KEY=****, ALPACA_SECRET_KEY=****`. Zusätzlich ersetzt `SecretScrubber` versehentlich auftauchende Schlüsselwerte durch `****`. Kontonummer und Konto-ID werden weder geloggt noch veröffentlicht.
- **Öffentliches Repository:** Actions-Logs und die Statusseite sind öffentlich lesbar. Deshalb enthält die Statusdatei nur Papierkonto-Daten (Kontostand, Positionen, Orders, Trades) – keine Schlüssel, keine Kontonummer, keine Order-IDs.

## Einrichtung in GitHub

### 1. Alpaca-Papierschlüssel holen

Im Alpaca-Dashboard auf **Paper Trading** umschalten und dort unter **API Keys** einen Schlüssel erzeugen (bzw. anzeigen): API Key ID und Secret Key. Das sind die Papierkonto-Schlüssel, nicht die Live-Schlüssel.

### 2. Secrets eintragen

Im Repository: **Settings → Secrets and variables → Actions → New repository secret**. Genau diese beiden Namen anlegen:

| Name | Wert |
| --- | --- |
| `ALPACA_API_KEY` | API Key ID des Alpaca-Papierkontos |
| `ALPACA_SECRET_KEY` | Secret Key des Alpaca-Papierkontos |

Wichtig: Die Namen müssen exakt so geschrieben sein. Werte niemals in Dateien, Commits oder Chats schreiben.

### 3. Taktgeber starten

Den 15-Minuten-Takt liefert der Workflow **Bot-Taktgeber (alle 15 Minuten)** (`ticker.yml`). Er startet den Bot jede Viertelstunde (UTC) und übergibt nach etwa 5,5 Stunden an einen neuen Taktgeber-Lauf. Einmal starten genügt:

- **Actions → Bot-Taktgeber (alle 15 Minuten) → Run workflow** (Branch `main`).
- **Actions → Paper-Trading-Bot → Run workflow** startet einen einzelnen Bot-Lauf sofort, z. B. zum Testen.
- **Warum nicht der normale Zeitplan?** GitHub startet `schedule`-Läufe auf öffentlichen Repositories oft erst Stunden später oder lässt sie aus (hier beobachtet: 2 Läufe in 12 Stunden bei `*/15`). Der Taktgeber löst den Bot stattdessen per `workflow_dispatch` über die GitHub-API aus. Dafür nutzt er das eingebaute `GITHUB_TOKEN` mit der Berechtigung `actions: write`; ein zusätzliches Secret ist nicht nötig. Solche Läufe starten in Sekunden.
- Der normale Zeitplan in beiden Workflows bleibt als Notreserve. Fällt der Taktgeber aus (z. B. GitHub bricht den Job ab), startet ihn der stündliche Notreserve-Zeitplan verspätet neu, oder du startest ihn von Hand. Bis dahin springt der Notreserve-Zeitplan des Bots ein.
- Ohne die beiden Secrets schlägt der Bot-Lauf mit einer klaren Meldung fehl, setzt keine Orders und markiert den Lauf rot.

### 4. Statusseite (GitHub Pages)

- **Settings → Pages** ist auf **Source: GitHub Actions** eingestellt. Die Seite wird nach jedem erfolgreichen Bot-Lauf mit veröffentlicht.
- URL: <https://djstimhac.github.io/alpaca-paper-crypto-bot/>
- Bis zum ersten Lauf, der eine Statusdatei erzeugt, ist die URL noch nicht erreichbar (GitHub liefert dann 404). Ohne die beiden Secrets entsteht keine Statusdatei. Order-Fehler erscheinen auf der Seite als roter Hinweis „Letzter Lauf mit Fehlern“, sobald die Seite einmal veröffentlicht ist.

## Dateien

| Datei | Zweck |
| --- | --- |
| `bot.py` | Ein kompletter Bot-Lauf: Daten holen, Regeln prüfen, Orders setzen, Status schreiben |
| `strategy.py` | Regeln und Berechnungen (4-Stunden-Kerzen, Ausbruch/SMA-Signale, Trailing-Stop, Positionsgröße, FIFO-Round-Trips mit 0,25 % Gebühr je Kauf/Verkauf, Pause) |
| `alpaca_client.py` | Alpaca-Client mit Papierendpunkt-Sperre, Kursdaten und Orderaufgabe |
| `backtest.py` | Backtest über die letzten 30 Tage (Standard) mit 4-Stunden-Signalen, 15-Minuten-Stop-Prüfung, Tabellenausgabe und 0,25 % Gebühr je Kauf/Verkauf |
| `formatting.py` | Zahlenformat (deutsch) und Tabellen für Logs und Backtest |
| `test_bot.py` | End-to-End- und CLI-Tests; `python test_bot.py` startet die gesamte Testsuite |
| `test_units.py` | Unit-Tests für Strategie, Papierendpunkt-Sperre, Client-Schutz und Backtest |
| `test_ticker.py` | Unit-Tests für den Taktgeber (Viertelstunden-Takt, Wiederholversuche, Übergabe) |
| `test_support.py` | Lokaler Fake-Alpaca-Server und Testhilfen inkl. 4-Stunden-Kerzen (kein echtes Konto nötig) |
| `ticker.py` | Taktgeber: startet den Bot jede Viertelstunde per GitHub-API (Tests in `test_ticker.py`) |
| `.github/workflows/bot.yml` | GitHub-Actions-Workflow: Bot-Lauf, Notreserve-Zeitplan, manueller Start, Statusseite veröffentlichen (auch bei Bot-Fehlern), Lauf bei Fehlern rot |
| `.github/workflows/ticker.yml` | GitHub-Actions-Workflow: Taktgeber-Job (startet den Bot jede Viertelstunde, übergibt nach 5,5 Stunden), stündliche Notreserve |
| `docs/` | Statusseite (`index.html`, `style.css`, `app.js`, `favicon.svg`); `status.json` wird pro Lauf erzeugt |
| `requirements.txt` | Python-Abhängigkeit (`requests`) |

## Lokal starten

Voraussetzungen: Python 3.10 oder neuer.

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Tests (Fake-Alpaca-Server, kein echtes Konto, keine Secrets nötig)
python test_bot.py

# Backtest über die letzten 30 Tage (nur Lesen von Kursdaten)
python backtest.py
python backtest.py --days 30 --equity 100000

# Ein echter Lauf gegen das Papierkonto (Schlüssel nur in die Umgebung, nicht in Dateien)
export ALPACA_API_KEY="..."
export ALPACA_SECRET_KEY="..."
python bot.py
```

- `backtest.py` braucht keine Schlüssel: Die Alpaca-Krypto-Kursdaten sind ohne Anmeldung abrufbar. Falls Alpaca einmal Schlüssel verlangt, werden `ALPACA_API_KEY` und `ALPACA_SECRET_KEY` aus der Umgebung mitgesendet. Der Backtest lädt das Handelsfenster plus 40 Tage Aufwärmphase für die 200 4-Stunden-Kerzen.
- Ein lokaler `bot.py`-Lauf schreibt `docs/status.json` (in `.gitignore`, wird nicht eingecheckt).
- `test_bot.py` nutzt einen lokalen HTTP-Server, der Konto, Positionen, Orders und Bars nachbildet. Der Produktivcode spricht dabei weiterhin nur `https://paper-api.alpaca.markets` an; ein Test-Adapter leitet die Requests auf `127.0.0.1` um. Die Tests prüfen unter anderem: 4-Stunden-Ausbruch, Trailing-Stop, Stop-Loss, Gewinnmitnahme, Verkaufssignal, max. 3 Positionen, 10-%-Cap, Cash-Grenze ohne Hebel, Pause nach 2 Verlusten inkl. Ablauf, Gebühren im Backtest und in der Live-Verlustserie, offene Orders, abgelehnte Orders, fehlende/falsche Secrets, Papierendpunkt-Sperre, den Backtest und den Taktgeber (Viertelstunden-Takt, Wiederholversuche, Übergabe). `python test_bot.py` startet alle Testmodule (`test_bot.py`, `test_units.py`, `test_ticker.py`); `python test_units.py` bzw. `python test_ticker.py` starten nur die jeweiligen Unit-Tests.

## Backtest

`python backtest.py` lädt 70 Tage 15-Minuten-Kerzen (30 Tage Handelsfenster + 40 Tage Aufwärmphase für die 200 4-Stunden-Kerzen) und wendet dieselben Regeln an. Die Ausgabe enthält:

- **Gesamtergebnis:** Endkapital, Rendite, Trades, Gewinne/Verluste, Trefferquote, Profitfaktor, max. Drawdown, Anzahl Pausen, gezahlte Gebühren.
- **Buy & Hold im Vergleich:** BTC/USD, ETH/USD, SOL/USD, gleichgewichtet und die Strategie.
- **Je Markt:** Trades, Gewinne, Verluste, Trefferquote, P&L, Ø P&L je Trade.
- **Abgeschlossene Trades:** Kauf-/Verkaufszeit (UTC), Menge, Kurse, P&L, Grund (Trailing-Stop, Stop-Loss, Gewinnmitnahme, Verkaufssignal, Backtest-Ende).

**Annahmen:** Signale auf abgeschlossenen 4-Stunden-Kerzen (aus 15-Minuten-Kerzen zusammengefasst): Einstieg bei Ausbruch über das Hoch der letzten 20 Kerzen mit SMA 20 > SMA 50 und Schluss über SMA 200; Ausstiegssignal bei Schluss unter dem Tief der letzten 20 Kerzen. Ein- und Ausstieg per Signal werden zum Schlusskurs der 15-Minuten-Kerze ausgeführt. Stop-Loss (−8 %), Trailing-Stop (8 % unter dem höchsten Hoch seit Einstieg) und Gewinnmitnahme (+25 %) werden an jeder 15-Minuten-Kerze über Hoch/Tief geprüft; trifft der Stop zuerst zu, gilt der Stop (pessimistisch). Die Schwellen bleiben preisbasiert wie im Live-Bot; Lücken werden zum Eröffnungskurs gefüllt; **0,25 % Gebühr je Kauf und Verkauf wie im Papierkonto** (Alpaca-Taker-Gebühr bei 30-Tage-Volumen unter 100.000 $; beim Kauf von der erhaltenen Coin-Menge, beim Verkauf vom USD-Erlös abgezogen); die Buy-&-Hold-Benchmark rechnet ohne Gebühren; kein Slippage; offene Positionen werden am Ende zum letzten Schlusskurs geschlossen (mit Verkaufsgebühr); Pausen sperren nur neue Käufe; nach einem Ausstieg ist ein Wiedereinstieg im selben Symbol erst zur nächsten 15-Minuten-Kerze möglich (wie im Live-Bot, der ein Symbol nach einem Verkauf im selben Lauf nicht erneut kauft). Die Pause wird im Backtest und im Live-Bot aus den Netto-Ergebnissen nach Gebühren abgeleitet (im Backtest aus den simulierten Trades, im Live-Bot aus der FIFO-Trade-Historie, siehe oben). Vergangene Ergebnisse sagen nichts über zukünftige Entwicklungen aus.

**Geprüfte Ergebnisse (18 Monate, 03.07.2025 – 25.12.2026, 15-Minuten-Kerzen von Alpaca, inkl. 0,25 % Gebühr je Kauf/Verkauf):** Die frühere 15-Minuten-SMA-Strategie (20/50, Stop-Loss −4 %, Gewinnmitnahme +6 %, 5 % pro Position) verlor in diesem Zeitraum 36,9 % (1844 Trades). Die neue Strategie (4-Stunden-Ausbruch, Trend-SMA 200, Trailing-Stop 8 %, Gewinnmitnahme +25 %, 10 % pro Position) gewann 4,7 % bei 47 Trades, Trefferquote 44,7 %, Profitfaktor 1,44 und max. Drawdown 6,0 %; mit 5 % pro Position waren es +2,4 %. Buy & Hold gleichgewichtet verlor im selben Zeitraum 49,3 % (BTC −53,5 %, ETH −36,3 %, SOL −57,9 %). Nach Märkten: ETH +2.580 $ und SOL +3.513 $, BTC −1.359 $ (bei 100.000 $ Startkapital und 10 % pro Position). Die ersten rund 33 Tage sind Aufwärmphase für SMA 200. Das sind Vergangenheitswerte aus dem Backtest, keine Garantie für die Zukunft.

## Grenzen und Hinweise

- **Zeitplan:** GitHub Actions startet geplante Workflows (`schedule`) auf öffentlichen Repositories oft erst Stunden später oder lässt sie aus. Deshalb startet der Taktgeber (`ticker.yml`) den Bot per API jede Viertelstunde. Sein Job wartet zwischen den Starts und belegt dabei dauerhaft einen kostenlosen Runner öffentlicher Repositories; nach 5,5 Stunden übergibt er an einen neuen Lauf. Ganz ohne Verzögerung geht es nicht: API-Aufruf und Runner-Start brauchen meist 10 bis 60 Sekunden.
- **60-Tage-Regel:** GitHub deaktiviert den eigenen Zeitplan, wenn 60 Tage lang keine Aktivität im Repository war. Der Taktgeber ist nicht betroffen, weil er sich per `workflow_dispatch` selbst weiterstartet. Ein manueller Lauf oder ein Commit reaktiviert den Notreserve-Zeitplan.
- **Mindestordersumme:** Alpaca verlangt für USD-Kryptopaare mindestens 10 $ Ordervolumen. Bei 10 % pro Position werden Käufe erst ab etwa 100 $ Kontostand möglich.
- **Krypto-Orders:** Der Bot nutzt ausschließlich `market`-Orders mit `time_in_force=gtc` und `qty` (max. 9 Nachkommastellen). Krypto-Bracket-Orders werden von Alpaca nicht unterstützt; deshalb überwacht der Bot Stop-Loss, Trailing-Stop und Gewinnmitnahme selbst bei jedem Lauf.
- **Kein Short, kein Hebel:** Es wird nur gekauft, was mit dem verfügbaren Cash bezahlt werden kann. Verkauft wird nur, was als Position vorhanden ist.
- **Papierkonto:** Ausführung, Preise und Fills im Papierkonto können vom echten Markt abweichen. Das ist Spielgeld und keine Anlageberatung.
