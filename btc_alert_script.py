import argparse
import csv
import html
import json
import math
import os
import sys
import time
import traceback
import requests
from datetime import date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

class BotError(Exception):
    """OPS 알림에 문구를 그대로 실어도 되는 장애 (비밀값이 섞이지 않은 메시지만 담는다)"""

def now_utc():
    return datetime.now(timezone.utc)


# =========================================================================
# [0] HTTP 공통, 텔레그램 발송, 데드맨 스위치
# =========================================================================
HTTP_TRIES = 3

def http_request(name, method, url, timeout=15, **kwargs):
    # 네트워크 오류·429·5xx만 재시도. 마지막 응답을 반환하고, 응답이 전혀 없으면 None
    # 예외 문구에는 토큰이 든 URL이 섞일 수 있고 실행 로그는 공개되므로 예외 종류만 출력한다
    res = None
    for i in range(HTTP_TRIES):
        if i:
            time.sleep(2 * i)
        try:
            res = requests.request(method, url, timeout=timeout, headers={"User-Agent": "btc-alert-bot/1.0"}, **kwargs)
            if res.status_code == 200:
                return res
            print(f"{name} 응답 오류({res.status_code})")
            if res.status_code != 429 and res.status_code < 500:
                return res
        except requests.RequestException as e:
            print(f"{name} 요청 실패({type(e).__name__})")
    return res

def get_json(name, url, params=None):
    res = http_request(name, "GET", url, params=params)
    if res is None or res.status_code != 200:
        raise BotError(f"{name} 조회 실패")
    return res.json()

def attempt(name, func, *args):
    # 소스 하나의 장애나 응답 형식 변경이 전체 실행을 막지 않도록 None으로 바꾼다
    try:
        return func(*args)
    except Exception as e:
        print(f"{name} 사용 불가: {type(e).__name__}: {e}")
        return None

def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("양수가 아닌 값")
    return number

# 종류별 (채팅 우선순위, 토픽). 평시 브리핑만 무음으로 보낸다
ROUTES = {
    "ACTION": (("TELEGRAM_ACTION_CHAT_ID", "TELEGRAM_CHAT_ID"), "TELEGRAM_ACTION_THREAD_ID"),
    "BRIEFING": (("TELEGRAM_CHAT_ID",), "TELEGRAM_BRIEFING_THREAD_ID"),
    "OPS": (("TELEGRAM_OPS_CHAT_ID", "TELEGRAM_ACTION_CHAT_ID", "TELEGRAM_CHAT_ID"), "TELEGRAM_OPS_THREAD_ID"),
}

def send_telegram_message(text, kind="BRIEFING"):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_keys, thread_key = ROUTES[kind]
    chat_id = next((os.environ[k] for k in chat_keys if os.environ.get(k)), None)
    if not token or not chat_id:
        print("텔레그램 환경변수 미설정")
        return False
    payload = {
        "chat_id": chat_id, "text": text, "parse_mode": "HTML",
        "disable_notification": kind == "BRIEFING"
    }
    thread_id = os.environ.get(thread_key, "").strip()
    if thread_id.isdigit():
        payload["message_thread_id"] = int(thread_id)
    elif thread_id:
        print(f"{thread_key} 값이 숫자가 아니어서 무시합니다")
    res = http_request("텔레그램", "POST", f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
    return res is not None and res.status_code == 200

def ping_healthcheck(suffix=""):
    url = os.environ.get("HEALTHCHECKS_PING_URL", "").strip()
    if url:
        http_request("Healthchecks", "GET", url.rstrip("/") + suffix, timeout=10)

def notify_failure(reason):
    send_telegram_message(
        "<b>🚨 [OPS] 비트코인 알림 봇 장애</b>\n"
        f"• 내용: {esc(reason)}\n"
        f"• 시각: {now_utc().astimezone(KST):%Y-%m-%d %H:%M} KST\n"
        "• 조치: 새 신호를 받기 전까지 기존 비중을 유지하세요. 다음 실행에서 자동으로 다시 시도합니다.",
        "OPS"
    )
    ping_healthcheck("/fail")


# =========================================================================
# [1] 상태(State) 저장 및 로드 모듈
# =========================================================================
base_dir = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(base_dir, "alert_state.json")
SCAN_LOG_FILE = os.path.join(base_dir, "data", "scans.csv")

# 매매 규칙 (2013~2026년 일봉으로 검증). 값을 바꾸면 monthly_report.py의 RULE_DATE도 함께 갱신할 것
TREND_DAYS = 120      # 추세 판정 이동평균 기간
TREND_BAND = 0.03     # 이동평균 ±3%를 벗어나야 추세 전환 (잦은 매매 방지)
MVRV_CHEAP = 1.0      # 하락 추세라도 이 값 미만이면 30%까지 분할 매수
MVRV_CHEAP_EXIT = 1.1 # 30% 보유 중에는 이 값 이상이 되어야 0%로 축소 (기준 근처의 잦은 매매 방지)

def load_state():
    default_state = {
        "last_sent_utc_date": None,   # 브리핑을 보낸 확정 일봉의 UTC 일자
        "trend": None,
        "target": None,
        "last_market_cache": {"mvrv_ratio": None, "mvrv_date": None}
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                for k, v in default_state.items():
                    if k not in loaded:
                        loaded[k] = v
                # 장중 센서 제거로 쓰이지 않게 된 항목 정리
                for k in ("is_initialized", "last_daily_date", "last_scenario", "last_error_date", "oi_history"):
                    loaded.pop(k, None)
                return loaded
        except Exception as e:
            print(f"상태 로드 실패: {e}")
    return default_state

def write_atomic(path, text):
    # 쓰는 도중 중단되어도 기존 파일이 깨지지 않도록 임시 파일로 쓴 뒤 교체
    with open(path + ".tmp", "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(path + ".tmp", path)

def save_state(state):
    write_atomic(STATE_FILE, json.dumps(state, indent=2))


# =========================================================================
# [2] 데이터 수집 (1차 → 2차 폴백)
# =========================================================================
MIN_DAILY = 130          # 120일선 계산에 요구하는 최소 확정 일봉 수
PRICE_GAP_LIMIT = 1.0    # 시세 소스 간 마감 종가 괴리 경고 기준(%)
MVRV_RETRY_WAIT = 15     # 온체인 미갱신 시 재확인 간격(초)
MVRV_GATE = (10, 10)     # 이 KST 시각 전이면 미갱신 시 다음 실행을 기다린다

def confirmed_closes(by_date, base_date):
    # 직전 마감일(T-1)부터 거꾸로 빠진 날이 없는 구간만 사용. 진행 중인 오늘 봉은 자연히 제외된다
    closes, day = [], base_date
    while day in by_date:
        closes.append(positive(by_date[day]))
        day -= timedelta(days=1)
    if len(closes) < MIN_DAILY:
        raise ValueError(f"{base_date} 마감까지 이어지는 일봉 {len(closes)}개 (최소 {MIN_DAILY}개)")
    return closes[::-1]

def utc_day(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).date()

def fetch_coinbase(base_date):
    url = "https://api.exchange.coinbase.com/products/BTC-USD"
    candles = get_json("Coinbase 일봉", f"{url}/candles", {"granularity": 86400})  # [시각, 저, 고, 시, 종, 거래량]
    return {
        "source": "Coinbase",
        "closes": confirmed_closes({utc_day(c[0]): c[4] for c in candles}, base_date),
        "live": positive(get_json("Coinbase 현재가", f"{url}/ticker")["price"])
    }

def fetch_kraken(base_date):
    url = "https://api.kraken.com/0/public"
    pair = "XXBTZUSD"
    candles = get_json("Kraken 일봉", f"{url}/OHLC", {"pair": "XBTUSD", "interval": 1440})["result"][pair]  # [시각, 시, 고, 저, 종, ...]
    return {
        "source": "Kraken",
        "closes": confirmed_closes({utc_day(c[0]): c[4] for c in candles}, base_date),
        "live": positive(get_json("Kraken 현재가", f"{url}/Ticker", {"pair": "XBTUSD"})["result"][pair]["c"][0])
    }

def fetch_prices(base_date):
    primary = attempt("Coinbase", fetch_coinbase, base_date)
    backup = attempt("Kraken", fetch_kraken, base_date)
    if primary is None and backup is None:
        raise BotError("시세 1·2차 소스(Coinbase·Kraken) 모두 조회 실패")
    if primary is None:
        return backup, ["[백업 시세 사용: Kraken]"]
    if backup and abs(primary["closes"][-1] / backup["closes"][-1] - 1) * 100 > PRICE_GAP_LIMIT:
        return primary, ["[시세 소스 괴리 주의]"]
    return primary, []

def fetch_krw_price():
    # (거래소 이름, 원화가). 모두 실패하면 None
    return (
        attempt("Upbit", lambda: ("업비트", positive(get_json(
            "Upbit", "https://api.upbit.com/v1/ticker", {"markets": "KRW-BTC"})[0]["trade_price"])))
        or attempt("Bithumb", lambda: ("빗썸", positive(get_json(
            "Bithumb", "https://api.bithumb.com/public/ticker/BTC_KRW")["data"]["closing_price"])))
    )

def fetch_usdkrw():
    return (
        attempt("환율 1차", lambda: positive(get_json(
            "open.er-api", "https://open.er-api.com/v6/latest/USD")["rates"]["KRW"]))
        or attempt("환율 2차", lambda: positive(get_json(
            "frankfurter", "https://api.frankfurter.app/latest", {"from": "USD", "to": "KRW"})["rates"]["KRW"]))
    )

def fetch_coinmetrics(metrics, base_date):
    # {일자: 첫 번째 지표 값}. 값이 아직 비어 있는 일자는 제외
    rows = get_json("CoinMetrics", "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics", {
        "assets": "btc", "metrics": metrics, "frequency": "1d", "start_time": str(base_date - timedelta(days=5))
    })["data"]
    name = metrics.split(",")[0]
    if rows:
        print(f"CoinMetrics 최신 행: {rows[-1]}")
    return {date.fromisoformat(r["time"][:10]): positive(r[name]) for r in rows if r.get(name) is not None}

def fetch_bgeometrics():
    data = get_json("BGeometrics", "https://bitcoin-data.com/v1/mvrv/last")
    row = data[-1] if isinstance(data, list) else data
    return {date.fromisoformat(row["d"]): positive(row["mvrv"])}

def fetch_mvrv(base_date, cache, force):
    # 반환: value/date/source/confirmed(T-1 여부)/failed(두 소스 모두 오류). 다음 실행을 기다려야 하면 None
    for i in range(3):
        if i:
            time.sleep(MVRV_RETRY_WAIT)
        primary = attempt("CoinMetrics", fetch_coinmetrics, "CapMVRVCur,PriceUSD", base_date)
        if primary and base_date in primary:
            return {"value": primary[base_date], "date": base_date, "source": "CoinMetrics", "confirmed": True, "failed": False}
    kst = now_utc().astimezone(KST)
    if not force and (kst.hour, kst.minute) < MVRV_GATE:
        return None
    backup = attempt("BGeometrics", fetch_bgeometrics)
    if backup and base_date in backup:
        return {"value": backup[base_date], "date": base_date, "source": "BGeometrics", "confirmed": True, "failed": False}

    # 두 소스 모두 T-1이 없으면 직전 정상값 사용 (캐시보다 최근 일자를 CoinMetrics가 갖고 있으면 그 값)
    value, day = cache.get("mvrv_ratio"), cache.get("mvrv_date")
    day = date.fromisoformat(day) if day else None
    if primary and (day is None or max(primary) > day):
        day = max(primary)
        value = primary[day]
    if value is None:
        raise BotError("MVRV 1·2차 소스와 저장된 직전 값이 모두 없음")
    return {"value": value, "date": day, "source": "직전 정상값", "confirmed": False, "failed": primary is None and backup is None}


# =========================================================================
# [3] 스캔 기록 (data/scans.csv)
# =========================================================================
# 앞의 18개는 기존 컬럼. 제거된 장중 센서 컬럼은 과거 기록 보존을 위해 자리만 남기고 비워 둔다
LOG_FIELDS = [
    "utc", "price", "close_1d", "ma", "trend", "target", "mvrv", "funding_annual", "oi", "premium", "buy_ratio",
    "usdc_usdt", "fgi", "drop_24h", "score", "scenario", "c_level", "failed",
    "date_utc", "realized_price", "kimchi_premium", "price_source", "mvrv_source"
]

def load_scans():
    try:
        with open(SCAN_LOG_FILE, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []

def extend_log_header():
    # 예전 헤더 뒤에 새 컬럼 이름만 덧붙인다. 과거 행은 그대로 둔다
    with open(SCAN_LOG_FILE, encoding="utf-8", newline="") as f:
        header, newline, rows = f.read().partition("\n")
    names, full = header.rstrip("\r"), ",".join(LOG_FIELDS)
    if names == full:
        return
    if not full.startswith(names + ","):
        raise ValueError("예상과 다른 CSV 헤더")
    write_atomic(SCAN_LOG_FILE, full + header[len(names):] + newline + rows)

def log_scan(row):
    # 확정 일봉 하루에 한 줄. 같은 일자를 다시 발송해도 비중이 바뀐 경우에만 추가한다
    try:
        os.makedirs(os.path.dirname(SCAN_LOG_FILE), exist_ok=True)
        rows = load_scans()
        if rows and rows[-1].get("date_utc") == row["date_utc"] and rows[-1]["target"] == str(row["target"]):
            return
        is_new = not os.path.exists(SCAN_LOG_FILE)
        if not is_new:
            extend_log_header()
        with open(SCAN_LOG_FILE, "a", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=LOG_FIELDS)
            if is_new:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        print(f"스캔 기록 실패: {e}")


# =========================================================================
# [4] 참고 지표 (매매 판정에 쓰지 않음)
# =========================================================================
def realized_price_change(rows, realized_price, base_date):
    # 약 30일 전(±3일) 기록과 비교
    past = {r["date_utc"]: r["realized_price"] for r in rows if r.get("date_utc") and r.get("realized_price")}
    for offset in (0, -1, 1, -2, 2, -3, 3):
        value = past.get(str(base_date - timedelta(days=30 + offset)))
        if value:
            return f"{(realized_price / float(value) - 1) * 100:+.1f}%"
    return "누적 중"

def regime_days(closes):
    # 현재 추세가 이어진 확정 일봉 수와, 조회 구간 시작부터 같은 추세였는지 여부
    trend, since = None, TREND_DAYS
    for end in range(TREND_DAYS, len(closes) + 1):
        current = decide_trend(closes[end - TREND_DAYS:end], trend)[0]
        if current != trend:
            trend, since = current, end
    return len(closes) - since + 1, since == TREND_DAYS

def coupon_reminder(today_kst):
    start = os.environ.get("BITHUMB_COUPON_START_DATE", "").strip()
    if not start:
        return None
    try:
        elapsed = (today_kst - date.fromisoformat(start)).days
    except ValueError:
        print("BITHUMB_COUPON_START_DATE 형식 오류 (YYYY-MM-DD)")
        return None
    # 시작일이 1일차, 30일차가 만료일
    if elapsed >= 0 and elapsed % 30 + 1 >= 28:
        return "🎟 빗썸 0.04% 수수료 쿠폰 만료 임박 — 갱신 확인"
    return None


# =========================================================================
# [5] 매매 신호 (추세 + 온체인 가치)
# =========================================================================
def decide_trend(closes, prev_trend=None):
    # 종가가 이동평균 +3% 위면 상승, -3% 아래면 하락, 그 사이는 직전 추세 유지
    trend = prev_trend
    ma = None
    for end in range(TREND_DAYS, len(closes) + 1):
        ma = sum(closes[end - TREND_DAYS:end]) / TREND_DAYS
        if closes[end - 1] > ma * (1 + TREND_BAND):
            trend = "UP"
        elif closes[end - 1] < ma * (1 - TREND_BAND):
            trend = "DOWN"
    if trend is None and ma is not None:
        trend = "UP" if closes[-1] > ma else "DOWN"
    return trend, ma

def decide_target(trend, mvrv, prev_target):
    # 비트코인에 배정한 금액 중 보유 비율(%)
    if trend == "UP":
        return 100
    if trend == "DOWN":
        return 30 if mvrv < (MVRV_CHEAP_EXIT if prev_target == 30 else MVRV_CHEAP) else 0
    return None


# =========================================================================
# [6] 텔레그램 메시지 생성 (HTML, Action-First)
# =========================================================================
KIMCHI_WARN = 3.0        # 이 값(%) 초과면 분할 체결 권고

def esc(value):
    return html.escape(str(value), quote=False)

def usd(value):
    return f"${value:,.0f}"

def threshold_lines(target, ma, realized_price):
    if target == 100:
        return [f"• 하락 전환선: 일봉 종가 {usd(ma * (1 - TREND_BAND))} 미만 시 (MVRV {MVRV_CHEAP} 미만이면 30%, 아니면 0%)"]
    lines = [f"• 100% 전환선: 일봉 종가 {usd(ma * (1 + TREND_BAND))} 초과 시"]
    if target == 30:
        lines.append(f"• 0% 축소선: MVRV {MVRV_CHEAP_EXIT} 이상 (현 환산 {usd(realized_price * MVRV_CHEAP_EXIT)} · 동적 변동)")
    else:
        lines.append(f"• 30% 매수선: MVRV {MVRV_CHEAP} 미만 (현 환산 {usd(realized_price * MVRV_CHEAP)} · 동적 변동)")
    return lines

def monthly_lines(rows, closes, trend, target, today_kst):
    last_month = (today_kst.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    changes = sum(
        1 for prev, cur in zip(rows, rows[1:])
        if prev["target"] and cur["target"] and prev["target"] != cur["target"] and cur["utc"][:7] == last_month
    )
    days, is_capped = regime_days(closes)
    lines = [
        "", f"<b>월간 요약 ({last_month})</b>",
        f"• 지난달 비중 변경: {changes}회",
        f"• 현재 레짐: {'상승' if trend == 'UP' else '하락'} 추세 {days}일{' 이상' if is_capped else '째'} 유지",
        "• 규칙 동결 원칙 유지: 매매 규칙은 바뀌지 않았습니다"
    ]
    if target < 100:
        lines.append(f"• 대기 현금 {100 - target}%의 원화 예치금 이용료·CMA·MMF 이자 운용 상태를 점검하세요")
    return lines

def build_message(view):
    target, prev, price, mvrv = view["target"], view["prev_target"], view["price"], view["mvrv"]
    ma, live, close, rp = view["ma"], price["live"], price["closes"][-1], view["realized_price"]
    kst = view["now"].astimezone(KST)
    kimchi = "조회 지연" if view["kimchi"] is None else f"{view['kimchi']:+.2f}%"

    lines = []
    if view["badges"]:
        lines.append("⚠️ <b>" + esc(" ".join(view["badges"])) + "</b>")

    # 1·2단계: 접힘 밖
    if target == prev:
        lines.append(f"<b>[유지 · 무음] 비트코인 목표 비중: {target}% 유지</b>")
        lines.append("• 행동 지시: 변동 없음 (규칙 유지)")
        lines += threshold_lines(target, ma, rp)
    else:
        before, diff = ("기록 없음", "신규 기준") if prev is None else (f"{prev}%", f"{target - prev:+d}%p")
        lines.append(f"<b>🚨 [ACTION REQUIRED] 목표 비중 변경: {before} → {target}% ({diff})</b>")
        if prev is None:
            action = f"보유 비중을 {target}%로 맞추기"
        elif target > prev:
            action = f"보유 비중을 {target}%까지 확대" + (" (30%를 넘기지 말고 여러 번 나눠 매수)" if target == 30 else "")
        else:
            action = f"보유 비중을 {target}%로 축소"
        lines.append(f"• 행동 지시: {action}")
        lines += threshold_lines(target, ma, rp)
        lines += ["", f"• 실시간 김프 확인: {kimchi}"]
        if view["kimchi"] is not None and view["kimchi"] > KIMCHI_WARN:
            lines.append("• ⚠️ 고김프 구간: 2~3회 분할 지정가 체결 권고")
        lines.append("• 수수료 점검: 빗썸 이용 시 0.04% 수수료 쿠폰 적용 여부 확인")
        lines.append("• 세제 증빙 기록: 체결 일시·수량·단가·수수료·출금 TXID 영구 기록 (2029년 과세 대비)")

    # 3단계: 접힘 안
    mvrv_text = f"{mvrv['value']:.3f}"
    if view["mvrv_ff"]:
        mvrv_text += f" (Free Float {view['mvrv_ff']:.3f})"
    if not mvrv["confirmed"]:
        mvrv_text += f" (기준일 {mvrv['date'] or '미상'})"
    exchange, krw = view["krw"] or ("업비트", None)
    fold = [
        f"<b>확정 기준 (UTC 00:00 마감 · {view['base_date']})</b>",
        f"• 마감 종가: {usd(close)}",
        f"• 120일 SMA: {usd(ma)} (괴리율 {(close / ma - 1) * 100:+.1f}%)",
        f"• 확정 MVRV: {mvrv_text}",
        f"• 역산 실현가격: {usd(rp)} (30일 변화율 {view['rp_change']})",
        "",
        f"<b>실시간 참고 ({kst:%Y-%m-%d %H:%M} KST)</b>",
        f"• 글로벌 시세: {usd(live)}",
        f"• 실시간 추정 MVRV: {live / rp:.3f}",
        f"• {exchange} 원화가: " + ("조회 지연" if krw is None else f"₩{krw:,.0f}"),
        f"• 실시간 김치프리미엄: {kimchi}"
    ]
    exit_line = ma * (1 - TREND_BAND)
    if live > exit_line:
        fold.append(f"• 120일선 이탈(-3%) 예상 낙폭: {(exit_line / live - 1) * 100:.1f}%")
    fold += [
        "",
        "<b>운영 정보</b>",
        f"• 시세 소스: {esc(price['source'])}",
        f"• 온체인 소스: {esc(mvrv['source'])}",
        f"• 대기 현금 비중: {100 - target}%"
    ]
    if kst.day == 1:
        fold += monthly_lines(view["rows"], price["closes"], view["trend"], target, kst.date())
    lines += ["", "<blockquote expandable>" + "\n".join(fold) + "</blockquote>"]

    reminder = coupon_reminder(kst.date())
    if reminder:
        lines.append(reminder)
    return "\n".join(lines)


# =========================================================================
# [7] 메인 실행 함수
# =========================================================================
def run(force=False, dry_run=False):
    now = now_utc()
    base_date = now.date() - timedelta(days=1)   # 직전 마감 UTC 일자 (T-1)
    print(f"[{now:%Y-%m-%d %H:%M:%S} UTC] 일봉 자산배분 점검 시작 (확정 일봉 {base_date})")
    state = load_state()

    price, badges = fetch_prices(base_date)
    mvrv = fetch_mvrv(base_date, state["last_market_cache"], force or dry_run)
    if mvrv is None:
        print(f"온체인 {base_date} 미갱신: 브리핑을 보내지 않고 다음 실행을 기다립니다")
        return
    if not mvrv["confirmed"]:
        badges.insert(0, f"[온체인 데이터 지연 · 기준일 {mvrv['date'] or '미상'}]")
    elif mvrv["source"] != "CoinMetrics":
        badges.append(f"[백업 온체인 사용: {mvrv['source']}]")

    trend, ma = decide_trend(price["closes"], state["trend"])
    prev_target = state["target"]
    target = decide_target(trend, mvrv["value"], prev_target)
    is_changed = target != prev_target
    if not (force or dry_run or is_changed) and state["last_sent_utc_date"] == str(base_date):
        print(f"{base_date} 브리핑은 이미 발송했고 목표 비중({target}%) 변화도 없어 종료합니다")
        return

    krw, usdkrw = fetch_krw_price(), fetch_usdkrw()
    kimchi = (krw[1] / (price["live"] * usdkrw) - 1.0) * 100 if krw and usdkrw else None
    mvrv_ff = None
    if mvrv["source"] == "CoinMetrics":
        mvrv_ff = (attempt("CoinMetrics Free Float", fetch_coinmetrics, "CapMVRVFF", base_date) or {}).get(base_date)
    # MVRV와 같은 일자의 종가로 역산. 기준일이 일봉 범위 밖이거나 미상이면 최근 종가 사용
    age = (base_date - mvrv["date"]).days if mvrv["date"] else 0
    realized_price = price["closes"][-1 - age if age < len(price["closes"]) else -1] / mvrv["value"]
    rows = load_scans()

    kind = "ACTION" if is_changed else "BRIEFING"
    text = build_message({
        "now": now_utc(), "base_date": base_date, "badges": badges, "price": price, "mvrv": mvrv, "mvrv_ff": mvrv_ff,
        "trend": trend, "ma": ma, "target": target, "prev_target": prev_target, "krw": krw, "kimchi": kimchi,
        "realized_price": realized_price, "rp_change": realized_price_change(rows, realized_price, base_date), "rows": rows
    })
    if dry_run:
        print(f"--- 드라이런: {kind}, 알림음 {'켬' if is_changed else '끔'}, {len(text)}자 (발송·저장 없음) ---\n{text}")
        return

    if not send_telegram_message(text, kind):
        raise BotError(f"텔레그램 {kind} 메시지 전송 실패")

    state["trend"], state["target"] = trend, target
    state["last_market_cache"] = {"mvrv_ratio": mvrv["value"], "mvrv_date": str(mvrv["date"]) if mvrv["date"] else None}
    # 지연 데이터로 보낸 수동 테스트가 그날의 정규 브리핑을 막지 않게 한다
    if mvrv["confirmed"] or not force:
        state["last_sent_utc_date"] = str(base_date)
    save_state(state)
    failed = [name for name, ok in (("fx", usdkrw), ("krw", krw), ("mvrv", mvrv["confirmed"])) if not ok]
    log_scan({
        "utc": f"{now:%Y-%m-%d %H:%M:%S}", "price": price["live"], "close_1d": price["closes"][-1], "ma": round(ma, 2),
        "trend": trend, "target": target, "failed": "|".join(failed), "date_utc": str(base_date),
        # 확정되지 않은 값은 기록하지 않고 빈칸으로 남긴다
        "mvrv": mvrv["value"] if mvrv["confirmed"] else "",
        "realized_price": round(realized_price, 2) if mvrv["confirmed"] else "",
        "kimchi_premium": "" if kimchi is None else round(kimchi, 3),
        "price_source": price["source"],
        "mvrv_source": mvrv["source"] if mvrv["confirmed"] else f"{mvrv['source']} {mvrv['date'] or '미상'}"
    })
    print(f"{kind} 발송 완료 (비중: {prev_target} -> {target}, 추세: {trend})")

    if mvrv["failed"]:
        notify_failure("MVRV 1·2차 소스(CoinMetrics·BGeometrics) 모두 조회 실패. 브리핑은 직전 정상값으로 보냈습니다")
    else:
        ping_healthcheck()

def main():
    parser = argparse.ArgumentParser(description="비트코인 일봉 자산배분 텔레그램 알림")
    parser.add_argument("--dry-run", action="store_true", help="발송·상태 저장 없이 메시지만 콘솔에 출력")
    args = parser.parse_args()
    try:
        run(force=os.environ.get("FORCE_SEND", "").lower() == "true", dry_run=args.dry_run)
    except Exception as e:
        traceback.print_exc()
        if not args.dry_run:
            notify_failure(str(e) if isinstance(e, BotError) else f"예상하지 못한 오류 ({type(e).__name__})")
        sys.exit(1)

if __name__ == "__main__":
    main()
