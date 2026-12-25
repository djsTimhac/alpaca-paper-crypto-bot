#!/usr/bin/env python3
"""Unit-Tests für den Taktgeber (ticker.py)."""

from __future__ import annotations

import io
import json
import os
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

import ticker


class FakeClock:
    """Simulierte Uhr für den Taktgeber: sleep springt in der Zeit vorwärts."""

    def __init__(self, start: datetime):
        self.now = start
        self.mono = 0.0

    def sleep(self, seconds: float) -> None:
        delta = timedelta(seconds=max(0.0, float(seconds)))
        self.now += delta
        self.mono += max(0.0, float(seconds))


class TickerUnitTests(unittest.TestCase):
    START = datetime(2026, 12, 25, 8, 2, 0, tzinfo=timezone.utc)

    def run_ticker(self, clock: FakeClock, dispatch_fn, *, max_runtime: float = ticker.MAX_RUNTIME_SECONDS, sleep_fn=None, log=None):
        lines: list[str] = []
        code = ticker.run_ticker(
            repo="owner/repo",
            token="T0KEN",
            now_fn=lambda: clock.now,
            sleep_fn=sleep_fn or clock.sleep,
            monotonic_fn=lambda: clock.mono,
            max_runtime=max_runtime,
            log=log or lines.append,
            dispatch_fn=dispatch_fn,
        )
        return code, lines

    def test_next_slot_is_next_quarter_hour_plus_offset(self):
        tz = timezone.utc
        cases = [
            (datetime(2026, 12, 25, 8, 0, 0, tzinfo=tz), datetime(2026, 12, 25, 8, 15, 5, tzinfo=tz)),
            (datetime(2026, 12, 25, 8, 14, 59, tzinfo=tz), datetime(2026, 12, 25, 8, 15, 5, tzinfo=tz)),
            (datetime(2026, 12, 25, 8, 15, 0, tzinfo=tz), datetime(2026, 12, 25, 8, 30, 5, tzinfo=tz)),
            (datetime(2026, 12, 25, 8, 15, 5, tzinfo=tz), datetime(2026, 12, 25, 8, 30, 5, tzinfo=tz)),
            (datetime(2026, 12, 25, 8, 29, 59, tzinfo=tz), datetime(2026, 12, 25, 8, 30, 5, tzinfo=tz)),
            (datetime(2026, 12, 25, 23, 45, 5, tzinfo=tz), datetime(2026, 12, 26, 0, 0, 5, tzinfo=tz)),
            (datetime(2026, 12, 25, 23, 59, 30, tzinfo=tz), datetime(2026, 12, 26, 0, 0, 5, tzinfo=tz)),
        ]
        for now, expected in cases:
            self.assertEqual(ticker.next_slot(now), expected, str(now))

    def test_dispatch_workflow_posts_ref_with_token(self):
        captured = {}

        class FakeResponse:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            captured["request"] = request
            captured["timeout"] = timeout
            return FakeResponse()

        with mock.patch("ticker.urllib.request.urlopen", fake_urlopen):
            ticker.dispatch_workflow("bot.yml", repo="owner/repo", token="T0KEN")
        request = captured["request"]
        self.assertEqual(request.full_url, "https://api.github.com/repos/owner/repo/actions/workflows/bot.yml/dispatches")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data.decode("utf-8")), {"ref": "main"})
        self.assertEqual(request.get_header("Authorization"), "Bearer T0KEN")
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("X-github-api-version"), ticker.API_VERSION)
        self.assertEqual(captured["timeout"], ticker.HTTP_TIMEOUT_SECONDS)

    def test_dispatch_workflow_reports_http_error_without_token(self):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url,
                403,
                "Forbidden",
                {},
                io.BytesIO(b'{"message":"Resource not accessible by integration"}'),
            )

        with mock.patch("ticker.urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(RuntimeError) as ctx:
                ticker.dispatch_workflow("bot.yml", repo="owner/repo", token="T0KEN")
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertIn("Resource not accessible", str(ctx.exception))
        self.assertNotIn("T0KEN", str(ctx.exception))

    def test_dispatch_workflow_reports_network_error_without_token(self):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.URLError("timed out")

        with mock.patch("ticker.urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(RuntimeError) as ctx:
                ticker.dispatch_workflow("bot.yml", repo="owner/repo", token="T0KEN")
        self.assertIn("nicht erreichbar", str(ctx.exception))
        self.assertNotIn("T0KEN", str(ctx.exception))

    def test_run_ticker_starts_bot_every_quarter_hour_then_hands_over(self):
        clock = FakeClock(self.START)
        calls: list[tuple[str, datetime]] = []

        def fake_dispatch(workflow, *, repo, token):
            self.assertEqual(repo, "owner/repo")
            self.assertEqual(token, "T0KEN")
            calls.append((workflow, clock.now))

        code, lines = self.run_ticker(clock, fake_dispatch)
        self.assertEqual(code, 0)
        bot_calls = [moment for workflow, moment in calls if workflow == "bot.yml"]
        handoffs = [moment for workflow, moment in calls if workflow == "ticker.yml"]
        self.assertEqual(calls[0][0], "bot.yml")
        self.assertEqual(calls[-1][0], "ticker.yml")
        # 08:15:05 bis 13:30:05 UTC: 22 Starts, jede Viertelstunde, 5 s nach der Viertelstunde
        self.assertEqual(len(bot_calls), 22)
        self.assertEqual(bot_calls[0], datetime(2026, 12, 25, 8, 15, 5, tzinfo=timezone.utc))
        self.assertEqual(bot_calls[-1], datetime(2026, 12, 25, 13, 30, 5, tzinfo=timezone.utc))
        for previous, current in zip(bot_calls, bot_calls[1:]):
            self.assertEqual((current - previous).total_seconds(), 900)
        for moment in bot_calls:
            self.assertEqual((moment.minute % 15, moment.second), (0, 5))
        self.assertEqual(len(handoffs), 1)
        self.assertEqual(handoffs[0], datetime(2026, 12, 25, 13, 30, 6, tzinfo=timezone.utc))
        self.assertEqual(handoffs[0], bot_calls[-1] + timedelta(seconds=1))
        self.assertLess((handoffs[0] - bot_calls[-1]).total_seconds(), 15 * 60)
        self.assertNotIn("T0KEN", "\n".join(lines))

    def test_run_ticker_retries_failed_bot_dispatch(self):
        clock = FakeClock(datetime(2026, 12, 25, 8, 14, 0, tzinfo=timezone.utc))
        calls: list[tuple[str, datetime]] = []
        failures = {"left": 2}

        def flaky_dispatch(workflow, *, repo, token):
            calls.append((workflow, clock.now))
            if workflow == "bot.yml" and failures["left"] > 0:
                failures["left"] -= 1
                raise RuntimeError("HTTP 503")

        code, lines = self.run_ticker(clock, flaky_dispatch, max_runtime=1200)
        self.assertEqual(code, 0)
        bot_calls = [moment for workflow, moment in calls if workflow == "bot.yml"]
        self.assertEqual(
            bot_calls,
            [
                datetime(2026, 12, 25, 8, 15, 5, tzinfo=timezone.utc),
                datetime(2026, 12, 25, 8, 15, 7, tzinfo=timezone.utc),
                datetime(2026, 12, 25, 8, 15, 12, tzinfo=timezone.utc),
                datetime(2026, 12, 25, 8, 30, 5, tzinfo=timezone.utc),
            ],
        )
        self.assertEqual(calls[-1], ("ticker.yml", datetime(2026, 12, 25, 8, 30, 6, tzinfo=timezone.utc)))
        self.assertTrue(any(line.startswith("WARNUNG") for line in lines))

    def test_run_ticker_keeps_going_after_failed_bot_slot(self):
        clock = FakeClock(self.START)
        calls: list[tuple[str, datetime]] = []

        def failing_bot(workflow, *, repo, token):
            calls.append((workflow, clock.now))
            if workflow == "bot.yml":
                raise RuntimeError("HTTP 403")

        code, lines = self.run_ticker(clock, failing_bot, max_runtime=3600)
        self.assertEqual(code, 0)
        bot_calls = [moment for workflow, moment in calls if workflow == "bot.yml"]
        # Vier Slots (08:15, 08:30, 08:45, 09:00), je vier Versuche (0 s, 2 s, 5 s, 10 s Pause)
        self.assertEqual(len(bot_calls), 16)
        slots = sorted({moment.replace(second=5, microsecond=0) for moment in bot_calls})
        self.assertEqual(
            slots,
            [datetime(2026, 12, 25, hour, minute, 5, tzinfo=timezone.utc) for hour, minute in ((8, 15), (8, 30), (8, 45), (9, 0))],
        )
        for index in range(0, 16, 4):
            base = bot_calls[index]
            offsets = [(moment - base).total_seconds() for moment in bot_calls[index:index + 4]]
            self.assertEqual(offsets, [0, 2, 7, 17])
        self.assertEqual(calls[-1], ("ticker.yml", datetime(2026, 12, 25, 9, 0, 22, tzinfo=timezone.utc)))
        self.assertTrue(any("nächste Viertelstunde wird versucht" in line for line in lines))
        self.assertNotIn("T0KEN", "\n".join(lines))

    def test_run_ticker_reports_failed_handoff(self):
        clock = FakeClock(datetime(2026, 12, 25, 8, 14, 0, tzinfo=timezone.utc))
        calls: list[tuple[str, datetime]] = []

        def failing_dispatch(workflow, *, repo, token):
            calls.append((workflow, clock.now))
            raise RuntimeError("HTTP 500")

        code, lines = self.run_ticker(clock, failing_dispatch, max_runtime=60)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(workflow == "ticker.yml" for workflow, _ in calls))
        self.assertEqual(calls[-1][1], datetime(2026, 12, 25, 8, 14, 17, tzinfo=timezone.utc))
        self.assertTrue(any("Übergabe fehlgeschlagen" in line for line in lines))

    def test_run_ticker_retries_failed_handoff(self):
        clock = FakeClock(datetime(2026, 12, 25, 8, 14, 0, tzinfo=timezone.utc))
        calls: list[tuple[str, datetime]] = []
        failures = {"left": 1}

        def flaky_handoff(workflow, *, repo, token):
            calls.append((workflow, clock.now))
            if failures["left"] > 0:
                failures["left"] -= 1
                raise RuntimeError("HTTP 502")

        code, lines = self.run_ticker(clock, flaky_handoff, max_runtime=60)
        self.assertEqual(code, 0)
        self.assertEqual(
            calls,
            [
                ("ticker.yml", datetime(2026, 12, 25, 8, 14, 0, tzinfo=timezone.utc)),
                ("ticker.yml", datetime(2026, 12, 25, 8, 14, 2, tzinfo=timezone.utc)),
            ],
        )
        self.assertTrue(any(line.startswith("WARNUNG") for line in lines))

    def test_run_ticker_does_not_start_twice_in_one_slot_when_sleep_returns_early(self):
        clock = FakeClock(datetime(2026, 12, 25, 8, 14, 0, tzinfo=timezone.utc))
        calls: list[tuple[str, datetime]] = []

        def short_sleep(seconds: float) -> None:
            clock.sleep(min(seconds, 10.0))

        def fake_dispatch(workflow, *, repo, token):
            calls.append((workflow, clock.now))

        code, _ = self.run_ticker(clock, fake_dispatch, max_runtime=600, sleep_fn=short_sleep)
        self.assertEqual(code, 0)
        bot_calls = [moment for workflow, moment in calls if workflow == "bot.yml"]
        self.assertEqual(bot_calls, [datetime(2026, 12, 25, 8, 15, 5, tzinfo=timezone.utc)])
        self.assertEqual(calls[-1], ("ticker.yml", datetime(2026, 12, 25, 8, 15, 6, tzinfo=timezone.utc)))

    def test_main_requires_token_and_repository(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(ticker.main(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
