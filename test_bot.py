"""외부 접속 없이 봇 전체 경로를 검증한다. 실행: python -m unittest -v test_bot"""
import contextlib
import csv
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from unittest import mock

import requests

import btc_alert_script as bot
import monthly_report

T1 = date(2026, 12, 22)                 # 확정 일봉 일자
SMA = 72000.0
ENV = {"TELEGRAM_BOT_TOKEN": "TOKEN", "TELEGRAM_CHAT_ID": "main", "HEALTHCHECKS_PING_URL": "https://hc-ping.com/uuid"}


def closes_ending_at(last, days=200):
    # 마지막 종가가 last이고, 마지막 120일 평균이 정확히 SMA인 하락 추세 일봉
    flat = (SMA * 120 - last) / 119
    return [flat * 1.5] * (days - 120) + [flat] * 119 + [last]


class Response:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


class World:
    """requests.request 대역. down에 든 호스트는 연결 오류를 낸다"""
    def __init__(self):
        self.now = datetime(2026, 12, 23, 4, 20, tzinfo=timezone.utc)   # KST 13:20
        self.closes = closes_ending_at(45023.0)
        self.kraken_scale = 1.0
        self.live = 48438.0
        self.mvrv = {T1: 0.905}
        self.bg = {"d": str(T1), "mvrv": "0.91"}
        self.krw = 72_000_000.0
        self.down = set()
        self.telegram_status = 200
        self.sent, self.pings, self.calls = [], [], []

    def candles(self, scale=1.0):
        midnight = datetime(T1.year, T1.month, T1.day, tzinfo=timezone.utc)
        rows = [(int((midnight - timedelta(days=i)).timestamp()), c * scale) for i, c in enumerate(reversed(self.closes))]
        # 진행 중인 오늘 봉: 판정에 섞이면 바로 상승 추세가 되는 값
        return [(int((midnight + timedelta(days=1)).timestamp()), 999999.0)] + rows

    def request(self, method, url, timeout=None, headers=None, params=None, json=None):
        host = url.split("/")[2]
        self.calls.append((host, timeout))
        if host in self.down:
            raise requests.ConnectionError(f"secret url {url}")
        if host == "api.exchange.coinbase.com":
            if url.endswith("ticker"):
                return Response({"price": str(self.live)})
            return Response([[t, 1, 1, 1, c, 1] for t, c in self.candles()])
        if host == "api.kraken.com":
            if url.endswith("Ticker"):
                return Response({"error": [], "result": {"XXBTZUSD": {"c": [str(self.live), "1"]}}})
            return Response({"error": [], "result": {
                "XXBTZUSD": [[t, "1", "1", "1", str(c), "1", "1", 1] for t, c in reversed(self.candles(self.kraken_scale))], "last": 0}})
        if host == "community-api.coinmetrics.io":
            if params["metrics"] == "CapMVRVFF":
                return Response({"data": [{"time": f"{T1}T00:00:00.000000000Z", "CapMVRVFF": "1.021"}]})
            rows = [{"time": f"{d}T00:00:00.000000000Z", "CapMVRVCur": str(v)} for d, v in sorted(self.mvrv.items())]
            return Response({"data": rows + ([] if T1 in self.mvrv else [{"time": f"{T1}T00:00:00.000000000Z", "PriceUSD": "1"}])})
        if host == "bitcoin-data.com":
            return Response(self.bg)
        if host == "api.upbit.com":
            return Response([{"trade_price": self.krw}])
        if host == "api.bithumb.com":
            return Response({"data": {"closing_price": str(self.krw)}})
        if host == "open.er-api.com":
            return Response({"rates": {"KRW": 1470.0}})
        if host == "api.frankfurter.app":
            return Response({"rates": {"KRW": 1470.0}})
        if host == "api.telegram.org":
            if self.telegram_status == 200:
                self.sent.append(json)
            return Response({}, self.telegram_status)
        if host == "hc-ping.com":
            self.pings.append(url)
            return Response("OK")
        raise AssertionError(url)


class BotTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.world = World()
        self.env = dict(ENV)
        for target, value in (
            ("STATE_FILE", os.path.join(self.dir, "alert_state.json")),
            ("SCAN_LOG_FILE", os.path.join(self.dir, "data", "scans.csv")),
            ("now_utc", lambda: self.world.now),
        ):
            patcher = mock.patch.object(bot, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sleep = mock.patch.object(bot.time, "sleep").start()
        mock.patch.object(bot.requests, "request", self.world.request).start()
        self.addCleanup(mock.patch.stopall)
        self.set_state(trend="DOWN", target=30, last_market_cache={"mvrv_ratio": 0.93, "mvrv_date": "2026-12-21"})

    def set_state(self, **state):
        with open(bot.STATE_FILE, "w") as f:
            json.dump(state, f)

    def state(self):
        with open(bot.STATE_FILE) as f:
            return json.load(f)

    def execute(self, *argv):
        """(종료 코드, 콘솔 출력)"""
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch("sys.argv", ["bot", *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                bot.main()
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def rows(self):
        with open(bot.SCAN_LOG_FILE, newline="") as f:
            return list(csv.DictReader(f))


class StrategyRules(BotTest):
    def decide(self, last, mvrv, prev_target, prev_trend="DOWN"):
        trend, ma = bot.decide_trend(closes_ending_at(last)[-120:], prev_trend)
        self.assertAlmostEqual(ma, SMA)
        return trend, bot.decide_target(trend, mvrv, prev_target)

    def test_rules(self):
        above, below = SMA * 1.03 + 1, SMA * 0.97 - 1
        self.assertEqual(self.decide(above, 0.95, 30), ("UP", 100))
        self.assertEqual(self.decide(above, 3.0, 0), ("UP", 100))
        self.assertEqual(self.decide(below, 0.95, 0), ("DOWN", 30))
        self.assertEqual(self.decide(below, 0.95, 100, "UP"), ("DOWN", 30))
        self.assertEqual(self.decide(below, 1.05, 30), ("DOWN", 30))
        self.assertEqual(self.decide(below, 1.10, 30), ("DOWN", 0))
        self.assertEqual(self.decide(below, 1.05, 0), ("DOWN", 0))
        self.assertEqual(self.decide(below, 1.05, 100, "UP"), ("DOWN", 0))
        self.assertEqual(self.decide(below, 1.00, 0), ("DOWN", 0))

    def test_band_keeps_previous_trend(self):
        for last in (SMA * 1.03 - 1, SMA, SMA * 0.97 + 1):
            self.assertEqual(self.decide(last, 0.95, 100, "UP"), ("UP", 100))
            self.assertEqual(self.decide(last, 0.95, 30, "DOWN"), ("DOWN", 30))


class PriceSources(BotTest):
    def test_unfinished_candle_is_excluded(self):
        for fetch in (bot.fetch_coinbase, bot.fetch_kraken):
            self.assertEqual(fetch(T1)["closes"][-1], 45023.0)

    def test_coinbase_down_uses_kraken(self):
        self.world.down = {"api.exchange.coinbase.com"}
        code, _ = self.execute()
        text = self.world.sent[0]["text"]
        self.assertEqual(code, 0)
        self.assertIn("[백업 시세 사용: Kraken]", text.splitlines()[0])
        self.assertIn("• 시세 소스: Kraken", text)
        self.assertEqual(self.rows()[0]["price_source"], "Kraken")

    def test_price_gap_badge(self):
        self.world.kraken_scale = 1.011
        self.execute()
        self.assertIn("[시세 소스 괴리 주의]", self.world.sent[0]["text"].splitlines()[0])

    def test_no_badge_when_sources_agree(self):
        self.world.kraken_scale = 1.009
        self.execute()
        self.assertTrue(self.world.sent[0]["text"].startswith("<b>[유지 · 무음]"))

    def test_missing_last_close_is_rejected(self):
        self.world.closes = self.world.closes[:-1]
        original = self.world.candles
        # T-1 봉이 아직 없는 상황: 하루씩 과거로 민다
        self.world.candles = lambda scale=1.0: [(t - 86400, c) for t, c in original(scale)[1:]]
        code, _ = self.execute()
        self.assertEqual(code, 1)

    def test_both_down_sends_ops(self):
        self.world.down = {"api.exchange.coinbase.com", "api.kraken.com"}
        before = self.state()
        code, out = self.execute()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn("[OPS]", self.world.sent[0]["text"])
        self.assertFalse(self.world.sent[0]["disable_notification"])
        self.assertEqual(self.world.pings, ["https://hc-ping.com/uuid/fail"])
        self.assertEqual(self.state(), before)
        self.assertNotIn("secret url", out)

    def test_krw_and_fx_fallback(self):
        self.world.down = {"api.upbit.com", "open.er-api.com"}
        self.execute()
        self.assertIn("• 빗썸 원화가: ₩72,000,000", self.world.sent[0]["text"])
        self.assertIn(f"• 실시간 김치프리미엄: {(72e6 / (48438 * 1470) - 1) * 100:+.2f}%", self.world.sent[0]["text"])

    def test_krw_down_keeps_briefing(self):
        self.world.down = {"api.upbit.com", "api.bithumb.com"}
        code, _ = self.execute()
        self.assertEqual(code, 0)
        self.assertIn("• 실시간 김치프리미엄: 조회 지연", self.world.sent[0]["text"])
        self.assertEqual(self.rows()[0]["failed"], "krw")


class DateGate(BotTest):
    def setUp(self):
        super().setUp()
        self.world.mvrv = {T1 - timedelta(days=1): 0.93}

    def test_waits_before_gate(self):
        self.world.now = datetime(2026, 12, 23, 4, 9, tzinfo=timezone.utc)   # KST 13:09
        before = self.state()
        code, _ = self.execute()
        self.assertEqual((code, self.world.sent, self.world.pings), (0, [], []))
        self.assertEqual(self.state(), before)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [15, 15])
        self.assertNotIn("bitcoin-data.com", [h for h, _ in self.world.calls])

    def test_bgeometrics_after_gate(self):
        self.world.now = datetime(2026, 12, 23, 4, 10, tzinfo=timezone.utc)  # KST 13:10
        self.execute()
        text = self.world.sent[0]["text"]
        self.assertIn("• 온체인 소스: BGeometrics", text)
        self.assertIn("[백업 온체인 사용: BGeometrics]", text.splitlines()[0])
        self.assertIn("• 확정 MVRV: 0.910", text)

    def test_stale_everywhere_uses_cache_with_badge(self):
        self.world.bg = {"d": "2026-12-21", "mvrv": "0.93"}
        code, _ = self.execute()
        text = self.world.sent[0]["text"]
        self.assertEqual(code, 0)
        self.assertIn("[온체인 데이터 지연 · 기준일 2026-12-21]", text.splitlines()[0])
        self.assertEqual(self.world.pings, ["https://hc-ping.com/uuid"])
        self.assertEqual(self.rows()[0]["mvrv"], "")
        self.assertEqual(self.state()["last_market_cache"], {"mvrv_ratio": 0.93, "mvrv_date": "2026-12-21"})

    def test_both_failed_briefs_from_cache_and_alerts_ops(self):
        self.world.down = {"community-api.coinmetrics.io", "bitcoin-data.com"}
        code, _ = self.execute()
        self.assertEqual(code, 0)
        self.assertIn("[온체인 데이터 지연 · 기준일 2026-12-21]", self.world.sent[0]["text"])
        self.assertIn("[OPS]", self.world.sent[1]["text"])
        self.assertEqual(self.world.pings, ["https://hc-ping.com/uuid/fail"])

    def test_no_value_at_all_is_fatal(self):
        self.world.down = {"community-api.coinmetrics.io", "bitcoin-data.com"}
        self.set_state(trend="DOWN", target=30)
        code, _ = self.execute()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn("[OPS]", self.world.sent[0]["text"])

    def test_forced_early_test_does_not_consume_daily_slot(self):
        self.world.now = datetime(2026, 12, 23, 3, 30, tzinfo=timezone.utc)   # KST 12:30
        self.world.bg = {"d": "2026-12-21", "mvrv": "0.93"}
        self.env["FORCE_SEND"] = "true"
        self.execute()
        self.env["FORCE_SEND"] = ""
        self.world.now = datetime(2026, 12, 23, 4, 20, tzinfo=timezone.utc)
        self.world.mvrv = {T1: 0.905}
        self.execute()
        self.assertEqual(len(self.world.sent), 2)
        self.assertNotIn("데이터 지연", self.world.sent[1]["text"])


class Delivery(BotTest):
    def test_second_run_is_blocked(self):
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.state()["last_sent_utc_date"], "2026-12-22")
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(len(self.world.sent), 1)
        self.assertEqual(self.world.pings, ["https://hc-ping.com/uuid"])
        self.env["FORCE_SEND"] = "true"
        self.execute()
        self.assertEqual(len(self.world.sent), 2)
        self.assertEqual(len(self.rows()), 1)

    def test_change_after_briefing_is_sent(self):
        self.execute()
        self.world.mvrv = {T1: 1.2}
        self.execute()
        self.assertIn("30% → 0% (-30%p)", self.world.sent[1]["text"])
        self.assertEqual([r["target"] for r in self.rows()], ["30", "0"])

    def test_hold_is_silent(self):
        self.execute()
        self.assertIs(self.world.sent[0]["disable_notification"], True)
        self.assertEqual(self.world.sent[0]["parse_mode"], "HTML")

    def test_action_rings(self):
        self.world.closes = closes_ending_at(80000.0)
        self.world.krw = 80_000_000.0
        self.execute()
        sent = self.world.sent[0]
        self.assertIs(sent["disable_notification"], False)
        self.assertIn("<b>🚨 [ACTION REQUIRED] 목표 비중 변경: 30% → 100% (+70%p)</b>", sent["text"].splitlines()[0])
        self.assertIn("고김프 구간", sent["text"])
        self.assertIn("2029년 과세 대비", sent["text"])
        self.assertEqual((self.state()["trend"], self.state()["target"]), ("UP", 100))

    def test_telegram_failure_keeps_state(self):
        self.world.telegram_status = 500
        before = self.state()
        self.assertEqual(self.execute()[0], 1)
        self.assertEqual(self.state(), before)
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
        self.assertEqual(self.world.pings, ["https://hc-ping.com/uuid/fail"])
        self.world.telegram_status = 200
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(len(self.world.sent), 1)

    def test_routing(self):
        def route(kind, **env):
            self.world.sent.clear()
            with mock.patch.dict(os.environ, {**ENV, **env}, clear=True):
                bot.send_telegram_message("x", kind)
            return self.world.sent[0]["chat_id"], self.world.sent[0].get("message_thread_id")
        everything = {
            "TELEGRAM_ACTION_CHAT_ID": "action", "TELEGRAM_OPS_CHAT_ID": "ops", "TELEGRAM_ACTION_THREAD_ID": "11",
            "TELEGRAM_BRIEFING_THREAD_ID": "22", "TELEGRAM_OPS_THREAD_ID": "33"
        }
        empty = dict.fromkeys(everything, "")   # 등록하지 않은 Secrets는 빈 문자열로 들어온다
        for kind in bot.ROUTES:
            self.assertEqual(route(kind, **empty), ("main", None))
        self.assertEqual(route("ACTION", **everything), ("action", 11))
        self.assertEqual(route("BRIEFING", **everything), ("main", 22))
        self.assertEqual(route("OPS", **everything), ("ops", 33))
        self.assertEqual(route("OPS", TELEGRAM_ACTION_CHAT_ID="action"), ("action", None))

    def test_optional_env_missing(self):
        del self.env["HEALTHCHECKS_PING_URL"]
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.world.pings, [])

    def test_timeouts(self):
        self.execute()
        self.assertEqual({t for h, t in self.world.calls if h != "hc-ping.com"}, {15})
        self.assertEqual({t for h, t in self.world.calls if h == "hc-ping.com"}, {10})

    def test_dry_run_changes_nothing(self):
        before = self.state()
        code, out = self.execute("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("<blockquote expandable>", out)
        self.assertEqual((self.world.sent, self.world.pings, self.state()), ([], [], before))
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))


class TagChecker(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack, self.seen = [], set()

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)
        self.seen.add((tag, tuple(attrs)))

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag, tag


class Message(BotTest):
    def check_html(self, text):
        checker = TagChecker()
        checker.feed(text)
        self.assertEqual(checker.stack, [])
        self.assertEqual(checker.seen, {("b", ()), ("blockquote", (("expandable", None),))})
        self.assertLess(len(text), 4096)

    def test_html_is_valid_for_every_target(self):
        for closes, mvrv, prev in ((45023.0, 0.905, 30), (45023.0, 1.2, 30), (80000.0, 0.9, 30), (80000.0, 0.9, 100), (45023.0, 1.2, None)):
            self.world.sent.clear()
            self.world.closes, self.world.mvrv = closes_ending_at(closes), {T1: mvrv}
            self.set_state(trend=None, target=prev)
            self.execute()
            self.check_html(self.world.sent[0]["text"])

    def test_dynamic_text_is_escaped(self):
        self.assertEqual(bot.esc("<b>&\"'"), "&lt;b&gt;&amp;\"'")
        with mock.patch.dict(os.environ, ENV, clear=True), contextlib.redirect_stdout(io.StringIO()):
            bot.notify_failure("a<b & c>d")
        self.assertIn("a&lt;b &amp; c&gt;d", self.world.sent[0]["text"])

    def test_no_removed_content(self):
        self.execute()
        for word in ("<pre", "과열", "반등", "펀딩", "프리미엄 지수", "공포탐욕", "CVD", "급락", "MEXC"):
            self.assertNotIn(word, self.world.sent[0]["text"])

    def test_month_start(self):
        self.execute()
        self.assertNotIn("월간 요약", self.world.sent[0]["text"])
        self.assertIn("(30일 변화율 누적 중)", self.world.sent[0]["text"])
        self.world.now = datetime(2027, 1, 1, 4, 20, tzinfo=timezone.utc)
        with mock.patch(__name__ + ".T1", date(2026, 12, 31)):
            self.world.mvrv = {date(2026, 12, 31): 0.905}
            self.execute()
        text = self.world.sent[1]["text"]
        self.assertIn("월간 요약 (2026-12)", text)
        self.assertIn("• 지난달 비중 변경: 0회", text)
        self.assertIn("대기 현금 70%의 원화 예치금", text)
        self.assertLess(text.index("월간 요약"), text.index("</blockquote>"))
        self.check_html(text)

    def test_regime_days(self):
        self.assertEqual(bot.regime_days([100.0 + i for i in range(130)] + [50.0] * 5), (5, False))
        self.assertEqual(bot.regime_days([100.0 - i * 0.4 for i in range(150)]), (31, True))

    def test_coupon_reminder(self):
        with mock.patch.dict(os.environ, {"BITHUMB_COUPON_START_DATE": "2026-12-01"}), contextlib.redirect_stdout(io.StringIO()):
            shown = [d for d in range(1, 61) if bot.coupon_reminder(date(2026, 11, 30) + timedelta(days=d))]
            self.assertEqual(shown, [28, 29, 30, 58, 59, 60])
            self.assertIsNone(bot.coupon_reminder(date(2026, 11, 29)))
            os.environ["BITHUMB_COUPON_START_DATE"] = "12/01"
            self.assertIsNone(bot.coupon_reminder(date(2026, 12, 28)))

    def test_realized_price_change(self):
        rows = [{"date_utc": "2026-11-23", "realized_price": "50000"}]
        self.assertEqual(bot.realized_price_change(rows, 49000, T1), "-2.0%")
        self.assertEqual(bot.realized_price_change(rows, 49000, T1 + timedelta(days=5)), "누적 중")


class ScanLog(BotTest):
    def test_old_rows_survive_header_extension(self):
        os.makedirs(os.path.dirname(bot.SCAN_LOG_FILE))
        old = ",".join(bot.LOG_FIELDS[:18]) + "\r\n2026-12-22 22:38:24,48438.4,45023.0,71810.02,DOWN,30,0.905,10.95,1,0.1,0.5,1.0,12,-2.3,0,A,0,\r\n"
        with open(bot.SCAN_LOG_FILE, "w", newline="") as f:
            f.write(old)
        self.execute()
        with open(bot.SCAN_LOG_FILE, newline="") as f:
            lines = f.read().split("\r\n")
        self.assertEqual(lines[0], ",".join(bot.LOG_FIELDS))
        self.assertEqual(lines[1], old.split("\r\n")[1])
        row = self.rows()[1]
        self.assertEqual((row["date_utc"], row["close_1d"], row["trend"], row["target"], row["mvrv"], row["mvrv_source"]),
                         ("2026-12-22", "45023.0", "DOWN", "30", "0.905", "CoinMetrics"))

        # 월간 성적표가 예전 행과 새 행을 함께 읽는다
        history = {str(T1 - timedelta(days=i)): (c, 0.9) for i, c in enumerate(reversed(self.world.closes))}
        report = monthly_report.build_report(history, bot.load_scans(), datetime(2027, 1, 1))
        self.assertIn("브리핑 기록 2건", report)
        self.assertNotIn("제안", report)


if __name__ == "__main__":
    unittest.main()
