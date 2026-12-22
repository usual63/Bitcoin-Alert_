import os
import csv
import json
import requests
from datetime import datetime, timedelta

# =========================================================================
# [0] 텔레그램 메시지 발송 모듈 (전송 성공 여부 반환)
# =========================================================================
def send_telegram_message(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("텔레그램 환경변수 미설정")
        return False
    try:
        res = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10
        )
        return res.status_code == 200
    except Exception as e:
        print(f"텔레그램 발송 실패: {e}")
        return False


# =========================================================================
# [1] 상태(State) 저장 및 로드 모듈 (경로 무결성 및 히스토리 캐시 유지)
# =========================================================================
base_dir = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(base_dir, "alert_state.json")
SCAN_LOG_FILE = os.path.join(base_dir, "data", "scans.csv")

# 매매 규칙 (2013~2026년 일봉으로 검증). 값을 바꾸면 monthly_report.py의 RULE_DATE도 함께 갱신할 것
TREND_DAYS = 120      # 추세 판정 이동평균 기간
TREND_BAND = 0.03     # 이동평균 ±3%를 벗어나야 추세 전환 (잦은 매매 방지)
MVRV_TRIM = 2.4       # 상승 추세라도 이 값 이상이면 절반만 보유
MVRV_TRIM_EXIT = 2.16 # 절반 보유 중에는 이 값 아래로 내려와야 100%로 복귀 (기준 근처의 잦은 매매 방지)
MVRV_CHEAP = 1.0      # 하락 추세라도 이 값 미만이면 30%까지 분할 매수
MVRV_CHEAP_EXIT = 1.1 # 30% 보유 중에는 이 값 이상이 되어야 0%로 축소 (기준 근처의 잦은 매매 방지)

def load_state():
    default_state = {
        "is_initialized": False,
        "last_daily_date": None,
        "last_scenario": "A",
        "trend": None,
        "target": None,
        "oi_history": [],
        "last_error_date": None,
        "last_market_cache": {
            "mvrv_ratio": 1.5,
            "sopr_proxy": 1.0,
            "fear_greed_index": 50
        }
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                for k, v in default_state.items():
                    if k not in loaded:
                        loaded[k] = v
                return loaded
        except Exception as e:
            print(f"상태 로드 실패: {e}")
    return default_state

def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        print(f"상태 저장 실패: {e}")
        send_telegram_message(f"🚨 <b>[시스템 에러]</b> alert_state.json 파일 저장 실패. 권한/경로를 확인하세요. ({e})")


# =========================================================================
# [2] 실시간 API 데이터 수집 모듈 (현물/선물 분리 및 폴백 캐싱)
# =========================================================================
def get_json(url, headers=None, timeout=10):
    # 실패 시 None 반환 (API 하나의 장애가 나머지 지표 수집을 막지 않도록 개별 처리)
    try:
        res = requests.get(url, headers=headers, timeout=timeout)
        if res.status_code == 200:
            return res.json()
        print(f"API 응답 오류({res.status_code}): {url}")
    except Exception as e:
        print(f"API 수집 실패: {url} ({e})")
    return None

def fetch_coinmetrics_mvrv(fallback_val):
    try:
        now = datetime.utcnow()
        start_str = (now - timedelta(days=5)).strftime('%Y-%m-%d')
        url = f"https://community-api.coinmetrics.io/v4/timeseries/asset-metrics?assets=btc&metrics=CapMVRVCur&start_time={start_str}&frequency=1d"
        res = requests.get(url, timeout=10)
        if res.status_code == 200:
            data = res.json().get('data', [])
            if data and data[-1].get('CapMVRVCur') is not None:
                return float(data[-1]['CapMVRVCur'])
    except Exception as e:
        print(f"MVRV 수집 지연(캐시 사용): {e}")
    return fallback_val

def fetch_fear_and_greed_index(fallback_val):
    try:
        res = requests.get("https://api.alternative.me/fng/?limit=1", timeout=5)
        if res.status_code == 200:
            data = res.json().get('data', [])
            if data:
                return int(data[0]['value'])
    except Exception as e:
        print(f"FGI 수집 지연(캐시 사용): {e}")
    return fallback_val

def fetch_coinbase_price(pair):
    # 과거 시세로 대체하면 가짜 프리미엄이 생기므로 실패 시 0.0 반환
    try:
        res = requests.get(f"https://api.coinbase.com/v2/prices/{pair}/spot", timeout=5)
        if res.status_code == 200:
            return float(res.json()['data']['amount'])
    except Exception as e:
        print(f"코인베이스 {pair} 시세 수집 실패: {e}")
    return 0.0

def fetch_market_data(cache):
    market_data = {
        'price': 0.0,
        'spot_price': 0.0,
        'index_price': 0.0,
        'funding_rate_annual': 0.0,
        'oi_current': 0.0,
        'vwap_24h': 0.0,
        'was_below_vwap': False,
        'is_sweep_candle': False,
        'stablecoin_peg': 1.0,
        'price_to_ma120_ratio': 0.0,
        'mvrv_ratio': cache.get('mvrv_ratio', 1.5),
        'sopr': cache.get('sopr_proxy', 1.0),
        'fear_greed_index': cache.get('fear_greed_index', 50),
        'buy_vol_ratio': 0.5,
        'coinbase_premium': 0.0,
        'price_drop_24h': 0.0,
        'drawdown_24h_high': 0.0,
        'flash_crash_5m': False,
        'basis_ratio': 0.0,
        'liquidation': False,
        'closes_1d': [],
        # 수집 성공 시 하나씩 제거되고, 남은 항목은 메시지에 미확인으로 표시
        'failed': {'mvrv', 'fgi', 'sopr', 'ma120', 'peg', 'flash', 'drop24h', 'premium', 'cvd'}
    }
    failed = market_data['failed']
    headers = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}

    try:
        # 1. 외부 매크로 지표 수집 (실패 시 직전 캐시 유지)
        fgi = fetch_fear_and_greed_index(None)
        if fgi is not None:
            market_data['fear_greed_index'] = fgi
            failed.discard('fgi')
        mvrv = fetch_coinmetrics_mvrv(None)
        if mvrv is not None:
            market_data['mvrv_ratio'] = mvrv
            failed.discard('mvrv')
        cb_price = fetch_coinbase_price("BTC-USD")
        usdt_usd = fetch_coinbase_price("USDT-USD")

        # 2. MEXC 선물 티커 수집 (선물가, 인덱스가, 펀딩비, 미결제약정)
        ticker_url = "https://contract.mexc.com/api/v1/contract/ticker?symbol=BTC_USDT"
        ticker_data = (get_json(ticker_url, headers) or {}).get('data')
        if ticker_data:
            market_data['price'] = float(ticker_data.get('lastPrice', 0))
            market_data['index_price'] = float(ticker_data.get('indexPrice', market_data['price']))
            market_data['funding_rate_annual'] = float(ticker_data.get('fundingRate', 0)) * 3 * 365 * 100
            market_data['oi_current'] = float(ticker_data.get('openInterest', ticker_data.get('holdVol', 0)))

        # 3. MEXC 현물 가격 수집 (코인베이스 프리미엄 현물 대 현물 비교용)
        spot_url = "https://api.mexc.com/api/v3/ticker/price?symbol=BTCUSDT"
        spot_json = get_json(spot_url, headers, 5)
        if spot_json:
            market_data['spot_price'] = float(spot_json.get('price', market_data['price']))
        else:
            market_data['spot_price'] = market_data['index_price'] or market_data['price']

        # 코인베이스 프리미엄(현물 vs 현물) 및 선물 베이시스(선물 vs 인덱스) 분리 산출
        # USDT 할인/할증이 프리미엄으로 잡히지 않도록 MEXC 현물가를 달러로 환산해 비교
        spot_usd = market_data['spot_price'] * usdt_usd
        if cb_price > 0 and spot_usd > 0:
            market_data['coinbase_premium'] = ((cb_price - spot_usd) / spot_usd) * 100
            failed.discard('premium')
        if market_data['index_price'] > 0 and market_data['price'] > 0:
            market_data['basis_ratio'] = ((market_data['price'] - market_data['index_price']) / market_data['index_price']) * 100

        # 4. 5분봉 쾌속 센서 (직전 마감 캔들 -2, 현재 캔들 -1, 2개 합산 낙폭 모두 검증)
        k5_url = "https://contract.mexc.com/api/v1/contract/kline/BTC_USDT?interval=Min5&limit=3"
        k5_data = (get_json(k5_url, headers, 5) or {}).get('data')
        if k5_data:
            opens_5m = [float(x) for x in k5_data.get('open', [])]
            closes_5m = [float(x) for x in k5_data.get('close', [])]
            lows_5m = [float(x) for x in k5_data.get('low', [])]
            if len(closes_5m) >= 2:
                drop_curr = (closes_5m[-1] - opens_5m[-1]) / opens_5m[-1] if opens_5m[-1] > 0 else 0
                drop_prev = (closes_5m[-2] - opens_5m[-2]) / opens_5m[-2] if opens_5m[-2] > 0 else 0
                drop_two = (lows_5m[-1] - opens_5m[-2]) / opens_5m[-2] if opens_5m[-2] > 0 else 0
                if min(drop_curr, drop_prev, drop_two) <= -0.03:
                    market_data['flash_crash_5m'] = True
                failed.discard('flash')

        # 5. 선물 15분봉 (롤링 24시간 VWAP, 24시간 낙폭, 윗꼬리 필터 적용 스윕 캔들)
        klines_15m_url = "https://contract.mexc.com/api/v1/contract/kline/BTC_USDT?interval=Min15&limit=100"
        k15_data = (get_json(klines_15m_url, headers) or {}).get('data')
        if k15_data:
            closes = [float(x) for x in k15_data.get('close', [])]
            opens = [float(x) for x in k15_data.get('open', [])]
            highs = [float(x) for x in k15_data.get('high', [])]
            lows = [float(x) for x in k15_data.get('low', [])]
            vols = [float(x) for x in k15_data.get('vol', [])]

            if len(closes) >= 10:
                # 최근 96개 마감 캔들(24시간 롤링 윈도우) 기준 VWAP 및 24시간 낙폭 계산
                closed_end = len(closes) - 1
                start_24h = max(0, closed_end - 96)
                typical_price_vol = 0.0
                total_vol = 0.0
                for i in range(start_24h, closed_end):
                    tp = (highs[i] + lows[i] + closes[i]) / 3.0
                    typical_price_vol += tp * vols[i]
                    total_vol += vols[i]

                market_data['vwap_24h'] = typical_price_vol / total_vol if total_vol > 0 else market_data['price']

                # 최근 4개 캔들 중 저점이 VWAP 하단에 있었는지 확인 (하락 후 VWAP 상향 돌파 판정용)
                recent_lows = lows[-5:-1]
                if recent_lows and min(recent_lows) < market_data['vwap_24h']:
                    market_data['was_below_vwap'] = True

                # 24시간 전 시가 대비 낙폭 및 24시간 최고점 대비 낙폭 산출
                price_24h_ago = opens[start_24h]
                high_24h = max(highs[start_24h:])
                drop_from_24h_open = ((market_data['price'] - price_24h_ago) / price_24h_ago) * 100 if price_24h_ago > 0 else 0.0
                drop_from_24h_high = ((market_data['price'] - high_24h) / high_24h) * 100 if high_24h > 0 else 0.0
                market_data['price_drop_24h'] = min(drop_from_24h_open, drop_from_24h_high)
                market_data['drawdown_24h_high'] = drop_from_24h_high
                failed.discard('drop24h')

                # 직전 마감 캔들(-2) 스윕 판정 (아랫꼬리가 몸통 및 윗꼬리의 2배 초과)
                c_open, c_close, c_high, c_low = opens[-2], closes[-2], highs[-2], lows[-2]
                body = abs(c_close - c_open)
                lower_wick = min(c_open, c_close) - c_low
                upper_wick = c_high - max(c_open, c_close)
                if (lower_wick > body * 2.0) and (lower_wick > upper_wick * 2.0) and (lower_wick > market_data['price'] * 0.002):
                    market_data['is_sweep_candle'] = True

        # 6. 현물(Spot) CVD 산출 (현물 체결 및 마감 캔들 기반 매수 우위 비율)
        spot_cvd_calculated = False
        spot_trades_url = "https://api.mexc.com/api/v3/aggTrades?symbol=BTCUSDT&limit=1000"
        trades = get_json(spot_trades_url, headers, 5)
        if isinstance(trades, list) and len(trades) > 0:
            taker_buy_vol = sum(float(t['q']) for t in trades if not t.get('m', True))
            total_spot_vol = sum(float(t['q']) for t in trades)
            if total_spot_vol > 0:
                market_data['buy_vol_ratio'] = taker_buy_vol / total_spot_vol
                spot_cvd_calculated = True
                failed.discard('cvd')

        if not spot_cvd_calculated:
            spot_k15_url = "https://api.mexc.com/api/v3/klines?symbol=BTCUSDT&interval=15m&limit=7"
            sk_data = get_json(spot_k15_url, headers, 5)
            if isinstance(sk_data, list) and len(sk_data) >= 6:
                closed_spot = sk_data[-6:-1]  # 미완성 현재 캔들(-1) 제외
                buy_v = sum(float(k[5]) for k in closed_spot if float(k[4]) > float(k[1]))
                tot_v = sum(float(k[5]) for k in closed_spot)
                if tot_v > 0:
                    market_data['buy_vol_ratio'] = buy_v / tot_v
                    failed.discard('cvd')

        # 7. 1일봉 로직 (MA120 이격도 및 단기 홀더 실현 단가 STH-RP 기반 SOPR 프록시 산출)
        klines_1d_url = "https://contract.mexc.com/api/v1/contract/kline/BTC_USDT?interval=Day1&limit=150"
        k1d_data = (get_json(klines_1d_url, headers) or {}).get('data')
        if k1d_data:
            closes_1d = [float(c) for c in k1d_data.get('close', [])]
            vols_1d = [float(v) for v in k1d_data.get('vol', [])]
            # 추세 판정은 마감된 일봉 종가만 사용 (진행 중인 마지막 봉 제외)
            times_1d = k1d_data.get('time', [])
            is_last_closed = bool(times_1d) and float(times_1d[-1]) + 86400 <= datetime.utcnow().timestamp()
            market_data['closes_1d'] = closes_1d if is_last_closed else closes_1d[:-1]
            if len(closes_1d) >= 120:
                ma120 = sum(closes_1d[-120:]) / 120.0
                market_data['price_to_ma120_ratio'] = (market_data['price'] - ma120) / ma120
                failed.discard('ma120')

            # 최근 30일 거래량 가중 평균 매입단가(STH Realized Price Proxy) 대비 수익 실현 비율 산출
            if len(closes_1d) >= 31 and len(vols_1d) >= 31:
                sth_vwap = sum(closes_1d[-31:-1][i] * vols_1d[-31:-1][i] for i in range(30)) / max(1.0, sum(vols_1d[-31:-1]))
                if sth_vwap > 0:
                    raw_ratio = market_data['price'] / sth_vwap
                    # 단기 홀더 평균 수익률 +15% 이상을 SOPR 1.05, +6% 이상을 1.02 스케일로 정규화
                    market_data['sopr'] = 1.0 + ((raw_ratio - 1.0) / 3.0)
                    failed.discard('sopr')

        # 8. 스테이블코인 페깅 수집 (USDC/USDT 양방향 감시용)
        peg_url = "https://api.mexc.com/api/v3/ticker/price?symbol=USDCUSDT"
        peg_json = get_json(peg_url, headers)
        if peg_json and peg_json.get('price'):
            market_data['stablecoin_peg'] = float(peg_json['price'])
            failed.discard('peg')

    except Exception as e:
        print(f"시장 데이터 수집 에러: {e}")

    return market_data


# =========================================================================
# [3] 미결제약정(OI) 타임스탬프 히스토리 관리 모듈
# =========================================================================
OI_WINDOW_SEC = 2400  # 비교 허용 간격 40분 (30분 스캔 주기 + 지연 여유)

def analyze_oi_history(oi_history, current_oi, current_price, now_ts):
    # 최근 24시간(86400초) 이내 기록만 유지
    valid_history = [item for item in oi_history if (now_ts - item.get("ts", 0)) <= 86400 and item.get("oi", 0) > 0]

    oi_drop = None  # 40분 이내 기록이 없으면 측정 불가(None)
    is_liquidation = False
    oi_surge_24h = 0.0

    if current_oi > 0 and valid_history:
        # 최근 40분 이내의 최고 OI 대비 감소율 계산 (연쇄 청산 감지)
        recent = [item for item in valid_history if (now_ts - item["ts"]) <= OI_WINDOW_SEC and item.get("price", 0) > 0]
        if recent:
            ref = max(recent, key=lambda item: item["oi"])
            oi_drop = ((ref["oi"] - current_oi) / ref["oi"]) * 100
            price_change = ((current_price - ref["price"]) / ref["price"]) * 100
            # 가격이 함께 내려야 롱 청산으로 판정 (숏 청산, 만기, 거래소 집계 변경 제외)
            is_liquidation = oi_drop >= 5.0 and price_change <= -1.0

        # 최근 24시간 평균 OI 대비 증가율 계산 (조건 A 파생 레버리지 과열 감지)
        avg_oi_24h = sum(item["oi"] for item in valid_history) / len(valid_history)
        if avg_oi_24h > 0:
            oi_surge_24h = ((current_oi - avg_oi_24h) / avg_oi_24h) * 100

    if current_oi > 0:
        valid_history.append({"ts": now_ts, "oi": current_oi, "price": current_price})
        # 파일 용량 최적화를 위해 최근 300개 포인트만 유지
        valid_history = valid_history[-300:]

    return valid_history, oi_drop, is_liquidation, oi_surge_24h


# =========================================================================
# [4] 하이브리드 전략 엔진 (V4 무결성 가중치 및 논리 회로)
# =========================================================================
def analyze_strategy(market, oi_surge_24h):
    score = 0

    # [조건 A] 1. 온체인 절대 가치 평가 (최대 40점)
    if market['mvrv_ratio'] >= 3.0:
        score += 40
    elif market['mvrv_ratio'] >= 2.4:
        score += 20

    # [조건 A] 2. 파생 레버리지 과열 - 펀딩비(20점) + OI 급증(10점) 결합 (최대 30점)
    deriv_score = 0
    if market['funding_rate_annual'] > 50.0:
        deriv_score += 20
    elif market['funding_rate_annual'] > 20.0:
        deriv_score += 10

    if oi_surge_24h >= 10.0:
        deriv_score += 10
    elif oi_surge_24h >= 5.0:
        deriv_score += 5
    score += deriv_score

    # [조건 A] 3. 단기 과열 - 30일 거래량 가중 평균가 대비 이격 (최대 20점)
    if market['sopr'] >= 1.05:
        score += 20
    elif market['sopr'] >= 1.02:
        score += 10

    # [조건 A] 4. 투심(5점) 및 MA120 이격도(5점) (최대 10점)
    if market['fear_greed_index'] >= 80:
        score += 5
    elif market['fear_greed_index'] >= 75:
        score += 3

    if market['price_to_ma120_ratio'] > 0.30:
        score += 5
    elif market['price_to_ma120_ratio'] > 0.20:
        score += 2

    # [조건 B] 블랙스완 킬 스위치 (1Hit-Kill, 양방향 디페깅 포함)
    is_blackswan = False
    if market['stablecoin_peg'] < 0.985 or market['stablecoin_peg'] > 1.015:
        is_blackswan = True
    if market['liquidation']:
        is_blackswan = True
    if market['flash_crash_5m']:
        is_blackswan = True
    if market['basis_ratio'] < -5.0:
        is_blackswan = True
    if market['price_drop_24h'] <= -10.0:
        is_blackswan = True

    # [조건 C] 숏 스퀴즈 현물 구조대 (조정/하락 전제 조건 및 메인/서브 키 교차 검증)
    # 평상시 단순 강세장 오작동 방지를 위해 24시간 고점 대비 조정이거나 펀딩비가 음수일 때만 스나이퍼 활성화
    # (서브 키인 스윕/VWAP을 전제 조건에 넣으면 필터가 항상 통과되므로 제외)
    is_dip_context = (
        market['drawdown_24h_high'] <= -1.5
        or market['funding_rate_annual'] < 0.0
    )

    main_keys = 0
    if market['coinbase_premium'] > 0.05:
        main_keys += 1
    if market['buy_vol_ratio'] > 0.60:
        main_keys += 1

    sub_keys = 0
    if market['funding_rate_annual'] < -50.0:
        sub_keys += 1
    if market['is_sweep_candle']:
        sub_keys += 1
    if (market['price'] > market['vwap_24h']) and market['was_below_vwap']:
        sub_keys += 1

    # if-elif 순서 교정 완료 (레벨 3 최우선 평가)
    c_level = 0
    if is_dip_context:
        if main_keys == 2 and sub_keys >= 1:
            c_level = 3
        elif main_keys >= 1 and sub_keys >= 1:
            c_level = 2
        elif main_keys == 0 and sub_keys >= 1:
            c_level = 1

    scenario = 'B' if is_blackswan else 'A'

    return scenario, score, c_level, deriv_score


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
        return 50 if mvrv >= (MVRV_TRIM_EXIT if prev_target == 50 else MVRV_TRIM) else 100
    if trend == "DOWN":
        return 30 if mvrv < (MVRV_CHEAP_EXIT if prev_target == 30 else MVRV_CHEAP) else 0
    return None


# =========================================================================
# [6] 텔레그램 메시지 생성 및 스캔 기록
# =========================================================================
TARGET_TITLES = {
    100: "🟢 [매수·보유]",
    50: "🟠 [절반 보유]",
    30: "🟡 [분할 매수만]",
    0: "🔴 [매도·현금]",
    None: "⚪ [판정 보류]"
}

def get_action_text(target, prev_target):
    if target is None:
        return "일봉 데이터가 없어 판정할 수 없습니다. 기존 비중을 유지하십시오."
    if prev_target is None:
        text = f"보유 비중을 {target}%로 맞추십시오."
    elif prev_target == target:
        text = f"보유 비중 {target}%를 유지하십시오."
    elif target > prev_target:
        text = f"보유 비중을 {prev_target}%에서 {target}%로 늘리는 신호입니다."
    else:
        text = f"보유 비중을 {prev_target}%에서 {target}%로 줄이는 신호입니다."
    if target == 30:
        text += " 하락 추세이므로 30%를 넘기지 말고 여러 번 나눠 매수하십시오."
    return text

def get_strategy_message(market, scenario_type, score, c_level, deriv_score, oi_drop_ratio, oi_surge_24h, signal, prev_target, alert_mode="DAILY"):
    failed = market['failed']
    no_data = "⚪ 수집 실패 (판정 제외)"
    target = signal['target']

    # 매매 신호
    if signal['ma']:
        close, ma = signal['close'], signal['ma']
        icon = "🟢 상승" if signal['trend'] == "UP" else "🔴 하락"
        trend_stat = f"{icon} (종가 ${close:,.0f}, {TREND_DAYS}일선 ${ma:,.0f} 대비 {(close / ma - 1) * 100:+.1f}%)"
        if signal['trend'] == "UP":
            next_line = f"일봉 종가가 ${ma * (1 - TREND_BAND):,.0f} 아래면 매도 전환"
        else:
            next_line = f"일봉 종가가 ${ma * (1 + TREND_BAND):,.0f} 위면 매수 전환"
    else:
        trend_stat = "⚪ 일봉 수집 실패, 이전 판정 유지"
        next_line = "일봉 수집 후 표시"
    mvrv_next = {
        100: f", MVRV {MVRV_TRIM:.2f} 이상이면 50%로 축소",
        50: f", MVRV {MVRV_TRIM_EXIT:.2f} 미만이면 100%로 확대",
        30: f", MVRV {MVRV_CHEAP_EXIT:.2f} 이상이면 0%로 축소",
        0: f", MVRV {MVRV_CHEAP:.2f} 미만이면 30%까지 분할 매수"
    }.get(target, "")

    mvrv = market['mvrv_ratio']
    if mvrv >= MVRV_TRIM:
        mvrv_stat = f"🟠 고평가 (MVRV {mvrv:.2f})"
    elif mvrv < MVRV_CHEAP:
        mvrv_stat = f"🟢 저평가 (MVRV {mvrv:.2f})"
    else:
        mvrv_stat = f"⚪ 보통 (MVRV {mvrv:.2f})"
    if 'mvrv' in failed:
        mvrv_stat += " ※수집 실패, 이전 값"

    # 급락 감시
    peg = market['stablecoin_peg']
    peg_stat = f"🔴 위험 (디페깅 {peg:.4f})" if (peg < 0.985 or peg > 1.015) else f"🟢 안전 ({peg:.4f})"
    if oi_drop_ratio is None:
        oi_drop_stat = "⚪ 측정 불가 (40분 내 기록 없음)"
    elif market['liquidation']:
        oi_drop_stat = f"🔴 위험 (-{oi_drop_ratio:.1f}% 증발, 가격 동반 하락)"
    else:
        oi_drop_stat = f"🟢 방어 ({-oi_drop_ratio:+.1f}%)"
    flash_stat = "🔴 위험 (투매 발생)" if market['flash_crash_5m'] else "🟢 안전"
    basis_stat = f"🔴 위험 ({market['basis_ratio']:.2f}%)" if market['basis_ratio'] < -5.0 else f"🟢 안전 ({market['basis_ratio']:+.2f}%)"
    drop_stat = f"🔴 위험 ({market['price_drop_24h']:.1f}%)" if market['price_drop_24h'] <= -10.0 else f"🟢 안전 ({market['price_drop_24h']:+.1f}%)"
    if 'peg' in failed:
        peg_stat = no_data
    if 'flash' in failed:
        flash_stat = no_data
    if 'drop24h' in failed:
        drop_stat = no_data
    b_unknown = len(failed & {'peg', 'flash', 'drop24h'}) + (oi_drop_ratio is None)
    if scenario_type == 'B':
        b_decision = "🔴 급락 경보"
    elif b_unknown:
        b_decision = f"🟡 확인된 지표는 안전 (미확인 {b_unknown}개)"
    else:
        b_decision = "🟢 안전"

    # 참고 지표
    fr = market['funding_rate_annual']
    fr_icon = "🔴" if deriv_score >= 20 else "🟠" if deriv_score >= 10 else "🟢"
    gap_stat = f"{(market['sopr'] - 1.0) * 300:+.1f}%" + (" ※이전 값" if 'sopr' in failed else "")
    fgi_stat = f"{market['fear_greed_index']}" + (" ※이전 값" if 'fgi' in failed else "")
    cbp_stat = no_data if 'premium' in failed else f"{market['coinbase_premium']:+.3f}%"
    cvd_stat = no_data if 'cvd' in failed else f"{market['buy_vol_ratio'] * 100:.1f}%"

    prefix = "🌅 <b>[오전 07:30 정규 브리핑]</b>\n" if alert_mode == "DAILY" else "⚡ <b>[신호 변경 알림]</b>\n"
    crash_line = ""
    if scenario_type == 'B':
        crash_line = "\n🚨 <b>급락 경보</b>: 레버리지를 정리하고 신규 매수를 멈추십시오. 현물은 투매하지 말고 권장 비중을 따르십시오.\n"
    target_text = "판정 보류" if target is None else f"{target}%"
    if target is not None and prev_target is not None and prev_target != target:
        target_text += f" (이전 {prev_target}%)"

    return f"""{prefix}<b>{TARGET_TITLES[target]} 비트코인 매매 신호</b>
{crash_line}
📈 BTC ${market['price']:,.2f}
🎯 <b>권장 보유 비중: {target_text}</b>
- 추세: {trend_stat}
- 가치: {mvrv_stat}
➔ {get_action_text(target, prev_target)}
➔ 다음 기준: {next_line}{mvrv_next}

══════════════════════
<b>[급락 감시]</b>
- 스테이블코인: {peg_stat}
- 40분 연쇄 청산: {oi_drop_stat}
- 5분 투매/베이시스: {flash_stat} / {basis_stat}
- 24시간 낙폭: {drop_stat}
➔ 판정: {b_decision}

══════════════════════
<b>[참고 지표 (매매 판단에 미사용)]</b>
- 과열 점수: {score}점 / 100점
- 파생: {fr_icon} 펀딩 {fr:.1f}% / OI {oi_surge_24h:+.1f}%
- 30일 평균가 대비: {gap_stat}
- 공포탐욕지수: {fgi_stat}
- 코인베이스 프리미엄: {cbp_stat}
- 현물 매수 비율: {cvd_stat}
- 단기 반등 조건: 레벨 {c_level} / 3"""

def log_scan(now_utc, market, signal, score, scenario, c_level):
    # 신호 성적 검증용 기록. 수집에 실패한 값은 기본값 대신 빈칸으로 남긴다
    def val(key, name=None):
        return "" if name in market['failed'] else market[key]
    row = {
        "utc": now_utc.strftime('%Y-%m-%d %H:%M:%S'),
        "price": market['price'],
        "close_1d": signal['close'] or "",
        "ma": round(signal['ma'], 2) if signal['ma'] else "",
        "trend": signal['trend'] or "",
        "target": "" if signal['target'] is None else signal['target'],
        "mvrv": val('mvrv_ratio', 'mvrv'),
        "funding_annual": round(market['funding_rate_annual'], 3),
        "oi": market['oi_current'] or "",
        "premium": val('coinbase_premium', 'premium'),
        "buy_ratio": val('buy_vol_ratio', 'cvd'),
        "usdc_usdt": val('stablecoin_peg', 'peg'),
        "fgi": val('fear_greed_index', 'fgi'),
        "drop_24h": val('price_drop_24h', 'drop24h'),
        "score": score,
        "scenario": scenario,
        "c_level": c_level,
        "failed": "|".join(sorted(market['failed']))
    }
    try:
        os.makedirs(os.path.dirname(SCAN_LOG_FILE), exist_ok=True)
        is_new = not os.path.exists(SCAN_LOG_FILE)
        with open(SCAN_LOG_FILE, "a", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(row))
            if is_new:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        print(f"스캔 기록 실패: {e}")


# =========================================================================
# [7] 메인 실행 함수 (스마트 알림 및 상태 동기화 무결성 보장)
# =========================================================================
def main():
    now_utc = datetime.utcnow()
    now_ts = now_utc.timestamp()
    print(f"[{now_utc}] 비트코인 퀀트 전략 시스템 스캔 시작 (V4 Master Integrity Edition)...")

    current_kst = now_utc + timedelta(hours=9)
    kst_date_str = current_kst.strftime('%Y-%m-%d')

    state = load_state()
    is_first_run = not state.get("is_initialized", False)

    market_data = fetch_market_data(state.get("last_market_cache", {}))
    btc_current_price = market_data.get('price', 0.0)

    if btc_current_price == 0.0:
        if state.get("last_error_date") != kst_date_str:
            if send_telegram_message("<b>🚨 [시스템 에러]</b> API 통신 장애 발생. 봇이 데이터를 불러오지 못했습니다."):
                state["last_error_date"] = kst_date_str
                save_state(state)
        return

    # 정상 수집된 매크로 데이터를 캐시에 백업
    state["last_market_cache"] = {
        "mvrv_ratio": market_data['mvrv_ratio'],
        "sopr_proxy": market_data['sopr'],
        "fear_greed_index": market_data['fear_greed_index']
    }

    # 타임스탬프 기반 OI 히스토리 분석
    updated_oi_history, oi_drop_ratio, market_data['liquidation'], oi_surge_24h = analyze_oi_history(
        state.get("oi_history", []),
        market_data['oi_current'],
        btc_current_price,
        now_ts
    )
    state["oi_history"] = updated_oi_history

    scenario, total_score, current_c_level, deriv_score = analyze_strategy(market_data, oi_surge_24h)

    trend, ma = decide_trend(market_data['closes_1d'], state.get("trend"))
    signal = {
        "trend": trend,
        "ma": ma,
        "close": market_data['closes_1d'][-1] if ma else None,
        "target": decide_target(trend, market_data['mvrv_ratio'], state.get("target"))
    }
    log_scan(now_utc, market_data, signal, total_score, scenario, current_c_level)

    # 최초 실행 시 알림을 발송하지 않고 기준 상태만 기록
    if is_first_run:
        state["is_initialized"] = True
        state["last_scenario"] = scenario
        save_state(state)
        print("시스템 최초 실행: 초기 상태 기준점 저장 완료")
        return

    # ---------------------------------------------------------
    # 알림 판정: 권장 비중 변경 또는 급락 경보 신규 발동 (상태 덮어쓰기 전에 비교)
    # ---------------------------------------------------------
    prev_target = state.get("target")
    is_target_changed = signal["target"] is not None and signal["target"] != prev_target
    is_blackswan_triggered = (state.get("last_scenario", "A") == 'A' and scenario == 'B')

    def build_message(alert_mode):
        return get_strategy_message(
            market_data, scenario, total_score, current_c_level, deriv_score,
            oi_drop_ratio, oi_surge_24h, signal, prev_target, alert_mode
        )

    current_minutes = current_kst.hour * 60 + current_kst.minute
    target_minutes = 7 * 60 + 30
    is_daily_needed = (current_minutes >= target_minutes) and (state.get("last_daily_date") != kst_date_str)

    # 1. 오전 07:30 정규 브리핑 독립 실행 (전송 성공 시에만 일자 갱신)
    if is_daily_needed:
        if send_telegram_message(build_message("DAILY")):
            state["last_daily_date"] = kst_date_str
            print("정규 브리핑 발송 완료")

    # 2. 신호 변경 알림 독립 실행 (정규 브리핑과 동시 발생해도 누락되지 않음)
    if is_target_changed or is_blackswan_triggered:
        if not send_telegram_message(build_message("CHANGE")):
            print("신호 알림 전송 실패: 다음 스캔 시 재시도를 위해 이전 상태 유지")
            save_state(state)  # 정규 브리핑 발송일과 OI 기록은 보존
            return
        print(f"신호 알림 발송 완료 (비중: {prev_target} -> {signal['target']}, 시나리오: {scenario})")
    else:
        print(f"신호 변동 없음 (비중: {signal['target']}, 추세: {trend}, 시나리오: {scenario})")

    state["last_scenario"] = scenario
    if signal["target"] is not None:
        state["trend"] = trend
        state["target"] = signal["target"]
    save_state(state)

if __name__ == "__main__":
    main()
