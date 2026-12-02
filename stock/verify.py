"""단타 추천 장 마감 후 검증.

구글 시트 '추천' 탭 값을 JSON(get_values 결과의 values 배열)으로 받아,
네이버 증권 일봉·분봉으로 "추천대로 주문했다면 어땠을지"를 계산한다.

사용법:
    python verify.py recs.json [--existing verify_tab.json] [--start-row N] [--rules rules.json]

출력: '검증' 탭 A{start_row} 부터 붙일 행(JSON)을 stdout 으로 출력.
분봉은 네이버가 최근 약 7거래일만 주므로 매 거래일 장 마감 후 실행해야 한다.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

KST = timezone(timedelta(hours=9))
CHART_URL = "https://fchart.stock.naver.com/sise.nhn"

# 규칙 탭 기본값 (--rules 로 덮어쓸 수 있음)
DEFAULT_RULES = {
    "budget": 330_000,      # 종목당 매수 한도
    "stop": 0.03,           # 손절률
    "tp1": 0.05,            # 1차 익절률
    "tp2": 0.10,            # 2차 익절률
    "tp1_ratio": 0.5,       # 1차 익절 매도 비중
    "sell_cost": 0.0025,    # 매도 시 세금·수수료
    "cancel_time": "1300",  # 미체결 취소
    "exit_time": "1515",    # 잔량 강제 청산
}

# '검증' 탭 열 (A~Y). {r} 은 행 번호로 치환된다. 비율은 수식으로 넣는다.
HEADER = [
    "거래일", "순위", "종목", "코드",                              # A-D
    "시트 전일종가", "실제 전일종가", "전일종가 오차",              # E-G
    "시가", "시가 갭", "고가", "저가", "종가", "저가(전일종가 대비)",  # H-M
    "매수가", "매수가(전일종가 대비)", "수량",                     # N-P
    "추천대로 결과", "체결시각", "청산 내역", "순손익(원)", "수익률",  # Q-U
    "시가매수 결과", "시가매수 순손익(원)",                        # V-W
    "메모", "검증시각",                                           # X-Y
]


# ---------------------------------------------------------------- 유틸
def num(v) -> float | None:
    if v is None:
        return None
    s = re.sub(r"[^\d.\-]", "", str(v))
    return float(s) if s not in ("", "-", ".") else None


def tick(price: float) -> int:
    for limit, t in ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50),
                     (200_000, 100), (500_000, 500)):
        if price < limit:
            return t
    return 1_000


def round_tick(price: float, up: bool) -> int:
    t = tick(price)
    return int((math.ceil if up else math.floor)(price / t) * t)


def pct(a: float, b: float) -> str:
    return f"{(a / b - 1) * 100:+.1f}%"


# ---------------------------------------------------------------- 시세
def fetch(code: str, timeframe: str, count: int) -> list[list[str]]:
    r = requests.get(CHART_URL, params={"symbol": code, "timeframe": timeframe,
                                        "count": count, "requestType": 0}, timeout=15)
    r.raise_for_status()
    text = r.content.decode("euc-kr", errors="replace")
    return [m.split("|") for m in re.findall(r'<item data="([^"]+)"', text)]


@dataclass
class Day:
    prev_close: float
    o: float
    h: float
    l: float
    c: float
    minutes: list[tuple[str, float]]  # (HHMM, 분 종가), 정규장만


def load_day(code: str, ymd: str) -> Day | None:
    daily = fetch(code, "day", 30)
    idx = next((i for i, d in enumerate(daily) if d[0] == ymd), None)
    if idx is None or idx == 0:
        return None
    o, h, l, c = (float(x) for x in daily[idx][1:5])
    prev_close = float(daily[idx - 1][4])
    minutes = [(d[0][8:12], float(d[4])) for d in fetch(code, "minute", 3000)
               if d[0][:8] == ymd and "0900" <= d[0][8:12] <= "1530" and d[4] != "null"]
    return Day(prev_close, o, h, l, c, minutes)


# ---------------------------------------------------------------- 시뮬레이션
def simulate(day: Day, buy: float, qty: int, stop: float, tp1: float, tp2: float,
             rules: dict, at_open: bool = False) -> dict:
    """분봉 종가 순서대로 체결·손절·익절을 따라간다."""
    mins = day.minutes
    notes = []
    fill_t = None
    if at_open:
        fill_t, buy = "0900", day.o
    elif day.o <= buy:
        fill_t, buy = "0900", day.o  # 시가가 지정가 이하면 시가에 체결
    else:
        for t, p in mins:
            if t > rules["cancel_time"]:
                break
            if p <= buy:
                fill_t = t
                break
        if fill_t is None and day.l <= buy:
            # 분봉 종가로는 안 잡히지만 일봉 저가가 닿음 → 체결 가능성 있음
            pre = [p for t, p in mins if t <= rules["cancel_time"]]
            if pre and min(pre) - tick(buy) * 2 <= buy:
                fill_t = "추정"
                notes.append("저가가 매수가에 닿았으나 분봉 종가 기준 미확인(체결 추정)")
    if fill_t is None:
        return {"filled": False}

    q1 = int(qty * rules["tp1_ratio"])
    remain, proceeds, legs = qty, 0.0, []
    tp1_done = False
    start = "0900" if fill_t == "추정" else fill_t
    path = [(t, p) for t, p in mins if t >= start]
    for t, p in path:
        if remain == 0:
            break
        if t >= rules["exit_time"]:
            proceeds += remain * p
            legs.append(f"{t[:2]}:{t[2:]} 강제청산 {remain}주@{p:,.0f}")
            remain = 0
            break
        if p <= stop:
            proceeds += remain * stop
            legs.append(f"{t[:2]}:{t[2:]} 손절 {remain}주@{stop:,.0f}")
            remain = 0
        elif not tp1_done and p >= tp1 and q1 > 0:
            proceeds += q1 * tp1
            legs.append(f"{t[:2]}:{t[2:]} 1차익절 {q1}주@{tp1:,.0f}")
            remain -= q1
            tp1_done = True
        elif tp1_done and p >= tp2:
            proceeds += remain * tp2
            legs.append(f"{t[:2]}:{t[2:]} 2차익절 {remain}주@{tp2:,.0f}")
            remain = 0
    if remain:  # 분봉이 끊긴 경우 종가 청산
        proceeds += remain * day.c
        legs.append(f"종가청산 {remain}주@{day.c:,.0f}")

    # 분봉 종가는 꼬리를 놓칠 수 있으므로 일봉 고저가로 경고만 남긴다
    if not tp1_done and day.h >= tp1:
        notes.append("고가가 1차 익절가 터치(분봉 종가 미반영)")
    if not any("손절" in x for x in legs) and day.l <= stop and fill_t != "추정":
        notes.append("저가가 손절가 터치(분봉 종가 미반영)")

    cost = buy * qty
    net = proceeds * (1 - rules["sell_cost"]) - cost
    if any("손절" in x for x in legs):
        outcome = "손절" + (" (1차익절 후)" if tp1_done else "")
    elif any("2차익절" in x for x in legs):
        outcome = "2차익절"
    elif tp1_done:
        outcome = "1차익절+청산"
    else:
        outcome = "강제청산"
    return {"filled": True, "fill_t": fill_t, "buy": buy, "legs": legs,
            "outcome": outcome, "net": round(net), "ret": net / cost, "notes": notes}


def open_scenario(day: Day, rules: dict) -> dict:
    o = day.o
    qty = int(rules["budget"] // o)
    if qty == 0:
        return {"filled": False}
    return simulate(day, o, qty,
                    round_tick(o * (1 - rules["stop"]), up=False),
                    round_tick(o * (1 + rules["tp1"]), up=True),
                    round_tick(o * (1 + rules["tp2"]), up=True),
                    rules, at_open=True)


# ---------------------------------------------------------------- 메인
def parse_invalid(text: str) -> float | None:
    m = re.search(r"([\d,]+)\s*원\s*아래", text or "")
    return num(m.group(1)) if m else None


def verify(rec: dict, rules: dict, now: datetime) -> list | None:
    ymd = rec["거래일"].replace("-", "")
    if ymd == now.strftime("%Y%m%d") and now.strftime("%H%M") < "1535":
        return None  # 장 마감 전
    code = rec["코드"].zfill(6)
    day = load_day(code, ymd)
    if day is None:
        return None
    buy, qty = num(rec["매수가(지정가)"]), int(num(rec["수량"]) or 0)
    stop, tp1, tp2 = num(rec["손절가"]), num(rec["1차 익절가"]), num(rec["2차 익절가"])
    sheet_prev = num(rec["전일종가"])
    invalid = parse_invalid(rec.get("무효화 조건", ""))
    notes = []
    if sheet_prev and abs(sheet_prev / day.prev_close - 1) > 0.005:
        notes.append("시트 전일종가가 실제 종가와 다름(장중 가격 사용 의심)")

    if invalid and day.o < invalid:
        res = {"filled": False}
        outcome = "무효화(주문 안 함)"
    else:
        res = simulate(day, buy, qty, stop, tp1, tp2, rules)
        outcome = res["outcome"] if res["filled"] else "미체결"
    notes += res.get("notes", [])
    op = open_scenario(day, rules)

    filled = res.get("filled", False)
    fill_t = res.get("fill_t", "")
    return [
        rec["거래일"], int(num(rec["순위"]) or 0), rec["종목"], "'" + code,
        sheet_prev, day.prev_close, "=IF(E{r}=\"\",\"\",E{r}/F{r}-1)",
        day.o, "=H{r}/F{r}-1", day.h, day.l, day.c, "=K{r}/F{r}-1",
        buy, "=N{r}/F{r}-1", qty,
        outcome,
        ("'" + fill_t[:2] + ":" + fill_t[2:]) if filled and fill_t != "추정" else (fill_t if filled else ""),
        " / ".join(res.get("legs", [])),
        res["net"] if filled else 0,
        "=IF(R{r}=\"\",\"\",T{r}/(N{r}*P{r}))",
        f"{op['outcome']}: " + " / ".join(op["legs"]) if op.get("filled") else "",
        op.get("net", ""),
        "; ".join(notes),
        "'" + now.strftime("%Y-%m-%d %H:%M"),
    ]


def rows_to_dicts(values: list[list[str]]) -> list[dict]:
    head, *body = values
    return [dict(zip(head, r + [""] * (len(head) - len(r)))) for r in body if r and r[0]]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("recs")
    ap.add_argument("--existing", help="검증 탭 values JSON (중복 방지)")
    ap.add_argument("--rules", help="규칙 덮어쓰기 JSON")
    ap.add_argument("--start-row", type=int, default=2, help="검증 탭에 쓸 첫 행 번호")
    a = ap.parse_args()

    rules = dict(DEFAULT_RULES)
    if a.rules:
        rules.update(json.load(open(a.rules)))
    recs = rows_to_dicts(json.load(open(a.recs)))
    done = set()
    if a.existing:
        ex = json.load(open(a.existing))
        done = {(r[0], r[3].lstrip("'").zfill(6)) for r in ex[1:] if len(r) > 3}

    now = datetime.now(KST)
    out = []
    for rec in recs:
        key = (rec["거래일"], rec["코드"].zfill(6))
        if key in done:
            continue
        try:
            row = verify(rec, rules, now)
        except Exception as e:  # 한 종목 실패가 전체를 막지 않도록
            print(f"[warn] {key}: {e}", file=sys.stderr)
            continue
        if row:
            out.append(row)
    out.sort(key=lambda r: (r[0], r[1]))
    rows = [[c.replace("{r}", str(a.start_row + i)) if isinstance(c, str) else c for c in row]
            for i, row in enumerate(out)]
    json.dump({"header": HEADER, "start_row": a.start_row, "rows": rows},
              sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
