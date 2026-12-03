"""장 마감 후 국내 주식 확정 시세 스냅샷.

네이버 증권 모바일 API에서 코스피·코스닥의 거래대금 상위와 상승률 상위 종목을 받아
'전일시세' 탭에 쓸 행(JSON)을 출력한다. 아침 추천 작업은 네이버에 접속할 수 없어서,
이 탭의 확정 종가·거래대금·시가총액을 그대로 읽어 쓴다.

정규장 종가는 16:30에 확정되므로(closePriceSendTime 1630) 그 뒤에 실행한다.

사용법: python snapshot.py [--top 200] [--up 100]
출력: {"base_date": "YYYY-MM-DD", "header": [...], "rows": [[...], ...]}
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

import requests

KST = timezone(timedelta(hours=9))
API = "https://m.stock.naver.com/api/stocks/{sort}/{market}"
HEADER = ["시장", "코드", "종목명", "종가", "등락률(%)", "거래대금(억원)", "시가총액(억원)",
          "상한가", "거래정지"]


def num(s: str) -> float:
    return float(str(s).replace(",", "") or 0)


def fetch(sort: str, market: str, count: int) -> list[dict]:
    out, page = [], 1
    while len(out) < count:
        r = requests.get(API.format(sort=sort, market=market),
                         params={"page": page, "pageSize": 100}, timeout=15)
        r.raise_for_status()
        stocks = r.json().get("stocks", [])
        if not stocks:
            break
        out += stocks
        page += 1
    return out


def keep(s: dict) -> bool:
    """보통주만: ETF·ETN·스팩·우선주 제외."""
    if s.get("stockEndType") != "stock":
        return False
    name, code = s.get("stockName", ""), s.get("itemCode", "")
    if "스팩" in name:
        return False
    if not code.isdigit() or not code.endswith("0"):  # 우선주는 끝자리가 0이 아님
        return False
    return True


def row(s: dict, market: str) -> list:
    status = s.get("compareToPreviousPrice", {}).get("name", "")
    num_or_int = lambda v: int(v) if float(v).is_integer() else v
    return [num_or_int(x) if isinstance(x, float) else x for x in [
        "코스피" if market == "KOSPI" else "코스닥",
        "'" + s["itemCode"],
        s["stockName"],
        num(s["closePrice"]),
        num(s["fluctuationsRatio"]),
        round(num(s["accumulatedTradingValue"]) / 100, 1),  # 백만원 → 억원
        num(s["marketValue"]),                               # 억원
        "Y" if status == "UPPER_LIMIT" else "",
        "" if s.get("tradeStopType", {}).get("name") == "TRADING" else "Y",
    ]]


# 시트에 옮겨 쓴 값이 원본과 같은지 확인하는 검산값. 시트의 CHECK_FORMULA 결과와 같아야 한다.
CHECK_FORMULA = ("=SUM(MAP(A2:A{last},B2:B{last},C2:C{last},D2:D{last},E2:E{last},F2:F{last},"
                 "G2:G{last},H2:H{last},LAMBDA(a,b,c,d,e,f,g,h,"
                 "SUMPRODUCT(UNICODE(MID(c,SEQUENCE(LEN(c)),1))*SEQUENCE(LEN(c)))+VALUE(b)*7+d*3"
                 "+ROUND(e*100)*11+ROUND(f*10)*13+g*17+IF(h=\"Y\",19,0)+IF(a=\"코스피\",23,29))))")


def checksum(r: list) -> int:
    market, code, name, close, chg, value, cap, upper, _ = r
    return (sum(ord(ch) * (i + 1) for i, ch in enumerate(name)) + int(code.lstrip("'")) * 7
            + close * 3 + round(chg * 100) * 11 + round(value * 10) * 13 + cap * 17
            + (19 if upper == "Y" else 0) + (23 if market == "코스피" else 29))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=200, help="시장별 거래대금 상위 몇 종목")
    ap.add_argument("--up", type=int, default=100, help="시장별 상승률 상위 몇 종목")
    ap.add_argument("--min-value", type=float, default=100, help="이 거래대금(억원) 이상만 남김")
    ap.add_argument("--min-up", type=float, default=10, help="또는 이 등락률(%%) 이상이면 남김")
    a = ap.parse_args()

    seen, rows, latest = set(), [], ""
    for market in ("KOSPI", "KOSDAQ"):
        for sort, n in (("priceTop", a.top), ("up", a.up)):
            for s in fetch(sort, market, n * 2):  # 거르고 남을 만큼 넉넉히
                if not keep(s) or s["itemCode"] in seen:
                    continue
                seen.add(s["itemCode"])
                rows.append(row(s, market))
                latest = max(latest, s.get("localTradedAt", ""))
    # 시트에 넣을 분량을 줄이려고 거래대금이 작고 덜 오른 종목은 뺀다
    rows = [r for r in rows if r[5] >= a.min_value or r[4] >= a.min_up]
    rows.sort(key=lambda r: -r[5])  # 거래대금 큰 순
    now = datetime.now(KST)
    if now.strftime("%H%M") < "1630" or latest[:10] != now.strftime("%Y-%m-%d"):
        print(f"[warn] 확정 전이거나 오늘 자료가 아닙니다 (지금 {now:%H:%M}, 자료 {latest[:16]})",
              file=sys.stderr)
    json.dump({"base_date": latest[:10], "as_of": latest[:16].replace("T", " "),
               "checksum": sum(checksum(r) for r in rows),
               "checksum_formula": CHECK_FORMULA.format(last=len(rows) + 1),
               "header": HEADER, "rows": rows},
              sys.stdout, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    main()
