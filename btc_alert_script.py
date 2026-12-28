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

# 종류별 (채팅 우선순위, 토픽). 비중 전환(ACTION)과 장애(OPS)만 알림음을 켜고 BRIEFING은 무음으로 보낸다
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
        # 본문에 태그를 쓰지 않으므로 통째로 이스케이프한다
        "chat_id": chat_id, "text": html.escape(text, quote=False), "parse_mode": "HTML",
        "disable_notification": kind == "BRIEFING"
    }
    thread_id = os.environ.get(thread_key, "").strip()
    if thread_id.isdigit():
        payload["message_thread_id"] = int(thread_id)
    elif thread_id:
        print(f"{thread_key} 값이 숫자가 아니어서 무시합니다")
    res = http_request("텔레그램", "POST", f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
    if res is None or res.status_code != 200:
        return False
    # 로그가 공개되므로 이름이나 번호 없이 받는 곳의 종류만 남긴다
    chat_type = attempt("받는 곳 확인", lambda: res.json()["result"]["chat"]["type"])
    print(f"텔레그램 발송 완료 (받는 곳: {chat_type}, 알림음: {'끔' if kind == 'BRIEFING' else '켬'})")
    return True

def ping_healthcheck(suffix=""):
    url = os.environ.get("HEALTHCHECKS_PING_URL", "").strip()
    if url:
        http_request("Healthchecks", "GET", url.rstrip("/") + suffix, timeout=10)

def notify(state, base_date, name, text, kind="BRIEFING"):
    # 같은 일봉에 같은 종류의 알림은 한 번만 보낸다 (실패한 실행이 되풀이돼도 중복되지 않음)
    # 비중 전환은 저장된 비중과 실제로 달라졌을 때만 만들어지므로 건너뛰지 않는다
    key = f"{base_date} {name}"
    if key in state["sent"] and kind != "ACTION":
        return
    if not send_telegram_message(text, kind):
        raise BotError("텔레그램 전송 실패")
    # 월간 성적표가 경고 건수를 셀 수 있도록 지난달 것까지 남겨 둔다
    last_month = (base_date.replace(day=1) - timedelta(days=1)).replace(day=1)
    state["sent"] = [k for k in state["sent"] if k >= str(last_month)] + [key]
    save_state(state)


# =========================================================================
# [1] 상태(State) 저장 및 로드 모듈
# =========================================================================
base_dir = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(base_dir, "alert_state.json")
SCAN_LOG_FILE = os.path.join(base_dir, "data", "scans.csv")

# 매매 규칙 (2013~2026년 일봉으로 검증)
TREND_DAYS = 120      # 추세 판정 이동평균 기간
TREND_BAND = 0.03     # 이동평균 ±3%를 벗어나야 추세 전환 (잦은 매매 방지)
MVRV_CHEAP = 1.0      # 하락 추세라도 이 값 미만이면 30%까지 분할 매수
MVRV_CHEAP_EXIT = 1.1 # 30% 보유 중에는 이 값 이상이 되어야 0%로 축소 (기준 근처의 잦은 매매 방지)

def load_state():
    default_state = {
        "last_checked_utc_date": None,   # 하루 점검을 마친 확정 일봉의 UTC 일자 (중복 실행 차단 기준)
        "sent": [],                      # 보낸 알림 ("일봉 일자 종류"). 중복 발송 방지와 월간 집계용
        "trend": None,
        "trend_since": None,             # 현재 추세가 시작된 일봉의 UTC 일자
        "target": None,
        "signal_date": None,             # 매매 신호를 확정한 일봉의 UTC 일자 (그 뒤의 오류를 구분하는 용도)
        "last_market_cache": {"mvrv_ratio": None, "mvrv_date": None}
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                for k, v in default_state.items():
                    if k not in loaded:
                        loaded[k] = v
                loaded.pop("last_sent_utc_date", None)   # sent로 대체됨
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
MVRV_GATE = (13, 15)     # 이 KST 시각 전이면 미갱신 시 다음 실행을 기다린다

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
    price = primary or backup
    if price is None:
        raise BotError("시세 1·2차 소스(Coinbase·Kraken) 모두 조회 실패")
    # 두 소스의 마감 종가 차이(%). 한쪽만 확보했으면 None
    price["gap"] = abs(primary["closes"][-1] / backup["closes"][-1] - 1) * 100 if primary and backup else None
    return price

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
    # 반환: value/date/source/confirmed(T-1 여부). 다음 실행을 기다려야 하면 None
    for i in range(3):
        if i:
            time.sleep(MVRV_RETRY_WAIT)
        primary = attempt("CoinMetrics", fetch_coinmetrics, "CapMVRVCur,PriceUSD", base_date)
        if primary and base_date in primary:
            return {"value": primary[base_date], "date": base_date, "source": "CoinMetrics", "confirmed": True}
    kst = now_utc().astimezone(KST)
    if not force and (kst.hour, kst.minute) < MVRV_GATE:
        return None
    backup = attempt("BGeometrics", fetch_bgeometrics)
    if backup and base_date in backup:
        return {"value": backup[base_date], "date": base_date, "source": "BGeometrics", "confirmed": True}
    if primary is None and backup is None:
        raise BotError("MVRV 1·2차 소스(CoinMetrics·BGeometrics) 모두 조회 실패")

    # 두 소스 모두 T-1이 없으면 직전 정상값 사용 (캐시보다 최근 일자를 CoinMetrics가 갖고 있으면 그 값)
    value, day = cache.get("mvrv_ratio"), cache.get("mvrv_date")
    day = date.fromisoformat(day) if day else None
    if primary and (day is None or max(primary) > day):
        day = max(primary)
        value = primary[day]
    if value is None:
        raise BotError("확정 MVRV와 저장된 직전 값이 모두 없음")
    return {"value": value, "date": day, "source": "직전 정상값", "confirmed": False}


# =========================================================================
# [3] 스캔 기록 (data/scans.csv)
# =========================================================================
# 앞의 18개는 기존 컬럼. 제거된 장중 센서 컬럼은 과거 기록 보존을 위해 자리만 남기고 비워 둔다
LOG_FIELDS = [
    "utc", "price", "close_1d", "ma", "trend", "target", "mvrv", "funding_annual", "oi", "premium", "buy_ratio",
    "usdc_usdt", "fgi", "drop_24h", "score", "scenario", "c_level", "failed",
    "date_utc", "realized_price", "kimchi_premium", "price_source", "mvrv_source", "price_gap"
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
    # 확정 일봉 하루에 한 줄. 같은 일자를 다시 점검해도 비중이 바뀐 경우에만 추가한다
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
        raise BotError(f"점검 기록(scans.csv) 저장 실패 ({type(e).__name__})") from e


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

def trend_start(closes, base_date):
    # 현재 추세가 시작된 일봉의 일자. 조회 구간 안에서 처음부터 다시 판정한다
    trend, start = None, TREND_DAYS
    for end in range(TREND_DAYS, len(closes) + 1):
        current = decide_trend(closes[end - TREND_DAYS:end], trend)[0]
        if current != trend:
            trend, start = current, end
    return base_date - timedelta(days=len(closes) - start)

def coupon_reminder(today_kst):
    start = os.environ.get("BITHUMB_COUPON_START_DATE", "").strip()
    if not start:
        return None
    try:
        elapsed = (today_kst - date.fromisoformat(start)).days
    except ValueError:
        print("BITHUMB_COUPON_START_DATE 형식 오류 (YYYY-MM-DD)")
        return None
    # 시작일이 1일차, 30일차가 만료일. 만료 2일 전과 당일에만 알린다
    if elapsed >= 0 and elapsed % 30 + 1 in (28, 30):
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
# [6] 텔레그램 메시지 (비중 전환·장애는 알림음, 전환 근접·주간 요약·월간 성적표는 무음)
# =========================================================================
KIMCHI_WARN = 3.0        # 이 값(%) 초과면 분할 체결 권고
NEAR_RANGE = 0.02        # 전환 가격까지 2% 이내면 근접 예고 (2014년 이후 전환의 58%를 전날 예고, 1년에 8번 정도)

def usd(value):
    return f"${value:,.0f}"

def next_switches(closes, target, realized_price):
    # 다음 일봉 종가가 이 값을 넘거나 밑돌면 비중이 바뀐다: (기준, 가격, 조건). 가까운 순서
    # 120일선에서 하루치가 빠지고 새 종가가 들어가는 것까지 반영하고, MVRV 기준은 지금 실현가격으로 환산한다
    rest = sum(closes[-(TREND_DAYS - 1):])
    if target == 100:
        band = 1 - TREND_BAND
        return [("축소 기준", band * rest / (TREND_DAYS - band), f"미만 (MVRV {MVRV_CHEAP} 미만이면 30%, 아니면 0%)")]
    band = 1 + TREND_BAND
    up = band * rest / (TREND_DAYS - band)
    switches = [("100% 확대 기준", up, "초과")]
    if target == 0:
        switches.append(("30% 확대 기준", min(realized_price * MVRV_CHEAP, up), f"미만 (MVRV {MVRV_CHEAP})"))
    elif realized_price * MVRV_CHEAP_EXIT <= up:   # 이 값이 더 높으면 그 전에 100%로 바뀌므로 0%가 될 수 없다
        switches.append(("0% 축소 기준", realized_price * MVRV_CHEAP_EXIT, f"이상 (MVRV {MVRV_CHEAP_EXIT})"))
    return sorted(switches, key=lambda s: abs(s[1] - closes[-1]))

def switch_lines(view):
    close, lines = view["price"]["closes"][-1], []
    for name, price, condition in view["switches"]:
        gap = price - close
        lines.append(f"• {name}: 다음 일봉 종가 {usd(price)} {condition}")
        lines.append(f"   (현재 종가 대비 {gap / close * 100:+.1f}%, {'+' if gap >= 0 else '-'}{usd(abs(gap))})")
    return lines

def trend_line(view):
    days = (view["base_date"] - date.fromisoformat(view["trend_since"])).days + 1
    trend = "🟢 상승" if view["trend"] == "UP" else "🔴 하락"
    return f"• 추세: {trend} ({view['trend_since']}부터 {days}일째), 권장 비중 {view['target']}%"

def basis_lines(view):
    base_date, price, mvrv = view["base_date"], view["price"], view["mvrv"]
    close, gap = price["closes"][-1], price["gap"]
    cross_check = f"⚪ 미실시 ({price['source']}만 확인)"
    if gap is not None:
        cross_check = f"{'🚨 불일치' if gap > PRICE_GAP_LIMIT else '✅ 통과'} (종가 차이 {gap:.2f}%)"
    return [
        f"• 확정 일봉: {base_date} (한국시간 {base_date + timedelta(days=1):%m/%d} 오전 9시 마감)",
        trend_line(view),
        f"• BTC 종가: {usd(close)}",
        f"• {TREND_DAYS}일선: {usd(view['ma'])} (이격 {(close / view['ma'] - 1) * 100:+.1f}%)",
        f"• MVRV: {mvrv['value']:.3f}" + ("" if mvrv["confirmed"] else f" (🚨 갱신 지연, {mvrv['date'] or '날짜 미상'} 값)"),
        f"• 시세 교차 검증: {cross_check}"
    ]

def kimchi_text(view):
    return "조회 지연" if view["kimchi"] is None else f"{view['kimchi']:+.2f}%"

def switch_message(view):
    # 판단이 흐려지지 않도록 참고 지표는 넣지 않는다
    target, prev = view["target"], view["prev_target"]
    is_increase = target > (prev or 0)
    if target == 100:
        order = "비트코인에 배정한 돈을 모두 비트코인으로 바꾸십시오."
    elif target == 0:
        order = "비트코인을 모두 팔고 현금으로 두십시오."
    elif is_increase:
        order = f"비트코인에 배정한 돈의 {target}%까지 여러 번 나눠 사십시오. {target}%를 넘기지 마십시오."
    else:
        order = f"비트코인에 배정한 돈의 {target}%만 남기고 파십시오."
    kimchi = f"실시간 김치프리미엄: {kimchi_text(view)}"
    if view["kimchi"] is not None and view["kimchi"] > KIMCHI_WARN:
        kimchi += " (높은 구간입니다. 2~3회로 나눠 지정가로 체결하십시오)"
    return "\n".join([
        f"{'🟢' if is_increase else '🟠'} [ACTION 확정] BTC {'기록 없음' if prev is None else f'{prev}%'} → {target}% 비중 {'확대' if is_increase else '축소'}",
        "",
        *basis_lines(view),
        "",
        "실행 체크리스트",
        f"1. {order}",
        "2. 다음 [ACTION 확정]이 올 때까지 그 비중을 유지하십시오.",
        f"3. {kimchi}",
        "4. 빗썸을 쓰면 0.04% 수수료 쿠폰이 적용되는지 확인하십시오.",
        "5. 체결 일시·수량·단가·수수료·출금 TXID를 기록해 두십시오 (2029년 과세 대비).",
        "",
        "실행 시간 (한국)",
        "• 업비트·빗썸은 24시간 거래되므로 지금 바로 지정가로 주문할 수 있습니다."
    ])

def near_message(view):
    return "\n".join([
        "🔔 [전환 근접] 다음 일봉 종가에 따라 BTC 비중이 바뀔 수 있습니다",
        "➔ 오늘 선제 매매 금지 — 종가 확정 후 집행",
        "",
        *basis_lines(view),
        *switch_lines(view),
        "",
        "미리 확인할 것",
        "• 대기 중인 현금 (비중을 늘릴 때 필요)",
        f"• 실시간 김치프리미엄: {kimchi_text(view)}",
        "• 빗썸 0.04% 수수료 쿠폰"
    ])

def summary_message(title, action, view):
    live, rp = view["price"]["live"], view["realized_price"]
    exchange, krw = view["krw"] or ("업비트", None)
    lines = [
        title,
        f"➔ {action}",
        "",
        *basis_lines(view),
        *switch_lines(view),
        "",
        "══════════════════════",
        "[참고 전용 — 매매 규칙 미반영]",
        f"• 실시간 시세: {usd(live)} ({view['now'].astimezone(KST):%m/%d %H:%M})",
        f"• {exchange} 원화가: " + ("조회 지연" if krw is None else f"₩{krw:,.0f}"),
        f"• 실시간 김치프리미엄: {kimchi_text(view)}",
        f"• 실시간 추정 MVRV: {live / rp:.3f}"
    ]
    if view["mvrv_ff"]:
        lines.append(f"• 유통량 보정 MVRV (Free Float): {view['mvrv_ff']:.3f}")
    lines.append(f"• 역산 실현가격: {usd(rp)} (30일 변화율 {view['rp_change']})")
    lines.append(f"• 대기 현금 비중: {100 - view['target']}%")
    return "\n".join(lines)

def check_message(view, state):
    price, mvrv = view["price"], view["mvrv"]
    onchain = f"✅ {mvrv['source']} ({mvrv['date']})"
    if not mvrv["confirmed"]:
        onchain = f"⚪ {view['base_date']} 값이 아직 없어 {mvrv['date'] or '날짜 미상'} 값 사용"
    checked = state["last_checked_utc_date"]
    stored = f"{checked}까지 점검, 비중 {state['target']}%" if checked else "기록 없음"
    title = "\n".join([
        "🔧 [수동 점검] BTC 시세 연결 결과",
        f"• 시세: ✅ {price['source']}",
        f"• 온체인: {onchain}",
        f"• 저장된 상태: {stored}",
        ""
    ])
    return summary_message(title, "점검용 메시지입니다. 매매 신호가 아닙니다.", view)

def monthly_message(view, sent, rows, month_end):
    # 수익률 비교와 규칙 변경 제안은 넣지 않는다. 짧은 기간의 성과를 보고 규칙을 포기하거나 고치게 만들기 때문
    def tally(found, unit):
        return f"{len(found)}{unit} ({', '.join(dict.fromkeys(found))})" if found else "없음"

    month = f"{month_end:%Y-%m}"
    logged = {row["date_utc"]: row for row in rows if row.get("date_utc")}
    start = min(logged)   # 기록을 시작한 일자. 그 전은 누락으로 세지 않는다
    days = [day for day in (f"{month}-{d:02d}" for d in range(1, month_end.day + 1)) if day >= start]
    done = [logged[day] for day in days if day in logged]
    compared = [row for row in done if row.get("price_gap")]
    switches, prev = [], None
    for day, row in sorted(logged.items()):
        if prev not in (None, row["target"]) and day.startswith(month):
            switches.append(f"{day[5:]} {prev}% → {row['target']}%")
        prev = row["target"]
    lines = [
        f"📊 [월간 성적표] BTC {month_end.year}년 {month_end.month}월",
        "➔ 정기 보고입니다. 매매 신호가 아닙니다.",
        "",
        "시스템 가동",
        f"• 일봉: {len(days)}일 중 {len(done)}일 처리" + (f" (기록을 시작한 {start[5:]}부터)" if start.startswith(month) else ""),
        f"• 누락: {tally([day[5:] for day in days if day not in logged], '일')}",
        f"• 시스템 이상 경고: {tally([key[5:10] for key in sent if key.startswith(month) and ' alert ' in key], '건')}",
        f"• 시세 교차 검증: {len(compared)}일 실시, 불일치 "
        + tally([row["date_utc"][5:] for row in compared if float(row["price_gap"]) > PRICE_GAP_LIMIT], "일"),
        f"• 예비 시세(Kraken) 사용: {tally([row['date_utc'][5:] for row in done if row['price_source'] == 'Kraken'], '일')}",
        f"• 온체인 갱신 지연: {tally([row['date_utc'][5:] for row in done if not row['mvrv']], '일')}",
        "",
        f"추세와 비중 ({view['base_date']} 기준)",
        trend_line(view),
        f"• {month_end.month}월 비중 전환: {tally(switches, '회')}",
        *switch_lines(view)
    ]
    if view["target"] < 100:
        lines.append(f"• 대기 현금 {100 - view['target']}%의 원화 예치금 이용료·CMA·MMF 이자 운용 상태를 점검하십시오")
    return "\n".join(lines + [
        "",
        "이 전략의 목적",
        "단기 수익률을 높이는 것이 아니라, 큰 하락장에서 손실을 줄이는 것입니다. 한 달의 결과와 관계없이 확정된 신호만 따르십시오."
    ])

def alert_message(title, reason, action):
    return f"🚨 [시스템 이상] {title}\n\n• 원인: {reason}\n• 조치: {action}"


# =========================================================================
# [7] 메인 실행 함수
# =========================================================================
def due_messages(view, state, row):
    # 이번 점검에서 보낼 알림: (이름, 경로, 내용). 평시에는 없으므로 텔레그램을 호출하지 않는다
    # 하나씩 만들어 내보내므로, 뒤의 요약을 만들다 오류가 나도 맨 앞의 전환 알림은 이미 나가 있다
    base_date, today = view["base_date"], view["now"].astimezone(KST).date()
    is_changed = view["target"] != view["prev_target"]
    if is_changed:
        yield "switch", "ACTION", switch_message(view)
    elif any(abs(price / view["price"]["closes"][-1] - 1) <= NEAR_RANGE for _, price, _ in view["switches"]):
        yield "near", "BRIEFING", near_message(view)
    if view["is_weekly"]:
        action = f"매매 없음 — 현재 비중 {view['target']}% 유지"
        if is_changed or f"{base_date} switch" in state["sent"]:
            action = "비중 전환이 확정된 날입니다 — 전환 알림의 지침대로 집행"
        yield "summary", "BRIEFING", summary_message("✅ [주간 요약] BTC 봇 정상 작동 중", action, view)
    # 지난달 마지막 일봉까지 점검한 뒤 한 번만 보낸다. 1일에 실행되지 못했으면 7일까지 보충
    month_end = today.replace(day=1) - timedelta(days=1)
    monthly = f"monthly {month_end:%Y-%m}"
    if today.day <= 7 and base_date >= month_end and not any(key.endswith(monthly) for key in state["sent"]):
        rows = load_scans() + [{k: str(v) for k, v in row.items()}]   # 오늘 줄은 발송을 마친 뒤에 저장된다
        yield monthly, "BRIEFING", monthly_message(view, state["sent"], rows, month_end)

def with_coupon(messages, reminder):
    # 쿠폰 안내는 그날 첫 알림 아래에 붙이고, 다른 알림이 없으면 단독으로 보낸다
    for name, kind, text in messages:
        yield name, kind, f"{text}\n\n{reminder}" if reminder else text
        reminder = None
    if reminder:
        yield "coupon", "BRIEFING", reminder

def run(check_only=False, dry_run=False):
    now = now_utc()
    base_date = now.date() - timedelta(days=1)   # 직전 마감 UTC 일자 (T-1)
    print(f"[{now:%Y-%m-%d %H:%M:%S} UTC] 일봉 자산배분 점검 시작 (확정 일봉 {base_date})")
    state = load_state()
    is_preview = check_only or dry_run   # 기록과 매매 신호를 건드리지 않는 실행
    if state["last_checked_utc_date"] == str(base_date) and not is_preview:
        print(f"{base_date} 점검은 이미 마쳤으므로 종료합니다")
        return

    mvrv = fetch_mvrv(base_date, state["last_market_cache"], is_preview)
    if mvrv is None:
        print(f"온체인 {base_date} 미갱신: 발송과 기록 없이 다음 실행을 기다립니다")
        return
    price = fetch_prices(base_date)
    closes = price["closes"]
    trend, ma = decide_trend(closes, state["trend"])
    prev_target = state["target"]
    target = decide_target(trend, mvrv["value"], prev_target)
    trend_since = state["trend_since"]
    if trend != state["trend"] or not trend_since:
        trend_since = str(trend_start(closes, base_date))

    krw, usdkrw = fetch_krw_price(), fetch_usdkrw()
    kimchi = (krw[1] / (price["live"] * usdkrw) - 1.0) * 100 if krw and usdkrw else None
    is_weekly = base_date.weekday() == 4   # 금요일 일봉은 한국시간 토요일에 점검한다
    mvrv_ff = None
    if (is_weekly or is_preview) and mvrv["source"] == "CoinMetrics":
        mvrv_ff = (attempt("CoinMetrics Free Float", fetch_coinmetrics, "CapMVRVFF", base_date) or {}).get(base_date)
    # MVRV와 같은 일자의 종가로 역산. 기준일이 일봉 범위 밖이거나 미상이면 최근 종가 사용
    age = (base_date - mvrv["date"]).days if mvrv["date"] else 0
    realized_price = closes[-1 - age if age < len(closes) else -1] / mvrv["value"]
    failed = [name for name, ok in (("fx", usdkrw), ("krw", krw), ("mvrv", mvrv["confirmed"])) if not ok]
    row = {
        "utc": f"{now:%Y-%m-%d %H:%M:%S}", "price": price["live"], "close_1d": closes[-1], "ma": round(ma, 2),
        "trend": trend, "target": target, "failed": "|".join(failed), "date_utc": str(base_date),
        # 확정되지 않은 값은 기록하지 않고 빈칸으로 남긴다
        "mvrv": mvrv["value"] if mvrv["confirmed"] else "",
        "realized_price": round(realized_price, 2) if mvrv["confirmed"] else "",
        "kimchi_premium": "" if kimchi is None else round(kimchi, 3),
        "price_source": price["source"],
        "mvrv_source": mvrv["source"] if mvrv["confirmed"] else f"{mvrv['source']} {mvrv['date'] or '미상'}",
        "price_gap": "" if price["gap"] is None else round(price["gap"], 3)
    }
    view = {
        "now": now_utc(), "base_date": base_date, "price": price, "mvrv": mvrv, "mvrv_ff": mvrv_ff,
        "trend": trend, "trend_since": trend_since, "ma": ma, "target": target, "prev_target": prev_target,
        "is_weekly": is_weekly, "krw": krw, "kimchi": kimchi, "realized_price": realized_price,
        # 참고 지표이므로 기록 파일에 문제가 있어도 매매 신호를 막지 않는다
        "rp_change": attempt("실현가격 변화율", lambda: realized_price_change(load_scans(), realized_price, base_date)) or "계산 불가",
        "switches": next_switches(closes, target, realized_price)
    }
    messages = with_coupon(due_messages(view, state, row), coupon_reminder(view["now"].astimezone(KST).date()))

    if dry_run:
        for name, kind, text in [*messages, ("수동 점검", "BRIEFING", check_message(view, state))]:
            print(f"--- 드라이런 [{name}] 알림음 {'끔' if kind == 'BRIEFING' else '켬'}, {len(text)}자 (발송·저장 없음) ---\n{text}\n")
        return
    if check_only:
        if not send_telegram_message(check_message(view, state), "OPS"):
            raise BotError("텔레그램 전송 실패")
        print("수동 점검 메시지 발송 완료 (기록과 매매 신호는 그대로)")
        return

    state.update(trend=trend, trend_since=trend_since, target=target, signal_date=str(base_date))
    state["last_market_cache"] = {"mvrv_ratio": mvrv["value"], "mvrv_date": str(mvrv["date"]) if mvrv["date"] else None}
    if target == prev_target:
        save_state(state)
    # 비중이 바뀌었으면 전환 알림이 나간 순간 notify가 저장한다. 못 보냈으면 저장하지 않아 다음 실행이 다시 알리고,
    # 보낸 뒤 요약이나 기록에서 실패하면 다음 실행이 같은 전환을 되풀이하지 않는다
    names = []
    for name, kind, text in messages:
        notify(state, base_date, name, text, kind)
        names.append(name)
    log_scan(row)
    state["last_checked_utc_date"] = str(base_date)
    save_state(state)
    print(f"처리 완료 (비중: {prev_target} -> {target}, 추세: {trend}, 텔레그램: {', '.join(names) or '미발송'})")
    ping_healthcheck()

def report_failure(error, check_only):
    # 같은 일봉에서 같은 종류의 오류는 한 번만 경고한다. 다음 실행이 자동으로 다시 시도한다
    base_date = now_utc().date() - timedelta(days=1)
    state = load_state()   # 저장하지 못한 변경이 섞이지 않도록 파일에서 다시 읽는다
    title, action = "BTC 매매 신호를 확정하지 못했습니다", "매매하지 말고 현재 비중을 유지하십시오. 다음 실행에서 자동으로 다시 확인합니다."
    if state["signal_date"] == str(base_date):
        title, action = "BTC 신호 확정 후 기록·요약 단계에서 오류가 났습니다", "매매 신호에는 영향이 없습니다. 다음 실행에서 자동으로 다시 시도합니다."
    reason = str(error) if isinstance(error, BotError) else f"예상하지 못한 오류 ({type(error).__name__})"
    text = alert_message(title, f"{base_date} 일봉, {reason}", action)
    if check_only:
        send_telegram_message(f"🔧 [수동 점검] 실패\n{text}", "OPS")
    else:
        notify(state, base_date, f"alert {type(error).__name__}", text, "OPS")

def main():
    parser = argparse.ArgumentParser(description="비트코인 일봉 자산배분 텔레그램 알림")
    parser.add_argument("--dry-run", action="store_true", help="발송·상태 저장 없이 메시지만 콘솔에 출력")
    args = parser.parse_args()
    check_only = os.environ.get("FORCE_SEND", "").lower() == "true"
    try:
        run(check_only, args.dry_run)
    except Exception as e:
        traceback.print_exc()
        if not args.dry_run:
            try:
                report_failure(e, check_only)
            except Exception as failure:
                print(f"장애 알림 발송 실패: {type(failure).__name__}")
            if not check_only:
                ping_healthcheck("/fail")
        sys.exit(1)

if __name__ == "__main__":
    main()
