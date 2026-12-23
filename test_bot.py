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
PING = "https://hc-ping.com/uuid"
ENV = {"TELEGRAM_BOT_TOKEN": "TOKEN", "TELEGRAM_CHAT_ID": "main", "HEALTHCHECKS_PING_URL": PING}
BACKUP_RUN = datetime(2026, 12, 23, 4, 25, tzinfo=timezone.utc)   # KST 13:25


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
            if params["metrics"] == "PriceUSD,CapMVRVCur":   # 월간 성적표의 전체 이력
                return Response({"data": [{"time": f"{T1 - timedelta(days=i)}T00:00:00.000000000Z", "PriceUSD": str(c), "CapMVRVCur": "0.9"}
                                          for i, c in enumerate(reversed(self.closes))]})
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

    def execute(self, *argv, force=False):
        """(종료 코드, 콘솔 출력)"""
        out = io.StringIO()
        env = {**self.env, "FORCE_SEND": "true" if force else ""}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.argv", ["bot", *argv]), \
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
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.world.sent, [])   # 판정에 지장이 없으므로 기록에만 남긴다
        self.assertEqual(self.rows()[0]["price_source"], "Kraken")
        self.execute(force=True)
        text = self.world.sent[0]["text"]
        self.assertIn("[백업 시세 사용: Kraken]", text.splitlines()[0])
        self.assertIn("• 시세 소스: Kraken", text)

    def test_small_price_gap_is_quiet(self):
        self.world.kraken_scale = 1.009
        self.execute()
        self.assertEqual(self.world.sent, [])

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
        self.assertEqual(self.world.pings, [PING + "/fail"])
        self.assertEqual(self.state(), before)
        self.assertNotIn("secret url", out)

    def test_krw_and_fx_fallback(self):
        self.world.down = {"api.upbit.com", "open.er-api.com"}
        self.execute(force=True)
        self.assertIn("• 빗썸 원화가: ₩72,000,000", self.world.sent[0]["text"])
        self.assertIn(f"• 실시간 김치프리미엄: {(72e6 / (48438 * 1470) - 1) * 100:+.2f}%", self.world.sent[0]["text"])

    def test_krw_down_does_not_stop_check(self):
        self.world.down = {"api.upbit.com", "api.bithumb.com"}
        code, _ = self.execute(force=True)
        self.assertEqual(code, 0)
        self.assertIn("• 실시간 김치프리미엄: 조회 지연", self.world.sent[0]["text"])
        self.assertEqual(self.rows()[0]["failed"], "krw")


class DateGate(BotTest):
    def setUp(self):
        super().setUp()
        self.world.mvrv = {T1 - timedelta(days=1): 0.93}

    def test_waits_before_gate(self):
        self.world.now = datetime(2026, 12, 23, 4, 14, tzinfo=timezone.utc)   # KST 13:14
        before = self.state()
        code, _ = self.execute()
        self.assertEqual((code, self.world.sent, self.world.pings), (0, [], []))
        self.assertEqual(self.state(), before)
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [15, 15])
        self.assertNotIn("bitcoin-data.com", [h for h, _ in self.world.calls])

    def test_bgeometrics_after_gate(self):
        self.world.now = datetime(2026, 12, 23, 4, 15, tzinfo=timezone.utc)  # KST 13:15
        self.execute()
        self.assertEqual(self.world.sent, [])
        self.assertEqual((self.rows()[0]["mvrv"], self.rows()[0]["mvrv_source"]), ("0.91", "BGeometrics"))
        self.execute(force=True)
        text = self.world.sent[0]["text"]
        self.assertIn("• 온체인 소스: BGeometrics", text)
        self.assertIn("[백업 온체인 사용: BGeometrics]", text.splitlines()[0])

    def test_delay_after_gate_sends_silent_notice(self):
        self.world.bg = {"d": "2026-12-21", "mvrv": "0.93"}
        code, _ = self.execute()
        self.assertEqual((code, len(self.world.sent)), (0, 1))
        self.assertIs(self.world.sent[0]["disable_notification"], True)
        self.assertIn("[온체인 데이터 지연 · 기준일 2026-12-21]", self.world.sent[0]["text"].splitlines()[0])
        self.assertEqual(self.world.pings, [PING])
        self.assertEqual(self.rows()[0]["mvrv"], "")
        self.assertEqual(self.state()["last_market_cache"], {"mvrv_ratio": 0.93, "mvrv_date": "2026-12-21"})
        self.assertEqual(self.state()["last_checked_utc_date"], "2026-12-22")
        self.world.now = BACKUP_RUN
        self.execute()
        self.assertEqual((len(self.world.sent), len(self.rows())), (1, 1))

    def test_both_sources_failing_is_ops_and_retried(self):
        self.world.down = {"community-api.coinmetrics.io", "bitcoin-data.com"}
        before = self.state()
        self.assertEqual(self.execute()[0], 1)
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn("[OPS]", self.world.sent[0]["text"])
        self.assertIs(self.world.sent[0]["disable_notification"], False)
        self.assertEqual(self.state(), before)
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
        self.world.now, self.world.down, self.world.mvrv = BACKUP_RUN, set(), {T1: 0.905}
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual((len(self.world.sent), len(self.rows())), (1, 1))
        self.assertEqual(self.world.pings, [PING + "/fail", PING])

    def test_no_value_at_all_is_fatal(self):
        self.world.mvrv, self.world.bg = {}, {"d": "2026-12-15", "mvrv": "0.93"}
        self.set_state(trend="DOWN", target=30)
        self.assertEqual(self.execute()[0], 1)
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn("[OPS]", self.world.sent[0]["text"])

    def test_forced_early_status_keeps_regular_check(self):
        self.world.now = datetime(2026, 12, 23, 3, 30, tzinfo=timezone.utc)   # KST 12:30
        self.world.bg = {"d": "2026-12-21", "mvrv": "0.93"}
        self.execute(force=True)
        self.assertEqual((len(self.world.sent), self.world.pings), (1, []))
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
        self.world.now = datetime(2026, 12, 23, 4, 20, tzinfo=timezone.utc)
        self.world.mvrv = {T1: 0.905}
        self.execute()
        self.assertEqual((len(self.world.sent), self.world.pings), (1, [PING]))
        self.assertEqual([r["mvrv"] for r in self.rows()], ["0.905"])


class DailyPolicy(BotTest):
    """평시에는 보내지 않고, 예외가 있을 때만 보낸다"""
    def test_quiet_day_sends_nothing_but_completes_check(self):
        code, _ = self.execute()
        self.assertEqual((code, self.world.sent), (0, []))
        self.assertNotIn("api.telegram.org", [h for h, _ in self.world.calls])
        self.assertEqual([(r["date_utc"], r["target"], r["mvrv"]) for r in self.rows()], [("2026-12-22", "30", "0.905")])
        state = self.state()
        self.assertEqual((state["last_checked_utc_date"], state["last_sent_utc_date"]), ("2026-12-22", None))
        self.assertEqual((state["trend"], state["target"]), ("DOWN", 30))
        self.assertEqual(self.world.pings, [PING])

    def test_backup_run_on_checked_day_does_nothing(self):
        self.execute()
        before, calls = self.state(), len(self.world.calls)
        self.world.now = BACKUP_RUN
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(len(self.world.calls), calls)   # 외부 호출 자체가 없다
        self.assertEqual((self.world.sent, self.world.pings, len(self.rows())), ([], [PING], 1))
        self.assertEqual(self.state(), before)

    def test_forced_status_on_checked_day_is_silent(self):
        self.execute()
        self.assertEqual(self.execute(force=True)[0], 0)
        self.assertEqual(len(self.world.sent), 1)
        self.assertIs(self.world.sent[0]["disable_notification"], True)
        self.assertEqual(self.world.sent[0]["parse_mode"], "HTML")
        self.assertTrue(self.world.sent[0]["text"].startswith("<b>[유지 · 무음] 비트코인 목표 비중: 30% 유지</b>"))
        self.assertIn("<blockquote expandable>", self.world.sent[0]["text"])
        self.assertEqual((len(self.rows()), self.world.pings), (1, [PING]))

    def test_target_change_rings(self):
        self.world.closes = closes_ending_at(80000.0)
        self.world.krw = 80_000_000.0
        self.execute()
        self.assertEqual(len(self.world.sent), 1)
        sent = self.world.sent[0]
        self.assertIs(sent["disable_notification"], False)
        self.assertIn("<b>🚨 [ACTION REQUIRED] 목표 비중 변경: 30% → 100% (+70%p)</b>", sent["text"].splitlines()[0])
        self.assertIn("고김프 구간", sent["text"])
        self.assertIn("2029년 과세 대비", sent["text"])
        self.assertEqual((self.state()["trend"], self.state()["target"]), ("UP", 100))
        self.assertEqual((self.rows()[0]["target"], self.world.pings), ("100", [PING]))

    def test_change_found_by_forced_run_rings_once(self):
        self.execute()
        self.world.mvrv = {T1: 1.2}
        self.execute(force=True)
        self.assertIs(self.world.sent[0]["disable_notification"], False)
        self.assertIn("30% → 0% (-30%p)", self.world.sent[0]["text"])
        self.assertEqual((self.state()["target"], len(self.rows())), (0, 1))
        next_day = T1 + timedelta(days=1)
        self.world.now += timedelta(days=1)
        with mock.patch(__name__ + ".T1", next_day):
            self.world.mvrv = {next_day: 1.05}
            self.execute()
        self.assertEqual(len(self.world.sent), 1)
        self.assertEqual([r["target"] for r in self.rows()], ["30", "0"])

    def test_price_gap_sends_silent_notice(self):
        self.world.kraken_scale = 1.011
        self.execute()
        self.assertEqual(len(self.world.sent), 1)
        self.assertIs(self.world.sent[0]["disable_notification"], True)
        self.assertIn("[시세 소스 괴리 주의]", self.world.sent[0]["text"].splitlines()[0])
        self.assertEqual(self.world.pings, [PING])

    def test_coincident_reasons_are_one_ringing_message(self):
        self.world.closes = closes_ending_at(80000.0)
        self.world.kraken_scale = 1.011
        self.world.mvrv, self.world.bg = {T1 - timedelta(days=1): 0.93}, {"d": "2026-12-15", "mvrv": "0.9"}
        self.env["BITHUMB_COUPON_START_DATE"] = "2026-11-24"   # 30일차
        self.execute()
        self.assertEqual(len(self.world.sent), 1)
        lines = self.world.sent[0]["text"].splitlines()
        self.assertIs(self.world.sent[0]["disable_notification"], False)
        self.assertIn("[온체인 데이터 지연 · 기준일 2026-12-21] [시세 소스 괴리 주의]", lines[0])
        self.assertIn("[ACTION REQUIRED]", lines[1])
        self.assertIn("쿠폰 만료 임박", lines[-1])

    def test_coupon_reminder_only_on_day_28_and_30(self):
        for day in range(26, 33):
            with self.subTest(day=day):
                self.world.sent.clear()
                self.set_state(trend="DOWN", target=30)
                self.env["BITHUMB_COUPON_START_DATE"] = str(date(2026, 12, 23) - timedelta(days=day - 1))
                self.execute()
                expected = [("🎟 빗썸 0.04% 수수료 쿠폰 만료 임박 — 갱신 확인", True)] if day in (28, 30) else []
                self.assertEqual([(m["text"], m["disable_notification"]) for m in self.world.sent], expected)

    def test_coupon_reminder_is_not_repeated_after_manual_status(self):
        self.env["BITHUMB_COUPON_START_DATE"] = "2026-11-24"   # 30일차
        self.world.now = datetime(2026, 12, 23, 2, 0, tzinfo=timezone.utc)   # KST 11:00, T-1 온체인 미갱신
        self.world.mvrv, self.world.bg = {T1 - timedelta(days=1): 0.93}, {"d": "2026-12-15", "mvrv": "0.9"}
        self.execute(force=True)
        self.assertIn("쿠폰 만료 임박", self.world.sent[0]["text"].splitlines()[-1])
        self.world.now, self.world.mvrv = datetime(2026, 12, 23, 4, 20, tzinfo=timezone.utc), {T1: 0.905}
        self.execute()
        self.assertEqual((len(self.world.sent), len(self.rows()), self.world.pings), (1, 1, [PING]))

    def test_required_message_failure_is_retried(self):
        def change(): self.world.closes = closes_ending_at(80000.0)
        def gap(): self.world.kraken_scale = 1.011
        def coupon(): self.env["BITHUMB_COUPON_START_DATE"] = "2026-11-24"
        for reason in (change, gap, coupon):
            with self.subTest(reason=reason.__name__):
                self.doCleanups()
                self.setUp()
                reason()
                self.world.telegram_status = 500
                before = self.state()
                self.assertEqual(self.execute()[0], 1)
                self.assertEqual(self.state(), before)
                self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
                self.assertEqual(self.world.pings, [PING + "/fail"])
                self.world.telegram_status, self.world.now = 200, BACKUP_RUN
                self.assertEqual(self.execute()[0], 0)
                self.assertEqual((len(self.world.sent), len(self.rows())), (1, 1))
                self.assertEqual(self.state()["last_checked_utc_date"], "2026-12-22")
                self.assertEqual(self.world.pings, [PING + "/fail", PING])

    def test_log_failure_is_not_reported_as_healthy(self):
        open(os.path.dirname(bot.SCAN_LOG_FILE), "w").close()   # data 폴더 자리에 파일이 있어 기록할 수 없다
        before = self.state()
        self.assertEqual(self.execute()[0], 1)
        self.assertEqual((self.state(), self.world.pings), (before, [PING + "/fail"]))
        self.assertIn("scans.csv", self.world.sent[0]["text"])

    def test_state_from_previous_version_counts_as_checked(self):
        self.set_state(trend="DOWN", target=30, last_sent_utc_date="2026-12-22")
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.world.calls, [])


class Delivery(BotTest):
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
        self.execute(force=True)
        self.assertEqual({t for h, t in self.world.calls if h != "hc-ping.com"}, {15})
        self.assertEqual({t for h, t in self.world.calls if h == "hc-ping.com"}, {10})

    def test_dry_run_changes_nothing(self):
        before = self.state()
        code, out = self.execute("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("평시라 실제로는 발송하지 않음", out)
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
            self.execute(force=True)
            self.check_html(self.world.sent[0]["text"])

    def test_dynamic_text_is_escaped(self):
        self.assertEqual(bot.esc("<b>&\"'"), "&lt;b&gt;&amp;\"'")
        with mock.patch.dict(os.environ, ENV, clear=True), contextlib.redirect_stdout(io.StringIO()):
            bot.notify_failure("a<b & c>d")
        self.assertIn("a&lt;b &amp; c&gt;d", self.world.sent[0]["text"])

    def test_no_removed_content(self):
        self.execute(force=True)
        self.assertIn("(30일 변화율 누적 중)", self.world.sent[0]["text"])
        for word in ("<pre", "과열", "반등", "펀딩", "프리미엄 지수", "공포탐욕", "CVD", "급락", "MEXC"):
            self.assertNotIn(word, self.world.sent[0]["text"])

    def test_coupon_reminder(self):
        with mock.patch.dict(os.environ, {"BITHUMB_COUPON_START_DATE": "2026-12-01"}), contextlib.redirect_stdout(io.StringIO()):
            shown = [d for d in range(1, 61) if bot.coupon_reminder(date(2026, 11, 30) + timedelta(days=d))]
            self.assertEqual(shown, [28, 30, 58, 60])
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


class MonthlyReport(BotTest):
    def send(self, now=datetime(2027, 1, 1, 2, 13, tzinfo=timezone.utc)):   # KST 11:13
        with mock.patch.object(monthly_report, "now_utc", lambda: now), mock.patch.dict(os.environ, self.env, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            monthly_report.main()
        return self.world.sent[-1]

    def log(self, day, target, **extra):
        bot.log_scan({"utc": f"2026-12-{day} 04:20:00", "price": 48000, "close_1d": 48000, "ma": 72000, "trend": "DOWN",
                      "target": target, "date_utc": f"2026-12-{day - 1}", **extra})

    def test_silent_report_with_current_status(self):
        for day, target in ((23, 30), (24, 0), (30, 0), (31, 30)):
            self.log(day, target, mvrv=0.96, realized_price=50000)
        sent = self.send()
        self.assertIs(sent["disable_notification"], True)
        for line in ("• 목표 비중: 30% (하락 추세 81일째)", "• 100% 전환선: 일봉 종가 $74,160 초과 시",
                     "• 0% 축소선: MVRV 1.1 이상 (현 환산 $55,000 · 동적 변동)", "• 지난달(2026-12) 비중 변경: 2회",
                     "• 대기 현금 70%의 원화 예치금 이용료·CMA·MMF 이자 운용 상태를 점검하세요", "• 마지막 점검: 2026-12-31 13:20 KST"):
            self.assertIn(line, sent["text"].splitlines())
        for word in ("제안", "후보", "15개"):
            self.assertNotIn(word, sent["text"])
        checker = TagChecker()
        checker.feed(sent["text"])
        self.assertEqual((checker.stack, checker.seen), ([], {("b", ())}))

    def test_fully_invested_has_no_cash_line(self):
        self.set_state(trend="UP", target=100)
        self.log(31, 100, realized_price=50000)
        text = self.send()["text"]
        self.assertIn("• 하락 전환선: 일봉 종가 $69,840 미만 시", text)
        self.assertNotIn("대기 현금", text)

    def test_stopped_bot_is_flagged(self):
        self.log(29, 30, realized_price=50000)
        self.assertIn("• 마지막 점검: 2026-12-29 13:20 KST ⚠️ 확인 필요", self.send()["text"])

    def test_old_rows_do_not_distort_realized_price(self):
        # 예전 행은 종가와 MVRV의 일자가 다를 수 있으므로 CoinMetrics의 같은 일자 값(45023 / 0.9)으로 환산한다
        self.log(23, 30, mvrv=0.5)
        self.assertIn(f"현 환산 ${45023 / 0.9 * 1.1:,.0f}", self.send()["text"])

    def test_failure_goes_to_ops(self):
        self.world.down = {"community-api.coinmetrics.io"}
        sent = self.send()
        self.assertIn("생성 실패", sent["text"])
        self.assertIs(sent["disable_notification"], False)

    def test_regime_days(self):
        self.assertEqual(monthly_report.regime_days([100.0 + i for i in range(130)] + [50.0] * 5), 5)


if __name__ == "__main__":
    unittest.main()
