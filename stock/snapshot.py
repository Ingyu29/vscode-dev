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
          "상한가", "거래정지", "기준시각"]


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
    return [
        "코스피" if market == "KOSPI" else "코스닥",
        "'" + s["itemCode"],
        s["stockName"],
        num(s["closePrice"]),
        num(s["fluctuationsRatio"]),
        round(num(s["accumulatedTradingValue"]) / 100, 1),  # 백만원 → 억원
        num(s["marketValue"]),                               # 억원
        "Y" if status == "UPPER_LIMIT" else "",
        "" if s.get("tradeStopType", {}).get("name") == "TRADING" else "Y",
        s.get("localTradedAt", "")[:16].replace("T", " "),
    ]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=200, help="시장별 거래대금 상위 몇 종목")
    ap.add_argument("--up", type=int, default=100, help="시장별 상승률 상위 몇 종목")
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
    rows.sort(key=lambda r: -r[5])  # 거래대금 큰 순
    now = datetime.now(KST)
    if now.strftime("%H%M") < "1630" or latest[:10] != now.strftime("%Y-%m-%d"):
        print(f"[warn] 확정 전이거나 오늘 자료가 아닙니다 (지금 {now:%H:%M}, 자료 {latest[:16]})",
              file=sys.stderr)
    json.dump({"base_date": latest[:10], "header": HEADER, "rows": rows},
              sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
