"""월간 신호 성적표: 현재 상태, 데이터 품질, 신호 결과, 규칙 성과. 매매 규칙은 동결되어 있다.

평시에는 일일 알림이 없으므로, 봇이 살아 있는지 확인하는 정기 메시지를 겸한다 (무음).
"""
from datetime import datetime, timedelta, timezone

from btc_alert_script import (
    KST, TREND_BAND, TREND_DAYS, decide_target, decide_trend, get_json, load_scans, load_state, now_utc,
    send_telegram_message, threshold_lines
)

RULE_DATE = "2026-12-22"   # 현재 규칙을 정한 날. 이후 데이터만 '규칙을 만들 때 쓰지 않은 기간'으로 인정
FEE = 0.001                # 비중 100% 변경당 매매 비용


def fetch_history():
    # 날짜별 (종가, MVRV). CoinMetrics 커뮤니티 API는 UTC 자정 종가를 제공
    url = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
    params = {"assets": "btc", "metrics": "PriceUSD,CapMVRVCur", "start_time": "2012-01-01", "frequency": "1d", "page_size": 10000}
    history = {}
    while url:
        body = get_json("CoinMetrics", url, params)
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
        return {"total": 0.0, "mdd": 0.0}
    value, peak, mdd = 1.0, 1.0, 0.0
    for r in returns:
        value *= 1 + r
        peak = max(peak, value)
        mdd = min(mdd, value / peak - 1)
    return {"total": (value - 1) * 100, "mdd": mdd * 100}


def quality_lines(scans, history, today):
    since = (today - timedelta(days=30)).strftime("%Y-%m-%d")
    recent = [s for s in scans if s["utc"][:10] >= since]
    if not recent:
        return ["• 최근 30일 기록 없음"]
    times = [datetime.strptime(s["utc"], "%Y-%m-%d %H:%M:%S") for s in recent]
    gaps = [(b - a).total_seconds() / 3600 for a, b in zip(times, times[1:])]
    failures = {}
    for s in recent:
        for name in filter(None, s["failed"].split("|")):
            failures[name] = failures.get(name, 0) + 1
    # 봇이 쓴 일봉 종가를 다른 출처(CoinMetrics)의 전일 종가와 대조
    diffs = []
    for s, t in zip(recent, times):
        ref = history.get((t - timedelta(days=1)).strftime("%Y-%m-%d"))
        if s["close_1d"] and ref:
            diffs.append(abs(float(s["close_1d"]) / ref[0] - 1) * 100)
    lines = [f"• 점검 기록 {len(recent)}건, 최장 공백 {max(gaps, default=0):.1f}시간"]
    lines.append("• 수집 실패: " + (", ".join(f"{k} {v}회" for k, v in sorted(failures.items())) or "없음"))
    if diffs:
        lines.append(f"• 출처 간 종가 차이: 최대 {max(diffs):.2f}%" + (" ⚠️ 확인 필요" if max(diffs) > 2 else ""))
    return lines


def signal_events(scans):
    # (이름, 기대 방향, 날짜, 가격)
    events = []
    for prev, cur in zip(scans, scans[1:]):
        day, price = cur["utc"][:10], float(cur["price"])
        if prev["target"] and cur["target"] and prev["target"] != cur["target"]:
            is_buy = int(cur["target"]) > int(prev["target"])
            events.append(("비중 확대" if is_buy else "비중 축소", 1 if is_buy else -1, day, price))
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
        lines.append(f"• {name} {len(group)}회: " + (" / ".join(parts) or "결과 대기"))
    return lines or ["• 아직 기록된 신호 없음"]


def regime_days(closes):
    # 현재 추세가 이어진 일수
    trend, since = None, TREND_DAYS
    for end in range(TREND_DAYS, len(closes) + 1):
        current = decide_trend(closes[end - TREND_DAYS:end], trend)[0]
        if current != trend:
            trend, since = current, end
    return len(closes) - since + 1


def status_lines(state, scans, closes, mvrvs, now):
    # 봇이 마지막으로 점검한 값 기준
    target = state["target"]
    if target is None or not scans:
        return ["• 점검 기록 없음 ⚠️ 확인 필요"]
    # 실현가격 기록이 없으면 CoinMetrics의 같은 일자 값으로 역산 (예전 행은 종가와 MVRV의 일자가 달라 쓰지 않는다)
    realized_price = next((float(s["realized_price"]) for s in reversed(scans) if s.get("realized_price")), closes[-1] / mvrvs[-1])
    checked = datetime.strptime(scans[-1]["utc"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    last_month = (now.astimezone(KST).replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    changes = f"{sum(day.startswith(last_month) for _, _, day, _ in signal_events(scans))}회"
    if not any(s["utc"].startswith(last_month) for s in scans):
        changes = "기록 없음"
    lines = [
        f"• 목표 비중: {target}% ({'상승' if state['trend'] == 'UP' else '하락'} 추세 {regime_days(closes)}일째)",
        *threshold_lines(target, float(scans[-1]["ma"]), realized_price),
        f"• 지난달({last_month}) 비중 변경: {changes}"
    ]
    if target < 100:
        lines.append(f"• 대기 현금 {100 - target}%의 원화 예치금 이용료·CMA·MMF 이자 운용 상태를 점검하세요")
    lines.append("• 규칙 동결 원칙 유지: 매매 규칙은 바뀌지 않았습니다")
    # 점검은 하루 한 번이므로 36시간이 넘으면 최소 하루가 빠진 것
    is_late = now - checked > timedelta(hours=36)
    lines.append(f"• 마지막 점검: {checked.astimezone(KST):%Y-%m-%d %H:%M} KST" + (" ⚠️ 확인 필요" if is_late else ""))
    return lines


def build_report(history, scans, state, now):
    dates = sorted(history)
    closes = [history[d][0] for d in dates]
    mvrvs = [history[d][1] for d in dates]
    rule = simulate(closes, mvrvs, TREND_DAYS, TREND_BAND)
    hold = [0.0] + [b / a - 1 for a, b in zip(closes, closes[1:])]
    split = next((i for i, d in enumerate(dates) if d > RULE_DATE), len(dates))

    def compare(label, start):
        a, b = summarize(rule[start:]), summarize(hold[start:])
        return f"• {label}: 규칙 {a['total']:+,.0f}% (낙폭 {a['mdd']:.0f}%) / 보유 {b['total']:+,.0f}% (낙폭 {b['mdd']:.0f}%)"

    lines = ["📊 <b>[월간 신호 성적표] 비트코인</b>", f"기준일 {dates[-1]}", "", "<b>현재 상태</b>"]
    lines += status_lines(state, scans, closes, mvrvs, now)
    lines += ["", "<b>데이터 품질 (최근 30일)</b>"] + quality_lines(scans, history, now)
    lines += ["", "<b>신호 결과</b>"] + scorecard_lines(signal_events(scans), history)
    lines += ["", "<b>규칙 성과</b>", compare("최근 30일", -30), compare("최근 1년", -365)]
    if split < len(dates):
        lines.append(compare(f"규칙 확정({RULE_DATE}) 이후", split))
    return "\n".join(lines)


def main():
    kind = "BRIEFING"
    try:
        report = build_report(fetch_history(), load_scans(), load_state(), now_utc())
    except Exception as e:
        print(f"월간 성적표 생성 실패: {type(e).__name__}: {e}")
        report = f"🚨 월간 성적표 생성 실패 ({type(e).__name__})"
        kind = "OPS"
    print(report)
    if not send_telegram_message(report, kind):
        raise SystemExit("텔레그램 전송 실패")


if __name__ == "__main__":
    main()
