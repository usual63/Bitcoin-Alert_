"""월간 신호 성적표: 데이터 품질, 신호 결과, 규칙 재검증.

규칙은 자동으로 바꾸지 않는다. 더 나은 후보가 있으면 텔레그램으로 제안만 한다.
"""
import csv
import requests
from datetime import datetime, timedelta

from btc_alert_script import SCAN_LOG_FILE, TREND_BAND, TREND_DAYS, decide_target, send_telegram_message

RULE_DATE = "2026-12-22"   # 현재 규칙을 정한 날. 이후 데이터만 '규칙을 만들 때 쓰지 않은 기간'으로 인정
MIN_LIVE_DAYS = 365        # 이 기간이 지나기 전에는 규칙 변경을 제안하지 않음
FEE = 0.001                # 비중 100% 변경당 매매 비용
CANDIDATES = [(n, b) for n in (50, 75, 100, 120, 150, 200, 250) for b in (0.01, 0.02, 0.03, 0.05)]
WARMUP = max(n for n, _ in CANDIDATES)   # 이동평균이 만들어지기 전에는 현금 대기라 후보마다 시작일이 다르므로, 이 일수 이후부터 비교


def fetch_history():
    # 날짜별 (종가, MVRV). CoinMetrics 커뮤니티 API는 UTC 자정 종가를 제공
    url = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
    params = {"assets": "btc", "metrics": "PriceUSD,CapMVRVCur", "start_time": "2012-01-01", "frequency": "1d", "page_size": 10000}
    history = {}
    while url:
        res = requests.get(url, params=params, timeout=60)
        res.raise_for_status()
        body = res.json()
        for row in body["data"]:
            if row.get("PriceUSD") and row.get("CapMVRVCur"):
                history[row["time"][:10]] = (float(row["PriceUSD"]), float(row["CapMVRVCur"]))
        url, params = body.get("next_page_url"), None
    return history


def simulate(closes, mvrvs, days, band):
    # 종가로 판정해 다음 날부터 적용한 일별 수익률 (판정 전 기간은 현금)
    returns = [0.0]
    trend, target, weight = None, None, 0.0
    window = sum(closes[:days])
    for i in range(1, len(closes)):
        daily = weight * (closes[i] / closes[i - 1] - 1)
        if i >= days:
            window += closes[i] - closes[i - days]
        if i >= days - 1:
            ma = window / days
            if closes[i] > ma * (1 + band):
                trend = "UP"
            elif closes[i] < ma * (1 - band):
                trend = "DOWN"
            target = decide_target(trend, mvrvs[i], target)
            new_weight = (target or 0) / 100
            daily -= abs(new_weight - weight) * FEE
            weight = new_weight
        returns.append(daily)
    return returns


def summarize(returns):
    if not returns:
        return {"total": 0.0, "mdd": 0.0, "sharpe": 0.0}
    value, peak, mdd = 1.0, 1.0, 0.0
    for r in returns:
        value *= 1 + r
        peak = max(peak, value)
        mdd = min(mdd, value / peak - 1)
    mean = sum(returns) / len(returns)
    std = (sum((r - mean) ** 2 for r in returns) / len(returns)) ** 0.5
    return {"total": (value - 1) * 100, "mdd": mdd * 100, "sharpe": mean / std * 365 ** 0.5 if std > 0 else 0.0}


def load_scans():
    try:
        with open(SCAN_LOG_FILE, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def quality_lines(scans, history, today):
    since = (today - timedelta(days=30)).strftime("%Y-%m-%d")
    recent = [s for s in scans if s["utc"][:10] >= since]
    if not recent:
        return ["- 최근 30일 기록 없음"]
    times = [datetime.strptime(s["utc"], "%Y-%m-%d %H:%M:%S") for s in recent]
    gaps = [(b - a).total_seconds() / 3600 for a, b in zip(times, times[1:])]
    failures = {}
    for s in recent:
        for name in filter(None, s["failed"].split("|")):
            failures[name] = failures.get(name, 0) + 1
    # 봇이 쓴 일봉 종가(MEXC)를 다른 출처(CoinMetrics)의 전일 종가와 대조
    diffs = []
    for s, t in zip(recent, times):
        ref = history.get((t - timedelta(days=1)).strftime("%Y-%m-%d"))
        if s["close_1d"] and ref:
            diffs.append(abs(float(s["close_1d"]) / ref[0] - 1) * 100)
    lines = [f"- 실행 {len(recent)}회, 최장 공백 {max(gaps, default=0):.1f}시간"]
    lines.append("- 수집 실패: " + (", ".join(f"{k} {v}회" for k, v in sorted(failures.items())) or "없음"))
    if diffs:
        lines.append(f"- 출처 간 종가 차이: 최대 {max(diffs):.2f}%" + (" ⚠️ 확인 필요" if max(diffs) > 2 else ""))
    return lines


def signal_events(scans):
    # (이름, 기대 방향, 날짜, 가격)
    events = []
    for prev, cur in zip(scans, scans[1:]):
        day, price = cur["utc"][:10], float(cur["price"])
        if prev["target"] and cur["target"] and prev["target"] != cur["target"]:
            is_buy = int(cur["target"]) > int(prev["target"])
            events.append(("비중 확대" if is_buy else "비중 축소", 1 if is_buy else -1, day, price))
        if prev["scenario"] == "A" and cur["scenario"] == "B":
            events.append(("급락 경보(투매 금지)", 1, day, price))
        if int(prev["c_level"]) < 2 <= int(cur["c_level"]):
            events.append(("단기 반등(참고)", 1, day, price))
    return events


def scorecard_lines(events, history):
    lines = []
    for name in dict.fromkeys(e[0] for e in events):
        group = [e for e in events if e[0] == name]
        parts = []
        for horizon in (7, 30):
            moves = []
            for _, direction, day, price in group:
                ref = history.get((datetime.strptime(day, "%Y-%m-%d") + timedelta(days=horizon)).strftime("%Y-%m-%d"))
                if ref:
                    moves.append(((ref[0] / price - 1) * 100, direction))
            if moves:
                average = sum(m for m, _ in moves) / len(moves)
                hits = sum(m * d > 0 for m, d in moves)
                parts.append(f"{horizon}일 뒤 평균 {average:+.1f}%, 적중 {hits}/{len(moves)}")
        lines.append(f"- {name} {len(group)}회: " + (" / ".join(parts) or "결과 대기"))
    return lines or ["- 아직 기록된 신호 없음"]


def proposal_line(dates, closes, mvrvs):
    split = next((i for i, d in enumerate(dates) if d > RULE_DATE), len(dates))
    live_days = len(dates) - split
    if live_days < MIN_LIVE_DAYS:
        return f"- 실전 {live_days}일째: {MIN_LIVE_DAYS}일이 쌓인 뒤부터 변경을 제안합니다"
    current = simulate(closes, mvrvs, TREND_DAYS, TREND_BAND)
    base_past, base_live = summarize(current[WARMUP:split]), summarize(current[split:])
    best = None
    for days, band in CANDIDATES:
        returns = simulate(closes, mvrvs, days, band)
        past, live = summarize(returns[WARMUP:split]), summarize(returns[split:])
        # 과거와 실전 기간 모두에서 위험 대비 수익이 뚜렷하게 낫고 낙폭이 더 크지 않아야 제안
        if (past["sharpe"] > base_past["sharpe"] + 0.1 and live["sharpe"] > base_live["sharpe"] + 0.1
                and past["mdd"] >= base_past["mdd"] and live["mdd"] >= base_live["mdd"]):
            if best is None or live["sharpe"] > best[2]["sharpe"]:
                best = (days, band, live)
    if best is None:
        return "- 현재 규칙보다 뚜렷하게 나은 후보가 없어 유지를 권합니다"
    return (f"- 💡 후보: {best[0]}일선 ±{best[1] * 100:.0f}% (실전 {best[2]['total']:+.1f}%, 현재 {base_live['total']:+.1f}%). "
            "적용하려면 btc_alert_script.py의 TREND_DAYS와 TREND_BAND를 직접 변경하십시오")


def build_report(history, scans, today):
    dates = sorted(history)
    closes = [history[d][0] for d in dates]
    mvrvs = [history[d][1] for d in dates]
    rule = simulate(closes, mvrvs, TREND_DAYS, TREND_BAND)
    hold = [0.0] + [b / a - 1 for a, b in zip(closes, closes[1:])]
    split = next((i for i, d in enumerate(dates) if d > RULE_DATE), len(dates))

    def compare(label, start):
        a, b = summarize(rule[start:]), summarize(hold[start:])
        return f"- {label}: 규칙 {a['total']:+,.0f}% (낙폭 {a['mdd']:.0f}%) / 보유 {b['total']:+,.0f}% (낙폭 {b['mdd']:.0f}%)"

    lines = ["📊 <b>[월간 신호 성적표] 비트코인</b>", f"기준일 {dates[-1]}", "", "<b>데이터 품질 (최근 30일)</b>"]
    lines += quality_lines(scans, history, today)
    lines += ["", "<b>신호 결과</b>"] + scorecard_lines(signal_events(scans), history)
    lines += ["", "<b>규칙 성과</b>", compare("최근 30일", -30), compare("최근 1년", -365)]
    if split < len(dates):
        lines.append(compare(f"규칙 확정({RULE_DATE}) 이후", split))
    lines += ["", "<b>규칙 개선 제안</b>", proposal_line(dates, closes, mvrvs)]
    return "\n".join(lines)


def main():
    try:
        report = build_report(fetch_history(), load_scans(), datetime.utcnow())
    except Exception as e:
        print(f"월간 성적표 생성 실패: {type(e).__name__}: {e}")
        report = f"🚨 월간 성적표 생성 실패 ({type(e).__name__})"
    print(report)
    if not send_telegram_message(report):
        raise SystemExit("텔레그램 전송 실패")


if __name__ == "__main__":
    main()
