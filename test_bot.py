"""외부 접속 없이 봇 전체 경로를 검증한다. 실행: python -m unittest -v test_bot"""
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import requests

import btc_alert_script as bot

T1 = date(2026, 12, 22)                 # 확정 일봉 일자 (화요일)
FRIDAY = date(2026, 12, 25)
MONTH_END = date(2026, 12, 31)
SMA = 72000.0
PING = "https://hc-ping.com/uuid"
ENV = {"TELEGRAM_BOT_TOKEN": "TOKEN", "TELEGRAM_CHAT_ID": "main", "HEALTHCHECKS_PING_URL": PING}


def closes_ending_at(last, before=1.5):
    # 마지막 종가가 last이고, 마지막 120일 평균이 정확히 SMA인 일봉. before가 1보다 크면 하락, 작으면 상승 추세에서 온 것
    flat = (SMA * 120 - last) / 119
    return [flat * before] * 80 + [flat] * 119 + [last]


class Response:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


class World:
    """requests.request 대역. down에 든 호스트는 연결 오류를 낸다"""
    def __init__(self):
        self.closes = closes_ending_at(45023.0)
        self.kraken_scale = 1.0
        self.live = 48438.0
        self.krw = 72_000_000.0
        self.down = set()
        self.telegram_status = 200
        self.telegram_limit = 99    # 이만큼 보낸 뒤부터는 전송이 실패한다
        self.sent, self.pings, self.calls = [], [], []
        self.move_to(T1)

    def move_to(self, base, hour=4, minute=20):
        """base 일봉이 확정된 날의 한국시간 hour+9시로 옮긴다 (기본 13:20)"""
        self.base = base
        self.now = datetime(base.year, base.month, base.day, hour, minute, tzinfo=timezone.utc) + timedelta(days=1)
        self.mvrv = {base: 0.905}
        self.bg = {"d": str(base), "mvrv": "0.91"}

    def delay_mvrv(self):
        self.mvrv = {self.base - timedelta(days=1): 0.93}
        self.bg = {"d": str(self.base - timedelta(days=7)), "mvrv": "0.95"}

    def candles(self, scale=1.0):
        midnight = datetime(self.base.year, self.base.month, self.base.day, tzinfo=timezone.utc)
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
            stamp = f"{self.base}T00:00:00.000000000Z"
            if params["metrics"] == "CapMVRVFF":
                return Response({"data": [{"time": stamp, "CapMVRVFF": "1.021"}]})
            rows = [{"time": f"{d}T00:00:00.000000000Z", "CapMVRVCur": str(v)} for d, v in sorted(self.mvrv.items())]
            return Response({"data": rows + ([] if self.base in self.mvrv else [{"time": stamp, "PriceUSD": "1"}])})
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
            if len(self.sent) >= self.telegram_limit:
                return Response({}, 500)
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
        self.set_state(trend="DOWN", target=30, last_checked_utc_date="2026-12-21",
                       last_market_cache={"mvrv_ratio": 0.93, "mvrv_date": "2026-12-21"})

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
        return bot.load_scans()

    def titles(self):
        """보낸 메시지의 (첫 줄, 무음 여부)"""
        return [(m["text"].splitlines()[0], m["disable_notification"]) for m in self.world.sent]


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

    def test_next_switch_prices_match_rules(self):
        """안내한 가격 바로 위아래의 종가를 실제 규칙에 넣으면 그 지점에서 비중이 바뀐다"""
        closes = [60000 + 137 * (i % 90) for i in range(200)]
        for target, trend, rp, count in ((30, "DOWN", 50000, 2), (30, "DOWN", 65000, 1), (0, "DOWN", 40000, 2), (0, "DOWN", 90000, 2),
                                         (100, "UP", 50000, 1), (100, "UP", 90000, 1)):
            switches = bot.next_switches(closes, target, rp)
            self.assertEqual(len(switches), count)   # 100%로 먼저 바뀌어 일어날 수 없는 전환은 안내하지 않는다
            for name, price, condition in switches:
                def after(close):
                    new_trend = bot.decide_trend((closes + [close])[-120:], trend)[0]
                    return bot.decide_target(new_trend, close / rp, target)
                before, crossed = after(price - 0.01), after(price + 0.01)
                if condition.startswith("미만"):
                    before, crossed = crossed, before
                self.assertNotEqual(before, crossed, name)
                self.assertIn(crossed, (0, 30) if name == "축소 기준" else (int(name.split("%")[0]),), name)

    def test_trend_start(self):
        closes = [100.0 + i for i in range(130)] + [50.0] * 5
        self.assertEqual(bot.trend_start(closes, T1), T1 - timedelta(days=4))


class PriceSources(BotTest):
    def test_unfinished_candle_is_excluded(self):
        for fetch in (bot.fetch_coinbase, bot.fetch_kraken):
            self.assertEqual(fetch(T1)["closes"][-1], 45023.0)

    def test_coinbase_down_uses_kraken(self):
        self.world.down = {"api.exchange.coinbase.com"}
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.world.sent, [])
        self.assertEqual((self.rows()[0]["price_source"], self.rows()[0]["price_gap"]), ("Kraken", ""))
        self.execute(force=True)
        self.assertIn("• 시세: ✅ Kraken", self.world.sent[0]["text"])
        self.assertIn("• 시세 교차 검증: ⚪ 미실시 (Kraken만 확인)", self.world.sent[0]["text"])

    def test_price_gap_is_recorded_without_message(self):
        self.world.kraken_scale = 1.02
        self.execute()
        self.assertEqual((self.world.sent, self.world.pings), ([], [PING]))
        self.assertAlmostEqual(float(self.rows()[0]["price_gap"]), 1.961)
        self.execute(force=True)
        self.assertIn("• 시세 교차 검증: 🚨 불일치 (종가 차이 1.96%)", self.world.sent[0]["text"])

    def test_missing_last_close_is_rejected(self):
        self.world.closes = self.world.closes[:-1]
        original = self.world.candles
        # T-1 봉이 아직 없는 상황: 하루씩 과거로 민다
        self.world.candles = lambda scale=1.0: [(t - 86400, c) for t, c in original(scale)[1:]]
        self.assertEqual(self.execute()[0], 1)

    def test_krw_and_fx_fallback(self):
        self.world.down = {"api.upbit.com", "open.er-api.com"}
        self.execute(force=True)
        self.assertIn("• 빗썸 원화가: ₩72,000,000", self.world.sent[0]["text"])
        self.assertIn(f"• 실시간 김치프리미엄: {(72e6 / (48438 * 1470) - 1) * 100:+.2f}%", self.world.sent[0]["text"])

    def test_krw_down_does_not_stop_check(self):
        self.world.down = {"api.upbit.com", "api.bithumb.com"}
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.rows()[0]["failed"], "krw")
        self.execute(force=True)
        self.assertIn("• 실시간 김치프리미엄: 조회 지연", self.world.sent[0]["text"])


class DateGate(BotTest):
    def test_waits_before_gate(self):
        self.world.move_to(T1, 4, 14)   # 한국시간 13:14
        self.world.delay_mvrv()
        before = self.state()
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual((self.world.sent, self.world.pings, self.state()), ([], [], before))
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [15, 15])
        self.assertEqual({h for h, _ in self.world.calls}, {"community-api.coinmetrics.io"})

    def test_early_run_completes_when_data_is_ready(self):
        self.world.move_to(T1, 3, 47)   # 한국시간 12:47
        self.execute()
        self.assertEqual((len(self.rows()), self.world.pings), (1, [PING]))

    def test_bgeometrics_after_gate(self):
        self.world.move_to(T1, 4, 15)   # 한국시간 13:15
        self.world.mvrv = {}
        self.execute()
        self.assertEqual(self.world.sent, [])
        self.assertEqual((self.rows()[0]["mvrv"], self.rows()[0]["mvrv_source"]), ("0.91", "BGeometrics"))
        self.execute(force=True)
        self.assertIn("• 온체인: ✅ BGeometrics (2026-12-22)", self.world.sent[0]["text"])

    def test_delay_after_gate_uses_cache_without_message(self):
        self.world.delay_mvrv()
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual((self.world.sent, self.world.pings), ([], [PING]))
        self.assertEqual((self.rows()[0]["mvrv"], self.rows()[0]["mvrv_source"]), ("", "직전 정상값 2026-12-21"))
        self.assertEqual(self.state()["last_market_cache"], {"mvrv_ratio": 0.93, "mvrv_date": "2026-12-21"})
        self.execute(force=True)
        self.assertIn("• 온체인: ⚪ 2026-12-22 값이 아직 없어 2026-12-21 값 사용", self.world.sent[0]["text"])
        self.assertIn("• MVRV: 0.930 (🚨 갱신 지연, 2026-12-21 값)", self.world.sent[0]["text"])

    def test_no_value_at_all_is_fatal(self):
        self.world.mvrv, self.world.bg = {}, {"d": "2026-12-15", "mvrv": "0.93"}
        self.set_state(trend="DOWN", target=30)
        self.assertEqual(self.execute()[0], 1)
        self.assertIn("[시스템 이상]", self.world.sent[0]["text"])


class QuietDay(BotTest):
    def test_completes_check_without_message(self):
        code, _ = self.execute()
        self.assertEqual((code, self.world.sent), (0, []))
        self.assertNotIn("api.telegram.org", [h for h, _ in self.world.calls])
        self.assertEqual([(r["date_utc"], r["target"], r["mvrv"], r["price_gap"]) for r in self.rows()], [("2026-12-22", "30", "0.905", "0.0")])
        state = self.state()
        self.assertEqual((state["last_checked_utc_date"], state["sent"]), ("2026-12-22", []))
        self.assertEqual((state["trend"], state["target"]), ("DOWN", 30))
        self.assertEqual(self.world.pings, [PING])

    def test_later_run_on_checked_day_does_nothing(self):
        self.execute()
        before, calls = self.state(), len(self.world.calls)
        self.world.move_to(T1, 5, 47)
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(len(self.world.calls), calls)   # 외부 호출 자체가 없다
        self.assertEqual((self.world.pings, len(self.rows()), self.state()), ([PING], 1, before))

    def test_log_failure_is_not_reported_as_healthy(self):
        open(os.path.dirname(bot.SCAN_LOG_FILE), "w").close()   # data 폴더 자리에 파일이 있어 기록할 수 없다
        self.assertEqual(self.execute()[0], 1)
        self.assertEqual(self.state()["last_checked_utc_date"], "2026-12-21")
        self.assertEqual(self.world.pings, [PING + "/fail"])
        self.assertEqual(self.titles(), [("🚨 [시스템 이상] BTC 신호 확정 후 기록·요약 단계에서 오류가 났습니다", False)])
        self.assertIn("• 원인: 2026-12-22 일봉, 점검 기록(scans.csv) 저장 실패", self.world.sent[0]["text"])

    def test_state_from_previous_version(self):
        self.set_state(trend="DOWN", target=30, last_checked_utc_date="2026-12-22", last_sent_utc_date="2026-12-22")
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual(self.world.calls, [])
        self.world.move_to(T1 + timedelta(days=1))
        self.execute()
        self.assertEqual(self.world.sent, [])
        self.assertNotIn("last_sent_utc_date", self.state())


class Switch(BotTest):
    def test_increase_rings_with_checklist(self):
        self.world.closes = closes_ending_at(80000.0)
        self.world.krw = 48438 * 1470 * 1.031
        self.execute()
        self.assertEqual(self.titles(), [("🟢 [ACTION 확정] BTC 30% → 100% 비중 확대", False)])
        text = self.world.sent[0]["text"]
        self.assertIn("• 추세: 🟢 상승 (2026-12-22부터 1일째), 권장 비중 100%", text)
        self.assertIn("실시간 김치프리미엄: +3.10% (높은 구간입니다. 2~3회로 나눠 지정가로 체결하십시오)", text)
        self.assertIn("0.04% 수수료 쿠폰", text)
        self.assertIn("2029년 과세 대비", text)
        self.assertEqual((self.state()["trend"], self.state()["target"], self.state()["trend_since"]), ("UP", 100, "2026-12-22"))
        self.assertEqual((self.rows()[0]["target"], self.world.pings), ("100", [PING]))

    def test_trend_start_date_is_kept_until_trend_changes(self):
        self.set_state(trend="DOWN", trend_since="2026-11-12", target=30)
        self.execute()
        self.assertEqual(self.state()["trend_since"], "2026-11-12")
        self.world.move_to(T1 + timedelta(days=1))
        self.world.closes = closes_ending_at(80000.0)
        self.execute()
        self.assertEqual(self.state()["trend_since"], "2026-12-23")

    def test_decrease_rings_once(self):
        self.world.mvrv = {T1: 1.2}
        self.world.krw = 48438 * 1470 * 1.029
        self.execute()
        self.assertEqual(self.titles(), [("🟠 [ACTION 확정] BTC 30% → 0% 비중 축소", False)])
        self.assertIn("모두 팔고 현금으로", self.world.sent[0]["text"])
        self.assertIn("실시간 김치프리미엄: +2.90%\n", self.world.sent[0]["text"])
        self.world.move_to(T1 + timedelta(days=1))
        self.world.mvrv = {self.world.base: 1.05}
        self.execute()
        self.assertEqual(len(self.world.sent), 1)
        self.assertEqual([r["target"] for r in self.rows()], ["0", "0"])

    def test_orders_for_30_percent(self):
        self.set_state(trend="DOWN", target=0)
        self.execute()
        self.assertIn("30%까지 여러 번 나눠 사십시오. 30%를 넘기지 마십시오", self.world.sent[0]["text"])
        self.set_state(trend="UP", target=100)
        self.execute()
        self.assertIn("🟠 [ACTION 확정] BTC 100% → 30% 비중 축소", self.world.sent[1]["text"])
        self.assertIn("30%만 남기고 파십시오", self.world.sent[1]["text"])

    def test_data_problems_are_shown_in_the_same_message(self):
        self.world.closes = closes_ending_at(80000.0)
        self.world.kraken_scale = 1.02
        self.world.delay_mvrv()
        self.execute()
        self.assertEqual(len(self.world.sent), 1)
        self.assertIs(self.world.sent[0]["disable_notification"], False)
        self.assertIn("🚨 불일치 (종가 차이 1.96%)", self.world.sent[0]["text"])
        self.assertIn("🚨 갱신 지연, 2026-12-21 값", self.world.sent[0]["text"])

    def test_log_failure_after_switch_does_not_repeat_it(self):
        self.world.mvrv = {T1: 1.2}
        blocker = os.path.dirname(bot.SCAN_LOG_FILE)
        open(blocker, "w").close()
        self.assertEqual(self.execute()[0], 1)
        self.assertEqual([t[0] for t in self.titles()], ["🟠 [ACTION 확정] BTC 30% → 0% 비중 축소", "🚨 [시스템 이상] BTC 신호 확정 후 기록·요약 단계에서 오류가 났습니다"])
        os.remove(blocker)
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual((len(self.world.sent), [r["target"] for r in self.rows()]), (2, ["0"]))
        self.assertEqual(self.world.pings, [PING + "/fail", PING])

    def test_second_switch_on_the_same_day_is_announced(self):
        """직전 값으로 전환을 알린 뒤 기록에 실패하고, 재시도에서 확정값이 비중을 되돌리면 그것도 알린다"""
        self.set_state(trend="DOWN", target=0)
        self.world.delay_mvrv()
        blocker = os.path.dirname(bot.SCAN_LOG_FILE)
        open(blocker, "w").close()
        self.assertEqual(self.execute()[0], 1)
        os.remove(blocker)
        self.world.mvrv = {T1: 1.12}
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual([t for t in self.titles() if "ACTION" in t[0]],
                         [("🟢 [ACTION 확정] BTC 0% → 30% 비중 확대", False), ("🟠 [ACTION 확정] BTC 30% → 0% 비중 축소", False)])
        self.assertEqual((self.state()["target"], [r["target"] for r in self.rows()]), (0, ["0"]))


class Near(BotTest):
    def near(self, last, mvrv, trend="DOWN", target=30):
        self.world.sent.clear()
        self.world.closes, self.world.mvrv = closes_ending_at(last, 0.5 if trend == "UP" else 1.5), {T1: mvrv}
        self.set_state(trend=trend, target=target)
        self.execute()
        return [t[1] for t in self.titles()] if self.world.sent and "[전환 근접]" in self.titles()[0][0] else self.world.sent

    def test_only_within_two_percent(self):
        self.assertEqual(self.near(45000, 1.085), [True])                    # 0% 축소 기준까지 +1.4%
        self.assertEqual(self.near(45000, 1.070), [])                        # +2.8%
        self.assertEqual(self.near(45000, 1.015, target=0), [True])          # 30% 확대 기준까지 -1.5%
        self.assertEqual(self.near(45000, 1.030, target=0), [])
        self.assertEqual(self.near(SMA * 1.02, 0.8), [True])                 # 100% 확대 기준
        self.assertEqual(self.near(SMA * 0.98, 2.0, "UP", 100), [True])      # 축소 기준
        self.assertEqual(self.near(SMA * 1.02, 2.0, "UP", 100), [])

    def test_not_sent_together_with_a_switch(self):
        self.near(45000, 1.01, "UP", 100)   # 0%로 줄인 날, 30% 확대 기준까지 -1%
        self.assertEqual(self.titles(), [("🟠 [ACTION 확정] BTC 100% → 0% 비중 축소", False)])

    def test_message_forbids_early_trading(self):
        self.near(45000, 1.085)
        text = self.world.sent[0]["text"]
        self.assertIn("➔ 오늘 선제 매매 금지 — 종가 확정 후 집행", text)
        self.assertIn("• 0% 축소 기준: 다음 일봉 종가 $45,622 이상 (MVRV 1.1)\n   (현재 종가 대비 +1.4%, +$622)", text)
        self.assertLess(text.index("0% 축소 기준"), text.index("100% 확대 기준"))   # 가까운 기준이 먼저
        self.assertEqual(self.world.pings, [PING])


class Weekly(BotTest):
    def test_only_after_friday_close(self):
        for offset in range(7):
            self.world.move_to(T1 + timedelta(days=offset))
            self.execute()
        self.assertEqual(self.titles(), [("✅ [주간 요약] BTC 봇 정상 작동 중", True)])
        text = self.world.sent[0]["text"]
        self.assertIn("➔ 매매 없음 — 현재 비중 30% 유지", text)
        self.assertIn("• 확정 일봉: 2026-12-25 (한국시간 12/26 오전 9시 마감)", text)
        self.assertIn("[참고 전용 — 매매 규칙 미반영]", text)
        self.assertIn("• 유통량 보정 MVRV (Free Float): 1.021", text)

    def test_switch_on_friday(self):
        self.world.move_to(FRIDAY)
        self.world.mvrv = {FRIDAY: 1.2}
        self.execute()
        self.assertEqual([t[1] for t in self.titles()], [False, True])
        self.assertIn("➔ 비중 전환이 확정된 날입니다 — 전환 알림의 지침대로 집행", self.world.sent[1]["text"])

    def test_summary_failure_after_switch(self):
        """전환 알림만 나가고 요약 전송이 실패하면, 재시도에서는 요약만 다시 보낸다"""
        self.world.move_to(FRIDAY)
        self.world.mvrv = {FRIDAY: 1.2}
        self.world.telegram_limit = 1
        self.assertEqual(self.execute()[0], 1)
        self.world.telegram_limit = 99
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual([t[0] for t in self.titles()], ["🟠 [ACTION 확정] BTC 30% → 0% 비중 축소", "✅ [주간 요약] BTC 봇 정상 작동 중"])
        self.assertIn("➔ 비중 전환이 확정된 날입니다", self.world.sent[1]["text"])

    def test_old_marks_are_cleared(self):
        self.set_state(trend="DOWN", target=30, sent=["2026-10-31 near", "2026-11-01 near"])
        self.world.move_to(FRIDAY)
        self.execute()
        self.assertEqual(self.state()["sent"], ["2026-11-01 near", "2026-12-25 summary"])


class Monthly(BotTest):
    def test_sent_once_after_last_day_of_month(self):
        self.world.move_to(MONTH_END - timedelta(days=1), 15, 30)   # 한국시간 1월 1일 00:30. 12월 31일 일봉이 아직 열려 있다
        self.execute()
        self.assertEqual(self.world.sent, [])
        for day in range(3):
            self.world.move_to(MONTH_END + timedelta(days=day))
            self.execute()
        monthly = [t for t in self.titles() if "월간" in t[0]]
        self.assertEqual(monthly, [("📊 [월간 성적표] BTC 2026년 12월", True)])

    def test_missed_first_day_is_made_up_until_seventh(self):
        self.world.move_to(date(2027, 1, 3))   # 한국시간 1월 4일에 처음 실행
        self.execute()
        self.assertEqual(self.titles(), [("📊 [월간 성적표] BTC 2026년 12월", True)])
        for base, count in ((date(2027, 1, 6), 1), (date(2027, 1, 7), 0)):   # 한국시간 1월 7일과 8일에 처음 실행
            self.world.sent.clear()
            self.set_state(trend="DOWN", target=30)
            self.world.move_to(base)
            self.execute()
            self.assertEqual(len(self.world.sent), count)

    def test_contents(self):
        for day, mvrv in ((22, 0.905), (23, 1.2), (25, 1.05), (30, 0.95)):
            self.world.move_to(date(2026, 12, day))
            self.world.mvrv = {self.world.base: mvrv}
            self.world.kraken_scale = 1.02 if day == 25 else 1.0
            self.world.down = {"api.exchange.coinbase.com"} if day == 30 else set()
            self.execute()
        self.world.move_to(date(2026, 12, 29))
        self.world.down = {"api.exchange.coinbase.com", "api.kraken.com"}
        self.set_state(**{**self.state(), "last_checked_utc_date": None})
        self.execute()
        self.world.down = set()
        self.world.move_to(MONTH_END)
        self.world.delay_mvrv()
        self.world.mvrv = {date(2026, 12, 30): 0.95}
        self.execute()
        text = next(m["text"] for m in self.world.sent if "월간" in m["text"])
        for line in ("• 일봉: 10일 중 5일 처리 (기록을 시작한 12-22부터)", "• 누락: 5일 (12-24, 12-26, 12-27, 12-28, 12-29)",
                     "• 시스템 이상 경고: 1건 (12-29)", "• 시세 교차 검증: 4일 실시, 불일치 1일 (12-25)", "• 예비 시세(Kraken) 사용: 1일 (12-30)",
                     "• 온체인 갱신 지연: 1일 (12-31)", "추세와 비중 (2026-12-31 기준)", "• 12월 비중 전환: 2회 (12-23 30% → 0%, 12-30 0% → 30%)",
                     "• 대기 현금 70%의 원화 예치금 이용료·CMA·MMF 이자 운용 상태를 점검하십시오"):
            self.assertIn(line, text.splitlines())
        for word in ("제안", "후보", "15개", "보유 대비", "수익률 비교"):
            self.assertNotIn(word, text)

    def test_broken_log_does_not_block_a_switch(self):
        """손상된 기록 때문에 성적표를 만들지 못해도 전환 알림은 먼저 나가고, 오류는 한 번만 알린다"""
        os.makedirs(os.path.dirname(bot.SCAN_LOG_FILE))
        with open(bot.SCAN_LOG_FILE, "w") as f:
            f.write(",".join(bot.LOG_FIELDS) + "\n" + "," * 18 + "2026-12-01,손상,,,,\n" + "," * 18 + "2026-12-30,,,,,손상\n")
        self.world.move_to(MONTH_END)
        for mvrv, titles in ((0.905, []), (1.2, ["🟠 [ACTION 확정] BTC 30% → 0% 비중 축소"])):
            self.set_state(trend="DOWN", target=30)
            self.world.sent.clear()
            self.world.mvrv = {MONTH_END: mvrv}
            for _ in range(2):
                self.assertEqual(self.execute()[0], 1)
            self.assertEqual([t[0] for t in self.titles()], titles + ["🚨 [시스템 이상] BTC 신호 확정 후 기록·요약 단계에서 오류가 났습니다"])
            self.assertNotIn("손상", self.world.sent[-1]["text"])

    def test_fully_invested_has_no_cash_line(self):
        self.set_state(trend="UP", target=100)
        self.world.closes = closes_ending_at(80000.0)
        self.world.move_to(MONTH_END)
        self.execute()
        self.assertIn("• 축소 기준: 다음 일봉 종가", self.world.sent[0]["text"])
        self.assertNotIn("대기 현금", self.world.sent[0]["text"])


class Failure(BotTest):
    def test_both_price_sources_down(self):
        self.world.down = {"api.exchange.coinbase.com", "api.kraken.com"}
        code, out = self.execute()
        self.assertEqual(code, 1)
        self.assertEqual(self.titles(), [("🚨 [시스템 이상] BTC 매매 신호를 확정하지 못했습니다", False)])
        self.assertIn("• 원인: 2026-12-22 일봉, 시세 1·2차 소스(Coinbase·Kraken) 모두 조회 실패", self.world.sent[0]["text"])
        self.assertEqual(self.world.pings, [PING + "/fail"])
        state = self.state()
        self.assertEqual((state["trend"], state["target"], state["last_checked_utc_date"]), ("DOWN", 30, "2026-12-21"))
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
        self.assertNotIn("secret url", out)

    def test_same_failure_is_alerted_once_a_day_and_retried(self):
        self.world.down = {"community-api.coinmetrics.io", "bitcoin-data.com"}
        for hour in (5, 6, 7):
            self.world.move_to(T1, hour, 47)
            self.assertEqual(self.execute()[0], 1)
        self.assertEqual((len(self.world.sent), self.world.pings), (1, [PING + "/fail"] * 3))
        self.world.down = set()
        self.assertEqual(self.execute()[0], 0)
        self.assertEqual((len(self.world.sent), len(self.rows()), self.world.pings[-1]), (1, 1, PING))
        self.world.move_to(T1 + timedelta(days=1))
        self.world.down = {"api.exchange.coinbase.com", "api.kraken.com"}
        self.execute()
        self.assertEqual(len(self.world.sent), 2)   # 다음 날은 다시 알린다

    def test_required_message_failure_is_retried(self):
        def switch(): self.world.closes = closes_ending_at(80000.0)
        def near(): self.world.mvrv = {T1: 1.085}
        def summary(): self.world.move_to(FRIDAY)
        def monthly(): self.world.move_to(date(2027, 1, 3))
        def coupon(): self.env["BITHUMB_COUPON_START_DATE"] = "2026-11-24"
        for reason in (switch, near, summary, monthly, coupon):
            with self.subTest(reason=reason.__name__):
                self.doCleanups()
                self.setUp()
                reason()
                self.world.telegram_status = 500
                before = self.state()
                self.assertEqual(self.execute()[0], 1)
                for key in ("trend", "target", "last_checked_utc_date"):
                    self.assertEqual(self.state()[key], before[key])
                self.assertEqual(self.state().get("sent", []), [])
                self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))
                self.assertEqual(self.world.pings, [PING + "/fail"])
                self.world.telegram_status = 200
                self.assertEqual(self.execute()[0], 0)
                self.assertEqual((len(self.world.sent), len(self.rows())), (1, 1))
                self.assertEqual(self.state()["last_checked_utc_date"], str(self.world.base))
                self.assertEqual(self.world.pings, [PING + "/fail", PING])

    def test_text_is_escaped_on_sending(self):
        with mock.patch.dict(os.environ, ENV):
            bot.send_telegram_message("<b>&\"'")
        self.assertEqual((self.world.sent[0]["text"], self.world.sent[0]["parse_mode"]), ("&lt;b&gt;&amp;\"'", "HTML"))


class ManualCheck(BotTest):
    def test_changes_nothing_but_sends_silently(self):
        for prepare in (lambda: None, self.execute):   # 정규 점검 전과 후
            prepare()
            self.world.sent.clear(); self.world.pings.clear()
            before, rows = self.state(), self.rows()
            self.assertEqual(self.execute(force=True)[0], 0)
            self.assertEqual(self.titles(), [("🔧 [수동 점검] BTC 시세 연결 결과", True)])
            self.assertIn("➔ 점검용 메시지입니다. 매매 신호가 아닙니다.", self.world.sent[0]["text"])
            self.assertEqual((self.state(), self.rows(), self.world.pings), (before, rows, []))

    def test_does_not_consume_a_switch(self):
        self.world.mvrv = {T1: 1.2}
        self.execute(force=True)
        self.assertIn("• 저장된 상태: 2026-12-21까지 점검, 비중 30%", self.world.sent[0]["text"])
        self.assertIn("권장 비중 0%", self.world.sent[0]["text"])
        self.execute()
        self.assertEqual(self.titles()[1], ("🟠 [ACTION 확정] BTC 30% → 0% 비중 축소", False))

    def test_failure_is_reported_without_marks(self):
        self.world.down = {"api.exchange.coinbase.com", "api.kraken.com"}
        before = self.state()
        self.assertEqual(self.execute(force=True)[0], 1)
        self.assertEqual(self.titles(), [("🔧 [수동 점검] 실패", False)])
        self.assertEqual((self.state(), self.world.pings), (before, []))


class Coupon(BotTest):
    LINE = "🎟 빗썸 0.04% 수수료 쿠폰 만료 임박 — 갱신 확인"

    def test_only_on_day_28_and_30(self):
        for day in range(26, 33):
            with self.subTest(day=day):
                self.world.sent.clear()
                self.set_state(trend="DOWN", target=30)
                self.env["BITHUMB_COUPON_START_DATE"] = str(date(2026, 12, 23) - timedelta(days=day - 1))
                self.execute()
                self.assertEqual(self.titles(), [(self.LINE, True)] if day in (28, 30) else [])

    def test_cycle_and_invalid_date(self):
        with mock.patch.dict(os.environ, {"BITHUMB_COUPON_START_DATE": "2026-12-01"}), contextlib.redirect_stdout(io.StringIO()):
            shown = [d for d in range(1, 61) if bot.coupon_reminder(date(2026, 11, 30) + timedelta(days=d))]
            self.assertEqual(shown, [28, 30, 58, 60])
            self.assertIsNone(bot.coupon_reminder(date(2026, 11, 29)))
            os.environ["BITHUMB_COUPON_START_DATE"] = "12/01"
            self.assertIsNone(bot.coupon_reminder(date(2026, 12, 28)))

    def test_joins_another_message_on_the_same_day(self):
        self.world.move_to(FRIDAY)
        self.env["BITHUMB_COUPON_START_DATE"] = "2026-11-27"   # 12월 26일이 30일차
        self.execute()
        self.assertEqual(len(self.world.sent), 1)
        self.assertIn("[주간 요약]", self.world.sent[0]["text"])
        self.assertEqual(self.world.sent[0]["text"].splitlines()[-1], self.LINE)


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
        self.world.move_to(FRIDAY)
        self.execute()
        self.assertEqual({t for h, t in self.world.calls if h != "hc-ping.com"}, {15})
        self.assertEqual({t for h, t in self.world.calls if h == "hc-ping.com"}, {10})

    def test_dry_run_changes_nothing(self):
        self.world.move_to(FRIDAY)
        before = self.state()
        code, out = self.execute("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("[주간 요약]", out)
        self.assertIn("[수동 점검]", out)
        self.assertEqual((self.world.sent, self.world.pings, self.state()), ([], [], before))
        self.assertFalse(os.path.exists(bot.SCAN_LOG_FILE))

    def test_every_message_fits_and_reads_clean(self):
        self.env["BITHUMB_COUPON_START_DATE"] = "2026-12-04"
        for closes, mvrv, prev, base in ((45023.0, 0.905, 30, MONTH_END), (45023.0, 1.2, 30, FRIDAY), (80000.0, 0.9, 30, FRIDAY),
                                         (80000.0, 0.9, 100, MONTH_END), (45023.0, 1.085, 30, FRIDAY), (45023.0, 1.2, None, T1)):
            self.set_state(trend=None, target=prev)
            self.world.move_to(base)
            self.world.closes, self.world.mvrv = closes_ending_at(closes), {base: mvrv}
            self.execute(force=True)
            self.execute()
        self.assertGreater(len(self.world.sent), 12)
        for message in self.world.sent:
            self.assertNotRegex(message["text"], "[<>&]|None|nan|inf|\\{|\\}")
            self.assertLess(len(message["text"]), 4096)


class ScanLog(BotTest):
    def test_old_rows_survive_header_extension(self):
        os.makedirs(os.path.dirname(bot.SCAN_LOG_FILE))
        old = (",".join(bot.LOG_FIELDS[:-1]) + "\r\n"
               "2026-12-22 01:39:40,48438.4,45023.0,71810.02,DOWN,30,0.905,10.95,1,0.1,0.5,1.0,12,-2.3,0,A,0,\r\n"
               "2026-12-22 11:39:49,48438.4,45023.0,71810.02,DOWN,30,0.905,,,,,,,,,,,,2026-12-21,49518.28,1.289,Coinbase,CoinMetrics\r\n")
        with open(bot.SCAN_LOG_FILE, "w", newline="") as f:
            f.write(old)
        self.execute()
        with open(bot.SCAN_LOG_FILE, newline="") as f:
            lines = f.read().split("\r\n")
        self.assertEqual(lines[0], ",".join(bot.LOG_FIELDS))
        self.assertEqual(lines[1:3], old.split("\r\n")[1:3])
        row = self.rows()[2]
        self.assertEqual((row["date_utc"], row["close_1d"], row["trend"], row["target"], row["mvrv"], row["mvrv_source"], row["price_gap"]),
                         ("2026-12-22", "45023.0", "DOWN", "30", "0.905", "CoinMetrics", "0.0"))

    def test_realized_price_change(self):
        rows = [{"date_utc": "2026-11-23", "realized_price": "50000"}]
        self.assertEqual(bot.realized_price_change(rows, 49000, T1), "-2.0%")
        self.assertEqual(bot.realized_price_change(rows, 49000, T1 + timedelta(days=5)), "누적 중")


if __name__ == "__main__":
    unittest.main()
