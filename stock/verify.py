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
    "tp": 0.06,             # 익절률 (전량, 2026-12-02부터)
    "sell_cost": 0.0025,    # 매도 시 세금·수수료
    "cancel_time": "1300",  # 미체결 취소
    "exit_time": "1515",    # 잔량 강제 청산
    "old_depth": 0.02,      # 비교용 이전 매수가 규칙: 전일종가 × (1 − 2%) (2026-12-11까지)
}

# 2027-01-04부터 매수 규칙: 시가 매수, 매수 상한(= 전일종가 +2%, 추천 탭 J열)을 넘는 갭상승이면 취소.
# 손절·익절은 체결가(시가) 기준. 그 전 거래일은 당시 규칙(지정가)으로 검증한다.
OPEN_RULE_DATE = "2027-01-04"

# '검증' 탭 열 (A~AA). {r} 은 행 번호로 치환된다. 비율은 수식으로 넣는다.
HEADER = [
    "거래일", "순위", "종목", "코드",                              # A-D
    "시트 전일종가", "실제 전일종가", "전일종가 오차",              # E-G
    "시가", "시가 갭", "고가", "저가", "종가", "저가(전일종가 대비)",  # H-M
    "매수가", "매수가(전일종가 대비)", "수량",                     # N-P
    "추천대로 결과", "체결시각", "청산 내역", "순손익(원)", "수익률",  # Q-U
    "시가매수 결과", "시가매수 순손익(원)",                        # V-W
    "이전 규칙(-2%) 결과", "이전 규칙(-2%) 순손익(원)",            # X-Y
    "메모", "검증시각",                                           # Z-AA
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


def mround(price: float, t: int) -> int:
    """구글 시트 MROUND 와 같은 반올림(추천 탭 손절가·익절가 수식과 맞춤)."""
    return int(math.floor(price / t + 0.5) * t)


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
    day_h: float | None = None  # 일봉 고가·저가(꼬리 포함, NXT 포함 가능) — 경고용
    day_l: float | None = None


def load_day(code: str, ymd: str) -> Day | None:
    """정규장(09:00~15:30) 기준 하루 시세.

    네이버 일봉은 KRX 정규장과 NXT(넥스트레이드) 프리·애프터마켓이 합쳐져 있어서
    종가·고가·저가가 KRX 정규장 값과 다를 수 있다. 그래서 분봉에서 정규장 구간만 쓴다.
    분봉의 15:30 값이 KRX 종가(종가 단일가)다. 분봉이 없으면 일봉으로 대신한다.
    """
    daily = fetch(code, "day", 30)
    idx = next((i for i, d in enumerate(daily) if d[0] == ymd), None)
    if idx is None or idx == 0:
        return None
    prev_ymd = daily[idx - 1][0]
    all_min = [(d[0][:8], d[0][8:12], float(d[4])) for d in fetch(code, "minute", 3000)
               if d[4] != "null"]
    reg = lambda day: [(t, p) for dd, t, p in all_min if dd == day and "0900" <= t <= "1530"]
    minutes, prev_min = reg(ymd), reg(prev_ymd)

    def close_of(mins, fallback):
        last = [p for t, p in mins if t == "1530"]
        return last[0] if last else fallback

    prev_close = close_of(prev_min, float(daily[idx - 1][4]))
    if minutes:
        prices = [p for _, p in minutes]
        o, h, l = minutes[0][1], max(prices), min(prices)
        c = close_of(minutes, prices[-1])
    else:
        o, h, l, c = (float(x) for x in daily[idx][1:5])
    return Day(prev_close, o, h, l, c, minutes,
               float(daily[idx][2]), float(daily[idx][3]))


# ---------------------------------------------------------------- 시뮬레이션
def simulate(day: Day, buy: float, qty: int, stop: float, tp: float,
             rules: dict, at_open: bool = False) -> dict:
    """분봉 종가 순서대로 체결 → 손절 또는 익절(전량) → 15:15 청산을 따라간다."""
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

    remain, proceeds, legs = qty, 0.0, []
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
            out = min(stop, p)  # 손절가 아래로 건너뛰면(예: 시가가 손절가 아래) 그 가격에 팔림
            proceeds += remain * out
            legs.append(f"{t[:2]}:{t[2:]} 손절 {remain}주@{out:,.0f}")
            remain = 0
        elif p >= tp:
            proceeds += remain * tp
            legs.append(f"{t[:2]}:{t[2:]} 익절 {remain}주@{tp:,.0f}")
            remain = 0
    if remain:  # 분봉이 끊긴 경우 종가 청산
        proceeds += remain * day.c
        legs.append(f"종가청산 {remain}주@{day.c:,.0f}")

    # 분봉 종가는 꼬리를 놓칠 수 있으므로 일봉 고저가로 경고만 남긴다
    took_profit = any("익절" in x for x in legs)
    hi = max(day.h, day.day_h or 0)
    lo = min(day.l, day.day_l or day.l)
    # 체결 전에 이미 찍힌 고가(예: 갭상승 시가)는 체결 후 익절과 무관하다
    before = [p for t, p in mins if t < start]
    if before and max(before) >= hi:
        hi = max([p for _, p in path] or [0])
    if not took_profit and hi >= tp:
        notes.append(f"고가 {hi:,.0f}가 익절가 터치(분봉 종가 미반영, 실제 익절 가능)")
    if not any("손절" in x for x in legs) and lo <= stop and fill_t != "추정":
        notes.append(f"저가 {lo:,.0f}가 손절가 터치(분봉 종가 미반영, 실제 손절 가능)")

    cost = buy * qty
    net = proceeds * (1 - rules["sell_cost"]) - cost
    if any("손절" in x for x in legs):
        outcome = "손절"
    elif took_profit:
        outcome = "익절"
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
                    round_tick(o * (1 + rules["tp"]), up=True),
                    rules, at_open=True)


def old_rule_scenario(day: Day, rules: dict, invalid: float | None) -> dict:
    """이전 규칙(확정 전일종가 −2% 지정가)이었다면. 무효화·익절·손절 규칙은 현재와 같다."""
    buy = round_tick(day.prev_close * (1 - rules["old_depth"]), up=False)
    if invalid and day.o < invalid:
        return {"filled": False, "outcome": "무효화(주문 안 함)"}
    qty = int(rules["budget"] // buy)
    if qty == 0:
        return {"filled": False, "outcome": ""}
    t = tick(buy)
    res = simulate(day, buy, qty, mround(buy * (1 - rules["stop"]), t),
                   mround(buy * (1 + rules["tp"]), t), rules)
    res.setdefault("outcome", "미체결")
    res["buy"] = buy
    return res


def scenario_text(res: dict) -> str:
    if res.get("filled"):
        return f"{res['outcome']}: 매수 {res['buy']:,.0f} " + " / ".join(res["legs"])
    if res.get("outcome") == "미체결":
        return f"미체결: 매수 {res['buy']:,.0f}"
    return res.get("outcome", "")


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
    stop = num(rec["손절가"])
    tp = num(rec.get("익절가") or rec.get("1차 익절가"))  # 2026-12-02 헤더 변경 전후 모두 지원
    sheet_prev = num(rec["전일종가"])
    invalid = parse_invalid(rec.get("무효화 조건", ""))
    notes = []
    if sheet_prev and abs(sheet_prev / day.prev_close - 1) > 0.005:
        notes.append("시트 전일종가가 KRX 종가와 다름")

    if invalid and day.o < invalid:
        res = {"filled": False}
        outcome = "무효화(주문 안 함)"
    elif rec["거래일"] >= OPEN_RULE_DATE:
        # 시가 매수: 시가 ≤ 매수 상한이면 시가에 체결, 넘으면(+2% 초과 갭상승) 취소. 장중 재진입 없음.
        if day.o > buy:
            res = {"filled": False}
            outcome = "미체결(갭상승 취소)"
        else:
            t = tick(day.o)
            res = simulate(day, day.o, qty, mround(day.o * (1 - rules["stop"]), t),
                           mround(day.o * (1 + rules["tp"]), t), rules, at_open=True)
            outcome = res["outcome"]
            buy = day.o
    else:
        res = simulate(day, buy, qty, stop, tp, rules)
        outcome = res["outcome"] if res["filled"] else "미체결"
    notes += res.get("notes", [])
    op = open_scenario(day, rules)
    old = old_rule_scenario(day, rules, invalid)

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
        scenario_text(old),
        old["net"] if old.get("filled") else 0,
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
        if not rec.get("코드", "").strip().lstrip("'") or rec.get("종목") == "관망":
            continue  # 관망 행은 검증할 주문이 없음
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
