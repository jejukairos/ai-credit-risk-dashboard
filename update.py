# -*- coding: utf-8 -*-
"""데이터를 받아 docs/data.json 과 docs/status.json 을 만듭니다.

데이터 출처마다 따로 시도하고, 실패하면 data/ 폴더에 저장해 둔 지난 데이터를 그대로 쓰면서
status.json 에 오류를 기록합니다. 화면 상단에 그 오류가 표시됩니다.
"""
import html
import io
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

import config

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
DOCS = os.path.join(BASE, "docs")
KST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (ai-credit-risk-dashboard)"}


def now_kst():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M")


def load_env():
    path = os.path.join(BASE, ".env")
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


def get(url, tries=3, timeout=60, **kw):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, headers=UA, timeout=timeout, **kw)
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 ** (i + 1))
    raise last


# ---------- 1. 주가 (야후파이낸스) ----------
def fetch_prices():
    import yfinance as yf
    tickers = [t["ticker"] for t in config.TICKERS]
    df = yf.download(tickers, start=config.START_DATE, progress=False, auto_adjust=False, threads=False)["Close"]
    df = df.dropna(how="all")
    missing = [t for t in tickers if t not in df.columns or df[t].dropna().empty]
    if missing:
        raise RuntimeError("주가 없음: " + ", ".join(missing))
    df.index = pd.to_datetime(df.index).strftime("%Y-%m-%d")
    df.index.name = "date"
    df.round(4).to_csv(os.path.join(DATA, "prices.csv"))
    # 코스피(고객예탁금 비교용) · S&P500(공포탐욕지수 이후 수익률 계산용) · 다우(미국 지수 칸), 2020년부터.
    # 다우는 고점 대비 하락률 칸(사용자 요청 26.12.11)의 '자료 전체'용으로 Yahoo에 있는 처음(1992년)부터
    for sym, name, start in [("^KS11", "kospi", "2020-01-01"), ("^KQ11", "kosdaq", "2020-01-01"), ("^GSPC", "sp500", "2020-01-01"), ("^DJI", "dow", "1992-01-01")]:
        k = yf.download(sym, start=start, progress=False, auto_adjust=False)["Close"].squeeze().dropna()
        if not k.empty:
            k.index = pd.to_datetime(k.index).strftime("%Y-%m-%d")
            k.rename(name).rename_axis("date").round(2).to_csv(os.path.join(DATA, f"{name}.csv"))


# ---------- 2·3. 등급별 회사채 스프레드 (FRED) ----------
def fred_series(series_id, start=None):
    start = start or config.START_DATE
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        r = get("https://api.stlouisfed.org/fred/series/observations",
                params={"series_id": series_id, "api_key": key, "file_type": "json",
                        "observation_start": start})
        obs = r.json()["observations"]
        s = pd.Series({o["date"]: o["value"] for o in obs})
    else:
        r = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}",
                tries=1, timeout=60)
        d = pd.read_csv(io.StringIO(r.text))
        s = pd.Series(d.iloc[:, 1].values, index=d.iloc[:, 0].values)
    s = pd.to_numeric(s, errors="coerce").dropna() * 100  # % -> bp
    return s.round(1)


def fetch_spreads():
    out = {}
    errors = []
    for bucket, sid in config.SPREAD_SERIES.items():
        try:
            out[bucket] = fred_series(sid)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{bucket}({sid}): {e}")
            if not out and not os.environ.get("FRED_API_KEY"):
                break  # 키 없이 첫 시도부터 막히면 나머지도 막히므로 시간 낭비하지 않음
    path = os.path.join(DATA, "spreads.csv")
    if out:
        new = pd.DataFrame(out)
        if os.path.exists(path):
            old = pd.read_csv(path, index_col=0)
            new = new.combine_first(old)
        new.index.name = "date"
        new.sort_index().to_csv(path)
    if errors:
        hint = "" if os.environ.get("FRED_API_KEY") else " (FRED API 키가 없어 대체 경로 사용 중 — README의 FRED 키 안내 참고)"
        raise RuntimeError("; ".join(errors)[:400] + hint)


# ---------- GPU 임대가격 (Price of Compute) ----------
def fetch_gpu():
    path = os.path.join(DATA, "gpu_prices.csv")
    old = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame(columns=["date", "sku", "type", "usd"])
    rows = []
    for g in config.GPU_SKUS:
        j = get(f"https://priceofcompute.com/api/v1/history/{g['sku']}").json()
        for s in j.get("series", []):
            for p in s.get("points", []):
                rows.append({"date": p["day"], "sku": g["sku"], "type": s["pricing_type"],
                             "usd": p["usd_per_gpu_hr"]})
        time.sleep(1)
    new = pd.DataFrame(rows)
    allp = pd.concat([old, new]).drop_duplicates(["date", "sku", "type"], keep="last")
    allp.sort_values(["sku", "type", "date"]).to_csv(path, index=False)


# ---------- D램 현물가격 (TrendForce/DRAMeXchange 무료 공개분) ----------
DRAM_ITEMS = {  # 대표 품목만: 현물 시세표 품목명 -> 저장 이름
    "DDR5 16Gb (2Gx8) 4800/5600": "DDR5 16Gb",
    "DDR4 8Gb (1Gx8) 3200": "DDR4 8Gb",
}


def fetch_dram():
    errors = []
    # 1) 주간 기사(Memory Spot Price Update)에서 과거 주력칩(DDR4 8Gb) 가격 — 새 기사만 추가
    try:
        sys.path.insert(0, os.path.join(BASE, "tools"))
        import backfill_dram
        backfill_dram.main()
    except Exception as e:  # noqa: BLE001
        errors.append(f"주간 기사: {e}")
    # 2) 오늘 현물 시세표 (매일 쌓아서 일별 이력 만들기)
    try:
        html = get("https://www.trendforce.com/price/dram/dram_spot").text
        t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<script[\s\S]*?</script>", " ", html)))
        m = re.search(r"Last Update (\d{4}-\d\d-\d\d)", t)
        if not m:
            raise RuntimeError("시세표 날짜를 못 찾음 (사이트 구조 변경?)")
        day = m.group(1)
        rows = []
        for item, name in DRAM_ITEMS.items():
            mm = re.search(re.escape(item) + r" ([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+)", t)
            if mm:
                rows.append({"date": day, "item": name, "usd": float(mm.group(5))})
        if not rows:
            raise RuntimeError("현물 시세표에서 가격을 못 찾음 (사이트 구조 변경?)")
        # 계약(고정거래)가격 — 같은 페이지 아래 표, 반월(2주)마다 갱신. 대표 칩 DDR4 8Gb만
        cm = re.search(r"DRAM Contract Price.{0,200}?Last Update (\d{4}-\d\d-\d\d).{0,600}?DDR4 8Gb 1Gx8 ([\d.]+) ([\d.]+) ([\d.]+)", t)
        if cm:
            rows.append({"date": cm.group(1), "item": "DDR4 8Gb 계약", "usd": float(cm.group(4))})
        # DXI(D램 전체 지수) — DRAMeXchange 첫 화면
        try:
            h2 = get("https://www.dramexchange.com/").text
            t2 = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<script[\s\S]*?</script>", " ", h2)))
            dm = re.search(r"DXI ([A-Za-z]+)\.?\s?(\d{1,2}), [\d:]+ \(GMT\+8\) ([\d.,]+)", t2)
            if dm:
                mon = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(dm.group(1)[:3].lower()) + 1
                today = datetime.now(KST).date()
                yr = today.year if mon <= today.month else today.year - 1
                rows.append({"date": f"{yr}-{mon:02d}-{int(dm.group(2)):02d}", "item": "DXI",
                             "usd": float(dm.group(3).replace(",", ""))})
            else:
                errors.append("DXI 지수를 못 찾음")
        except Exception as e:  # noqa: BLE001
            errors.append(f"DXI: {e}")
        path = os.path.join(DATA, "dram_daily.csv")
        old = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame(columns=["date", "item", "usd"])
        allr = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates(["date", "item"], keep="last")
        allr.sort_values(["item", "date"]).to_csv(path, index=False)
    except Exception as e:  # noqa: BLE001
        errors.append(f"일별 시세표: {e}")
    if errors:
        raise RuntimeError("; ".join(errors)[:400])


# ---------- 미수금·반대매매·신용융자 (금융투자협회 FreeSIS) ----------
KOFIA_URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"


def kofia_query(obj, start, end):
    body = {"dmSearch": {"tmpV40": "1000000", "tmpV41": "1", "tmpV1": "D",
                         "tmpV45": start, "tmpV46": end, "OBJ_NM": obj}}
    r = requests.post(KOFIA_URL, json=body, headers=UA, timeout=120)
    r.raise_for_status()
    return pd.DataFrame(r.json()["ds1"])


def fetch_kofia():
    path = os.path.join(DATA, "kofia.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else None
    start = "20150101" if old is None or old.empty else \
        (pd.Timestamp(old["date"].max()) - pd.Timedelta(days=40)).strftime("%Y%m%d")
    end = datetime.now(KST).strftime("%Y%m%d")
    # 증시자금추이 (단위 백만원): 투자자예탁금, 위탁매매 미수금, 실제 반대매매금액, 미수금 대비 반대매매 비중(%)
    a = kofia_query("STATSCU0100000060BO", start, end)
    a = a.rename(columns={"TMPV1": "date", "TMPV2": "deposit", "TMPV5": "misu", "TMPV6": "forced", "TMPV7": "ratio"})
    a = a[["date", "deposit", "misu", "forced", "ratio"]]
    # 신용공여 잔고 추이 (단위 백만원): 신용거래융자 전체/코스피/코스닥
    b = kofia_query("STATSCU0100000070BO", start, end)
    b = b.rename(columns={"TMPV1": "date", "TMPV2": "credit", "TMPV3": "credit_kospi", "TMPV4": "credit_kosdaq"})
    b = b[["date", "credit", "credit_kospi", "credit_kosdaq"]]
    new = a.merge(b, on="date", how="outer")
    new["date"] = pd.to_datetime(new["date"], format="%Y%m%d").dt.strftime("%Y-%m-%d")
    if old is not None:
        new = pd.concat([old, new]).drop_duplicates("date", keep="last")
    if new.empty:
        raise RuntimeError("금투협 응답이 비어 있음")
    new.sort_values("date").to_csv(path, index=False)
    # 신용잔고 증가율(1년 전 대비) 장기 차트용: 2015년 전 코스피 신용거래융자(1998-07~, 그 전·일부 날은 0이라 뺌). 지난 자료라 한 번만 받음
    op = os.path.join(DATA, "kofia_credit_old.csv")
    if not os.path.exists(op):
        o = kofia_query("STATSCU0100000070BO", "19980101", "20141231").rename(columns={"TMPV1": "date", "TMPV3": "credit_kospi"})
        o["credit_kospi"] = pd.to_numeric(o["credit_kospi"])
        o = o[o["credit_kospi"] > 0]
        o["date"] = pd.to_datetime(o["date"], format="%Y%m%d").dt.strftime("%Y-%m-%d")
        o[["date", "credit_kospi"]].sort_values("date").to_csv(op, index=False)


def build_credit_growth():
    # 신용잔고 1년 전 대비 증가율(%) + 지수. 미국 = FINRA 월말 신용잔고(1997~) · S&P500 월말 종가, 한국 = 금투협 코스피 신용거래융자
    # (1998-07~, 1년 전 그날이 없으면 그 전 날) · 코스피. 한국은 2년보다 오래된 기간을 주 1점(금요일)으로 줄여 보냄.
    # 한국을 코스피만으로 한 이유: 사용자 제공 그림 [표2]의 2026년 고점(약 160%)과 맞는 건 코스피 신용(162.7%), 전체는 107%
    out = {}
    mp, sp = os.path.join(DATA, "margin_debt.csv"), os.path.join(DATA, "sp500_monthly.csv")
    if os.path.exists(mp) and os.path.exists(sp):
        m = pd.read_csv(mp).set_index("month")["debit"]
        m.index = pd.PeriodIndex(m.index, freq="M")
        yoy = ((m / m.reindex(m.index - 12).values - 1) * 100).dropna()
        s = pd.read_csv(sp).set_index("month")["sp500"]
        s = s[s.index >= str(yoy.index[0])]
        end = lambda p: pd.Period(p, freq="M").end_time.strftime("%Y-%m-%d")  # noqa: E731  월말 날짜로 찍음
        out["us"] = {"x": [end(p) for p in yoy.index], "yoy": [round(float(v), 1) for v in yoy],
                     "ix": [end(p) for p in s.index], "iy": [round(float(v), 2) for v in s]}
        fp = os.path.join(DATA, "margin_seen.csv")  # 새 달이 처음 들어온 날(fetch_margin이 기록)
        if os.path.exists(fp):
            ls = pd.read_csv(fp).iloc[-1]
            if ls["month"] == str(yoy.index[-1]):
                out["us"]["seen"] = ls["seen"]
    kp, op, lp = os.path.join(DATA, "kofia.csv"), os.path.join(DATA, "kofia_credit_old.csv"), os.path.join(DATA, "kospi_long.csv")
    if os.path.exists(kp) and os.path.exists(op) and os.path.exists(lp):
        c = pd.concat([pd.read_csv(op), pd.read_csv(kp)[["date", "credit_kospi"]]]).dropna().drop_duplicates("date", keep="last")
        c = c.assign(date=pd.to_datetime(c["date"])).set_index("date")["credit_kospi"].sort_index()
        c = c[c > 0]
        yoy = ((c / c.reindex(c.index - pd.DateOffset(years=1), method="ffill").values - 1) * 100)[c.index - pd.DateOffset(years=1) >= c.index[0]]
        k = pd.read_csv(lp, dtype={"date": str}).assign(date=lambda d: pd.to_datetime(d["date"])).set_index("date")["kospi"]
        k = k[k.index >= yoy.index[0]]
        cut = c.index[-1] - pd.DateOffset(years=2)
        thin = lambda v: pd.concat([v[v.index < cut].resample("W-FRI").last().dropna(), v[v.index >= cut]])  # noqa: E731
        yoy, k = thin(yoy), thin(k)
        out["kr"] = {"x": list(yoy.index.strftime("%Y-%m-%d")), "yoy": [round(float(v), 1) for v in yoy],
                     "ix": list(k.index.strftime("%Y-%m-%d")), "iy": [round(float(v), 2) for v in k]}
    return out or None


# ---------- CNN 공포·탐욕 지수 (CNN 사이트가 쓰는 공개 데이터 주소, 비공식) ----------
CNN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://edition.cnn.com",
    "Referer": "https://edition.cnn.com/",
    "sec-ch-ua": '"Chromium";v="130", "Google Chrome";v="130", "Not?A_Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
}


def fetch_fear_greed():
    path = os.path.join(DATA, "fear_greed.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else None
    # 처음엔 2021년부터 전체, 그 뒤엔 최근 1년치만 받아서 합침
    starts = ["/2021-01-01"] if old is None or old.empty else [""]
    j = None
    for s in starts + [""]:
        r = requests.get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata" + s,
                         headers=CNN_HEADERS, timeout=60)
        if r.status_code == 200:
            j = r.json()
            break
    if j is None:
        raise RuntimeError(f"CNN 응답 오류 {r.status_code}")
    rows = [{"date": datetime.fromtimestamp(p["x"] / 1000, timezone.utc).strftime("%Y-%m-%d"),
             "score": round(float(p["y"]), 1)} for p in j["fear_and_greed_historical"]["data"]]
    now = j["fear_and_greed"]
    ts = pd.Timestamp(now["timestamp"]).tz_convert("America/New_York").strftime("%Y-%m-%d")
    rows.append({"date": ts, "score": round(float(now["score"]), 1)})
    new = pd.DataFrame(rows)
    if old is not None:
        new = pd.concat([old, new])
    new.drop_duplicates("date", keep="last").sort_values("date").to_csv(path, index=False)
    # 역발상 판독기 풋/콜 = CNN의 '5일 평균 풋/콜 비율'(CBOE 전체 풋/콜의 5일 평균) 기록
    pc = j["put_call_options"]
    pp = os.path.join(DATA, "putcall_cnn.csv")
    prow = pd.DataFrame([{"date": datetime.fromtimestamp(p["x"] / 1000, timezone.utc).strftime("%Y-%m-%d"),
                          "ratio5": round(float(p["y"]), 3)} for p in pc["data"]])
    if os.path.exists(pp):
        prow = pd.concat([pd.read_csv(pp, dtype={"date": str}), prow])
    prow.drop_duplicates("date", keep="last").sort_values("date").to_csv(pp, index=False)
    with open(os.path.join(DATA, "fear_greed_now.json"), "w", encoding="utf-8") as f:
        json.dump({"score": round(float(now["score"]), 1), "rating": now["rating"], "timestamp": now["timestamp"],
                   "previous_close": now.get("previous_close"), "previous_1_week": now.get("previous_1_week"),
                   "previous_1_month": now.get("previous_1_month"), "previous_1_year": now.get("previous_1_year")}, f)


# ---------- Silicon Data 지수 (GPU 임대·LLM 토큰 가격, 공개 페이지에 실린 최근 30일치를 매일 저장) ----------
SILICON_SERIES = {  # 페이지 표기 -> 저장 이름
    "A100(SDA100RT)": "A100", "H100(SDH100RT)": "H100", "H200": "H200", "B200(SDB200RT)": "B200", "B300": "B300",
    "LLM Token(SDLLMTK)": "LLM Token", "Open LLM": "Open LLM", "Proprietary LLM": "Proprietary LLM",
}


def fetch_silicon():
    html = get("https://www.silicondata.com/products/silicon-index?gpu=h100").text.replace('\\"', '"')
    rows = []
    for m in re.finditer(r'"(?:title|name|label|ticker|symbol)":"([^"]{1,60})"[^\[]{0,400}?"points":\[(.*?)\]', html):
        name = SILICON_SERIES.get(m.group(1))
        if not name:
            continue
        for d, p in re.findall(r'"date":"(\d{4}-\d\d-\d\d)","price":([\d.]+)', m.group(2)):
            rows.append({"date": d, "series": name, "price": float(p)})
    got = {r["series"] for r in rows}
    if len(got) < 5:
        raise RuntimeError(f"Silicon Data 지수를 일부만 찾음({sorted(got)}) — 사이트 구조 변경?")
    path = os.path.join(DATA, "silicon.csv")
    old = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame(columns=["date", "series", "price"])
    allr = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates(["date", "series"], keep="last")
    allr.sort_values(["series", "date"]).to_csv(path, index=False)


# ---------- ADR(등락비율) — adrinfo.kr 차트 페이지에 실린 일별 값 (2019-10~) ----------
def fetch_adr():
    html = get("http://adrinfo.kr/chart").text
    rows = []
    for market in ("kospi", "kosdaq"):
        m = re.search(market + r"_adr\s*=\s*(\[.*?\])\s*;", html, re.S)  # 배열은 '[[..], [..], ];' 로 끝남
        if not m:
            raise RuntimeError(f"{market} ADR 데이터를 못 찾음 (사이트 구조 변경?)")
        for ms, v in re.findall(r"\[(\d{12,13}),\s*([\d.]+)\]", m.group(1)):  # 값 없는 날(null 등)은 건너뜀
            day = datetime.fromtimestamp(int(ms) / 1000, KST).strftime("%Y-%m-%d")
            rows.append({"date": day, "market": market, "adr": float(v)})
    path = os.path.join(DATA, "adr.csv")
    old = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame(columns=["date", "market", "adr"])
    allr = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates(["date", "market"], keep="last")
    allr.sort_values(["market", "date"]).to_csv(path, index=False)


# ---------- 네비우스 GPU 현물(스팟) 가격 — 공개 API, 인증 없음, 최근 30일 시간별 ----------
NEBIUS_API = "https://api.nebius.cloud/billing/v1alpha1/spot-price"


def _nebius_model(platform):
    m = re.search(r"gpu-([a-z]+\d+)", platform or "")
    return m.group(1).upper() if m else None


def fetch_nebius():
    start = (datetime.now(timezone.utc) - timedelta(days=29)).strftime("%Y-%m-%dT%H:00:00Z")
    j = get(NEBIUS_API + "/list-series", params={"filters.startTime": start, "aggregation.granularity": "GRANULARITY_HOUR_1",
                                                 "aggregation.method": "METHOD_AVG_PRICE", "pageSize": 100}, timeout=120).json()
    rows = []
    for s in j.get("items", []):
        model = _nebius_model(s["computeInstance"]["platform"])
        if model not in ("B300", "B200", "H200", "H100"):
            continue
        for p in s.get("points", []):
            rows.append({"time": p["timestamp"][:16], "model": model, "region": s["region"], "usd": float(p["value"])})
    if not rows:
        raise RuntimeError("네비우스 현물가격 응답이 비어 있음")
    path = os.path.join(DATA, "nebius_spot.csv")  # 시간별·지역별 기록을 계속 쌓음 (API는 30일만 줌)
    old = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame(columns=["time", "model", "region", "usd"])
    allr = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates(["time", "model", "region"], keep="last")
    allr.sort_values(["model", "region", "time"]).to_csv(path, index=False)


# ---------- 내부자(임원·이사) 매수·매도 (Yahoo Finance가 SEC Form 4 공시를 정리한 데이터) ----------
def _insider_tickers():
    return [t["ticker"] for t in config.TICKERS if "." not in t["ticker"]]  # 일본 등 해외 상장(9984.T)은 미국식 Form 4가 없음


def _insider_kind(text):
    s = (text or "").strip().lower()
    if s.startswith("sale"):
        return "sale"
    if s.startswith("purchase"):
        return "purchase"
    if s.startswith("stock award"):
        return "award"
    if s.startswith("stock gift"):
        return "gift"
    return "other"  # 설명 없음: 세금 납부용 처분·옵션 행사 등 (금액 미표기)


def fetch_insiders():
    import yfinance as yf
    path = os.path.join(DATA, "insider_trades.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else None
    frames, errors = [], []
    for t in _insider_tickers():
        try:
            d = yf.Ticker(t).insider_transactions
            if d is None or d.empty:
                errors.append(f"{t}: 데이터 없음")
                continue
            d = d.rename(columns={"Start Date": "date", "Insider": "insider", "Position": "position", "Shares": "shares",
                                  "Value": "value", "Text": "text", "Ownership": "ownership"})
            d["ticker"] = t
            d["date"] = pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
            d["kind"] = d["text"].map(_insider_kind)
            frames.append(d[["ticker", "date", "insider", "position", "shares", "value", "text", "ownership", "kind"]])
        except Exception as e:  # noqa: BLE001
            errors.append(f"{t}: {e}")
        time.sleep(1)
    if not frames:
        raise RuntimeError("내부자 거래 데이터를 못 받음: " + "; ".join(errors)[:300])
    new = pd.concat(frames + ([old] if old is not None else []))
    new["text"] = new["text"].fillna("")
    # Yahoo는 최근 약 150건만 주므로 매일 받아 쌓아서 기간을 늘림
    new = new.drop_duplicates(["ticker", "date", "insider", "text", "shares", "value"], keep="first")
    new.sort_values(["ticker", "date"], ascending=[True, False]).to_csv(path, index=False)
    if errors:
        raise RuntimeError("; ".join(errors)[:300])


# ---------- VIX 지수 (Yahoo Finance) · 하이일드 스프레드 (FRED) ----------
def fetch_vix():
    import yfinance as yf
    v = yf.download("^VIX", start="1990-01-01", progress=False, auto_adjust=False)["Close"].squeeze().dropna()  # 1990년~: 'VIX 30 이상 사례·40 터치 횟수'(사용자 그림 26.11.23)
    if v.empty:
        raise RuntimeError("VIX 데이터가 비어 있음")
    v.index = pd.to_datetime(v.index).strftime("%Y-%m-%d")
    v.rename("vix").rename_axis("date").round(2).to_csv(os.path.join(DATA, "vix.csv"))


def fetch_vkospi_krx(start=None):
    # VKOSPI 종가: 한국거래소 Open API '파생상품지수 시세정보'(호출 1번 = 그날 하루치, 2010-01-04~, 다음 날 아침에 나옴).
    # 평소엔 최근 7일을 다시 불러 거래소 공식 종가로 덮음. 과거 채우기는 한 번만 fetch_vkospi_krx("2010-01-04")
    # (인베스팅닷컴 당일 값은 26.11.11부터 403으로 막혀서 뺌. 아침 8시쯤 나오는 전날 값은 fg_update.py가 30분마다 확인해 바로 올림)
    key = os.environ.get("KRX_API_KEY")
    if not key:
        raise RuntimeError("KRX_API_KEY 없음 (.env)")
    path = os.path.join(DATA, "vkospi.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else pd.DataFrame(columns=["date", "vkospi"])
    have, recent = set(old["date"]), (pd.Timestamp(old["date"].max()) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
    days = [d for d in pd.bdate_range(start or recent, datetime.now(KST).date()).strftime("%Y-%m-%d") if d not in have or d >= recent]
    rows, ses = [], requests.Session()
    for d in days:
        r = ses.get(KRX_IDX_URL, params={"basDd": d.replace("-", "")}, headers={"AUTH_KEY": key}, timeout=30)
        r.raise_for_status()
        v = [x["CLSPRC_IDX"] for x in r.json().get("OutBlock_1", []) if x.get("IDX_NM") == "코스피 200 변동성지수"]
        if v and v[0]:
            rows.append({"date": d, "vkospi": float(v[0].replace(",", ""))})
    if rows:
        pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("date", keep="last").sort_values("date").to_csv(path, index=False)


KRX_STK_URL = "https://data-dbg.krx.co.kr/svc/apis/sto/stk_bydd_trd"
SEMI_CODES = {"005930", "005935", "000660"}  # 삼성전자·삼성전자우·SK하이닉스


def fetch_kr_semi_share():
    # 반도체 두 회사(삼성전자 보통주+우선주·SK하이닉스) 시가총액 ÷ 유가증권시장 전체 주식 시가총액. 한국거래소 Open API '유가증권 일별매매정보'
    # (호출 1번 = 그날 모든 종목, 2010~, 다음 날 아침에 나옴). 처음 한 번은 2010년부터 달마다 마지막 거래일, 그 뒤로는 날마다
    key = os.environ.get("KRX_API_KEY")
    if not key:
        raise RuntimeError("KRX_API_KEY 없음 (.env)")
    path = os.path.join(DATA, "kr_semi_share.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else pd.DataFrame(columns=["date", "semi_jo", "total_jo", "share"])
    ses, today = requests.Session(), datetime.now(KST).date()

    def one(d):
        r = ses.get(KRX_STK_URL, params={"basDd": d.strftime("%Y%m%d")}, headers={"AUTH_KEY": key}, timeout=30)
        r.raise_for_status()
        rows = r.json().get("OutBlock_1", [])
        if not rows:
            return None  # 쉬는 날이거나 아직 안 나옴
        tot = sum(int(x["MKTCAP"]) for x in rows)
        semi = sum(int(x["MKTCAP"]) for x in rows if x["ISU_CD"] in SEMI_CODES)
        return {"date": d.strftime("%Y-%m-%d"), "semi_jo": round(semi / 1e12, 1), "total_jo": round(tot / 1e12, 1), "share": round(semi / tot * 100, 2)}

    rows = []
    if old.empty:
        for m in pd.date_range("2010-01-01", today, freq="ME"):
            r = next((r for d in pd.bdate_range(end=m, periods=5)[::-1] if (r := one(d))), None)
            if r:
                rows.append(r)
    start = pd.Timestamp(old["date"].max() if len(old) else rows[-1]["date"]) + pd.Timedelta(days=1)
    rows += [r for d in pd.bdate_range(start, today) if (r := one(d))]
    if rows:
        pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("date", keep="last").sort_values("date").to_csv(path, index=False)


def build_kr_semi_share():
    p = os.path.join(DATA, "kr_semi_share.csv")
    if not os.path.exists(p):
        return None
    d = pd.read_csv(p, dtype={"date": str})
    return {"d": d["date"].tolist(), "v": d["share"].tolist(), "cap": d["total_jo"].tolist(), "semi": float(d["semi_jo"].iloc[-1]), "total": float(d["total_jo"].iloc[-1])}


SEIBRO_URL = "https://apis.data.go.kr/1160100/GetDrForeSecuSettInfoService_V2/getMarkForeSecuSettStat_V2"


def fetch_seibro_us():
    # 서학개미: 국내 투자자의 미국 주식 결제일별 매수·매도 금액(달러). 공공데이터포털 '금융위원회_국제거래외화증권예탁결제정보'(15043445,
    # 한국예탁결제원 세이브로와 같은 숫자: 26년 10월 합계 순매수 54.23억 달러 = 매일경제 26.11.02 기사 54.2억). 호출 1번 = 그날 나라·증권 종류별 한 줄씩.
    # 처음엔 2025년부터, 그 뒤엔 마지막 날 7일 전부터 다시 받음(늦게 올라오는 날 대비). 중간에 끊겨도 받은 날까지는 저장
    key = os.environ.get("DATA_GO_KR_KEY", "").strip()
    if not key:
        raise RuntimeError("DATA_GO_KR_KEY 가 .env 에 없음")
    path = os.path.join(DATA, "seibro_us_stock.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else pd.DataFrame(columns=["date", "buy", "sell"])
    start = pd.Timestamp(old["date"].max()) - pd.Timedelta(days=7) if len(old) else pd.Timestamp("2025-01-01")
    ses, rows = requests.Session(), []
    try:
        for d in pd.bdate_range(start, datetime.now(KST).date()):
            r = ses.get(SEIBRO_URL, timeout=60, params={"serviceKey": key, "pageNo": 1, "numOfRows": 100, "resultType": "json",
                                                        "frcrScrtDpsgStlDt": d.strftime("%Y%m%d")})
            r.raise_for_status()
            it = (r.json()["response"]["body"].get("items") or {}).get("item") or []
            us = [x for x in ([it] if isinstance(it, dict) else it) if x["scrsDcd"] == "21" and x["scrsMrktNtnlDcd"] == "US"]  # 21 = 주식
            if us:  # 쉬는 날·아직 안 나온 날은 빈 응답
                rows.append({"date": d.strftime("%Y-%m-%d"), "buy": round(float(us[0]["buynAmt"]), 2), "sell": round(float(us[0]["dpsgScrtSlngAmt"]), 2)})
    finally:
        if rows:
            pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("date", keep="last").sort_values("date").to_csv(path, index=False)


def build_seibro_us():
    # 달마다 순매수(매수 − 매도, 억 달러)
    p = os.path.join(DATA, "seibro_us_stock.csv")
    if not os.path.exists(p):
        return None
    d = pd.read_csv(p, dtype={"date": str})
    m = (d["buy"] - d["sell"]).groupby(d["date"].str[:7]).sum()
    return {"m": m.index.tolist(), "net": [round(v / 1e8, 2) for v in m], "last": d["date"].iloc[-1]}


def fetch_kospi_long():
    # 코스피 1990년~ 일별 종가 (네이버 금융 차트 데이터, 야후는 1996년 12월부터라 MDD 계산엔 부족).
    # 코스닥은 출범(1996-07)부터 (주변자금 섹션 '전체' 기간은 2019년~만 씀, 홀짝 효과 메모는 연도별 수익률 계산에 씀)
    for sym, start, min_rows in (("KOSPI", "19900101", 8000), ("KOSDAQ", "19960701", 7000)):
        r = requests.get("https://api.finance.naver.com/siseJson.naver", headers=BROWSER_UA, timeout=60,
                         params={"symbol": sym, "requestType": 1, "startTime": start,
                                 "endTime": datetime.now().strftime("%Y%m%d"), "timeframe": "day"})
        # 행 모양: ["19900104", 시가, 고가, 저가, 종가, ...]
        rows = re.findall(r'\["(\d{8})",\s*[\d.]+,\s*[\d.]+,\s*[\d.]+,\s*([\d.]+)', r.text)
        if len(rows) < min_rows or rows[0][0] > start[:6] + "10":
            raise RuntimeError(f"네이버 {sym} 장기 데이터가 이상함 ({len(rows)}행)")
        pd.DataFrame([{"date": f"{d[:4]}-{d[4:6]}-{d[6:]}", sym.lower(): float(v)} for d, v in rows]) \
            .to_csv(os.path.join(DATA, f"{sym.lower()}_long.csv"), index=False)


TV_URL = "https://finance.daum.net/api/market_index/days"


def fetch_trading_value():
    # 코스피·코스닥 일별 거래대금(백만원) — 다음 금융 지수 일별 시세. 처음엔 2015년부터 받고(26.11.30 사용자 요청: SK증권 '코스닥 일 거래대금 추이'처럼), 이후엔 최근 100일만 받아 합침
    path = os.path.join(DATA, "trading_value.csv")
    old = pd.read_csv(path, dtype={"date": str}).set_index("date") if os.path.exists(path) else None
    h = {**BROWSER_UA, "Referer": "https://finance.daum.net/domestic/kospi"}
    if old is not None and ("kospi_idx" not in old.columns or old.index.min() > "2015-01-31"):
        old = None  # 지수 열이 없거나 2020년부터만 있던 옛 파일이면 처음부터 다시 받음
    cols = {}
    for mk in ("KOSPI", "KOSDAQ"):
        got, idx = {}, {}
        for page in range(1, 2 if old is not None else 36):
            rows = requests.get(TV_URL, headers=h, timeout=30,
                                params={"page": page, "perPage": 100, "market": mk, "pagination": "true"}).json()["data"]
            got.update({r["date"][:10]: float(r["accTradePrice"]) for r in rows})
            idx.update({r["date"][:10]: float(r["tradePrice"]) for r in rows})
            if not rows or rows[-1]["date"] < "2015-01-01":
                break
        if len(got) < 20:
            raise RuntimeError(f"{mk} 거래대금을 못 읽음")
        cols[mk.lower()] = pd.Series(got)
        cols[mk.lower() + "_idx"] = pd.Series(idx)
    new = pd.DataFrame(cols).rename_axis("date")
    new = new[new.index >= "2015-01-01"]
    if old is not None:
        new = new.combine_first(old)
    new.sort_index().to_csv(path)


def fetch_wti():
    import yfinance as yf
    v = yf.download("CL=F", start="2000-01-01", progress=False, auto_adjust=False)["Close"].squeeze().dropna()  # Yahoo는 2000-08-23부터
    if v.empty:
        raise RuntimeError("WTI 데이터가 비어 있음")
    v.index = pd.to_datetime(v.index).strftime("%Y-%m-%d")
    v.rename("wti").rename_axis("date").round(2).to_csv(os.path.join(DATA, "wti.csv"))


def fetch_usmkt():
    # 미국채 10년물 금리(%, ^TNX)·달러인덱스(DX-Y.NYB)·원/달러 환율(KRW=X)·나스닥 종합(^IXIC, 26.12.10 사용자 요청으로 나스닥100 ^NDX 대신)·나스닥100(^NDX, 트럼프 1기 데자뷰 카드용 26.12.13)·필라델피아 반도체 지수(^SOX)·러셀2000(^RUT)·금 선물(GC=F)·비트코인(BTC-USD). S&P500은 fetch_prices가 sp500.csv로 받음
    import yfinance as yf
    for sym, name, start in [("^TNX", "us10y", "1962-01-01"), ("DX-Y.NYB", "dxy", "2020-01-01"), ("KRW=X", "usdkrw", "2020-01-01"),
                             ("^SOX", "sox", "1994-01-01"), ("^IXIC", "nasdaq", "1985-01-01"), ("^NDX", "ndx", "1985-01-01"),
                             ("^RUT", "rut", "1987-01-01"), ("GC=F", "gold", "2000-01-01"), ("BTC-USD", "btc", "2014-01-01"),
                             ("KRE", "kre", "2020-01-01")]:  # KRE = 미국 지역은행 ETF(하락장 패턴 메모 '지역은행이 휘청' 신호, 26.12.11)
        v = yf.download(sym, start=start, progress=False, auto_adjust=False)["Close"].squeeze().dropna()
        if v.empty:
            raise RuntimeError(f"{sym} 데이터가 비어 있음")
        v.index = pd.to_datetime(v.index).strftime("%Y-%m-%d")
        v.rename(name).rename_axis("date").round(3).to_csv(os.path.join(DATA, f"{name}.csv"))
    # JP모건 일별 종가·저가 — 하락장 패턴 메모 ② '은행 대장주 상승 추세선'(build_bear, 26.12.16)
    j = yf.download("JPM", start="2025-01-01", progress=False, auto_adjust=False)
    j = pd.DataFrame({"close": j["Close"].squeeze(), "low": j["Low"].squeeze()}).dropna()
    if j.empty:
        raise RuntimeError("JPM 데이터가 비어 있음")
    j.index = pd.to_datetime(j.index).strftime("%Y-%m-%d")
    j.rename_axis("date").round(3).to_csv(os.path.join(DATA, "jpm.csv"))
    # SPY 하루 거래량(주) — 광기·외면 곡선 '곡소리 → 무관심' 판정의 미국 관심도(build_mute, 26.12.11)
    v = yf.download("SPY", start="2015-01-01", progress=False, auto_adjust=False)["Volume"].squeeze().dropna()
    if v.empty:
        raise RuntimeError("SPY 거래량이 비어 있음")
    v.index = pd.to_datetime(v.index).strftime("%Y-%m-%d")
    v.astype("int64").rename("spy_vol").rename_axis("date").to_csv(os.path.join(DATA, "spy_vol.csv"))
    # S&P500 월말 종가 1997년~ (미국 신용잔고 증가율 차트용, 이번 달은 지금까지 마지막 종가)
    m = yf.download("^GSPC", start="1997-01-01", interval="1mo", progress=False, auto_adjust=False)["Close"].squeeze().dropna()
    m.index = pd.to_datetime(m.index).strftime("%Y-%m")
    m.rename("sp500").rename_axis("month").round(2).to_csv(os.path.join(DATA, "sp500_monthly.csv"))


# ISM 제조업지수: ISM이 매달 첫 영업일 PR Newswire에 올리는 보도자료의 'MANUFACTURING AT A GLANCE' 표(ISM 사이트는 자동 접속을 막음).
# 달마다 그달 보도자료의 첫 발표값(다음 해 1월 계절조정 수정은 반영 안 함). 처음엔 목록 끝(2012년쯤)까지, 이후엔 첫 쪽(최근 100건)만
ISM_COLS = [("pmi", r"PMI"), ("new_orders", r"New Orders"), ("production", r"Production"), ("employment", r"Employment"),
            ("supplier_deliveries", r"Supplier Deliveries"), ("inventories", r"(?<!Customers' )Inventories"), ("customers_inventories", r"Customers' Inventories"),
            ("prices", r"Prices"), ("backlog", r"Backlog ?of Orders"), ("export_orders", r"(?:New Export Orders|Exports)"), ("imports", r"Imports")]  # 2016년 봄까지는 'Exports'
ISM_LIST = "https://www.prnewswire.com/news/institute-for-supply-management/?page={}&pagesize=100"


def parse_ism(html_text):
    t = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>|<style.*?</style>", " ", html_text, flags=re.S)))
    t = re.sub(r"\s+", " ", t.replace("®", "").replace("™", "").replace("’", "'"))
    m = re.search(r"MANUFACTURING AT A GLANCE ([A-Za-z]+) ((?:\d ?){3}\d)", t, re.I)  # 태그 때문에 '202 2', 'O rders'처럼 끊긴 글자가 있음
    if not m:
        return None
    seg = re.sub(r"(?<=[A-Za-z]) (?=[a-z])", "", t[m.end():m.end() + 1500])
    o = {"month": pd.to_datetime(f"{m.group(1)} {m.group(2).replace(' ', '')}").strftime("%Y-%m")}
    for k, pat in ISM_COLS:
        v = re.search(pat + r" ([\d.]+) ([\d.]+)", seg)
        o[k] = float(v.group(1)) if v else None
    d = re.search(r"PMI [\d.]+ ([\d.]+) [+-]?[\d.]+ ([A-Za-z]+) ((?:From )?[A-Za-z]+) (\d+)", seg)  # 전달 값 · 방향 · 속도 · 몇 달째
    if d:
        o.update(pmi_prev=float(d.group(1)), pmi_dir=d.group(2), pmi_rate=d.group(3), pmi_trend=int(d.group(4)))
    return o if o["pmi"] else None


def fetch_ism():
    path = os.path.join(DATA, "ism_mfg.csv")
    old = pd.read_csv(path, dtype={"month": str}) if os.path.exists(path) else None
    done = set() if old is None else set(old["source_url"])
    links = []
    for page in range(1, 2 if old is not None else 20):
        hs = list(dict.fromkeys(re.findall(r'href="(/news-releases/[^"]+\.html)"', get(ISM_LIST.format(page), tries=1, timeout=40).text)))
        if not hs:
            break
        links += [h for h in hs if re.search(r"(?<!non-)manufacturing-(?:ism-report-on-business|pmi-report)", h)]
    rows = []
    for h in links:
        url = "https://www.prnewswire.com" + h
        if url in done:
            continue
        o = parse_ism(get(url, tries=1, timeout=40).content.decode("utf-8", "replace"))
        if o:
            rows.append({**o, "source_url": url})
        else:
            print("   ISM 표를 못 읽음:", url)
        time.sleep(0.5)
    if not rows and old is not None:
        return
    df = pd.concat([old, pd.DataFrame(rows)]) if old is not None else pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError("ISM 보도자료를 하나도 못 읽음")
    df.sort_values("month").drop_duplicates("month", keep="first").to_csv(path, index=False)


LEI_URL = "https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/10/901Y067/M/{a}/{b}/{item}"
LEI_ITEMS = (("I16E", "lead"), ("I16D", "coin"))  # 선행지수 순환변동치 · 동행지수 순환변동치(통계청 경기종합지수, 2020=100)


def fetch_lei():
    # 경기선행·동행지수 순환변동치(통계청 → 한국은행 ECOS 901Y067, 월간 — 매달 말에 전달 숫자). 26.12.16 사용자 요청(보유관심종목 세션 전달)
    # shortcut: ECOS 키가 없어 공개 'sample' 키(한 번에 10건)로 10달씩 나눠 받음 — .env 에 ECOS_API_KEY 를 넣으면 그 키로 받음
    key = os.environ.get("ECOS_API_KEY", "").strip() or "sample"
    path = os.path.join(DATA, "lei.csv")
    old = pd.read_csv(path, dtype={"month": str}) if os.path.exists(path) else None
    end = pd.Period(now_kst()[:7], "M")
    a = pd.Period("2000-01", "M") if old is None else end - 24  # 순환변동치는 새 달이 나오면 지난 값도 조금씩 고쳐져서 최근 2년은 매번 다시 받음
    rows = {}
    while a <= end:
        b = min(a + 9, end)
        for code, col in LEI_ITEMS:
            j = get(LEI_URL.format(key=key, a=a.strftime("%Y%m"), b=b.strftime("%Y%m"), item=code), timeout=30).json()
            for r in j.get("StatisticSearch", {}).get("row", []):
                rows.setdefault(f"{r['TIME'][:4]}-{r['TIME'][4:]}", {})[col] = float(r["DATA_VALUE"])
        a = b + 1
    new = pd.DataFrame([{"month": m, **v} for m, v in rows.items()])
    if new.empty or new[["lead", "coin"]].isna().any().any():
        raise RuntimeError(f"ECOS 경기종합지수가 비었거나 한쪽만 옴 ({len(new)}달)")
    df = pd.concat([old, new]) if old is not None else new
    df.drop_duplicates("month", keep="last").sort_values("month")[["month", "lead", "coin"]].to_csv(path, index=False)


# ---------- 미국 탭 위쪽: 오늘의 미국 증시 · 올해 주가 흐름 · ETF 고점 대비 하락률 · 원유/금/비트코인 · 국채 금리 ----------
def _yahoo_chart(sym, interval, rng):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}", params={"interval": interval, "range": rng},
                     headers=BROWSER_UA, timeout=20)
    r.raise_for_status()
    return r.json()["chart"]["result"][0]


US_TODAY = [("^GSPC", "sp500"), ("CL=F", "oil"), ("GC=F", "gold"), ("BTC-USD", "btc"),
            ("NQ=F", "nq"), ("ES=F", "es"), ("YM=F", "ym")]  # 지수선물 3개 = 지수 온도용


def fetch_us_today():
    # Yahoo Finance: S&P500은 그날 5분 단위에서 날짜·장중/마감(종목 수 판정용), 원유·금·비트코인·지수선물은 마지막 값.
    # 전일 = 하루 전 일봉 종가. 그날 것만 보여 주므로 받을 때마다 덮어씀 (26.12.03 사용자 요청으로 지수 4개 장중 차트는 뺌)
    out = {}
    for sym, k in US_TODAY:
        d = _yahoo_chart(sym, "1d", "5d")
        m, cl = d["meta"], [c for c in d["indicators"]["quote"][0]["close"] if c is not None]
        close, prev = float(m["regularMarketPrice"]), float(cl[-2])
        o = {"close": round(close, 2), "prev": round(prev, 2), "chg": round(close - prev, 2), "pct": round((close / prev - 1) * 100, 2),
             "kst": datetime.fromtimestamp(m["regularMarketTime"], KST).strftime("%m/%d %H:%M"),
             "day": datetime.fromtimestamp(d["timestamp"][-1] + m["gmtoffset"], timezone.utc).strftime("%Y-%m-%d")}  # 마지막 일봉 날짜(거래소 시간)
        if k == "sp500":
            i = _yahoo_chart(sym, "5m", "1d")
            off, reg = i["meta"]["gmtoffset"], i["meta"]["currentTradingPeriod"]["regular"]
            ts = [t for t, c in zip(i["timestamp"], i["indicators"]["quote"][0]["close"]) if c is not None]
            et = datetime.fromtimestamp(ts[-1] + off, timezone.utc)  # 거래소(미국 동부) 시각
            o.update(date=et.strftime("%Y-%m-%d"), time=et.strftime("%H:%M"), status="OPEN" if reg["start"] <= time.time() < reg["end"] else "CLOSE")
        out[k] = o
    with open(os.path.join(DATA, "us_today.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


FINVIZ_STATS = {"Advancing / Declining": ("adv", "dec"), "New High / New Low": ("high", "low"),
                "Above SMA50 / Below SMA50": ("above50", "below50"), "Above SMA200 / Below SMA200": ("above200", "below200")}


def fetch_us_breadth():
    # Finviz 첫 화면(finviz.com)의 미국 전체 종목(NYSE·Nasdaq·AMEX) 상승/하락, 52주 신고가/신저가, 50일·200일선 위/아래 종목 수와 %.
    # 그날 값만 보여 주므로 장 마감 뒤에만 날마다 쌓음. 날짜 = Yahoo S&P500 마지막 거래일(미국 날짜).
    # 같은 날은 처음 받은 값(16시 = 미국 새벽)을 지킴 — 20시(미국 장 시작 전)엔 프리마켓 값이 섞일 수 있어서
    m = _yahoo_chart("^GSPC", "5m", "1d")
    reg = m["meta"]["currentTradingPeriod"]["regular"]
    if reg["start"] <= time.time() < reg["end"] + 1800:
        return
    row = {"date": datetime.fromtimestamp(m["timestamp"][-1] + m["meta"]["gmtoffset"], timezone.utc).strftime("%Y-%m-%d")}
    t = requests.get("https://finviz.com/", headers=BROWSER_UA, timeout=30).text
    for name, lp, ln, rn, rp in re.findall(r'Total &lt;b&gt;(.*?)&lt;/b&gt; issues.*?translate="no">([\d.]+)% \((\d+)\)<.*?translate="no">\((\d+)\) ([\d.]+)%<', t, re.S):
        if name in FINVIZ_STATS:
            a, b = FINVIZ_STATS[name]
            row.update({a: int(ln), a + "_pct": float(lp), b: int(rn), b + "_pct": float(rp)})
    if len(row) != 17:
        raise RuntimeError(f"Finviz 종목 수를 못 읽음 ({(len(row) - 1) // 4}/4개)")
    path = os.path.join(DATA, "us_breadth.csv")
    df = pd.DataFrame([row])
    if os.path.exists(path):
        df = pd.concat([pd.read_csv(path, dtype={"date": str}), df]).drop_duplicates("date", keep="first")
    df.sort_values("date").to_csv(path, index=False)


US_YIELDS = {"3 Mo": "m3", "1 Yr": "y1", "2 Yr": "y2", "5 Yr": "y5", "10 Yr": "y10", "30 Yr": "y30"}


def fetch_us_yields():
    # 미국 국채 만기별 금리(미 재무부 Daily Treasury Par Yield Curve, 매일 장 마감 기준). 처음엔 1990년(재무부 자료 시작)부터, 그 뒤엔 올해(1월엔 작년도)만 받아 합침
    path, now = os.path.join(DATA, "us_yields.csv"), datetime.now(KST)
    full = not os.path.exists(path) or pd.read_csv(path, dtype={"date": str})["date"].min() > "1990-12-31"
    years = range(1990, now.year + 1) if full else sorted({now.year, now.year if now.month > 1 else now.year - 1})
    frames = []
    for yr in years:
        r = get(f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{yr}/all",
                params={"type": "daily_treasury_yield_curve", "field_tdr_date_value": yr, "page": "", "_format": "csv"})
        d = pd.read_csv(io.StringIO(r.text))
        d["date"] = pd.to_datetime(d["Date"], format="%m/%d/%Y").dt.strftime("%Y-%m-%d")
        frames.append(d.reindex(columns=["date", *US_YIELDS]).rename(columns=US_YIELDS))  # 30년물은 2002~2006년 발행 중단(빈칸)
    df = pd.concat(frames)
    if os.path.exists(path):
        df = pd.concat([pd.read_csv(path, dtype={"date": str}), df]).drop_duplicates("date", keep="last")
    df.sort_values("date").to_csv(path, index=False)


US_ETFS = ["SPY", "QQQ", "SOXX", "DIA", "MAGS", "DRAM", "AIPO", "LYTE", "NCLD",
           # 빅테크·반도체주(사용자 요청 26.12.24, 고점 대비 하락률 칸) — 이름은 ETF지만 주식도 같은 방식
           "ANT", "AAPL", "AMZN", "META", "SPCX", "MSFT", "GOOGL", "TSLA", "NVDA", "AVGO", "AMD", "TSM", "ASML", "MU", "INTC", "SNDK"]


def fetch_us_etfs():
    # 미국 ETF 일별 종가·장중 최고가(Yahoo, 1999년 또는 상장 뒤부터): QQQ·SOXX 섹션(전체 기간), 고점 대비 하락률(2020년~만)에 씀
    import yfinance as yf
    d = yf.download(US_ETFS, start="1999-01-01", progress=False, auto_adjust=False, threads=False, actions=True)
    miss = [t for t in US_ETFS if d["Close"][t].dropna().empty]
    if miss:
        raise RuntimeError("ETF 주가 없음: " + ", ".join(miss))
    df = pd.concat([d["Close"][US_ETFS], d["High"][US_ETFS].add_suffix("_high")], axis=1).round(2)
    # Yahoo가 분할 직전 며칠을 분할 전 가격 그대로 줄 때가 있음(26.11.05 SOXX 3:1 → 11/02~04만 3배) → 분할 직전 10일 안에서
    # 하루 만에 분할 비율만큼 뛴 날부터 분할 전날까지만 비율로 나눔. Yahoo가 고치면 뛴 날이 없어져 저절로 안 함
    for t in US_ETFS:
        for s, r in d["Stock Splits"][t][lambda x: x > 0].items():
            pre = df[t][df.index < s].dropna().tail(10)
            j = pre / pre.shift(1)
            jump = j[(j > r * 0.85) & (j < r * 1.15)]
            if len(jump):
                bad = (df.index >= jump.index[-1]) & (df.index < s)
                df.loc[bad, [t, t + "_high"]] = (df.loc[bad, [t, t + "_high"]] / r).round(2)
    df.index = pd.to_datetime(df.index).strftime("%Y-%m-%d")
    df.rename_axis("date").to_csv(os.path.join(DATA, "us_etfs.csv"))


FUTS = ["NQ=F", "ES=F"]


def fetch_futures():
    # 나스닥100·S&P500 지수선물 일봉(Yahoo NQ=F·ES=F, 근월물을 이어 붙인 값): 이동평균선·RSI 차트(사용자 그림 26.11.06)
    import yfinance as yf
    d = yf.download(FUTS, start="2019-01-01", progress=False, auto_adjust=False, threads=False)
    miss = [t for t in FUTS if d["Close"][t].dropna().empty]
    if miss:
        raise RuntimeError("지수선물 일봉 없음: " + ", ".join(miss))
    df = pd.DataFrame({f"{t}_{k}": d[c][t] for t in FUTS for k, c in (("o", "Open"), ("h", "High"), ("l", "Low"), ("c", "Close"), ("v", "Volume"))})
    df.index = pd.to_datetime(df.index).strftime("%Y-%m-%d")
    df.dropna(how="all").round(2).rename_axis("date").to_csv(os.path.join(DATA, "futures_daily.csv"))


def wilder_rsi(s, n):
    # 와일더 방식 RSI: 오른 폭·내린 폭의 지수평균 비율
    ch = s.diff()
    up = ch.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-ch.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / dn)


def build_futures():
    # 선물 일봉 + RSI(14, 와일더). 이동평균선은 화면에서 계산(2019년부터 보내서 2020년부터 240일선까지 그려짐)
    p = os.path.join(DATA, "futures_daily.csv")
    if not os.path.exists(p):
        return None
    f = pd.read_csv(p, dtype={"date": str}).set_index("date").sort_index()
    nz = lambda v, d=2: None if pd.isna(v) else round(float(v), d)
    out = {}
    for t in FUTS:
        g = f[[f"{t}_{k}" for k in "ohlcv"]].dropna(subset=[f"{t}_c"])
        rsi = wilder_rsi(g[f"{t}_c"], config.RSI_DAYS)
        out[t[:2].lower()] = {"x": list(g.index), **{k: [nz(v) for v in g[f"{t}_{k}"]] for k in "ohlc"},
                              "v": [0 if pd.isna(v) else int(v) for v in g[f"{t}_v"]], "rsi": [nz(v) for v in rsi]}
    return out


def build_us_today():
    # 올해 수익률 = 마지막 종가 ÷ 작년 마지막 종가 − 1 (올해 상장이면 상장 첫날 종가)
    # 고점 대비 하락률 = 마지막 종가 ÷ 2020년(또는 상장) 이후 장중 최고가 − 1
    out = {}
    tp = os.path.join(DATA, "us_today.json")
    if os.path.exists(tp):
        out.update(json.load(open(tp, encoding="utf-8")))
    for name, key, n in [("us_breadth.csv", "breadth", 260), ("us_yields.csv", "yields", None)]:
        p = os.path.join(DATA, name)
        if os.path.exists(p):
            d = pd.read_csv(p, dtype={"date": str}).sort_values("date")
            d = d.tail(n) if n else d
            out[key] = {c: [None if pd.isna(v) else v for v in d[c].tolist()] for c in d.columns}
    ep = os.path.join(DATA, "us_etfs.csv")
    if os.path.exists(ep):
        e = pd.read_csv(ep, dtype={"date": str}).set_index("date").sort_index()
        e = e[e.index >= "2020-01-01"]
        yr, etf = e.index[-1][:4], {"date": e.index[-1]}
        for t in US_ETFS:
            c, hi = e[t].dropna(), e[t + "_high"].dropna()
            before = c[c.index < yr]
            base = float(before.iloc[-1]) if len(before) else float(c.iloc[0])
            etf[t] = {"last": float(c.iloc[-1]), "ytd": round((c.iloc[-1] / base - 1) * 100, 1), "new": not len(before),
                      "high": float(hi.max()), "high_date": hi.idxmax(), "dd": round((c.iloc[-1] / hi.max() - 1) * 100, 1)}
        sp = os.path.join(DATA, "sox.csv")
        if os.path.exists(sp):  # 필라델피아 반도체지수(^SOX): SOXX ETF 대신 막대에 씀(사용자 요청 26.12.10). 종가만 있어 고점 = 2020년 이후 최고 종가
            c = pd.read_csv(sp, dtype={"date": str}).set_index("date").sort_index()["sox"].dropna()
            c = c[c.index >= "2020-01-01"]
            base = float(c[c.index < yr].iloc[-1])
            etf["SOX"] = {"last": float(c.iloc[-1]), "ytd": round((c.iloc[-1] / base - 1) * 100, 1), "new": False,
                          "high": float(c.max()), "high_date": c.idxmax(), "dd": round((c.iloc[-1] / c.max() - 1) * 100, 1)}
        out["etf"] = etf
    return out or None


def fetch_kr_breadth(back=70):
    # 시장 온도계의 '폭' 지표: 코스피·코스닥 보통주(우선주·ETF·스팩 제외, 네이버 시총 목록) 중
    # 20일선(종가 20일 평균) 아래 종목 비율, 60일 신고가 − 신저가 종목 수(그날 고가 ≥ 60일 최고 고가 / 저가 ≤ 60일 최저 저가).
    # + ADR 섹션 50일 신고가·신저가 종목 수(그날 고가 > 직전 50거래일 최고 고가 / 저가 < 직전 50거래일 최저 저가 — 거래정지 종목이 안 잡히게 '보다 큼')
    # + 200일선 위 종목 비율(종가 > 종가 200일 평균, 사용자 요청 26.11.06) → kr_above200.csv. 과거(2015년~)는 26.11.06 한 번 같은 식으로 채움(네이버가 종목마다 최근 3,000거래일까지만 줌)
    # 네이버 일별 시세를 종목마다 1번(최근 back+200거래일, 약 2,600번 · 10~20초) 받아 최근 back거래일치를 다시 계산해 합침. 과거 채우기는 한 번만 fetch_kr_breadth(260)
    # shortcut: 지금 상장된 종목으로 과거도 계산(그사이 상장폐지된 종목 빠짐), 과거를 길게 볼 땐 날마다 쌓인 값을 씀
    import itertools
    from concurrent.futures import ThreadPoolExecutor
    now = datetime.now(KST)
    s = requests.Session()
    s.headers.update(BROWSER_UA)

    def one(code):
        for _ in range(3):
            try:
                r = s.get(f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count={back + 200}&requestType=0", timeout=20)
                return [x.split("|") for x in re.findall(r'data="([^"]+)"', r.text)]
            except Exception:  # noqa: BLE001
                time.sleep(1)
        return []
    out, out200 = [], []
    for mk in ("KOSPI", "KOSDAQ"):
        codes = []
        for page in range(1, 60):
            st = s.get(f"https://m.stock.naver.com/api/stocks/marketValue/{mk}?page={page}&pageSize=60", timeout=30).json().get("stocks", [])
            if not st:
                break
            codes += [x["itemCode"] for x in st if x.get("stockEndType") == "stock" and x["itemCode"].endswith("0")
                      and not re.search(r"우[A-Z]?$|우\(|스팩", x.get("stockName", ""))]
        with ThreadPoolExecutor(6) as ex:
            rows = [r for r in ex.map(one, codes) if r]
        if len(rows) < len(codes) * 0.9:
            raise RuntimeError(f"{mk} 일별 시세를 너무 적게 받음 ({len(rows)}/{len(codes)})")
        days = sorted({r[0] for rs in rows for r in rs})[-back:]
        if now.strftime("%H%M") < "1540":  # 장 마감 전엔 오늘 값이 아직 움직이는 중
            days = [d for d in days if d < now.strftime("%Y%m%d")]
        acc = {d: [0] * 10 for d in days}  # 20일 대상, 20일선 아래, 60일 대상, 신고가, 신저가, 50일 대상, 50일 신고가, 50일 신저가, 200일 대상, 200일선 위
        for rs in rows:
            pos = {r[0]: i for i, r in enumerate(rs)}
            cl, hi, lo = [float(r[4]) for r in rs], [float(r[2]) for r in rs], [float(r[3]) for r in rs]
            cs = list(itertools.accumulate(cl, initial=0))  # 누적합 → 200일 평균을 한 번에
            for d in days:
                i = pos.get(d)
                if i is None or i < 19:
                    continue
                a = acc[d]
                a[0] += 1
                a[1] += cl[i] < sum(cl[i - 19:i + 1]) / 20
                if i >= 59:
                    a[2] += 1
                    a[3] += hi[i] >= max(hi[i - 59:i + 1])
                    a[4] += lo[i] <= min(lo[i - 59:i + 1])
                if i >= 50:
                    a[5] += 1
                    a[6] += hi[i] > max(hi[i - 50:i])
                    a[7] += lo[i] < min(lo[i - 50:i])
                if i >= 199:
                    a[8] += 1
                    a[9] += cl[i] > (cs[i + 1] - cs[i - 199]) / 200
        out += [{"date": f"{d[:4]}-{d[4:6]}-{d[6:]}", "market": mk.lower(), "n20": a[0], "below20": a[1], "n60": a[2], "highs": a[3], "lows": a[4],
                 "n50": a[5], "highs50": a[6], "lows50": a[7]}
                for d, a in acc.items() if a[0]]
        out200 += [{"date": f"{d[:4]}-{d[4:6]}-{d[6:]}", "market": mk.lower(), "n200": a[8], "above200": a[9]} for d, a in acc.items() if a[8]]
    for name, rows_ in (("kr_breadth.csv", out), ("kr_above200.csv", out200)):
        path = os.path.join(DATA, name)
        df = pd.DataFrame(rows_)
        if os.path.exists(path):
            old = pd.read_csv(path, dtype={"date": str})
            df = pd.concat([old, df]).drop_duplicates(["date", "market"], keep="last")
        df.sort_values(["date", "market"]).to_csv(path, index=False)


def fetch_kr_flows():
    # 시장 온도계 '수급': 네이버 증권이 보여 주는 그날 코스피·코스닥 외국인·기관·개인 순매수(억원, 마감 직후엔 잠정치).
    # 그날 값만 주므로 날마다 쌓고, 같은 날은 나중에 받은 값(20시)으로 덮음. 장 마감 전엔 움직이는 중이라 저장 안 함
    now = datetime.now(KST)
    rows = []
    for mk in ("KOSPI", "KOSDAQ"):
        j = requests.get(f"https://m.stock.naver.com/api/index/{mk}/trend", headers=BROWSER_UA, timeout=20).json()
        d, num = j["bizdate"], (lambda k: int(j[k].replace(",", "")))
        if d == now.strftime("%Y%m%d") and now.strftime("%H%M") < "1540":
            return
        rows.append({"date": f"{d[:4]}-{d[4:6]}-{d[6:]}", "market": mk.lower(),
                     "foreign": num("foreignValue"), "inst": num("institutionalValue"), "indiv": num("personalValue")})
    path = os.path.join(DATA, "kr_flows.csv")
    df = pd.DataFrame(rows)
    if os.path.exists(path):
        df = pd.concat([pd.read_csv(path, dtype={"date": str}), df]).drop_duplicates(["date", "market"], keep="last")
    df.sort_values(["date", "market"]).to_csv(path, index=False)


def fetch_kr_today():
    # 한국 탭 맨 위 '오늘의 지수': 네이버 증권 시장 화면(stock.naver.com/market/stock/kr)과 같은 자료 —
    # 코스피·코스닥 종가·등락, 개인·외국인·기관 순매수(억원), 상승·보합·하락 종목 수(상한가·하한가), 그날 1분 단위 지수.
    # 그날 것만 주므로 받을 때마다 덮어씀
    num = lambda v: float(str(v).replace(",", "").replace("+", ""))  # noqa: E731
    out = {}
    for mk in ("KOSPI", "KOSDAQ"):
        b = get(f"https://m.stock.naver.com/api/index/{mk}/basic", timeout=20).json()
        it = get(f"https://m.stock.naver.com/api/index/{mk}/integration", timeout=20).json()
        day = b["localTradedAt"][:10].replace("-", "")
        mins = get(f"https://api.stock.naver.com/chart/domestic/index/{mk}/minute", timeout=20,
                   params={"startDateTime": day + "0900", "endDateTime": day + "1600"}).json()
        ud, dt = it["upDownStockInfo"], it["dealTrendInfo"]
        out[mk.lower()] = {
            "date": f"{day[:4]}-{day[4:6]}-{day[6:]}", "time": b["localTradedAt"][11:16], "status": b["marketStatus"],
            "close": num(b["closePrice"]), "chg": num(b["compareToPreviousClosePrice"]), "pct": num(b["fluctuationsRatio"]),
            "prev": num(next(x["value"] for x in it["totalInfos"] if x["code"] == "lastClosePrice")),
            "flow": {"indiv": int(num(dt["personalValue"])), "foreign": int(num(dt["foreignValue"])), "inst": int(num(dt["institutionalValue"]))},
            "updown": {k: int(num(ud[k + "Count"])) for k in ("upper", "rise", "steady", "fall", "lower")},
            "intraday": {"t": [m["localDateTime"][8:10] + ":" + m["localDateTime"][10:12] for m in mins],
                         "y": [m["currentPrice"] for m in mins]},
        }
    with open(os.path.join(DATA, "kr_today.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


# 투자자별 매매동향 열 이름 ← 네이버 투자자 코드(그 화면 묶음과 같게: 외국인 = 외국인+기타외국인, 투신(사모) = 투신+사모,
# 연기금등 = 연기금+국가·지자체). 기관계 = 금융투자~연기금등 합
INVESTORS = {"indiv": ["8000"], "foreign": ["9000", "9001"], "fin": ["1000"], "ins": ["2000"], "trust": ["3000", "3100"],
             "bank": ["4000"], "otherfin": ["5000"], "pension": ["6000", "7000"], "corp": ["7100"]}
BIG_BUY = ["pension", "foreign", "inst"]  # 대량매수 강조할 주체(연기금등·외국인·기관계)


def fetch_kr_investors():
    # 투자자별 매매동향(네이버 증권 stock.naver.com/market/stock/kr/trend/trader): 일별 순매수(억원) = 한국거래소(KRX) + 넥스트레이드(NXT)
    # 합계(증권사 HTS '통합' 화면과 같음, 26.10.30 연기금 8,929 + 36 = 8,965억 ≈ HTS 8,966억 확인). NXT는 2025-03부터라 그 전은 KRX만.
    # 평소엔 최근 100거래일, 저장된 게 2년(500일)이 안 되면 600거래일을 받아 쌓음(같은 날은 나중 값으로). 장 마감 전 오늘 값은 움직이는 중이라 뺌
    # + 매물대용으로 거래소(KRX)만 따로 kr_investors_krx.csv 에(FnGuide·증권사 보고서 기준. 26.11.06 한화투자증권 '개인 매물대' 그림과 같은 숫자 확인).
    #   이 파일이 4,000거래일이 안 되면 네이버가 주는 끝(2005년쯤)까지 받음(한 번만, 약 110번)
    now = datetime.now(KST)
    accs = {"kr_investors.csv": {}, "kr_investors_krx.csv": {}}
    olds = {f: pd.read_csv(os.path.join(DATA, f), dtype={"date": str}) if os.path.exists(os.path.join(DATA, f)) else None for f in accs}
    pages = range(6) if any(o is None or (o["market"] == "kospi").sum() < 500 for o in olds.values()) else range(1)
    ko = olds["kr_investors_krx.csv"]
    deep = ko is None or (ko["market"] == "kospi").sum() < 4000
    for mk in ("KOSPI", "KOSDAQ"):
        for tt in ("KRX", "NXT"):
            for st in range(80) if tt == "KRX" and deep else pages:
                j = get("https://stock.naver.com/api/domestic/market/trend/daily", timeout=30,
                        params={"tradeType": tt, "marketType": mk, "bizdate": now.strftime("%Y%m%d"), "startIdx": st, "pageSize": 100}).json()
                if not j["content"]:
                    break
                # 평소 범위 밖(깊게 받은 옛날 쪽)은 거래소만 파일에만
                to = ["kr_investors_krx.csv"] if st not in pages else list(accs) if tt == "KRX" else ["kr_investors.csv"]
                for d in j["content"]:
                    if d["bizdate"] == now.strftime("%Y%m%d") and now.strftime("%H%M") < "1540":
                        continue
                    for f in to:
                        v = accs[f].setdefault((d["bizdate"], mk.lower()), {})
                        for a in d["netAmounts"]:
                            v[a["investorGubun"]] = v.get(a["investorGubun"], 0) + int(a["diffValue"])
    for f, acc in accs.items():
        rows = []
        for (bd, mk), v in acc.items():
            r = {k: round(sum(v.get(c, 0) for c in cs) / 1e8, 2) for k, cs in INVESTORS.items()}
            r["inst"] = round(sum(r[k] for k in ("fin", "ins", "trust", "bank", "otherfin", "pension")), 2)
            rows.append({"date": f"{bd[:4]}-{bd[4:6]}-{bd[6:]}", "market": mk, **r})
        if len(rows) < 100:
            raise RuntimeError(f"투자자별 매매동향을 너무 적게 받음 ({f}, {len(rows)}행)")
        df = pd.DataFrame(rows)
        if olds[f] is not None:
            df = pd.concat([olds[f], df]).drop_duplicates(["date", "market"], keep="last")
        df.sort_values(["date", "market"]).to_csv(os.path.join(DATA, f), index=False)


def build_kr_investors():
    path = os.path.join(DATA, "kr_investors.csv")
    if not os.path.exists(path):
        return None
    df = pd.read_csv(path, dtype={"date": str})
    kp = os.path.join(DATA, "kr_investors_krx.csv")
    krx = pd.read_csv(kp, dtype={"date": str}) if os.path.exists(kp) else None
    if krx is not None:  # 넥스트레이드(2025-03~) 전엔 거래소만 = 통합 → 기간 버튼 3년·5년용으로 그 앞 날짜는 거래소 파일에서(사용자 요청 26.11.08)
        df = pd.concat([krx[krx["date"] < df["date"].min()], df])
    out = {}
    for mk in ("kospi", "kosdaq"):
        m = df[df["market"] == mk].sort_values("date").tail(1300)  # 약 5년
        lp = os.path.join(DATA, f"{mk}_long.csv")
        idx = pd.read_csv(lp, dtype={"date": str}).set_index("date")[mk] if os.path.exists(lp) else pd.Series(dtype=float)
        # 대량매수 = 그날 순매수가 그 전 1년(250거래일, 최소 120일) 하루 값 중 상위 5% 이상. th = 다음 날 기준선
        th = {k: m[k].rolling(250, min_periods=120).quantile(0.95) for k in BIG_BUY}
        out[mk] = {"x": list(m["date"]), **{k: [round(float(v), 1) for v in m[k]] for k in ["inst", *INVESTORS]},
                   "idx": [None if pd.isna(idx.get(d)) else float(idx.get(d)) for d in m["date"]],
                   "big": {k: [int(v >= t) for v, t in zip(m[k], th[k].shift(1))] for k in BIG_BUY},
                   "big_th": {k: round(float(th[k].iloc[-2]), 0) for k in BIG_BUY}}
        if krx is not None:  # 외국인 월별 순매수(억원, 거래소만 — 사용자 그림 '외국인 월별 코스피 순매수' 26.11.08(자료 한국거래소)과 같은 기준), 거래소 파일 처음(2005-01)부터 — 화면이 맨 위 기간 버튼만큼 잘라 씀
            q = krx[krx["market"] == mk]
            g = q.groupby(q["date"].str[:7])["foreign"].sum()
            out[mk]["mon"] = {"m": list(g.index), "foreign": [round(float(v)) for v in g], "last": q["date"].max()}
            # 12월 1~20일 vs 21일~말일 외국인 하루 평균 순매수(억원, 거래소만) — 받은 글(user 26.12.17) '연말 회계연도 마감 리밸런싱, 하순엔 매도 줄어' 확인용
            dq = q[q["date"].str[5:7] == "12"]
            dec = []
            for y, gy in dq.groupby(dq["date"].str[:4]):
                e, l = gy[gy["date"].str[8:] <= "20"]["foreign"], gy[gy["date"].str[8:] > "20"]["foreign"]
                dec.append({"y": y, "e": round(float(e.mean())) if len(e) else None, "ne": len(e), "l": round(float(l.mean())) if len(l) else None, "nl": len(l)})
            out[mk]["dec"] = dec
            # 한국 탭 '오늘의 지수' 카드의 기관 세부(사용자 요청 26.11.25): 그 카드 개인·외국인·기관과 같은 거래소만 기준, 마지막 날 하루
            r = q.sort_values("date").iloc[-1]
            out[mk]["krx_day"] = {"date": r["date"], **{k: round(float(r[k]), 1) for k in ["inst", *INVESTORS]}}
        if os.path.exists(kp):  # 매물대: 거래소만 순매수(억원)를 그날 종가가 속한 가격대(코스피 400pt·코스닥 50pt)마다 더함 → 조원, 기간마다 미리 계산
            k = pd.read_csv(kp, dtype={"date": str})
            k = k[(k["market"] == mk) & k["date"].isin(idx.index)].sort_values("date")
            W, last = (400 if mk == "kospi" else 50), k["date"].iloc[-1]
            k["b"] = (idx[k["date"]].to_numpy() // W * W).astype(int)
            lt = pd.Timestamp(last)
            starts = {"ytd": f"{lt.year}-01-01", "all": k["date"].iloc[0],
                      **{p: (lt - pd.Timedelta(days=dd)).strftime("%Y-%m-%d") for p, dd in (("1y", 365), ("2y", 730), ("5y", 1826))}}
            mm = {"W": W, "last": last, "cur": float(idx[last]), "p": {}}
            for p, s in starts.items():
                q = k[k["date"] >= s]
                g = q.groupby("b")
                mm["p"][p] = {"from": q["date"].iloc[0], "days": len(q), "b": [int(b) for b in g.size().index], "n": g.size().astype(int).tolist(),
                              **{c: [round(float(v) / 1e4, 1) for v in g[c].sum()] for c in ("indiv", "foreign", "inst")}}
            out[mk]["mm"] = mm
    return out


def build_kr_thermo():
    # 한국 시장 폭·수급·200일선 위 비율(ADR·200일선 섹션용). 온도는 build_idx_temp로 옮김(26.11.06, −100~100도)
    tvp, bp = os.path.join(DATA, "trading_value.csv"), os.path.join(DATA, "kr_breadth.csv")
    if not os.path.exists(tvp):
        return None
    t = pd.read_csv(tvp, dtype={"date": str}).set_index("date").sort_index()
    b = pd.read_csv(bp, dtype={"date": str}) if os.path.exists(bp) else None
    fp = os.path.join(DATA, "kr_flows.csv")
    f = pd.read_csv(fp, dtype={"date": str}) if os.path.exists(fp) else None
    ap = os.path.join(DATA, "kr_above200.csv")
    a2 = pd.read_csv(ap, dtype={"date": str}) if os.path.exists(ap) else None
    out = {}
    for c in ("kospi", "kosdaq"):
        idx = t[c + "_idx"].dropna()
        ma = idx.rolling(50).mean()
        disp = (idx / ma * 100).dropna()
        o = {"x": list(disp.index),
             "last": round(float(idx.iloc[-1]), 2), "chg": round(float(idx.iloc[-1] / idx.iloc[-2] - 1) * 100, 2), "ma50": round(float(ma.iloc[-1]), 1)}
        if b is not None:
            m = b[b["market"] == c].sort_values("date")
            o["breadth"] = {"x": list(m["date"]), "below_pct": [round(v, 1) for v in m["below20"] / m["n20"] * 100],
                            "below": m["below20"].astype(int).tolist(), "n20": m["n20"].astype(int).tolist(),
                            "net": (m["highs"] - m["lows"]).astype(int).tolist(), "n60": m["n60"].astype(int).tolist()}
            if "highs50" in m:  # ADR 섹션 50일 신고가·신저가(옛 줄은 빈칸)
                o["breadth"].update({k: [None if pd.isna(v) else int(v) for v in m[c2]] for k, c2 in (("hi50", "highs50"), ("lo50", "lows50"))})
        if a2 is not None and (a2["market"] == c).any():
            m = a2[a2["market"] == c].sort_values("date")
            m = m[m["n200"] >= m["n200"].max() * 0.4]  # 거래정지가 길던 몇 종목만 기록이 더 길어서 생긴 옛날 날짜(종목 수 몇 개)는 뺌
            o["above200"] = {"x": list(m["date"]), "pct": [round(v, 1) for v in m["above200"] / m["n200"] * 100],
                             "above": m["above200"].astype(int).tolist(), "n": m["n200"].astype(int).tolist()}
        if f is not None and (f["market"] == c).any():
            r = f[f["market"] == c].sort_values("date").iloc[-1]
            o["flow"] = {"date": r["date"], **{k: int(r[k]) for k in ("foreign", "inst", "indiv")}}
        out[c] = o
    return out


# 지수 온도(사용자가 받은 그림 '지수 온도' 26.11.06 식. 화면 카드는 같은 날 사용자 요청으로 뺌 — 곡선 단계에만 씀) + 광기·외면 곡선 단계(미국·한국 같은 규칙)
IDX_TEMP = [("kospi", "코스피", "kospi_long.csv", None), ("kosdaq", "코스닥", "kosdaq_long.csv", None),
            ("nasdaq", "나스닥", "nasdaq.csv", "nq"), ("sp500", "S&P500", "sp500.csv", "es"), ("dow", "다우", "dow.csv", "ym")]


def idx_temp(disp):
    # 50일 이격 → 온도: 110 = 80도 · 100 = 40도 · 90 = 0도 · 70 = −80도, −100~100도에서 자름
    return max(-100.0, min(100.0, (disp - 90) * 4))


def curve_stage(t, up):
    # 광기·외면 곡선 단계(이 대시보드 규칙, 26.11.06): 온도 + 한 달(20거래일) 전 온도보다 오르는 중(up)인지 내리는 중인지
    if up:
        for lim, n in ((-20, "분노"), (0, "외면"), (40, "희망~안정"), (80, "낙관~흥분"), (95, "스릴")):
            if t < lim:
                return n
        return "광기"
    if t >= 95:
        return "광기"
    for lim, n in ((-20, "패닉"), (0, "공포"), (40, "짜증")):
        if t < lim:
            return n
    return "부정"


assert idx_temp(110) == 80 and idx_temp(70) == -80 and idx_temp(60) == -100
assert [curve_stage(x, True) for x in (-50, -5, 10, 50, 90, 99)] == ["분노", "외면", "희망~안정", "낙관~흥분", "스릴", "광기"]
assert [curve_stage(x, False) for x in (99, 60, 10, -5, -50)] == ["광기", "부정", "짜증", "공포", "패닉"]


def cycle_stage(t, up, dd, hot):
    # 월가 '마켓 사이클 심리' 그림(Wall St. Cheat Sheet, 사용자 26.11.09) 단계 — 이 대시보드 규칙: 온도 + 오르는 중(up) + 1년(250거래일) 최고점보다 몇 % 아래(dd ≤ 0)
    # hot = 지난 120거래일 안에 온도가 −20도 밑(패닉)을 겪음 → 깊이 빠진 뒤 미지근하면 '우울', 아니면 아직 '부정'
    if up:
        if dd <= -20:
            return "분노" if t < 40 else "불신"
        if dd <= -10:
            return "희망"
        if dd <= -5:
            return "낙관"
        return "광기" if t >= 95 else "스릴" if t >= 80 else "믿음"
    if t >= 95:
        return "광기"
    for lim, n in ((-5, "자만"), (-10, "불안"), (-20, "부정")):
        if dd > lim:
            return n
    return "항복" if t < -60 else "패닉" if t < -20 else "우울" if hot else "부정"


assert [cycle_stage(t, True, d, False) for t, d in ((0, -30), (50, -30), (0, -15), (0, -7), (50, -1), (90, -1), (99, 0))] == ["분노", "불신", "희망", "낙관", "믿음", "스릴", "광기"]
assert [cycle_stage(t, False, d, h) for t, d, h in ((99, 0, False), (50, -2, False), (30, -7, False), (0, -15, False), (-70, -30, True), (-30, -30, True), (0, -30, True), (0, -30, False))] == \
    ["광기", "자만", "불안", "부정", "항복", "패닉", "우울", "부정"]


def mute_stage(f, a, up, dd):
    # 곡소리 → 무관심(사용자 제공 그림 '광기 & 외면 곡선' 26.12.05·12.11 — 칸은 이 대시보드 규칙, 26.12.11). 지수가 1년 고점보다 10% 넘게 빠졌을 때만 판정
    # f = 공포지수 ÷ 최근 60거래일 최고, a = 거래대금(량) 5일 평균 ÷ 최근 250거래일 최고, up = 5일 평균이 20거래일 전보다 많음
    if dd > -10:
        return "-"
    if f >= 0.85:
        return "곡소리"
    if a <= 0.5:
        return "무관심"
    return "관심 돌아옴" if up else "곡소리 → 무관심"


assert [mute_stage(*x) for x in ((1, 1, True, -5), (0.9, 0.3, False, -30), (0.7, 0.3, True, -30), (0.7, 0.8, False, -30), (0.7, 0.8, True, -30))] == \
    ["-", "곡소리", "무관심", "곡소리 → 무관심", "관심 돌아옴"]


def _stage_hist(days, n=8):
    # [(날짜, 단계)] → 이틀 이상 머문 단계만 '바뀐 순서'로(하루 깜빡임 빼기, 마지막 단계는 하루라도) [[시작 날짜, 단계], …] 마지막 n개
    segs = []
    for d, c in days:
        if segs and segs[-1][1] == c:
            segs[-1][2] += 1
        else:
            segs.append([d, c, 1])
    keep = [g for g in segs[:-1] if g[2] >= 2] + segs[-1:]
    return [g[:2] for i, g in enumerate(keep) if i == 0 or g[1] != keep[i - 1][1]][-n:]


assert _stage_hist([("a", "x"), ("b", "x"), ("c", "y"), ("d", "x"), ("e", "z")]) == [["a", "x"], ["e", "z"]]


def build_idx_temp():
    # 지금 값 = 오늘 지수 ÷ 어제까지 50거래일 평균 × 100 (그림 15:40 숫자와 같아지는 식), 지난 날 = 그날 종가 ÷ 그날까지 50거래일 평균.
    # 미국은 마지막 종가 다음 날 지수선물(Yahoo NQ=F·ES=F·YM=F, fetch_us_today)이 거래 중이면 '종가 × (1 + 선물 변화율)'을 오늘 값으로 씀
    tp = os.path.join(DATA, "us_today.json")
    fut = json.load(open(tp, encoding="utf-8")) if os.path.exists(tp) else {}
    rows = []
    for k, name, f, fk in IDX_TEMP:
        p = os.path.join(DATA, f)
        if not os.path.exists(p):
            continue
        s = pd.read_csv(p, dtype={"date": str}).set_index("date").sort_index()[k].dropna()
        hist = ((s / s.rolling(50).mean() * 100 - 90) * 4).clip(-100, 100)
        F = fut.get(fk) if fk else None
        if F and F.get("day", "") > s.index[-1]:
            v, pct, date, ma, ref = float(s.iloc[-1]) * (1 + F["pct"] / 100), F["pct"], F["day"], s.iloc[-50:].mean(), hist.iloc[-20]
        else:
            v, pct, date, ma, ref = float(s.iloc[-1]), (s.iloc[-1] / s.iloc[-2] - 1) * 100, s.index[-1], s.iloc[-51:-1].mean(), hist.iloc[-21]
        disp = v / ma * 100
        tt = idx_temp(disp)
        # 마켓 사이클 단계: 지난 250거래일은 그날 종가로, 마지막 날은 위 '지금 값'으로. 2거래일 넘게 머문 단계만 '바뀐 순서'에 남김(하루 이틀 깜빡임 빼기)
        est = date != s.index[-1]
        hi_s = s.iloc[-250:] if est else s.iloc[-251:-1]
        hi, hi_d = (v, date) if v >= hi_s.max() else (float(hi_s.max()), hi_s.idxmax())
        dds = (s / s.rolling(250, min_periods=1).max() - 1) * 100
        days = [(s.index[i], cycle_stage(hist.iloc[i], hist.iloc[i] >= hist.iloc[i - 20], dds.iloc[i], hist.iloc[max(0, i - 119):i + 1].min() < -20))
                for i in range(max(20, len(s) - 250), len(s) if est else len(s) - 1)]
        dd = (v / hi - 1) * 100
        cyc = cycle_stage(tt, tt >= ref, dd, min(hist.iloc[-119:].min(), tt) < -20)
        days.append((date, cyc))
        hist_c = _stage_hist(days)
        rows.append({"k": k, "name": name, "date": date, "est": date != s.index[-1], "disp": round(float(disp), 1), "temp": round(float(tt), 2), "pct": round(float(pct), 2),
                     "ref": round(float(ref), 1), "up": bool(tt >= ref), "stage": curve_stage(tt, tt >= ref),
                     "dd": round(float(dd), 1), "hi": round(float(hi), 2), "hi_d": hi_d, "cyc": cyc, "cyc_hist": hist_c})
    return {"made": now_kst(), "rows": rows} if rows else None


def build_mute():
    # 광기·외면 곡선 '곡소리 → 무관심'(mute_stage). 한국 = VKOSPI · 코스피+코스닥 거래대금(다음 금융, 조원) · 코스피, 미국 = VIX · SPY 거래량(백만 주) · S&P500
    rd = lambda f, c: pd.read_csv(os.path.join(DATA, f), dtype={"date": str}).set_index("date").sort_index()[c]
    out = {}
    for k, att, fear, px, fn in (("kr", lambda: (lambda t: ((t.kospi + t.kosdaq) / 1e6, t.kospi_idx))(rd("trading_value.csv", ["kospi", "kosdaq", "kospi_idx"])), "vkospi.csv", None, "VKOSPI"),
                                 ("us", lambda: (rd("spy_vol.csv", "spy_vol") / 1e6, rd("sp500.csv", "sp500")), "vix.csv", None, "VIX")):
        try:
            a, p = att()
            f = rd(fear, fear[:-4])
        except (FileNotFoundError, KeyError):
            continue
        df = pd.DataFrame({"att": a.rolling(5).mean(), "fear": f, "px": p}).dropna()
        fm, am = df.fear.rolling(60).max(), df.att.rolling(250).max()
        F, A, up = df.fear / fm, df.att / am, df.att > df.att.shift(20)
        dd = (df.px / df.px.rolling(250, min_periods=1).max() - 1) * 100
        st = [mute_stage(*x) for x in zip(F, A, up, dd)]
        i, w60, w250 = len(df) - 1, df.fear.iloc[-60:], df.att.iloc[-250:]
        out[k] = {"date": df.index[i], "stage": st[i], "fear_name": fn, "fear": round(float(df.fear.iloc[i]), 2),
                  "fear_max": {"date": w60.idxmax(), "value": round(float(w60.max()), 2)}, "f": round(float(F.iloc[i]), 2),
                  "att": round(float(df.att.iloc[i]), 2), "att_20": round(float(df.att.iloc[i - 20]), 2),
                  "att_max": {"date": w250.idxmax(), "value": round(float(w250.max()), 2)}, "a": round(float(A.iloc[i]), 2),
                  "dd": round(float(dd.iloc[i]), 1), "hist": _stage_hist(list(zip(df.index[-250:], st[-250:])))}
    return out or None


WISE = "https://navercomp.wisereport.co.kr/v2/company"


def _naver_caps(s, market, pages):
    # 네이버 시총 순위 → [(종목코드, 시총 억원)]. 우선주·ETF 빼고 보통주만 (밸류 신호등과 같은 기준)
    out = []
    for page in range(1, pages + 1):
        j = s.get(f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page={page}&pageSize=60", timeout=30).json()
        for x in j.get("stocks", []):
            if x.get("stockEndType") == "stock" and not re.search(r"우[A-Z]?$|우\(", x.get("stockName", "")) and x["itemCode"].endswith("0"):
                out.append((x["itemCode"], float(str(x["marketValue"]).replace(",", ""))))
    return out


WISE_ROWS = {"sales": "매출액", "op": "영업이익(발표기준)", "ni": "당기순이익(지배)", "eq": "자본총계(지배)"}


def _wise_fin(s, code):
    # 와이즈리포트 연간 주요재무(억원, 컨센서스 포함) → ({sales/op/ni/eq: {연도: 값}}, 추정(E) 연도 집합). 없는 항목은 빈 칸(NaN)
    page = f"{WISE}/c1010001.aspx?cmp_cd={code}"
    enc = re.search(r"encparam\s*:\s*'([^']+)'", s.get(page, timeout=30).text).group(1)
    r = s.get(f"{WISE}/ajax/cF1001.aspx", headers={"Referer": page}, timeout=30,
              params={"cmp_cd": code, "fin_typ": "0", "freq_typ": "Y", "extY": "0", "extQ": "0", "encparam": enc})
    r.encoding = "utf-8"
    tb = pd.read_html(io.StringIO(r.text))[-1]
    cols = [c[1] if isinstance(c, tuple) else c for c in tb.columns]
    names = list(tb.iloc[:, 0].astype(str).str.replace(r"\s+", "", regex=True))
    yc = {int(str(c)[:4]): i for i, c in enumerate(cols) if re.match(r"\d{4}/\d\d", str(c))}
    num = lambda v: float(str(v).replace(",", ""))  # noqa: E731
    fin = {k: ({y: num(tb.iloc[names.index(lab), i]) for y, i in yc.items()} if lab in names else {}) for k, lab in WISE_ROWS.items()}
    return fin, {int(str(c)[:4]) for c in cols if "(E)" in str(c)}


def _fwd_w0(now):
    return max(0.0, (12 - (now.month - 1) - now.day / 31) / 12)  # 올해 남은 비중 (12개월 선행 = 올해·내년 가중 평균)


EARN_CSV = os.path.join(DATA, "kr_fwd_earn.csv")


def _earn_append(market, now, used, total, sums):
    # 코스피·코스닥 이익 컨센서스 합(조원) 하루 한 줄 기록 — 올해·내년 매출액·영업이익·순이익(지배) + 12개월 선행 순이익
    # 12개월 선행 순이익은 달로 섞음(11월 = 올해 1/12 + 내년 11/12) — 사용자 그림(26.11.06) 숫자 791.0·1,132.6 → 1,103.7 과 같은 방식
    y0, w0, jo = now.year, (12 - now.month) / 12, (lambda v: round(v / 1e4, 1))
    row = {"date": now.strftime("%Y-%m-%d"), "market": market, "used": used, "total": total, "y0": y0,
           **{f"{k}_y{i}": jo(sums[k][y0 + i]) for i in (0, 1) for k in ("sales", "op", "ni")},
           "ni_fwd": jo(w0 * sums["ni"][y0] + (1 - w0) * sums["ni"][y0 + 1])}
    old = pd.read_csv(EARN_CSV, dtype={"date": str}) if os.path.exists(EARN_CSV) else None
    pd.concat([old, pd.DataFrame([row])]).to_csv(EARN_CSV, index=False)


def _earn_done(market, today):
    if not os.path.exists(EARN_CSV):
        return False
    d = pd.read_csv(EARN_CSV, dtype={"date": str})
    return bool(((d["date"] == today) & (d["market"] == market)).any())


def fetch_kospi_bps():
    # 코스피 선행 BPS를 키움·FnGuide처럼 넓은 범위(시총 상위 약 350개 중 컨센서스 있는 종목)로 직접 계산, 하루 한 번.
    # 밸류 신호등은 상위 150개만 써서 대형주(PBR 높음) 쏠림으로 BPS가 약 3% 낮게 나옴 (2026-10-28: 4,907 vs 넓게 5,055, 키움 1배≈5,060~5,100)
    # 같은 종목들로 올해·내년 매출액·영업이익·순이익 합도 kr_fwd_earn.csv 에 (26.11.09 사용자 요청: 이익 전망 트래킹)
    path = os.path.join(DATA, "kospi_fwd_bps.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else None
    now = datetime.now(KST)
    today = now.strftime("%Y-%m-%d")
    bps_done = old is not None and today in set(old["date"])
    if bps_done and _earn_done("kospi", today):
        return
    s = requests.Session()
    s.headers.update(BROWSER_UA)
    stocks = _naver_caps(s, "KOSPI", 10)
    y0 = now.year
    ys = [y0, y0 + 1, y0 + 2]
    w0 = _fwd_w0(now)
    cap, used, t0 = 0.0, 0, time.time()
    sums = {k: {y: 0.0 for y in ys} for k in WISE_ROWS}
    for code, mcap in stocks:
        if time.time() - t0 > 1500:
            break
        try:
            fin, est = _wise_fin(s, code)
            if y0 + 1 not in est or any(v != v for k in ("eq", "ni") for v in [fin[k][y] for y in ys]):  # 연도 없음(KeyError)·NaN 은 뺌
                continue
        except Exception:  # noqa: BLE001
            continue
        finally:
            time.sleep(0.3)
        cap += mcap
        used += 1
        for k in WISE_ROWS:
            for y in ys:
                v = fin[k].get(y, float("nan"))
                sums[k][y] += v if v == v else 0.0  # 금융사 등 매출액 칸이 비면 0
    if used < 200:
        raise RuntimeError(f"컨센서스 있는 종목이 너무 적음 ({used}/{len(stocks)})")
    if not _earn_done("kospi", today):
        _earn_append("kospi", now, used, len(stocks), sums)
    if bps_done:
        return
    eq, ni = sums["eq"], sums["ni"]
    kospi = float(pd.read_csv(os.path.join(DATA, "kospi.csv"))["kospi"].iloc[-1])
    fwd_eq = w0 * eq[y0] + (1 - w0) * eq[y0 + 1]
    row = {"date": today, "used": used, "total": len(stocks), "kospi": kospi, "y0": y0,
           **{f"bps_y{i}": round(kospi * eq[y] / cap, 1) for i, y in enumerate(ys)},
           "bps_fwd": round(kospi * fwd_eq / cap, 1),
           "fwd_roe": round((w0 * ni[y0] + (1 - w0) * ni[y0 + 1]) / fwd_eq * 100, 1)}
    pd.concat([old, pd.DataFrame([row])]).to_csv(path, index=False)


def fetch_kosdaq_earn():
    # 코스닥 시총 상위 720개 중 올해·내년 컨센서스 있는 종목의 매출액·영업이익·순이익(지배) 합, 하루 한 번 (26.11.09 사용자 요청)
    # 큰 회사 중에도 예상치 없는 곳이 많아(에코프로·HLB 등) 300개면 그림보다 18% 낮고, 720개면 3% 안쪽 (26.11.09 확인)
    now = datetime.now(KST)
    if _earn_done("kosdaq", now.strftime("%Y-%m-%d")):
        return
    s = requests.Session()
    s.headers.update(BROWSER_UA)
    stocks = _naver_caps(s, "KOSDAQ", 12)
    y0, used, t0 = now.year, 0, time.time()
    sums = {k: {y0: 0.0, y0 + 1: 0.0} for k in WISE_ROWS}
    for code, _ in stocks:
        if time.time() - t0 > 900:
            break
        try:
            fin, est = _wise_fin(s, code)
            if y0 + 1 not in est or any(fin["ni"][y] != fin["ni"][y] for y in (y0, y0 + 1)):
                continue
        except Exception:  # noqa: BLE001
            continue
        finally:
            time.sleep(0.3)
        used += 1
        for k in sums:
            for y in (y0, y0 + 1):
                v = fin[k].get(y, float("nan"))
                sums[k][y] += v if v == v else 0.0
    if used < 50:
        raise RuntimeError(f"코스닥 컨센서스 있는 종목이 너무 적음 ({used}/{len(stocks)})")
    _earn_append("kosdaq", now, used, len(stocks), sums)


def build_kr_fwd():
    if not os.path.exists(EARN_CSV):
        return None
    d = pd.read_csv(EARN_CSV, dtype={"date": str})
    return {mk: {"d": g["date"].tolist(), "ni_fwd": g["ni_fwd"].tolist(), "first": g.iloc[0].to_dict(), "last": g.iloc[-1].to_dict()}
            for mk, g in d.groupby("market")}


def _kospi_bps_override(m):
    # 시장 탭의 코스피 PBR·BPS만 넓은 범위 계산값(fetch_kospi_bps)으로 바꿈. PER은 150개로도 1% 안쪽이라 밸류 신호등 값 그대로
    path = os.path.join(DATA, "kospi_fwd_bps.csv")
    k = m["kospi_forward"]
    if not os.path.exists(path) or not k.get("level"):
        return
    b = pd.read_csv(path, dtype={"date": str}).iloc[-1]
    if int(b["y0"]) != int(k["date"][:4]) or (pd.Timestamp(k["date"]) - pd.Timestamp(b["date"])).days > 5:
        return
    lvl, old_fb = k["level"], k["level"] / k["fwd_pbr"]
    labs = [f"{str(int(b['y0']) + i)[2:]}E" for i in range(3)]
    k["years"]["bps"] = {lab: round(float(b[f"bps_y{i}"]), 1) for i, lab in enumerate(labs)}
    k["years"]["pbr"] = {lab: round(lvl / float(b[f"bps_y{i}"]), 3) for i, lab in enumerate(labs)}
    # 소수 4자리: 화면은 2자리로 보이지만 '내 기준선'(지수 ÷ PBR)이 밴드 숫자와 반올림 차이 없이 맞게
    k["fwd_pbr"], k["fwd_roe"] = round(lvl / float(b["bps_fwd"]), 4), float(b["fwd_roe"])
    k["pbr_src"] = f"시총 상위 {int(b['total'])}개 중 {int(b['used'])}개 · {b['date']}"
    # 선행 PBR 밴드: 최근 1년은 '1년 전 값 → 지금 선행값'을 시간 비율로 이어 붙인 근사라, 끝점이 바뀐 만큼 같은 비율로 다시 이어 붙임
    B = m.get("kospi_fwd_bands")
    if B and B["f_bps"] and B["f_bps"][-1]:
        end = pd.Timestamp(B["dates"][-1])
        shift = float(b["bps_fwd"]) - old_fb
        for i, d in enumerate(B["dates"]):
            w = ((pd.Timestamp(d) - end).days + 364) / 364
            if w > 0 and B["f_bps"][i] is not None:
                B["f_bps"][i] = round(B["f_bps"][i] + shift * w, 2)
        B["note"] += " · PBR은 키움·FnGuide처럼 시총 상위 약 350개로 넓혀 계산"


VAL_REPO = "https://github.com/jejukairos/valuation-dashboard.git"


def fetch_valmarket():
    # '🚦 시장' 탭: 사용자의 다른 대시보드(밸류 신호등, 비공개 저장소)가 매일 07:30·18:30에 모은 시장 탭 숫자만 복사 → docs/market.json
    # 이 컴퓨터의 GitHub 로그인으로 받음. 보유종목 정보는 빼고 시장 탭에 쓰는 것만 옮김
    import subprocess
    repo = os.path.join(BASE, ".valuation_cache")

    def git(*a):
        return subprocess.run(["git", "-C", repo, *a], capture_output=True, check=True, timeout=300).stdout
    if not os.path.isdir(os.path.join(repo, ".git")):
        os.makedirs(repo, exist_ok=True)
        git("init", "-q")
        git("remote", "add", "origin", VAL_REPO)
    git("fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", "main")
    d = json.loads(git("show", "FETCH_HEAD:site/data/dashboard.json").decode("utf-8"))
    s = d["settings"]
    out = {"updated_at": d["updated_at"], "rates": d["rates"],
           "market": {k: v for k, v in d["market"].items() if k != "manheim"},
           "settings": {k: s.get(k) for k in ("band", "index_scenarios", "kospi_pbr_marks", "kospi_bands", "kospi_notes")},
           # 크로스체크 표의 매그7 '이 사이트' 값
           "mag7_fwd_per": {c["code"]: c.get("fwd_per") for c in d["stocks"] if c.get("code") in ("GOOG", "NVDA", "MSFT", "META", "TSLA")}}
    if not out["market"].get("kospi_forward"):
        raise RuntimeError("밸류 신호등 시장 데이터가 비어 있음")
    _kospi_bps_override(out["market"])
    with open(os.path.join(DOCS, "market.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))


def fetch_move():
    import yfinance as yf
    v = yf.download("^MOVE", start="2002-01-01", progress=False, auto_adjust=False)["Close"].squeeze().dropna()
    if v.empty:
        raise RuntimeError("MOVE 데이터가 비어 있음")
    v.index = pd.to_datetime(v.index).strftime("%Y-%m-%d")
    v.rename("move").rename_axis("date").round(2).to_csv(os.path.join(DATA, "move.csv"))


def fetch_bubble():
    # 버블 후반부 강세장 비교(신한투자증권 원차트 재구성, 사용자 제공 26.10.30 업데이트판과 같은 방식): 나스닥(^IXIC)·필라델피아 반도체(^SOX)
    # 일별 종가(Yahoo, 1994-12~)는 매일, 1920년대 다우(FRED/NBER M1109BUSM293NNBR, 월별)는 지난 자료라 한 번만
    import yfinance as yf
    d = yf.download(["^IXIC", "^SOX"], start="1994-12-01", progress=False, auto_adjust=False, threads=False)["Close"].dropna(how="all")
    if d["^SOX"].dropna().empty or d["^IXIC"].dropna().empty:
        raise RuntimeError("나스닥·반도체 지수가 비어 있음")
    d.index = pd.to_datetime(d.index).strftime("%Y-%m-%d")
    d.rename(columns={"^IXIC": "ixic", "^SOX": "sox"}).rename_axis("date").round(2).to_csv(os.path.join(DATA, "bubble_idx.csv"))
    dp = os.path.join(DATA, "dow_1920s.csv")
    if not os.path.exists(dp):
        (fred_series("M1109BUSM293NNBR", start="1924-01-01") / 100).loc[:"1932-12-31"].rename("dow").rename_axis("date").round(2).to_csv(dp)


# 시작 달(그 달 첫 거래일 종가 = 100), 원차트 이름과 같게
BUBBLES = [("dow20", "광란의 20년대: 다우", "dow", "1924-07"), ("dot_ixic", "닷컴: 나스닥", "ixic", "1995-01"), ("dot_sox", "닷컴: 반도체(SOX)", "sox", "1995-01"),
           ("fang", "FANG: 나스닥", "ixic", "2016-07"), ("ai_sox", "AI: 반도체(SOX)", "sox", "2023-01"), ("ai_ixic", "AI: 나스닥", "ixic", "2023-01")]


def build_bubble():
    # x = 시작일부터 지난 햇수, y = 시작일 종가 = 100. 일별 자료는 주 1점(금요일) + 마지막 날. 시작 뒤 7년까지
    ip, dp = os.path.join(DATA, "bubble_idx.csv"), os.path.join(DATA, "dow_1920s.csv")
    if not (os.path.exists(ip) and os.path.exists(dp)):
        return None
    src = pd.read_csv(ip, dtype={"date": str}).set_index("date")
    src = {"ixic": src["ixic"].dropna(), "sox": src["sox"].dropna(), "dow": pd.read_csv(dp, dtype={"date": str}).set_index("date")["dow"].dropna()}
    out = []
    for key, name, col, start in BUBBLES:
        s = src[col][src[col].index >= start]
        s.index = pd.to_datetime(s.index)
        s = s[s.index < s.index[0] + pd.DateOffset(years=7)]
        base, t0 = float(s.iloc[0]), s.index[0]
        w = s if col == "dow" else pd.concat([s.resample("W-FRI").last().dropna().iloc[:-1], s.iloc[[-1]]])
        w = w[~w.index.duplicated(keep="last")].sort_index()
        pk = s.idxmax()
        out.append({"key": key, "name": name, "start": t0.strftime("%Y-%m-%d"), "d": list(w.index.strftime("%Y-%m-%d")),
                    "t": [round((i - t0).days / 365.25, 3) for i in w.index], "y": [round(float(v) / base * 100, 1) for v in w],
                    "peak": round(float(s.max()) / base * 100, 1), "peak_date": pk.strftime("%Y-%m-%d"), "peak_t": round((pk - t0).days / 365.25, 2)})
    return out


def fetch_sp500_1950():
    # 미국 중간선거 메모용 S&P500 일별 종가 1950~2019 (Yahoo ^GSPC). 지난 자료라 한 번만, 2020년~은 sp500.csv를 이어 씀
    p = os.path.join(DATA, "sp500_1950.csv")
    if os.path.exists(p):
        return
    import yfinance as yf
    s = yf.download("^GSPC", start="1950-01-01", end="2020-01-01", progress=False, auto_adjust=False)["Close"].squeeze().dropna()
    s.index = pd.to_datetime(s.index).strftime("%Y-%m-%d")
    s.rename("sp500").rename_axis("date").round(2).to_csv(p)


def _election_day(y):  # 미국 선거일 = 11월 첫 월요일 다음 화요일(11/2~11/8 사이 화요일)
    d = datetime(y, 11, 2)
    return d + timedelta(days=(1 - d.weekday()) % 7)


def build_midterm():
    # 중간선거(1950~2022 19번) 선거일 종가 → 1·2·3·6·12개월 뒤(그날 쉬면 그 전 거래일) 종가 변화율 + 이번(2026) 선거 뒤 추적
    HORIZONS = (1, 2, 3, 6, 12)
    hp, cp = os.path.join(DATA, "sp500_1950.csv"), os.path.join(DATA, "sp500.csv")
    if not (os.path.exists(hp) and os.path.exists(cp)):
        return None
    s = pd.concat([pd.read_csv(hp, dtype={"date": str}), pd.read_csv(cp, dtype={"date": str})]).drop_duplicates("date", keep="last")
    s = s.assign(date=pd.to_datetime(s["date"])).set_index("date")["sp500"].sort_index()
    at = lambda d: float(s[s.index <= d].iloc[-1])  # noqa: E731
    rows, last = [], s.index[-1]
    for y in range(1950, datetime.now(KST).year + 1, 4):
        e = pd.Timestamp(_election_day(y))
        r = {"year": y, "date": e.strftime("%Y-%m-%d")}
        if last >= e:
            b = at(e)
            for m in HORIZONS:
                r[f"m{m}"] = round((at(e + pd.DateOffset(months=m)) / b - 1) * 100, 1) if last >= e + pd.DateOffset(months=m) else None
            r["now"] = round((float(s.iloc[-1]) / b - 1) * 100, 1)
        rows.append(r)
    done = [r for r in rows if r.get("m12") is not None]
    st = lambda k: {"avg": round(sum(r[k] for r in done) / len(done), 1), "pos": sum(r[k] > 0 for r in done), "n": len(done)}  # noqa: E731
    return {"rows": rows, **{f"m{m}": st(f"m{m}") for m in HORIZONS}, "last": last.strftime("%Y-%m-%d")}


def build_santa():
    # S&P500 계절성: 해마다 10/27(그날 쉬면 그 전 거래일) 종가 → 12/31 종가 변화율(1950~작년), 달별 평균(그달 마지막 종가 ÷ 전달 − 1),
    # 올해 10/27 뒤 지금까지. 10/27 = 사용자 제공 도이치방크 그림의 계절적 저점 날짜
    hp, cp = os.path.join(DATA, "sp500_1950.csv"), os.path.join(DATA, "sp500.csv")
    if not (os.path.exists(hp) and os.path.exists(cp)):
        return None
    s = pd.concat([pd.read_csv(hp, dtype={"date": str}), pd.read_csv(cp, dtype={"date": str})]).drop_duplicates("date", keep="last")
    s = s.assign(date=pd.to_datetime(s["date"])).set_index("date")["sp500"].sort_index()
    at = lambda d: float(s[s.index <= d].iloc[-1])  # noqa: E731
    now_y = s.index[-1].year
    yrs = range(1950, now_y if s.index[-1] < pd.Timestamp(f"{now_y}-12-31") else now_y + 1)
    r = [round((at(pd.Timestamp(f"{y}-12-31")) / at(pd.Timestamp(f"{y}-10-27")) - 1) * 100, 2) for y in yrs]
    m = s.resample("ME").last().pct_change() * 100
    m = m[(m.index.year >= 1950) & (m.index.year < now_y)].dropna()
    cur = None
    if s.index[-1] >= pd.Timestamp(f"{now_y}-10-27"):
        cur = {"base": round(at(pd.Timestamp(f"{now_y}-10-27")), 2), "now": round((float(s.iloc[-1]) / at(pd.Timestamp(f"{now_y}-10-27")) - 1) * 100, 2),
               "date": s.index[-1].strftime("%Y-%m-%d")}
    rec = [v for y, v in zip(yrs, r) if y >= 2000]
    return {"n": len(r), "avg": round(sum(r) / len(r), 2), "pos": sum(v > 0 for v in r), "first": yrs[0], "last": yrs[-1],
            "n2000": len(rec), "avg2000": round(sum(rec) / len(rec), 2), "pos2000": sum(v > 0 for v in rec),
            "month_avg": [round(float(v), 2) for v in m.groupby(m.index.month).mean()], "year": now_y, "cur": cur}


PATH_FIXED = {2026: [2018]}  # 올해 → 꼭 같이 그릴 해. user: 사용자 제공 그림 'S&P 500 Price Path: 2026 vs 2018'(26.12.11)·'트럼프 1기 vs 현재, 매우 유사한 흐름'(26.12.13)
TRUMP_TERMS = [2017, 2025]  # 트럼프 1기·2기 임기 첫 해(4년씩). user: 사용자 제공 그림 '나스닥100(1기 vs 현재)'(26.12.13) — 그림과 같게 취임일이 아니라 그해 1월부터


def _load_px(col, *files):
    # data/ 의 종가 CSV 여러 개(옛 자료 → 새 자료 순)를 날짜로 이어 붙인 Series. 파일이 하나라도 없으면 None
    ps = [os.path.join(DATA, f) for f in files]
    if not all(map(os.path.exists, ps)):
        return None
    s = pd.concat([pd.read_csv(p, dtype={"date": str}) for p in ps]).drop_duplicates("date", keep="last")
    return s.set_index("date")[col].dropna().sort_index()


def _path_corr(a, b):
    # 두 경로(누적 수익률 %)를 같은 거래일끼리 견준 상관계수(1 = 오르내린 모양이 똑같음, 0 = 상관없음, −1 = 정반대)
    n = min(len(a), len(b))
    return float(pd.Series(a[:n]).corr(pd.Series(b[:n])))


assert round(_path_corr([1, 2, 3], [2, 4, 6, 0]), 6) == 1 and round(_path_corr([1, 2, 3], [3, 2, 1]), 6) == -1


def build_path(s):
    # 지수(S&P500·나스닥100) 올해 vs 과거 해 경로: n번째 거래일 누적 수익률 = 종가 ÷ 전해 마지막 종가 − 1(과거 해는 다음 해 말까지 이어 그림).
    # 닮은 해 = 올해 지금까지와 _path_corr 이 가장 큰 해(자료 첫 해 다음 해~재작년: 전해 종가·다음 해가 다 있는 해). 꼭 그릴 해(PATH_FIXED)까지 합쳐 2개
    if s is None:
        return None
    yr = pd.Series(s.index.str[:4].astype(int), index=s.index)
    now_y = int(yr.iloc[-1])

    def path(y, span=1):
        seg = s[(yr >= y) & (yr < y + span)]
        return seg.index.tolist(), [round(float(v), 2) for v in (seg / float(s[yr == y - 1].iloc[-1]) - 1) * 100]

    cur_d, cur = path(now_y)
    n = len(cur)
    sims = sorted(((round(_path_corr(cur, path(y)[1]), 2), y) for y in range(int(yr.iloc[0]) + 1, now_y - 1)), reverse=True)
    fixed = PATH_FIXED.get(now_y, [])
    an = []
    for y in fixed + [y for _, y in sims if y not in fixed][:max(1, 2 - len(fixed))]:
        d, p = path(y, 2)
        n1, k = len(path(y)[1]), min(n, len(path(y)[1])) - 1  # n1 = 그해 거래일 수, k = 올해와 같은 n번째 거래일 자리
        ch = lambda i: round(((1 + p[i] / 100) / (1 + p[k] / 100) - 1) * 100, 1)  # noqa: E731
        lo = min(range(k, len(p)), key=lambda i: p[i])
        an.append({"y": y, "fixed": y in fixed, "corr": dict((b, a) for a, b in sims)[y], "rank": [b for _, b in sims].index(y) + 1, "n1": n1, "d": d, "p": p,
                   "same": d[k], "ye": ch(n1 - 1), "ye2": ch(len(p) - 1), "low": {"date": d[lo], "chg": ch(lo)}})
    return {"year": now_y, "n": n, "date": cur_d[-1], "d": cur_d, "p": cur, "an": an, "cands": len(sims), "first": int(yr.iloc[0]) + 1}


def build_term(s):
    # 트럼프 임기마다 4년 길: 임기 첫 해 n번째 거래일 누적 수익률 = 종가 ÷ 첫 해 전해 마지막 종가 − 1(임기 마지막 해 말까지).
    # 지금 임기와 같은 n번째 거래일 뒤 1기는 임기 끝까지 얼마나 갔나, 그 사이 가장 낮았던 날
    if s is None:
        return None
    t = []
    for y in TRUMP_TERMS:
        seg, base = s[(s.index >= str(y)) & (s.index < str(y + 4))], s[s.index < str(y)]
        t.append({"y": y, "base_d": base.index[-1], "d": seg.index.tolist(), "p": [round(float(v), 2) for v in (seg / float(base.iloc[-1]) - 1) * 100]})
    p, k = t[0]["p"], min(len(t[1]["p"]), len(t[0]["p"])) - 1
    lo = min(range(k, len(p)), key=lambda i: p[i])
    ch = lambda i: round(((1 + p[i] / 100) / (1 + p[k] / 100) - 1) * 100, 1)  # noqa: E731
    assert abs(p[-1] - 165.0) < 0.5, p[-1]  # 나스닥100 1기(2017~2020) = 받은 그림 +165.0%와 같아야 함
    return {"terms": t, "n": len(t[1]["p"]), "same": t[0]["d"][k], "same_p": p[k], "rest": ch(len(p) - 1), "low": {"date": t[0]["d"][lo], "chg": ch(lo)}}


def _dd_episodes(v, lim):
    # 종가 목록 → 고점에서 lim(예 −0.15) 넘게 빠졌다가 그 고점을 되찾은 구간 [(고점 자리, 바닥 자리, 회복 자리)], 그리고 아직 진행 중인 (고점 자리, 바닥 자리)
    eps, pk, lo = [], 0, 0
    for i in range(1, len(v)):
        if v[i] >= v[pk]:
            if v[lo] / v[pk] - 1 <= lim:
                eps.append((pk, lo, i))
            pk = lo = i
        elif v[i] < v[lo]:
            lo = i
    return eps, (pk, lo)


assert _dd_episodes([100, 90, 101, 80, 70, 95, 102, 99], -0.15) == ([(2, 4, 6)], (6, 7))

BEAR_FAST = 100  # 바닥까지 이 거래일 수 안이면 '빨리 빠진 하락'(이 대시보드가 정한 칸, 약 5달)
JPM_LINE = ("2025-04-07", "2026-03-12")  # JP모건 상승 추세선이 지나는 두 저점(사용자 제공 주봉 그림 26.12.16에 맞춤, 저가 202.16 · 279.10)


def build_bear():
    # 하락장 패턴 메모(user: 사용자 제공 글 26.12.11 '빨리 하락할수록 반등도 빨리(2018), 천천히 하락할수록 늦게(2022)')를 S&P500 일별 종가(1950~)로 확인:
    # 종가 고점에서 15% 넘게 빠진 구간마다 바닥까지 거래일 수 · 하락폭 · 바닥에서 고점을 되찾기까지 거래일 수. + 지역은행 ETF(KRE) 1년 고점 대비
    hp, cp = os.path.join(DATA, "sp500_1950.csv"), os.path.join(DATA, "sp500.csv")
    if not (os.path.exists(hp) and os.path.exists(cp)):
        return None
    s = pd.concat([pd.read_csv(hp, dtype={"date": str}), pd.read_csv(cp, dtype={"date": str})]).drop_duplicates("date", keep="last")
    s = s.set_index("date")["sp500"].sort_index()
    v, d = s.tolist(), s.index.tolist()
    eps, (pk, lo) = _dd_episodes(v, -0.15)
    pc = lambda a, b: round((v[a] / v[b] - 1) * 100, 1)  # noqa: E731
    rows = [{"peak": d[p], "low": d[q], "down": q - p, "dd": pc(q, p), "rec": r - q} for p, q, r in eps]
    med = lambda x: (lambda y: None if not y else round((y[(len(y) - 1) // 2] + y[len(y) // 2]) / 2))(sorted(x))  # noqa: E731
    grp = lambda f: (lambda g: {"n": len(g), "rec": med([r["rec"] for r in g])})([r for r in rows if f(r["down"])])  # noqa: E731
    out = {"rows": rows, "first": d[0][:4], "cut": BEAR_FAST, "fast": grp(lambda x: x <= BEAR_FAST), "slow": grp(lambda x: x > BEAR_FAST),
           "cur": {"date": d[-1], "peak": d[pk], "days": len(v) - 1 - pk, "dd": pc(-1, pk), "low": d[lo], "low_dd": pc(lo, pk), "low_days": lo - pk}}
    kp = os.path.join(DATA, "kre.csv")
    if os.path.exists(kp):
        k = pd.read_csv(kp, dtype={"date": str}).set_index("date")["kre"].dropna().iloc[-250:]
        out["kre"] = {"date": k.index[-1], "last": round(float(k.iloc[-1]), 2), "hi": round(float(k.max()), 2), "hi_d": k.idxmax(), "dd": round((float(k.iloc[-1]) / float(k.max()) - 1) * 100, 1)}
    # JP모건 상승 추세선(user: 사용자 제공 글·주봉 그림 26.12.16 '경기 바로미터가 처음 추세 이탈, 다시 올라서면 시장에 좋을 수 있음'):
    # 선 = JPM_LINE 두 날 저가를 이은 직선(달력 날짜로 늘림), 두 번째 날 뒤 종가가 선 아래면 이탈. 지금 상태가 이어진 거래일 수·시작일
    jp = os.path.join(DATA, "jpm.csv")
    if os.path.exists(jp):
        j = pd.read_csv(jp, dtype={"date": str}).set_index("date")
        (d1, d2), t1 = JPM_LINE, pd.Timestamp(JPM_LINE[0])
        l1, l2 = float(j.at[d1, "low"]), float(j.at[d2, "low"])
        k = j.loc[j.index > d2, "close"]
        ln = l1 + (l2 - l1) * (pd.to_datetime(k.index) - t1).days.to_numpy() / (pd.Timestamp(d2) - t1).days
        below = k.to_numpy() < ln
        n = next((i for i, b in enumerate(below[::-1]) if b != below[-1]), len(below))
        out["jpm"] = {"date": k.index[-1], "close": round(float(k.iloc[-1]), 2), "line": round(float(ln[-1]), 2), "below": bool(below[-1]),
                      "n": n, "since": k.index[-n], "broke": bool(below.any()), "l1": round(l1, 2), "l2": round(l2, 2),
                      "slope": round((l2 - l1) / (pd.Timestamp(d2) - t1).days, 3)}
    return out


def build_kosdaq_oddeven():
    # 코스닥 연도별 수익률 = 그해 마지막 종가 ÷ 전해 마지막 종가 − 1 (1996년은 출범 첫 거래일 종가부터, 올해는 지금까지).
    # 홀수해만·짝수해만·쭉 보유 누적 = 해당 해 (1 + 수익률)을 곱한 값 − 1. 네이버 금융 코스닥 일별
    p = os.path.join(DATA, "kosdaq_long.csv")
    if not os.path.exists(p):
        return None
    k = pd.read_csv(p, dtype={"date": str}).assign(date=lambda d: pd.to_datetime(d["date"])).set_index("date")["kosdaq"].sort_index()
    if k.index[0].year > 1996:
        return None
    ye = k.groupby(k.index.year).last()
    ret = (ye / ye.shift(1)).fillna(ye.iloc[0] / k.iloc[0])
    cum = lambda sel: round((float(ret[sel].prod()) - 1) * 100, 1)  # noqa: E731
    yrs = ret.index
    out = {"years": [int(y) for y in yrs], "ret": [round((float(v) - 1) * 100, 1) for v in ret], "last": k.index[-1].strftime("%Y-%m-%d"),
           "all": cum(yrs == yrs), "odd": cum(yrs % 2 == 1), "even": cum(yrs % 2 == 0)}
    r10 = yrs >= yrs[-1] - 10  # 최근 10년 + 올해
    out.update(from10=int(yrs[r10][0]), all10=cum(r10), odd10=cum(r10 & (yrs % 2 == 1)), even10=cum(r10 & (yrs % 2 == 0)))
    return out


def build_monthly_avg():
    # 코스피·코스닥 달별 평균 상승률: 달마다 (그달 마지막 종가 ÷ 전달 마지막 종가 − 1)을 2001-01부터 지난달까지 같은 달끼리 평균.
    # 2001-01~2023-12로 하면 사용자 제공 머니투데이 그림 숫자와 소수 둘째 자리까지 같음(26.11.01 확인). 오른 해 = 그 달이 플러스였던 해 수
    out = {}
    for c in ("kospi", "kosdaq"):
        p = os.path.join(DATA, f"{c}_long.csv")
        if not os.path.exists(p):
            continue
        s = pd.read_csv(p, dtype={"date": str}).assign(date=lambda d: pd.to_datetime(d["date"])).set_index("date")[c]
        m = s.resample("ME").last()
        r = ((m / m.shift(1) - 1) * 100)["2001-01":]
        r = r[r.index < pd.Timestamp(datetime.now(KST).strftime("%Y-%m-01"))]  # 이번 달은 아직 안 끝나서 뺌
        g = r.groupby(r.index.month)
        out[c] = {"avg": [round(float(v), 2) for v in g.mean()], "up": [int(v) for v in g.apply(lambda x: (x > 0).sum())],
                  "n": [int(v) for v in g.size()], "to": r.index[-1].strftime("%Y-%m")}
    return out or None


def build_trade():
    # 한국 월별 수출입(trade_log.csv, 산업통상부 발표를 사람/예약 작업이 출처와 함께 추가). 같은 달·항목이 여러 줄이면 마지막 줄
    p = os.path.join(BASE, "trade_log.csv")
    if not os.path.exists(p):
        return None
    t = pd.read_csv(p, dtype=str).fillna("")
    t = t[t["source_url"].str.startswith("http") | t["source_url"].str.startswith("user:")]
    t["value"] = pd.to_numeric(t["value"], errors="coerce")
    t = t.dropna(subset=["value"]).drop_duplicates(["month", "item"], keep="last").sort_values("month")
    ex, im = (t[t["item"] == k].set_index("month")["value"] for k in ("수출", "수입"))
    months = sorted(set(ex.index) & set(im.index))
    # items에 수출·수입 줄도 넣음(메모가 '월간 역대 최대' 같은 note를 씀), 줄마다 출처(그달 메모 아래 출처 줄)
    out = {"x": months, "ex": [float(ex[m]) for m in months], "im": [float(im[m]) for m in months],
           "items": t[["month", "item", "value", "note", "source_url"]].to_dict("records"), "src": sorted(set(t["source_url"]))}
    # 주요 품목 수출 증가율(export_items_log.csv: 한경 에픽 AI 텔레그램 '잠정 수출' 요약, 1년 전·전월 대비 %, ath = 사상 최고 표시). 같은 달·품목은 마지막 줄
    ip = os.path.join(BASE, "export_items_log.csv")
    if os.path.exists(ip):
        e = pd.read_csv(ip, dtype=str).fillna("")
        e = e[e["source_url"].str.startswith("http") | e["source_url"].str.startswith("user:")].drop_duplicates(["month", "item"], keep="last")
        for c in ("yoy", "mom", "ath"):
            e[c] = pd.to_numeric(e[c], errors="coerce")
        out["exp_items"] = e.sort_values("month")[["month", "item", "yoy", "mom", "ath", "source_url", "note"]].to_dict("records")
    # 나라별 수출(export_country_log.csv: 라면·화장품(기초·색조), 월합계·영업일수 감안 일평균, 백만 달러·1년 전·전월 대비 %)
    cp = os.path.join(BASE, "export_country_log.csv")
    if os.path.exists(cp):
        c = pd.read_csv(cp, dtype=str).fillna("")
        c = c[c["source_url"].str.startswith("http") | c["source_url"].str.startswith("user:")]
        c = c.drop_duplicates(["month", "product", "basis", "country"], keep="last")
        for k in ("usd_m", "yoy", "mom"):
            c[k] = pd.to_numeric(c[k], errors="coerce")
        out["country"] = c.dropna(subset=["usd_m"]).sort_values("month", kind="stable").to_dict("records")
    return out


# 관세청 품목별 수출(HS 10자리 코드 앞부분). 사용자 제공 품목 그림(26.10)의 26년 9월 값과 맞춰 고름 —
# 디램 = 칩(8542.32-1010) + 모듈(8473.30-4060) 합이어야 그림과 같음, 반도체장비 = HS 8486 전체(그림보다 약 7% 적음: 품목 범위 차이)
HS_ITEMS = {"디램": ["8542321010", "8473304060"], "낸드": ["8542321030"], "SSD": ["8523511000"], "MCP(HBM)": ["8542323000"],
            "반도체장비": ["8486"], "MLCC": ["8532240000"], "PCB": ["8534"], "대형변압기(10000KVA 이상)": ["8504230000"],
            "화장품": ["3304"], "라면": ["1902301010"]}
# 화면 품목 버튼엔 없고 계산에만 쓰는 코드: D램 중량 기준 수출 단가 = 칩 수출액 ÷ 수출 중량
# (사용자 제공 메리츠증권 그림 'DRAM 중량 기준 수출 단가'(자료: TRASS)와 칩만 쓸 때 소수 첫째 자리까지 같음, 26.11.11 확인)
HS_KG = {"디램 칩": ["8542321010"]}


def fetch_hs_exports():
    # 공공데이터포털 '관세청_품목별 수출입실적(GW)' (키 DATA_GO_KR_KEY 는 .env 에만). 한 번에 1년까지라 해마다 따로,
    # 처음엔 2021년부터, 그 뒤엔 작년·올해만 다시 받음(확정치가 고쳐질 수 있어서). 달마다 HS 코드 합(백만 달러)·수출 중량(kg)
    import xml.etree.ElementTree as ET
    key = os.environ.get("DATA_GO_KR_KEY", "").strip()
    if not key:
        raise RuntimeError("DATA_GO_KR_KEY 가 .env 에 없음")
    path, now = os.path.join(DATA, "hs_exports.csv"), datetime.now(KST)
    old = pd.read_csv(path, dtype={"month": str}) if os.path.exists(path) else None
    rows = []
    full = old is None or "kg" not in old.columns or not set(HS_KG) <= set(old["item"])  # 중량 칸·새 품목이 없으면 2021년부터 다시
    for y in (range(2021, now.year + 1) if full else (now.year - 1, now.year)):
        end = f"{y}12" if y < now.year else now.strftime("%Y%m")
        for item, codes in {**HS_ITEMS, **HS_KG}.items():
            acc, kg = {}, {}
            for c in codes:
                root = ET.fromstring(get("https://apis.data.go.kr/1220000/Itemtrade/getItemtradeList", timeout=120,
                                         params={"serviceKey": key, "strtYymm": f"{y}01", "endYymm": end, "hsSgn": c}).text)
                if root.findtext(".//resultCode") != "00":
                    raise RuntimeError(f"관세청 API 오류 {root.findtext('.//resultCode')} {root.findtext('.//resultMsg')}")
                for it in root.findall(".//item"):
                    ym, hs = it.findtext("year") or "", it.findtext("hsCode") or ""
                    if re.fullmatch(r"\d{4}\.\d{2}", ym) and hs.startswith(c):
                        acc[ym] = acc.get(ym, 0) + float(it.findtext("expDlr") or 0)
                        kg[ym] = kg.get(ym, 0) + float(it.findtext("expWgt") or 0)
            rows += [{"month": ym.replace(".", "-"), "item": item, "usd_m": round(v / 1e6, 2), "kg": round(kg[ym])} for ym, v in acc.items()]
    if not rows:
        raise RuntimeError("관세청 품목별 수출을 하나도 못 받음")
    df = pd.DataFrame(rows)
    if old is not None:
        df = pd.concat([old, df]).drop_duplicates(["month", "item"], keep="last")
    df.sort_values(["item", "month"]).to_csv(path, index=False)


def build_hs_exports():
    p = os.path.join(DATA, "hs_exports.csv")
    if not os.path.exists(p):
        return None
    d = pd.read_csv(p, dtype={"month": str}).sort_values("month")
    out = {"items": list(HS_ITEMS), "codes": HS_ITEMS,
           "data": {it: {"x": list(g["month"]), "y": g["usd_m"].tolist()} for it, g in d.groupby("item") if it in HS_ITEMS}}
    if "kg" in d.columns:  # D램 중량 기준 수출 단가(천 달러/kg) = 칩 수출액 ÷ 수출 중량
        k = d[(d["item"] == "디램 칩") & (d["kg"] > 0)]
        if len(k):
            out["dram_kg"] = {"x": list(k["month"]), "y": (k["usd_m"] * 1000 / k["kg"]).round(1).tolist(), "code": HS_KG["디램 칩"]}
    return out


def fetch_liquidity():
    # 미국 M2 매달 계절조정(FRED M2SL, 연준 H.6, 십억 달러), 2006년부터
    (fred_series("M2SL", start="2006-01-01") / 100).rename("m2").rename_axis("date").round(1).to_csv(os.path.join(DATA, "m2.csv"))
    # MMF 긴 흐름: 연준 Z.1 분기 MMF 총금융자산(FRED MMMFFAQ027S, 백만 달러 → 십억 달러), 0이 아닌 1974년 1분기부터
    (fred_series("MMMFFAQ027S", start="1974-01-01") / 1e5).rename("mmf").rename_axis("date").round(1).to_csv(os.path.join(DATA, "mmf_fed_q.csv"))
    # 재무부 통장(TGA) 주간 평균(FRED WTREGEN, 연준 H.4.1, 백만 달러 → 십억 달러), 2006년부터
    (fred_series("WTREGEN", start="2006-01-01") / 1e5).rename("tga").rename_axis("date").round(1).to_csv(os.path.join(DATA, "tga.csv"))
    # 지표 탭 순유동성용(26.12.03): 연준 총자산 매주 수요일(FRED WALCL, 백만 → 십억 달러) · 역레포 매일(FRED RRPONTSYD, 십억 달러 —
    # 매일 열린 건 2013-09-23부터, 그 전엔 몇 달씩 빈 곳이 있어 뺌)
    (fred_series("WALCL", start="2006-01-01") / 1e5).rename("fed").rename_axis("date").round(1).to_csv(os.path.join(DATA, "walcl.csv"))
    (fred_series("RRPONTSYD", start="2013-09-23") / 100).rename("rrp").rename_axis("date").round(3).to_csv(os.path.join(DATA, "rrp.csv"))


def fetch_kr_bond():
    # 국고채 3년·10년 금리(%, 그날 마지막 값): 네이버 증권 시장지표(m.stock.naver.com/marketindex/bond/KR3YT=RR · KR10YT=RR).
    # 한 번에 60일치 — 처음엔 있는 만큼(2023-12~) 받고, 그 뒤엔 최근 60일만 다시 받아 덮음(장중 값이 마감 값으로 바뀌게)
    path = os.path.join(DATA, "kr_bond.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else None
    cols = {}
    for code, col in (("KR3YT=RR", "kr3y"), ("KR10YT=RR", "kr10y")):
        rows = {}
        for page in range(1, 2 if old is not None else 40):
            res = get("https://m.stock.naver.com/front-api/marketIndex/prices", timeout=20,
                      params={"category": "bond", "reutersCode": code, "page": page, "pageSize": 60}).json().get("result") or []
            rows.update({x["localTradedAt"][:10]: float(x["closePrice"]) for x in res})
            if len(res) < 60:
                break
        if not rows:
            raise RuntimeError(f"네이버 국고채 금리가 비어 있음 ({code})")
        cols[col] = pd.Series(rows)
    df = pd.DataFrame(cols).rename_axis("date").reset_index()
    if old is not None:
        df = pd.concat([old, df]).drop_duplicates("date", keep="last")
    df.sort_values("date").to_csv(path, index=False)


def fetch_ici_mmf():
    # ICI(미국 자산운용협회) 주간 MMF 자산: 매주 목요일 발표(그 주 수요일 기준). 최근 20주가 든 엑셀(백만 달러)을 매일 받아
    # data/ici_mmf.csv(십억 달러)에 쌓음. 같은 주는 새 값으로(ICI가 지난주 숫자를 고치기도 함). 2026-06-17부터
    x = None
    for yr in (datetime.now(KST).year, 2025):  # 화면 링크 이름이 'mm_summary_data_2025.xls'(26.11 기준). 해가 바뀌어 이름이 바뀌어도 받게
        try:
            x = pd.read_excel(io.BytesIO(get(f"https://www.ici.org/mm_summary_data_{yr}.xls", tries=2, timeout=60).content), header=None)
            break
        except Exception:  # noqa: BLE001
            continue
    if x is None:
        raise RuntimeError("ICI 주간 MMF 엑셀을 받지 못함")
    head = x.iloc[4].astype(str)
    col = {k: head[head.str.startswith(w)].index[0] + 1 for k, w in [("total", "TOTAL"), ("inst", "INSTITUTIONAL"), ("retail", "RETAIL")]}  # 'TNA' 칸 = 이름 칸 오른쪽
    d = pd.to_datetime(x[0].astype(str).str.strip(), format="%m/%d/%Y", errors="coerce")  # 날짜 칸 끝에 빈칸이 붙어 있음
    rows = pd.DataFrame({"date": d.dt.strftime("%Y-%m-%d"), **{k: pd.to_numeric(x[c], errors="coerce") / 1000 for k, c in col.items()}})
    rows = rows.dropna().round(2)
    if len(rows) < 10 or ((rows["inst"] + rows["retail"] - rows["total"]).abs() > rows["total"] * 0.005).any():
        raise RuntimeError("ICI 주간 MMF 엑셀 구조가 바뀐 것 같음 (전체 ≠ 기관용 + 개인용)")
    path = os.path.join(DATA, "ici_mmf.csv")
    if os.path.exists(path):
        rows = pd.concat([pd.read_csv(path, dtype={"date": str}), rows]).drop_duplicates("date", keep="last")
    rows.sort_values("date").to_csv(path, index=False)


def build_liquidity():
    # MMF(ICI 주간)·M2(FRED 매달), 십억 달러. 증감·1년 전 대비는 화면에서 계산(README 공식)
    out = {}
    mp, gp = os.path.join(DATA, "ici_mmf.csv"), os.path.join(DATA, "m2.csv")
    if os.path.exists(mp):
        m = pd.read_csv(mp, dtype={"date": str}).sort_values("date")
        out["mmf"] = {"x": list(m["date"]), **{k: m[k].tolist() for k in ("total", "inst", "retail")}}
    if os.path.exists(gp):
        s = pd.read_csv(gp, dtype={"date": str}).set_index("date")["m2"].dropna()
        out["m2"] = {"x": list(s.index), "y": [round(float(v), 1) for v in s]}
    qp = os.path.join(DATA, "mmf_fed_q.csv")
    if os.path.exists(qp):
        s = pd.read_csv(qp, dtype={"date": str}).set_index("date")["mmf"].dropna()
        out["mmf_q"] = {"x": list(s.index), "y": [round(float(v), 1) for v in s]}
    tp = os.path.join(DATA, "tga.csv")
    if os.path.exists(tp):
        s = pd.read_csv(tp, dtype={"date": str}).set_index("date")["tga"].dropna()
        out["tga"] = {"x": list(s.index), "y": [round(float(v), 1) for v in s]}
    return out or None


def build_ind():
    # 지표 탭(사용자 요청 26.12.03): 국고채 3년·10년, 연준 자산·역레포(십억 달러), 순유동성 = 연준 자산 − TGA − 역레포(매주 수요일,
    # 역레포는 그 수요일 값 — 미국 휴일이면 바로 전 영업일 값), 미국 10년·2년(FRED DGS10·DGS2, %). TGA는 liquidity.tga, VIX·MOVE·VKOSPI는 원래 자료를 씀
    out = {}
    for f, c in (("kr_bond.csv", "kr3y"), ("kr_bond.csv", "kr10y"), ("rate_us10y.csv", "us10y"), ("rate_us2y.csv", "us2y")):
        s = _csv_series(f, c)
        if s is not None:
            out[c] = {"x": list(s.index), "y": [round(float(v), 3) for v in s]}
    uy = os.path.join(DATA, "us_yields.csv")
    if os.path.exists(uy):  # FRED(DGS10·DGS2)는 하루 늦게 나옴 → 그 원본인 미 재무부 일별 금리로 최근 날짜를 먼저 채움(사용자 요청 26.12.10)
        y = pd.read_csv(uy, dtype={"date": str}).set_index("date").sort_index()
        for c, col in (("us10y", "y10"), ("us2y", "y2")):
            if c in out:
                for d, v in y[col].dropna()[lambda s: s.index > out[c]["x"][-1]].items():
                    out[c]["x"].append(d)
                    out[c]["y"].append(round(float(v), 3))
    fed, tga, rrp = _csv_series("walcl.csv", "fed"), _csv_series("tga.csv", "tga"), _csv_series("rrp.csv", "rrp")
    for k, s in (("fed", fed), ("rrp", rrp)):
        if s is not None:
            out[k] = {"x": list(s.index), "y": [round(float(v), 3) for v in s]}
    if fed is not None and tga is not None and rrp is not None:
        r = rrp.reindex(sorted(set(rrp.index) | set(fed.index))).ffill().reindex(fed.index)
        n = (fed - tga.reindex(fed.index) - r).dropna()
        out["netliq"] = {"x": list(n.index), "y": [round(float(v), 1) for v in n]}
    return out or None


def fetch_hy():
    # ICE BofA US High Yield Index Option-Adjusted Spread (블룸버그 하이일드 스프레드와 같은 계열의 무료 데이터, 단위 %)
    h = fred_series("BAMLH0A0HYM2") / 100
    path = os.path.join(DATA, "hy_spread.csv")
    new = h.rename("hy").rename_axis("date").to_frame()
    if os.path.exists(path):
        new = new.combine_first(pd.read_csv(path, index_col=0))  # FRED는 최근 3년만 주므로 옛 기록은 보존
    new.sort_index().round(2).to_csv(path)
    # 장기 비교용: Moody's Baa 회사채 - 10년 국채 스프레드 (1986~, 라이선스 제한 없음, 단위 %)
    b = fred_series("BAA10Y", start="1986-01-01") / 100
    b.rename("baa").rename_axis("date").round(2).to_csv(os.path.join(DATA, "baa_spread.csv"))


# ---------- 판독기 탭: AAII 심리 · CBOE 풋콜 · FINRA 신용잔고 · S&P500 이평선 위 종목 비율 · FactSet P/E ----------
# 일부 사이트는 프로그램 이름이 붙은 요청을 막아서 일반 브라우저처럼 요청
KRX_IDX_URL = "https://data-dbg.krx.co.kr/svc/apis/idx/drvprod_dd_trd"
BROWSER_UA ={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}


RATE_SERIES = {"us10y": "DGS10", "fedfunds": "DFF", "kr10y": "IRLTLT01KRM156N",  # 미국 10년물·실효 기준금리(일별), 한국 10년물(월별)
               "fedupper": "DFEDTARU", "fedlower": "DFEDTARL",  # 미국 기준금리 목표 범위 위·아래(일별)
               "t10y2y": "T10Y2Y",  # 미국 장단기 금리차(10년 − 2년, %p) — 주식 4계 카드의 '임계 수준' 확인용
               "us2y": "DGS2",  # 미국 2년물(일별) — 지표 탭(26.12.03)
               "ecb": "ECBDFR"}  # 유럽중앙은행 예금금리(일별) — 지표 탭 나라별 기준금리(26.12.05)


def fetch_boj():
    # 일본 기준금리(일별, %): BIS 정책금리 통계(WS_CBPOL) — 지표 탭 나라별 기준금리(26.12.05). 며칠 늦게 나옴
    r = get("https://stats.bis.org/api/v2/data/dataflow/BIS/WS_CBPOL/1.0/D.JP?startPeriod=2020-01-01&format=csv", timeout=30)
    s = pd.read_csv(io.StringIO(r.text))[["TIME_PERIOD", "OBS_VALUE"]].dropna()
    if len(s) < 100:
        raise RuntimeError("BIS 일본 기준금리가 비어 있어요")
    s.columns = ["date", "boj"]
    for d, r, _ in config.BOJ_NEWS:  # BIS가 아직 안 바뀌었으면 발표 뉴스 값으로 먼저(연준 발표문처럼)
        if not ((s.date >= d) & (s.boj == r)).any():
            s = pd.concat([s[s.date < d], pd.DataFrame({"date": [d], "boj": [r]})])
    s.sort_values("date").to_csv(os.path.join(DATA, "rate_boj.csv"), index=False)


REAL10Y = {"nominal": "DGS10", "real": "DFII10", "bei": "T10YIE"}  # 미국 10년 명목·실질(TIPS)·기대 인플레이션(FRED가 10년물 − 실질로 발표). 실질은 2003-01-02부터


def _fomc_range(text):
    # 연준 발표문에서 목표 범위(아래, 위 %) 읽기: "... to 4 to 4-1/4 percent"(바꿈) · "... at 3-3/4 to 4 percent"(그대로)
    m = re.search(r"target range for the federal funds rate (?:by [^.]{0,60}? )?(?:to|at) (\d+(?:-\d/\d)?) to (\d+(?:-\d/\d)?) percent", text)
    if not m:
        return None
    f = lambda s: float(s.split("-")[0]) + (eval(s.split("-")[1]) if "-" in s else 0)  # '4-1/4' → 4.25 (정규식이 숫자·/만 통과시킴)
    return f(m.group(1)), f(m.group(2))


assert _fomc_range("decided to raise the target range for the federal funds rate by 1/4 percentage point to 4 to 4-1/4 percent, in") == (4.0, 4.25)
assert _fomc_range("decided to maintain the target range for the federal funds rate at 3-3/4 to 4 percent.") == (3.75, 4.0)


def fetch_fomc():
    # FRED 목표 범위(DFEDTARU·L)는 FOMC 결정 다음 날(적용일)이 지나야 새 값이 나옴 → 그 사이(하루쯤)만 연준 발표문으로 먼저 채움(사용자 요청 26.12.10).
    # 적용일 = 회의 다음 날. FRED가 따라오면 fetch_rates가 같은 값으로 덮어씀
    past = [d for d in config.FOMC_DATES if d < datetime.now(KST).strftime("%Y-%m-%d")]
    up = _csv_series("rate_fedupper.csv", "fedupper")
    if not past or up is None:
        return
    eff = (pd.Timestamp(past[-1]) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    if up.index[-1] >= eff:
        return
    r = get(f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{past[-1].replace('-', '')}a.htm", timeout=30)
    rng = _fomc_range(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text)))
    if not rng:
        raise RuntimeError(f"연준 발표문({past[-1]})에서 목표 범위를 읽지 못했어요")
    for name, v in (("fedlower", rng[0]), ("fedupper", rng[1])):
        with open(os.path.join(DATA, f"rate_{name}.csv"), "a", encoding="utf-8", newline="") as fh:
            fh.write(f"{eff},{v}\n")


def fetch_rates():
    # 시장 국면 판단용 금리 (FRED, 단위 %)
    for name, sid in RATE_SERIES.items():
        (fred_series(sid, start="2019-01-01" if name == "us2y" else "2020-01-01") / 100).rename(name).rename_axis("date").round(3).to_csv(os.path.join(DATA, f"rate_{name}.csv"))
    pd.DataFrame({n: fred_series(s, start="2003-01-01") / 100 for n, s in REAL10Y.items()}).sort_index().round(3) \
        .rename_axis("date").to_csv(os.path.join(DATA, "real10y.csv"))


KR_BASE_URL = "https://www.bok.or.kr/portal/singl/baseRate/list.do?dataSeCd=01&menuNo=200643"


def fetch_kr_base():
    # 한국은행 기준금리 변경 이력 (한국은행 공식 페이지의 표: '2026 08월 27일 3.00' 꼴)
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", get(KR_BASE_URL).text))
    rows = re.findall(r"(\d{4}) (\d{2})월 (\d{2})일 (\d+\.\d+)", t)
    if len(rows) < 10:
        raise RuntimeError("한국은행 기준금리 표를 읽지 못함")
    df = pd.DataFrame([(f"{y}-{m}-{d}", float(v)) for y, m, d, v in rows], columns=["date", "rate"])
    df.drop_duplicates("date").sort_values("date").to_csv(os.path.join(DATA, "kr_base_rate.csv"), index=False)


HYNIX_CORP = "00164779"  # 에스케이하이닉스(주) DART 고유번호
DART_REPRT = [("Q1", "11013"), ("Q2", "11012"), ("Q3", "11014"), ("Q4", "11011")]  # 1분기·반기·3분기·사업보고서


SAMSUNG_CORP = "00126380"  # 삼성전자(주) DART 고유번호


def fetch_hynix_inventory():
    # SK하이닉스(D램 칸 재고일수 + ISM 칸 영업이익률)·삼성전자(영업이익률) 분기 실적. DART 분기 자료는 2016년부터
    for corp, name in [(HYNIX_CORP, "hynix"), (SAMSUNG_CORP, "samsung")]:
        _dart_quarterly(corp, os.path.join(DATA, f"{name}_quarterly.csv"))


def _dart_quarterly(corp, path):
    # 분기 매출·매출원가·영업이익·재고자산(OpenDART 연결재무제표). 이미 받은 분기는 건너뜀(영업이익 칸이 없던 옛 기록은 다시 받음)
    key = os.environ.get("DART_API_KEY", "").strip()
    if not key:
        raise RuntimeError("DART_API_KEY 가 .env 에 없음")
    old = pd.read_csv(path, dtype={"quarter": str, "rcept_no": str}) if os.path.exists(path) else None
    have = {} if old is None or "op_income" not in old else {r["quarter"]: r for r in old.dropna(subset=["op_income"]).to_dict("records")}
    rows = []
    for y in range(2016, datetime.now(KST).year + 1):
        for q, code in DART_REPRT:
            qk = f"{y}{q}"
            if qk in have:
                continue
            r = get("https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json", params={
                "crtfc_key": key, "corp_code": corp, "bsns_year": y, "reprt_code": code, "fs_div": "CFS"}).json()
            if r.get("status") == "013":  # 아직 안 나온 보고서
                break
            if r.get("status") != "000":
                raise RuntimeError(f"DART {qk}: {r.get('status')} {r.get('message')}")
            acc = {}
            for it in r["list"]:
                aid = it["account_id"].replace("ifrs_", "ifrs-full_")  # 2019년 보고서는 옛 이름(ifrs_)
                ok = it["sj_div"] == "BS" if aid == "ifrs-full_Inventories" else it["sj_div"] in ("IS", "CIS")
                if ok and aid not in acc and it["thstrm_amount"].strip():  # 옛 보고서엔 빈 칸 줄이 섞여 있음
                    acc[aid] = float(it["thstrm_amount"].replace(",", ""))
            o = {"quarter": qk, "revenue": acc["ifrs-full_Revenue"], "cogs": acc["ifrs-full_CostOfSales"], "op_income": acc["dart_OperatingIncomeLoss"],
                 "inventory": acc["ifrs-full_Inventories"], "rcept_no": r["list"][0]["rcept_no"]}
            if q == "Q4":  # 사업보고서는 1년치 → 4분기 = 1년 − 1~3분기
                for k in ("revenue", "cogs", "op_income"):
                    o[k] -= sum(float(have[f"{y}Q{i}"][k]) for i in (1, 2, 3))
            have[qk] = o
            rows.append(o)
        else:
            continue
        break
    if rows:
        df = pd.DataFrame(rows)
        if old is not None:
            df = pd.concat([old, df]).drop_duplicates("quarter", keep="last")
        df.sort_values("quarter").to_csv(path, index=False)


FF_CODES = "FGHJKMNQUVXZ"  # 선물 월물 코드 (1~12월)


def fetch_fed_futures():
    # 30일 연방기금 선물(CBOT ZQ) 월물 종가 → 기준금리 시장 예상(CME FedWatch 방식) 계산용.
    # 만기 지난 월물은 야후에서 사라지므로 받아 둔 값을 계속 쌓아 둠
    import yfinance as yf
    now = datetime.now(KST)
    syms = {}
    for i in range(-1, 16):
        y, m = divmod(now.year * 12 + now.month - 1 + i, 12)
        syms[f"ZQ{FF_CODES[m]}{y % 100:02d}.CBT"] = f"{y}-{m + 1:02d}"
    px = yf.download(list(syms), start="2025-01-01", progress=False, auto_adjust=False)["Close"]
    rows = [(d.strftime("%Y-%m-%d"), syms[c], round(float(p), 4)) for c in px.columns for d, p in px[c].dropna().items()]
    if len(rows) < 500:
        raise RuntimeError(f"연방기금 선물 자료가 너무 적음({len(rows)}행)")
    path = os.path.join(DATA, "fed_futures.csv")
    df = pd.DataFrame(rows, columns=["date", "month", "price"])
    if os.path.exists(path):
        df = pd.concat([pd.read_csv(path, dtype={"date": str, "month": str}), df]).drop_duplicates(["date", "month"], keep="last")
    df.sort_values(["date", "month"]).to_csv(path, index=False)


def fetch_aaii():
    # AAII 주간 투자자 심리 설문 (매주 목요일 발표). Bull-Bear Spread = 강세 응답 − 약세 응답
    r = requests.get("https://www.aaii.com/files/surveys/sentiment.xls", headers=BROWSER_UA, timeout=60)
    r.raise_for_status()
    df = pd.read_excel(io.BytesIO(r.content), sheet_name="SENTIMENT", header=None, engine="xlrd")
    df[0] = pd.to_datetime(df[0].where(df[0].map(lambda x: isinstance(x, (datetime, pd.Timestamp)))), errors="coerce")
    df = df[df[0].notna() & pd.to_numeric(df[1], errors="coerce").notna() & pd.to_numeric(df[6], errors="coerce").notna()]
    if df.empty:
        raise RuntimeError("AAII 표를 못 읽음 (파일 구조 변경?)")
    out = pd.DataFrame({"date": df[0].dt.strftime("%Y-%m-%d"), "bullish": df[1].astype(float) * 100,
                        "neutral": df[2].astype(float) * 100, "bearish": df[3].astype(float) * 100,
                        "spread": df[6].astype(float) * 100})
    # 엑셀이 늦게 갱신되는 주(26.11 추수감사절 주: 엑셀은 11/19에 멈췄는데 홈페이지엔 11/25 주 결과가 있었음)는 홈페이지 '최근 주간 결과' 표로 채움.
    # 홈페이지 날짜 = 설문 마감 수요일, 엑셀 날짜 = 발표 목요일 → +1일로 맞춤(홈페이지 11/18 = 엑셀 11/19 확인). 엑셀이 따라잡으면 매번 새로 만드니 엑셀 값으로 바뀜
    web_err = ""
    try:
        t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", requests.get("https://www.aaii.com/sentimentsurvey", headers=BROWSER_UA, timeout=60).text))
        web = [{"date": (datetime.strptime(d, "%m/%d/%Y") + timedelta(days=1)).strftime("%Y-%m-%d"),
                "bullish": float(b), "neutral": float(n), "bearish": float(e), "spread": float(b) - float(e)}
               for d, b, n, e in re.findall(r"(\d{1,2}/\d{1,2}/\d{4}) ([\d.]+)% ([\d.]+)% ([\d.]+)%", t.split("Historical view")[0])]
        out = pd.concat([out, pd.DataFrame([w for w in web if w["date"] > out["date"].max()])])
    except Exception as e:  # noqa: BLE001 — 홈페이지가 막혀도 엑셀 값은 저장, 아래에서 오래됐으면 실패로 표시
        web_err = f" (홈페이지도 못 읽음: {type(e).__name__})"
    out = out.drop_duplicates("date", keep="last").round(1)
    out.to_csv(os.path.join(DATA, "aaii.csv"), index=False)
    last = out["date"].max()
    if (datetime.now() - datetime.strptime(last, "%Y-%m-%d")).days > 10:  # 파일은 받았는데 새 주가 없으면 화면 맨 위에 '안 됐어요'로 보이게
        raise RuntimeError(f"AAII 새 설문이 {last} 뒤로 안 나옴{web_err}")


def fetch_putcall():
    # CBOE 일별 옵션 통계의 '주식(EQUITY) 풋/콜 비율'. 하루치씩 주므로 없는 날짜만 받아 쌓음(처음엔 2023년부터 — 풋/콜 역발상 그림이 23.03부터)
    path = os.path.join(DATA, "putcall.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else pd.DataFrame(columns=["date", "equity", "total"])
    today = datetime.now(timezone(timedelta(hours=-5))).date()  # 미국 동부 기준
    d = datetime(2023, 1, 1).date()
    if len(old):
        d = max(d, datetime.strptime(old["date"].max(), "%Y-%m-%d").date() + timedelta(days=1))
    rows, errs = [], 0
    while d <= today:
        if d.weekday() < 5:
            r = requests.get(f"https://cdn.cboe.com/data/us/options/market_statistics/daily/{d.isoformat()}_daily_options",
                             headers=UA, timeout=30)
            if r.status_code == 200:  # 휴장일·아직 안 나온 날은 403
                ratios = {x.get("name"): x.get("value") for x in r.json().get("ratios", [])}
                try:
                    rows.append({"date": d.isoformat(), "equity": float(ratios["EQUITY PUT/CALL RATIO"]),
                                 "total": float(ratios.get("TOTAL PUT/CALL RATIO") or "nan")})
                except (KeyError, ValueError):
                    errs += 1
            elif r.status_code not in (403, 404):
                errs += 1
        d += timedelta(days=1)
    allr = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("date", keep="last").sort_values("date")
    if allr.empty or (today - datetime.strptime(allr["date"].max(), "%Y-%m-%d").date()).days > 7:
        raise RuntimeError(f"최근 풋/콜 비율을 못 받음 (오류 {errs}건)")
    allr[allr["equity"] > 0].to_csv(path, index=False)  # 장이 쉰 날(25.01.09 등)은 0으로 나옴


def xlsx_rows(content):
    """엑셀(xlsx) 첫 시트를 글자 목록으로 (openpyxl 없이)"""
    import xml.etree.ElementTree as ET
    import zipfile
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(io.BytesIO(content))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        shared = ["".join(t.text or "" for t in si.iter(ns + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(ns + "si")]
    rows = []
    for row in ET.fromstring(z.read("xl/worksheets/sheet1.xml")).iter(ns + "row"):
        vals = []
        for c in row.findall(ns + "c"):
            v, t = c.find(ns + "v"), c.get("t")
            if t == "inlineStr":
                vals.append("".join(x.text or "" for x in c.iter(ns + "t")))
            elif v is None:
                vals.append(None)
            else:
                vals.append(shared[int(v.text)] if t == "s" else v.text)
        rows.append(vals)
    return rows


def fetch_margin():
    # FINRA 신용잔고(증권사 고객이 빌려서 산 주식 금액, 백만 달러), 매월 3주쯤 뒤 발표
    page = "https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics"
    m = re.search(r'href="([^"]*margin-statistics[^"]*\.xlsx)"', requests.get(page, headers=BROWSER_UA, timeout=60).text)
    url = "https://www.finra.org" + m.group(1) if m and m.group(1).startswith("/") else (m.group(1) if m else
          "https://www.finra.org/sites/default/files/2021-03/margin-statistics.xlsx")
    r = requests.get(url, headers=BROWSER_UA, timeout=60)
    r.raise_for_status()
    rows = []
    for v in xlsx_rows(r.content):
        if len(v) < 2 or not v[0] or not v[1]:
            continue
        a = v[0].strip()
        try:
            if re.fullmatch(r"\d{4}-\d{2}", a):  # 2026-09
                month = a
            elif re.fullmatch(r"\d+(\.\d+)?", a):  # 엑셀 날짜 숫자
                month = (pd.Timestamp("1899-12-30") + pd.Timedelta(days=float(a))).strftime("%Y-%m")
            else:  # Sep-26
                month = datetime.strptime(a, "%b-%y").strftime("%Y-%m")
            rows.append({"month": month, "debit": float(v[1])})
        except ValueError:
            continue
    if len(rows) < 24:
        raise RuntimeError("FINRA 신용잔고 표를 못 읽음 (파일 구조 변경?)")
    mp = os.path.join(DATA, "margin_debt.csv")
    old = pd.read_csv(mp)["month"].max() if os.path.exists(mp) else None
    df = pd.DataFrame(rows).drop_duplicates("month").sort_values("month")
    df.to_csv(mp, index=False)
    if old and df["month"].iloc[-1] > old:  # 새 달 숫자가 처음 들어온 날 → 화면 맨 위 🆕 알림(사용자 요청 26.12.16)
        with open(os.path.join(DATA, "margin_seen.csv"), "a", encoding="utf-8") as f:
            f.write(f"{df['month'].iloc[-1]},{now_kst()[:10]}\n")


def fetch_breadth():
    # S&P500 종목 중 50일·200일 이동평균선 위에 있는 종목 비율(%) — 지금 구성 종목(위키백과 목록)의 주가로 직접 계산
    import yfinance as yf
    html = get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies").text
    syms = pd.read_html(io.StringIO(html), attrs={"id": "constituents"})[0]["Symbol"].astype(str).str.replace(".", "-", regex=False).tolist()
    if len(syms) < 490:
        raise RuntimeError(f"S&P500 종목 목록이 {len(syms)}개뿐")
    start = (datetime.now() - timedelta(days=365 * 3)).strftime("%Y-%m-%d")
    px = yf.download(syms, start=start, progress=False, auto_adjust=True, threads=True)["Close"].dropna(axis=1, how="all")
    if px.shape[1] < len(syms) * 0.95:
        raise RuntimeError(f"주가를 받은 종목이 {px.shape[1]}/{len(syms)}개뿐")
    out = {}
    for w in (50, 200):
        sma = px.rolling(w, min_periods=w).mean()
        ok = sma.notna() & px.notna()
        n = ok.sum(axis=1)
        out[f"above{w}"] = ((px > sma) & ok).sum(axis=1) / n.where(n >= px.shape[1] * 0.9) * 100
    df = pd.DataFrame(out).dropna()
    df.index = pd.to_datetime(df.index).strftime("%Y-%m-%d")
    df.rename_axis("date").round(2).to_csv(os.path.join(DATA, "sp500_breadth.csv"))


FACTSET_PDF = ("https://advantage.factset.com/hubfs/Website/Resources%20Section/Research%20Desk/"
               "Earnings%20Insight/EarningsInsight_{}.pdf")


def fetch_pe():
    # FactSet 주간 'Earnings Insight' 보고서 첫 장의 S&P500 12개월 예상 P/E와 5년·10년 평균. 보고서마다 출처 URL 저장
    from pypdf import PdfReader
    path = os.path.join(DATA, "sp500_pe.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else pd.DataFrame(columns=["date", "pe", "avg5", "avg10", "url"])
    have = set(old["date"])
    today = datetime.now(KST).date()
    rows = []
    for wk in range(52):  # 최근 1년치 금요일(없으면 목요일) 보고서 중 아직 없는 것
        fri = today - timedelta(days=(today.weekday() - 4) % 7 + 7 * wk)
        if len(old) and wk >= 3 and fri.isoformat() < old["date"].max():
            break
        for d in (fri, fri - timedelta(days=1)):
            if d.isoformat() in have:
                break
            url = FACTSET_PDF.format(d.strftime("%m%d%y"))
            r = requests.get(url, headers=BROWSER_UA, timeout=60)
            if r.status_code != 200 or not r.content.startswith(b"%PDF"):
                continue
            txt = re.sub(r"\s+", " ", " ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(r.content)).pages[:2]))
            m = re.search(r"forward 12 ?- ?month P/E ratio for the S&P 500 is (\d+\.\d+).{0,120}?5-year average \((\d+\.\d+)\)"
                          r".{0,80}?10-year average \((\d+\.\d+)\)", txt)
            if m:
                rows.append({"date": d.isoformat(), "pe": float(m.group(1)), "avg5": float(m.group(2)),
                             "avg10": float(m.group(3)), "url": url})
            break
    allr = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("date", keep="last").sort_values("date")
    if allr.empty or (today - datetime.strptime(allr["date"].max(), "%Y-%m-%d").date()).days > 14:
        raise RuntimeError("최근 FactSet P/E 보고서를 못 읽음")
    allr.to_csv(path, index=False)


PE_HIST_NONE = {"2022-08"}  # 그달 목·금요일 보고서 파일이 없음(이름이 다름) — 다시 찾지 않고 연표는 앞달 값으로 이음


def fetch_pe_hist():
    # 주식 4계 자동 연표(미국 실적)용: FactSet 'Earnings Insight' 옛 보고서에서 달마다 한 권(그달 첫 목·금요일 보고서)의 S&P500 12개월 예상 P/E.
    # 2019-07 ~ sp500_pe.csv(매주, fetch_pe) 첫 달 전까지. 한 번 다 채우면 그 뒤엔 받을 게 없음
    from pypdf import PdfReader
    path = os.path.join(DATA, "sp500_pe_hist.csv")
    old = pd.read_csv(path, dtype={"date": str}) if os.path.exists(path) else pd.DataFrame(columns=["date", "pe", "url"])
    have, rows = set(old["date"].str[:7]), []
    end = pd.Period(pd.read_csv(os.path.join(DATA, "sp500_pe.csv"), dtype={"date": str})["date"].min()[:7], "M")
    for m in pd.period_range("2019-07", end - 1, freq="M"):
        if str(m) in have or str(m) in PE_HIST_NONE:
            continue
        for d in pd.date_range(m.start_time, m.end_time):
            if d.weekday() not in (3, 4):
                continue
            url = FACTSET_PDF.format(d.strftime("%m%d%y"))
            r = requests.get(url, headers=BROWSER_UA, timeout=60)
            if r.status_code != 200 or not r.content.startswith(b"%PDF"):
                continue
            txt = re.sub(r"\s+", " ", " ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(r.content)).pages[:2]))
            g = re.search(r"forward 12 ?- ?month P/E ratio for the S&P 500 is (\d ?\d?\.\d)", txt)  # 글자 사이 빈칸이 끼기도 함('2 2.1', 25-02)
            if g:
                rows.append({"date": d.strftime("%Y-%m-%d"), "pe": float(g.group(1).replace(" ", "")), "url": url})
                break
    if rows:
        pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("date").sort_values("date").to_csv(path, index=False)


# ---------- 국민연금 자산배분 (기금운용본부 홈페이지, 매월 갱신) ----------
NPS_ASSETS = ["국내주식", "해외주식", "국내채권", "해외채권", "대체투자", "단기자금"]


def fetch_nps():
    html = get("https://fund.nps.or.kr/main.do").text
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<script[\s\S]*?</script>", " ", html)))
    m = re.search(r"기금 포트폴리오 (\d{4})년 (\d{1,2})월 말 기준", t)
    if not m:
        raise RuntimeError("기금 포트폴리오 기준월을 못 찾음 (사이트 구조 변경?)")
    month = f"{m.group(1)}-{int(m.group(2)):02d}"
    seg = t[m.end():m.end() + 800]
    rows = []
    for a in NPS_ASSETS:
        mm = re.search(a + r" ([\d.,]+) 조 원 ([\d.]+) %", seg)
        if mm:
            rows.append({"month": month, "asset": a, "trillion": float(mm.group(1).replace(",", "")),
                         "pct": float(mm.group(2))})
    if len(rows) < 5:
        raise RuntimeError("자산군별 비중을 못 찾음 (사이트 구조 변경?)")
    path = os.path.join(DATA, "nps.csv")
    old = pd.read_csv(path) if os.path.exists(path) else pd.DataFrame(columns=["month", "asset", "trillion", "pct"])
    allr = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates(["month", "asset"], keep="last")
    allr.sort_values(["month", "asset"]).to_csv(path, index=False)
    # 올해 목표 포트폴리오
    tm = re.search(r"\((\d{4})년 목표 포트폴리오\)(.{0,400})", t)
    if tm:
        target = {"year": tm.group(1)}
        for a in NPS_ASSETS[:5]:
            mm = re.search(a + r" ([\d.]+)%", tm.group(2))
            if mm:
                target[a] = float(mm.group(1))
        with open(os.path.join(DATA, "nps_target.json"), "w", encoding="utf-8") as f:
            json.dump(target, f, ensure_ascii=False)


def fetch_nps_stakes():
    # 국민연금 지분율 변동: OpenDART 공시검색(최근 6개월, 주식등의대량보유상황보고서 D001)에서 보고자가 국민연금공단인 공시를 찾고,
    # 회사별 대량보유 현황 API(majorstock)에서 그 공시의 보유비율(stkrt)·직전 보고 대비 증감(stkrt_irds)을 받음. 이미 받은 공시는 다시 안 받음
    key = os.environ.get("DART_API_KEY", "").strip()
    if not key:
        raise RuntimeError("DART_API_KEY 가 .env 에 없음")
    path = os.path.join(DATA, "nps_stakes.csv")
    old = pd.read_csv(path, dtype=str) if os.path.exists(path) else pd.DataFrame(columns=["rcept_no"])
    now, found = datetime.now(KST), {}
    # 처음엔 6개월(회사 지정 없이 찾으면 한 번에 3개월까지라 두 번), 그 뒤엔 지난 31일만(전체 공시를 넘겨 봐야 해서 오래 걸림)
    for a, b in ([(184, 93), (92, 0)] if old.empty else [(31, 0)]):
        page = 1
        while True:
            j = get("https://opendart.fss.or.kr/api/list.json", timeout=30, params={
                "crtfc_key": key, "bgn_de": (now - timedelta(days=a)).strftime("%Y%m%d"), "end_de": (now - timedelta(days=b)).strftime("%Y%m%d"),
                "pblntf_ty": "D", "pblntf_detail_ty": "D001", "page_no": page, "page_count": 100}).json()
            if j.get("status") == "013":  # 조회된 데이터 없음
                break
            if j.get("status") != "000":
                raise RuntimeError(f"DART 공시검색 오류 {j.get('status')} {j.get('message')}")
            found.update({r["rcept_no"]: r["corp_code"] for r in j["list"] if "국민연금" in r["flr_nm"]})
            if page >= j["total_page"]:
                break
            page += 1
    rows = []
    for cc in sorted({c for r, c in found.items() if r not in set(old["rcept_no"])}):
        j = get("https://opendart.fss.or.kr/api/majorstock.json", timeout=30, params={"crtfc_key": key, "corp_code": cc}).json()
        rows += [{k: m.get(k, "") for k in ("rcept_no", "rcept_dt", "corp_code", "corp_name", "repror", "stkrt", "stkrt_irds", "report_resn")}
                 for m in j.get("list", []) if m["rcept_no"] in found and "국민연금" in m.get("repror", "")]
    if rows or not os.path.exists(path):
        pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("rcept_no", keep="last").sort_values("rcept_no").to_csv(path, index=False)


def build_nps_stakes():
    # 최근 NPS 공시일로부터 92일 안의 공시 중 회사마다 가장 최근 것. 직전 = 지금 − 증감. 회사분할·합병·신규상장으로 생긴 변화는 뺌(사고판 게 아님).
    # 많이 늘린 10곳·많이 줄인 10곳(증감 %p 순)
    path = os.path.join(DATA, "nps_stakes.csv")
    if not os.path.exists(path):
        return None
    d = pd.read_csv(path, dtype=str)
    d["now"] = pd.to_numeric(d["stkrt"].str.replace(",", ""), errors="coerce")
    d["chg"] = pd.to_numeric(d["stkrt_irds"].str.replace(",", ""), errors="coerce")
    d = d.dropna(subset=["now", "chg"])
    if d.empty:
        return None
    last = pd.to_datetime(d["rcept_dt"]).max()
    d = d[pd.to_datetime(d["rcept_dt"]) >= last - pd.Timedelta(days=92)].sort_values("rcept_no").drop_duplicates("corp_code", keep="last")
    d = d[~d["report_resn"].fillna("").str.contains("분할|합병|신규")]
    rec = lambda x: [{"name": r.corp_name, "prev": round(r.now - r.chg, 2), "now": r.now, "chg": r.chg, "date": r.rcept_dt, "rcept_no": r.rcept_no}  # noqa: E731
                     for r in x.itertuples()]
    return {"date": last.strftime("%Y-%m-%d"), "n": len(d), "up": rec(d[d["chg"] > 0].nlargest(10, "chg")), "down": rec(d[d["chg"] < 0].nsmallest(10, "chg"))}


def change_n(s, days, tol=10):
    """각 시점의 days일 전 대비 변화율(%). 그 시점 근처(tol일 이내)에 값이 없으면 None"""
    s = s.dropna()
    idx = pd.to_datetime(s.index)
    out = []
    for i, d in enumerate(idx):
        past = s[idx <= d - pd.Timedelta(days=days)]
        if past.empty or (d - pd.Timestamp(past.index[-1])).days > days + tol:
            out.append(None)
        else:
            out.append(round((s.iloc[i] / past.iloc[-1] - 1) * 100, 2))
    return out


def change_4w(s):
    """각 시점의 4주(28일) 전 대비 변화율(%) — 기울기가 완만해지는지 보는 용도"""
    return change_n(s, 28)


# ---------- 화면용 data.json 만들기 ----------
def pct_change(s, days):
    s = s.dropna()
    if s.empty:
        return None
    last_date = pd.Timestamp(s.index[-1])
    past = s[pd.to_datetime(s.index) <= last_date - pd.Timedelta(days=days)]
    # 비교 시점 근처(10일 이내)에 값이 없으면 계산하지 않음 (띄엄띄엄한 데이터에서 엉뚱한 비교 방지)
    if past.empty or (last_date - pd.Timedelta(days=days) - pd.Timestamp(past.index[-1])).days > 10:
        return None
    return round((s.iloc[-1] / past.iloc[-1] - 1) * 100, 2)


def build_cds_board(cds):
    # 'CDS 단계' 표: 기록된 회사마다 가장 최근 CDS(같은 날이면 마지막 줄 = 종가)·단계(config.CDS_TIERS)·우리 기록 중 최고. CDS 높은 순
    names = {t["ticker"]: t["name"] for t in config.TICKERS} | config.CDS_EXTRA
    rows = []
    for tk, nm in names.items():
        c = cds[cds["ticker"] == tk]
        if not len(c):
            continue
        last, mx = c.iloc[-1], c.loc[c["bp"].idxmax()]
        rows.append({"ticker": tk, "name": nm, "bp": float(last["bp"]), "date": last["date"], "src": last["source_url"],
                     "tier": next(n for lo, n in config.CDS_TIERS if last["bp"] >= lo), "max": float(mx["bp"]), "max_date": mx["date"],
                     "risk": risk_level(float(last["bp"]), last["date"], None, None)[0],  # 종목 카드 없는 회사는 CDS만으로 색
                     # 비교 차트용 기록 전체(날짜당 1개, 같은 날 여러 기사면 마지막 줄)
                     "x": list(c.drop_duplicates("date", keep="last")["date"]), "y": [float(v) for v in c.drop_duplicates("date", keep="last")["bp"]]})
    return {"tiers": config.CDS_TIERS, "rows": sorted(rows, key=lambda r: -r["bp"])}


def risk_level(cds_bp, cds_date, spread_bp, m1):
    R = config.RISK
    level = 0
    reasons = []
    if cds_bp is not None and cds_date:
        age = (datetime.now(KST).date() - datetime.strptime(cds_date, "%Y-%m-%d").date()).days
        if age <= R["cds_max_age_days"]:
            if cds_bp >= R["cds_red"]:
                level = 2; reasons.append(f"CDS {cds_bp:.0f}bp ≥ {R['cds_red']}")
            elif cds_bp >= R["cds_yellow"]:
                level = max(level, 1); reasons.append(f"CDS {cds_bp:.0f}bp ≥ {R['cds_yellow']}")
    if spread_bp is not None:
        if spread_bp >= R["spread_red"]:
            level = 2; reasons.append(f"스프레드 {spread_bp:.0f}bp ≥ {R['spread_red']}")
        elif spread_bp >= R["spread_yellow"]:
            level = max(level, 1); reasons.append(f"스프레드 {spread_bp:.0f}bp ≥ {R['spread_yellow']}")
    if m1 is not None:
        if m1 <= R["m1_red"]:
            level = 2; reasons.append(f"1개월 주가 {m1:.1f}%")
        elif m1 <= R["m1_yellow"]:
            level = max(level, 1); reasons.append(f"1개월 주가 {m1:.1f}%")
    return ["green", "yellow", "red"][level], reasons


def _series(s):
    s = s.dropna().sort_index()
    return {"x": list(s.index), "y": [round(float(v), 3) for v in s.values], "chg4w": change_4w(s)}


def build_dram():
    out = []
    wk_path, dl_path = os.path.join(DATA, "dram_weekly.csv"), os.path.join(DATA, "dram_daily.csv")
    wk = pd.read_csv(wk_path) if os.path.exists(wk_path) else pd.DataFrame(columns=["date", "chip", "usd", "source_url"])
    dl = pd.read_csv(dl_path) if os.path.exists(dl_path) else pd.DataFrame(columns=["date", "item", "usd"])
    news_path = os.path.join(BASE, "dram_log.csv")
    news = pd.read_csv(news_path, dtype=str).fillna("") if os.path.exists(news_path) else pd.DataFrame(
        columns=["date", "item", "usd", "source_url", "note"])
    news = news[news["source_url"].str.startswith("http")]
    news["usd"] = pd.to_numeric(news["usd"], errors="coerce")
    specs = [
        ("DXI", "DXI 지수 (D램 전체 가격지수)", "DRAMeXchange 첫 화면 공개값(2026-10-16부터 매일 자동 기록, 과거치는 유료)"),
        ("DDR5 16Gb", "DDR5 16Gb 현물 (2Gx8, 현재 주력)", "DRAMeXchange 일별 시세(2026-10-16부터 자동 기록) + 뉴스 인용 수치"),
        ("DDR4 8Gb", "DDR4 8Gb 현물 (1Gx8, 과거 기준칩)",
         "TrendForce 주간 'Memory Spot Price Update' 기사(2024-11까지 2666MT/s, 이후 3200MT/s 기준) + DRAMeXchange 일별 시세"),
    ]
    for item, label, src in specs:
        parts = []
        if item == "DDR4 8Gb" and len(wk):
            parts.append(pd.Series(wk["usd"].values, index=wk["date"].values))
        d = dl[dl["item"] == item]
        if len(d):
            parts.append(pd.Series(d["usd"].values, index=d["date"].values))
        n = news[news["item"] == item]
        if len(n):
            parts.append(pd.Series(n["usd"].values, index=n["date"].values))
        if not parts:
            continue
        s = pd.concat(parts)
        s = s[~s.index.duplicated(keep="last")].sort_index()
        ser = _series(s)
        # 작년 같은 때 대비, 석 달 전 대비, 한 달 전 대비
        yoy, qoq, mom = change_n(s, 365, 14), change_n(s, 91, 14), change_n(s, 30, 10)
        entry = {"item": item, "label": label, "source": src, **ser,
                 "last": ser["y"][-1], "last_date": ser["x"][-1],
                 "m1": pct_change(s, 30), "m3": pct_change(s, 91),
                 "yoy": yoy, "qoq": qoq, "mom": mom, "yoy_last": yoy[-1], "qoq_last": qoq[-1], "mom_last": mom[-1]}
        # 같은 칩의 계약(고정거래)가격을 함께 표시: 시세표 자동 기록 + dram_log.csv(증권사 글 등) 기록
        c = pd.concat([dl[dl["item"] == item + " 계약"][["date", "usd"]], news[news["item"] == item + " 계약"][["date", "usd"]]])
        c = c.drop_duplicates("date", keep="last").sort_values("date")
        if len(c):
            entry["contract"] = {"x": list(c["date"]), "y": [float(v) for v in c["usd"]]}
        out.append(entry)
    return out


def _money_eras(ks, kp):
    # 시기별 숫자(README): 시작 = 그 시기 직전 거래일 값(시기끼리 이어지게), 끝·최고·최저 = 그 기간 일별 값 그대로.
    # 반대매매는 하루 최대·하루 평균(억원)·합계(조원), 코스피는 기간 안 가장 깊은 하락폭·하루 최대 하락
    last_day = ks.index[-1]
    out = []
    for s, e, name in config.MONEY_ERAS:
        e = e or last_day
        pe = kp.index[-1] if e == last_day else e  # 지금 시기의 코스피는 금투협(하루 늦음)보다 하루 더 최신
        w, p = ks.loc[s:e], kp.loc[s:pe]
        if w.empty or p.empty:
            continue

        def span(ser, div, nd, end=e):
            ser = ser.dropna()
            c, before = ser.loc[s:end], ser[ser.index < s]
            st = before.iloc[-1] if len(before) else c.iloc[0]
            return {"start": round(st / div, nd), "end": round(c.iloc[-1] / div, nd),
                    "max": [round(c.max() / div, nd), c.idxmax()], "min": [round(c.min() / div, nd), c.idxmin()]}
        ratio = (ks["credit"] / ks["deposit"] * 100).dropna()
        r = ratio.loc[s:e]
        f = w["forced"].dropna() / 100
        day = (kp.pct_change() * 100).loc[s:pe]
        k = span(kp, 1, 0, pe)
        out.append({"start": s, "end": e, "name": name, "ongoing": e == last_day,
                    "kospi": {**k, "chg": round((k["end"] / k["start"] - 1) * 100, 1),
                              "dd": round(float((p / p.cummax() - 1).min() * 100), 1),
                              "worst": [round(float(day.min()), 2), day.idxmin()]},
                    "deposit": span(ks["deposit"], 1e6, 1), "credit": span(ks["credit"], 1e6, 1),
                    "ratio": {"max": [round(r.max(), 1), r.idxmax()], "min": [round(r.min(), 1), r.idxmin()], "end": round(r.iloc[-1], 1)},
                    "forced": {"max": [int(round(f.max())), f.idxmax()], "avg": int(round(f.mean())), "sum": round(f.sum() / 1e4, 2)}})
    return out


def build_kofia():
    path = os.path.join(DATA, "kofia.csv")
    if not os.path.exists(path):
        return None
    k = pd.read_csv(path, dtype={"date": str}).sort_values("date")
    k = k[k["date"] >= "2015-01-01"]
    num = lambda c, div, nd=1: [None if pd.isna(v) else round(v / div, nd) for v in k[c]]  # noqa: E731
    last = k.dropna(subset=["forced"]).iloc[-1]
    one_y = k[k["date"] >= (pd.Timestamp(last["date"]) - pd.Timedelta(days=365)).strftime("%Y-%m-%d")]
    forced_avg_1y = one_y["forced"].mean()
    yr = last["date"][:4]  # 올해 1월 1일~최신일 반대매매 합계, 작년 1년 합계(백만원 → 조원)
    forced_ytd, forced_prev = (round(k.loc[k["date"].str[:4] == y, "forced"].sum() / 1e6, 2) for y in (yr, str(int(yr) - 1)))

    def peak(col):  # 최근 1년 최고점과 지금의 차이
        row = one_y.loc[one_y[col].idxmax()]
        now = k.dropna(subset=[col]).iloc[-1]
        return {"date": row["date"], "value": round(row[col] / 1e6, 1),
                "chg": round((now[col] / row[col] - 1) * 100, 1)}
    # 지수는 2015년~ (네이버 금융 장기 일별 종가) — 기간 버튼 '전체'와 시기별 흐름에 씀
    idx = {}
    for c in ("kospi", "kosdaq"):
        p = os.path.join(DATA, f"{c}_long.csv")
        if os.path.exists(p):
            s = pd.read_csv(p, dtype={"date": str}).set_index("date")[c]
            idx[c] = s[s.index >= "2015-01-01"]  # 금투협 자료(2015~)와 같은 기간
    kospi = {"x": list(idx["kospi"].index), "y": [round(float(v), 2) for v in idx["kospi"]]} if "kospi" in idx else {"x": [], "y": []}
    # 월별 일평균 반대매매(억원): 그 달 거래일 반대매매금액의 평균. 2023-11부터
    km = k.dropna(subset=["forced"]).copy()
    km = km[km["date"] >= "2023-11-01"]
    mg = (km.assign(m=km["date"].str[:7]).groupby("m")["forced"].mean() / 100).round(0)
    ks = k.set_index("date")
    # 코스닥 신용융자 청산 신호: 하루 감소액(억원)이 기준 이상인 날, 그날과 5거래일 뒤 코스닥
    cq = ks["credit_kosdaq"].dropna()
    dq = (cq.diff() / 100).round(0)
    qp = os.path.join(DATA, "kosdaq.csv")
    q = pd.read_csv(qp, dtype={"date": str}).set_index("date")["kosdaq"] if os.path.exists(qp) else pd.Series(dtype=float)
    liq = []
    for d, v in dq[(dq <= -config.KOSDAQ_LIQ_EOK) & (dq.index >= one_y["date"].iloc[0])].items():
        i = q.index.searchsorted(d)
        p0 = float(q.iloc[i]) if i < len(q) else None
        p5 = float(q.iloc[i + 5]) if i + 5 < len(q) else None
        liq.append({"date": d, "drop": int(-v), "kosdaq": None if p0 is None else round(p0, 1),
                    "after5": None if p5 is None else round((p5 / p0 - 1) * 100, 1)})
    yr_q = cq[cq.index >= one_y["date"].iloc[0]]
    wk = lambda c: None if _level_at(ks[c].dropna(), 7) is None else round(_level_at(ks[c].dropna(), 7) / 1e6, 2)  # noqa: E731
    return {
        "monthly": {"x": list(mg.index), "y": [int(v) for v in mg.values]},
        "liq": {"threshold": config.KOSDAQ_LIQ_EOK, "events": liq, "last_date": cq.index[-1], "last_chg": int(dq.iloc[-1]),
                "balance": round(float(cq.iloc[-1]) / 1e6, 2), "min_1y": {"date": yr_q.idxmin(), "value": round(float(yr_q.min()) / 1e6, 2)},
                "max_1y": {"date": yr_q.idxmax(), "value": round(float(yr_q.max()) / 1e6, 2)}},
        "w1_val": {c: wk(c) for c in ("deposit", "credit", "credit_kospi", "credit_kosdaq")},
        "kospi": kospi,
        "kosdaq": {"x": list(idx["kosdaq"].index), "y": [round(float(v), 2) for v in idx["kosdaq"]]} if "kosdaq" in idx else None,
        "eras": _money_eras(ks, idx["kospi"]) if "kospi" in idx else [],
        # 2019년 이후 코스피가 하루에 가장 크게 빠진 날 5번
        "drops": [{"date": d, "chg": round(v, 2)} for d, v in (idx["kospi"].pct_change() * 100).nsmallest(5).items()] if "kospi" in idx else [],
        "x": list(k["date"]),
        "misu": num("misu", 100, 0),          # 억원
        "forced": num("forced", 100, 0),      # 억원
        "ratio": [None if pd.isna(v) else float(v) for v in k["ratio"]],
        "credit": num("credit", 1e6, 2),      # 조원
        "credit_kospi": num("credit_kospi", 1e6, 4),  # 억원 자리까지(코스피 신용잔고 칸의 전일·1주·1개월 변화)
        "credit_kosdaq": num("credit_kosdaq", 1e6, 4),
        "deposit": num("deposit", 1e6, 2),    # 조원
        "last": {"date": last["date"], "misu": round(last["misu"] / 100), "forced": round(last["forced"] / 100),
                 "ratio": float(last["ratio"]), "credit": round(last["credit"] / 1e6, 2),
                 "deposit": round(last["deposit"] / 1e6, 2), "forced_avg_1y": round(forced_avg_1y / 100),
                 "forced_ytd": forced_ytd, "forced_prev_year": forced_prev,
                 "deposit_peak": peak("deposit"), "credit_peak": peak("credit"),
                 "deposit_w1": pct_change(k.set_index("date")["deposit"], 7),
                 "credit_w1": pct_change(k.set_index("date")["credit"], 7)},
    }


def build_fg():
    path = os.path.join(DATA, "fear_greed.csv")
    if not os.path.exists(path):
        return None
    fg = pd.read_csv(path, dtype={"date": str}).sort_values("date")
    now = json.load(open(os.path.join(DATA, "fear_greed_now.json"), encoding="utf-8"))
    sp_path = os.path.join(DATA, "sp500.csv")
    sp = pd.read_csv(sp_path, dtype={"date": str}).set_index("date")["sp500"] if os.path.exists(sp_path) else pd.Series(dtype=float)
    spd = pd.to_datetime(sp.index)

    def sp_at(d, months):  # d 이후 months개월 뒤(또는 그 직전 거래일) 종가
        t = pd.Timestamp(d) + pd.DateOffset(months=months)
        if len(sp) == 0 or t > spd[-1]:
            return None
        return float(sp[spd <= t].iloc[-1])

    # 10 이하로 떨어진 '구간' 찾기 (10 이하 날들이 30일 안에 이어지면 같은 구간)
    low = fg[fg["score"] <= 10]
    episodes = []
    for d, s in zip(low["date"], low["score"]):
        if episodes and (pd.Timestamp(d) - pd.Timestamp(episodes[-1]["end"])).days <= 30:
            e = episodes[-1]
            e["end"] = d
            if s < e["min"]:
                e["min"], e["min_date"] = s, d
        else:
            episodes.append({"start": d, "end": d, "min": s, "min_date": d})
    runmax = sp.cummax() if len(sp) else sp

    def dd_at(d):  # d일에 S&P500이 직전 최고점(2020년~)보다 몇 % 낮았는지
        m = spd <= pd.Timestamp(d)
        if len(sp) == 0 or not m.any():
            return None
        return round(float(sp[m].iloc[-1] / runmax[m].iloc[-1] - 1) * 100, 1)

    for e in episodes:
        e["dd"] = dd_at(e["min_date"])
        base = sp_at(e["start"], 0)
        e["sp_start"] = base
        for m in (3, 6, 12):
            v = sp_at(e["start"], m)
            e[f"r{m}"] = round((v / base - 1) * 100, 1) if base and v else None
    return {"now": now, "x": list(fg["date"]), "y": [float(v) for v in fg["score"]], "episodes": episodes}


def _level_at(s, days):
    """마지막 날짜의 days일 전(또는 그 직전 거래일) 값. 7일 넘게 공백이면 None"""
    idx = pd.to_datetime(s.index)
    t = idx[-1] - pd.Timedelta(days=days)
    m = idx <= t
    if not m.any() or (t - idx[m][-1]).days > 7:
        return None
    return float(s[m].iloc[-1])


POS_KR = [("chief executive", "CEO"), ("chief financial", "CFO"), ("chief operating", "COO"), ("chief technology", "CTO"),
          ("president", "사장"), ("general counsel", "법무책임자"), ("director", "이사"), ("officer", "임원")]


def _pos_kr(p):
    s = (p or "").lower()
    for k, v in POS_KR:
        if k in s:
            return v
    return p or "기타"


def build_insider(tk, ins):
    """종목 하나의 내부자 매수·매도 요약 (없으면 None)"""
    if ins is None:
        return None
    df = ins[(ins["ticker"] == tk) & (ins["kind"].isin(["sale", "purchase"]))].copy()
    if df.empty:
        return {"rows": 0, "first": None}
    price = df["text"].str.extract(r"price ([\d.]+)(?: - ([\d.]+))?").astype(float)
    avg = price.mean(axis=1)
    df["amount"] = df["value"].where(df["value"].notna() & (df["value"] > 0), df["shares"] * avg)
    df["pos"] = df["position"].map(_pos_kr)
    today = datetime.now(KST).date()
    c90 = (today - timedelta(days=90)).isoformat()
    r90 = df[df["date"] >= c90]
    sell, buy = r90[r90["kind"] == "sale"], r90[r90["kind"] == "purchase"]
    cxo = r90[r90["pos"].isin(["CEO", "CFO"])]
    df["month"] = df["date"].str[:7]
    mon = df.groupby(["month", "kind"])["amount"].sum().unstack(fill_value=0)
    months = pd.period_range(df["month"].min(), today.strftime("%Y-%m"), freq="M").strftime("%Y-%m")
    mon = mon.reindex(months, fill_value=0)
    allrows = ins[ins["ticker"] == tk]
    recent = df.sort_values("date", ascending=False).head(10)
    return {
        "rows": int(len(allrows)), "first": allrows["date"].min(), "last": allrows["date"].max(),
        "sell90": round(float(sell["amount"].sum())), "sell90_n": int(len(sell)), "sell90_people": int(sell["insider"].nunique()),
        "buy90": round(float(buy["amount"].sum())), "buy90_n": int(len(buy)),
        "cxo_sell90": round(float(cxo[cxo["kind"] == "sale"]["amount"].sum())),
        "cxo_buy90": round(float(cxo[cxo["kind"] == "purchase"]["amount"].sum())),
        "cxo_n": int(len(cxo)),
        "months": list(months),
        "m_sell": [round(float(mon["sale"].get(m, 0)) / 1e6, 2) if "sale" in mon else 0 for m in months],
        "m_buy": [round(float(mon["purchase"].get(m, 0)) / 1e6, 2) if "purchase" in mon else 0 for m in months],
        "recent": [{"date": r["date"], "name": r["insider"].title(), "pos": r["pos"], "kind": r["kind"],
                    "shares": int(r["shares"]), "amount": None if pd.isna(r["amount"]) else round(float(r["amount"])),
                    "indirect": r["ownership"] == "I"} for _, r in recent.iterrows()],
    }


def build_silicon():
    path = os.path.join(DATA, "silicon.csv")
    if not os.path.exists(path):
        return None
    sd = pd.read_csv(path, dtype={"date": str})
    out = []
    for name in SILICON_SERIES.values():
        g = sd[sd["series"] == name].sort_values("date")
        if g.empty:
            continue
        s = pd.Series(g["price"].values, index=g["date"].values)
        out.append({"name": name, "x": list(s.index), "y": [float(v) for v in s.values],
                    "last": float(s.iloc[-1]), "last_date": s.index[-1],
                    "w1": pct_change(s, 7), "m1": pct_change(s, 30)})
    return out


def build_nebius():
    path = os.path.join(DATA, "nebius_spot.csv")
    if not os.path.exists(path):
        return None
    n = pd.read_csv(path)
    n["t"] = pd.to_datetime(n["time"])
    out = []
    for model in ["B300", "B200", "H200", "H100"]:
        g = n[n["model"] == model]
        if g.empty:
            continue
        avg = g.groupby("t")["usd"].mean().sort_index()  # 지역 평균
        # 30일이 넘게 쌓이면 화면은 일별 평균으로 (데이터 가볍게)
        ser = avg if (avg.index[-1] - avg.index[0]).days <= 35 else avg.resample("D").mean().dropna()
        last_t = avg.index[-1]
        past = avg[avg.index <= last_t - pd.Timedelta(days=7)]
        cur = g[g["t"] == last_t]
        out.append({"model": model, "x": [t.strftime("%Y-%m-%d %H:%M") for t in ser.index], "y": [round(float(v), 3) for v in ser.values],
                    "last": round(float(avg.iloc[-1]), 2), "last_time": last_t.strftime("%Y-%m-%d %H:%M"),
                    "min": round(float(cur["usd"].min()), 2), "max": round(float(cur["usd"].max()), 2), "regions": int(cur["region"].nunique()),
                    "d7": None if past.empty else round((float(avg.iloc[-1]) / float(past.iloc[-1]) - 1) * 100, 1)})
    return out


def build_adr():
    path = os.path.join(DATA, "adr.csv")
    if not os.path.exists(path):
        return None
    a = pd.read_csv(path, dtype={"date": str})
    out = {}
    for market in ("kospi", "kosdaq"):
        g = a[a["market"] == market].sort_values("date")
        ip = os.path.join(DATA, f"{market}.csv")
        idx = {"x": [], "y": []}
        if os.path.exists(ip):
            k = pd.read_csv(ip, dtype={"date": str})
            idx = {"x": list(k["date"]), "y": [round(float(v), 2) for v in k[market]]}
        out[market] = {"x": list(g["date"]), "y": [round(float(v), 2) for v in g["adr"]], "index": idx,
                       "recent": [{"date": d, "adr": round(float(v), 1)} for d, v in zip(g["date"].tail(10), g["adr"].tail(10))]}
    return out


def build_opinions():
    path = os.path.join(BASE, "opinion_log.csv")
    if not os.path.exists(path):
        return None
    o = pd.read_csv(path, dtype=str).fillna("")
    o = o[o["source_url"].str.startswith("http")].sort_values("date", ascending=False, kind="stable")
    cut = (datetime.now(KST).date() - timedelta(days=60)).isoformat()
    recent = o[o["date"] >= cut]
    return {"rows": o.to_dict("records"),
            "count60": {s: int((recent["stance"] == s).sum()) for s in ("강세", "중립", "약세")}}


def build_arr():
    path = os.path.join(BASE, "arr_log.csv")
    if not os.path.exists(path):
        return None
    a = pd.read_csv(path, dtype=str).fillna("")
    a = a[a["source_url"].str.startswith("http")]  # 출처 없는 숫자는 쓰지 않음
    a["arr_b"] = pd.to_numeric(a["arr_b"], errors="coerce")
    a = a.dropna(subset=["arr_b"]).sort_values("date", kind="stable")
    return [{"company": c, "rows": g[["date", "arr_b", "kind", "source_url", "note"]].to_dict("records")}
            for c, g in a.groupby("company", sort=False)]


def build_vix():
    path = os.path.join(DATA, "vix.csv")
    if not os.path.exists(path):
        return None
    v = pd.read_csv(path, dtype={"date": str}).sort_values("date")
    s = v.set_index("date")["vix"]
    yr = s[pd.to_datetime(s.index) >= pd.Timestamp(s.index[-1]) - pd.Timedelta(days=365)]
    # 마감 30 이상 구간마다 꼭대기. 30 이상인 날 사이가 60거래일 넘게 벌어지면 새 구간 (README)
    spikes, last_i = [], -999
    for i, (d, a) in enumerate(s.items()):
        if a < 30:
            continue
        if i - last_i > 60:
            spikes.append({"start": d, "date": d, "value": round(float(a), 1)})
        elif a > spikes[-1]["value"]:
            spikes[-1].update(date=d, value=round(float(a), 1))
        last_i = i
    # 'VIX vs S&P500' 긴 그림(2006~)용 S&P500 주 단위 종가(금요일 + 마지막 날)
    spx = None
    hp, cp = os.path.join(DATA, "sp500_1950.csv"), os.path.join(DATA, "sp500.csv")
    if os.path.exists(hp) and os.path.exists(cp):
        p = pd.concat([pd.read_csv(hp, dtype={"date": str}), pd.read_csv(cp, dtype={"date": str})]).drop_duplicates("date", keep="last").sort_values("date")
        p = p[p["date"] >= "2006-01-01"].set_index("date")["sp500"]
        w = pd.Series(p.values, index=pd.to_datetime(p.index)).resample("W-FRI").last().dropna()
        spx = {"x": [d.strftime("%Y-%m-%d") for d in w.index[:-1]] + [p.index[-1]], "y": [round(float(a), 2) for a in w.values[:-1]] + [round(float(p.iloc[-1]), 2)]}
    return {"x": list(s.index), "y": [round(float(a), 2) for a in s.values], "spikes": spikes, "spx": spx,
            "last": round(float(s.iloc[-1]), 2), "last_date": s.index[-1], "prev": round(float(s.iloc[-2]), 2),
            "max_1y": {"date": yr.idxmax(), "value": round(float(yr.max()), 1)},
            "days_above_20_1y": int((yr >= 20).sum()), "days_1y": int(len(yr))}


def build_real10y():
    path = os.path.join(DATA, "real10y.csv")
    if not os.path.exists(path):
        return None
    d = pd.read_csv(path, dtype={"date": str}).dropna().sort_values("date")  # 세 값이 다 있는 날만(그래야 10년물 = 실질 + 기대 인플레이션이 맞음)
    return {"x": list(d["date"]), **{c: [round(float(v), 2) for v in d[c]] for c in REAL10Y}}


def build_vkospi():
    path = os.path.join(DATA, "vkospi.csv")
    if not os.path.exists(path):
        return None
    s = pd.read_csv(path, dtype={"date": str}).sort_values("date").set_index("date")["vkospi"]
    if len(s) < 2:
        return None
    yr = s[pd.to_datetime(s.index) >= pd.Timestamp(s.index[-1]) - pd.Timedelta(days=365)]
    return {"x": list(s.index), "y": [round(float(a), 2) for a in s.values],
            "last": round(float(s.iloc[-1]), 2), "last_date": s.index[-1], "prev": round(float(s.iloc[-2]), 2),
            "max_1y": {"date": yr.idxmax(), "value": round(float(yr.max()), 2)}, "since": s.index[0]}


def build_mdd():
    path = os.path.join(DATA, "kospi_long.csv")
    if not os.path.exists(path):
        return None
    s = pd.read_csv(path, dtype={"date": str}).set_index("date")["kospi"]
    peak = s.cummax()
    dd = (s / peak - 1) * 100
    # 화면용은 주 단위(그 주에서 가장 깊이 빠진 날)로 줄임 — 바닥값은 그대로 남음
    di = pd.Series(dd.values, index=pd.to_datetime(dd.index))
    wk = di.resample("W-FRI").min().dropna()
    x = [d.strftime("%Y-%m-%d") for d in wk.index[:-1]] + [dd.index[-1]]
    # 하락기 = 최고점을 새로 찍은 날부터 다음 최고점 전까지. 그 안의 가장 깊은 바닥이 '큰 폭락'이면 기록
    grp = (s >= peak).cumsum()
    big, recent = [], []
    di_s = pd.Series(s.values, index=pd.to_datetime(s.index))
    since20 = (pd.Timestamp(s.index[-1]) - pd.DateOffset(years=20)).strftime("%Y-%m-%d")

    def after(b, months):  # 바닥 날짜에서 n달 뒤(그날 또는 다음 거래일) 종가까지 변화율(%)
        later = di_s[pd.Timestamp(b) + pd.DateOffset(months=months):]
        return round(float(later.iloc[0] / s[b] - 1) * 100, 1) if len(later) else None
    for g, part in dd.groupby(grp):
        if part.min() <= -10 and part.index[0] >= since20:  # 최근 20년, 10% 넘게 빠진 하락기
            b = part.idxmin()
            nxt = grp[grp == g + 1]
            recent.append({"peak_date": part.index[0], "peak": float(s[part.index[0]]), "date": b, "low": float(s[b]),
                           "mdd": round(float(part.min()), 1), "recovered": nxt.index[0] if len(nxt) else None,
                           "after": {k: after(b, n) for k, n in (("1m", 1), ("3m", 3), ("6m", 6), ("1y", 12))}})
        if part.min() <= -config.KOSPI_MDD_BIG and g < grp.iloc[-1]:  # 지금 진행 중인 하락기는 cur_low로 따로
            b = part.idxmin()
            nxt = grp[grp == g + 1]
            big.append({"date": b, "mdd": round(float(part.min()), 1), "peak_date": part.index[0],
                        "peak": float(s[part.index[0]]), "low": float(s[b]),
                        "name": config.KOSPI_MDD_NAMES.get(b[:4], ""),
                        "recovered": nxt.index[0] if len(nxt) else None})
    now = float(dd.iloc[-1])
    cur = dd[grp == grp.iloc[-1]]
    zone = next(n for lim, n in config.KOSPI_MDD_ZONES if -now < lim)
    return {"x": x, "y": [round(float(v), 1) for v in wk.values[:-1]] + [round(now, 1)],
            "last": round(now, 1), "last_date": dd.index[-1], "close": float(s.iloc[-1]),
            "peak": float(peak.iloc[-1]), "peak_date": s[s == peak.iloc[-1]].index[0],
            "cur_low": {"date": cur.idxmin(), "mdd": round(float(cur.min()), 1), "low": float(s[cur.idxmin()])},
            "zone": zone, "zones": config.KOSPI_MDD_ZONES, "big": big, "recent": recent, "big_cut": config.KOSPI_MDD_BIG,
            "deeper_pct": round(float((dd < now).mean() * 100), 1), "since": dd.index[0]}


def build_tv():
    path = os.path.join(DATA, "trading_value.csv")
    if not os.path.exists(path):
        return None
    t = pd.read_csv(path, dtype={"date": str}).set_index("date").sort_index()
    a = t[["kospi", "kosdaq"]].rolling(5).mean() / 1e6  # 5거래일 평균, 백만원 → 조원
    yr = a[pd.to_datetime(a.index) >= pd.Timestamp(a.index[-1]) - pd.Timedelta(days=365)]
    out = {"x": list(t.index), "last_date": t.index[-1], "url": "https://finance.daum.net/domestic/kospi"}
    r2 = lambda s: [None if pd.isna(v) else round(float(v), 2) for v in s]
    for c in ("kospi", "kosdaq"):
        pk = yr[c].idxmax()
        after = yr[c][pk:]  # 최근 1년 최고점 이후 가장 낮았던 5일 평균 = '거래대금 바닥'
        low = after.idxmin()
        out[c] = {"avg5": r2(a[c]), "idx": r2(t[c + "_idx"]), "last": round(float(a[c].iloc[-1]), 2),
                  "day": round(float(t[c].iloc[-1]) / 1e6, 2), "day_prev": round(float(t[c].iloc[-2]) / 1e6, 2),
                  "idx_chg": round(float(t[c + "_idx"].iloc[-1] / t[c + "_idx"].iloc[-2] - 1) * 100, 2),
                  "peak": {"date": pk, "value": round(float(yr[c].max()), 2)},
                  "low": {"date": low, "value": round(float(after.min()), 2)},
                  "new_low": bool(low in a.index[-5:])}  # 바닥이 최근 5거래일 안에 생겼으면 '바닥을 새로 깨는 중'
    # 코스닥 하루 거래대금(조원)과 달마다 하루 평균(= 그 달 거래일 거래대금 합 ÷ 거래일 수) — '코스닥 하루 거래대금' 그림(26.11.30)
    q = (t["kosdaq"] / 1e6).dropna()
    m = q.groupby(q.index.str[:7])
    ms = m.mean()
    out["kosdaq"].update({"daily": r2(t["kosdaq"] / 1e6),
                          "month": {"x": list(ms.index), "y": r2(ms), "n": [int(v) for v in m.size()]}})
    return out


def build_wti():
    path = os.path.join(DATA, "wti.csv")
    if not os.path.exists(path):
        return None
    s = pd.read_csv(path, dtype={"date": str}).sort_values("date").set_index("date")["wti"]
    di = pd.to_datetime(s.index)
    yr = s[di >= di[-1] - pd.Timedelta(days=365)]
    m1 = s[di <= di[-1] - pd.Timedelta(days=30)]
    return {"x": list(s.index), "y": [round(float(a), 2) for a in s.values],
            "last": round(float(s.iloc[-1]), 2), "last_date": s.index[-1], "prev": round(float(s.iloc[-2]), 2),
            "m1": round(float(s.iloc[-1] / m1.iloc[-1] - 1) * 100, 1) if len(m1) else None,
            "max_1y": {"date": yr.idxmax(), "value": round(float(yr.max()), 2)},
            "min_1y": {"date": yr.idxmin(), "value": round(float(yr.min()), 2)}}


def build_usmkt():
    # 2020년~ 차트(화면 기간 버튼으로 자름) + 지금 값, 전일·1주 전·1달 전 대비 변화(금리는 %p 차이, 나머지는 %), 환율은 최고점 대비 하락률
    out = {}
    for fname, col in [("sp500.csv", "sp500"), ("dow.csv", "dow"), ("us10y.csv", "us10y"), ("dxy.csv", "dxy"), ("usdkrw.csv", "usdkrw"),
                      ("kospi_long.csv", "kospi"), ("kosdaq_long.csv", "kosdaq"), ("nasdaq.csv", "nasdaq"), ("sox.csv", "sox"), ("rut.csv", "rut"),
                      ("gold.csv", "gold"), ("btc.csv", "btc")]:  # 코스피·코스닥 = 네이버 금융 일별 종가(1990·1996년~)
        path = os.path.join(DATA, fname)
        if not os.path.exists(path):
            continue
        s = pd.read_csv(path, dtype={"date": str}).sort_values("date").set_index("date")[col].dropna()
        hp = os.path.join(DATA, "sp500_1950.csv")
        if col == "sp500" and os.path.exists(hp):  # 고점 대비 하락률 칸의 '자료 전체'용: 1985년~(나스닥과 같은 출발, 26.11.24 사용자 요청)
            h = pd.read_csv(hp, dtype={"date": str}).set_index("date")["sp500"].dropna()
            s = pd.concat([h[(h.index >= "1985-01-01") & (h.index < s.index[0])], s])
        di, end = pd.to_datetime(s.index), pd.to_datetime(s.index[-1])
        last = float(s.iloc[-1])

        def chg(before):
            b = s[di <= before]
            if not len(b):
                return None
            return round(last - float(b.iloc[-1]), 3) if col == "us10y" else round((last / float(b.iloc[-1]) - 1) * 100, 2)
        o = {"x": list(s.index), "y": [round(float(a), 2) for a in s.values],"last": round(last, 3), "last_date": s.index[-1],
             "d1": chg(pd.to_datetime(s.index[-2])), "w1": chg(end - pd.DateOffset(weeks=1)), "m1": chg(end - pd.DateOffset(months=1))}
        if col in ("sp500", "dow", "QQQ", "SOXX", "nasdaq", "sox", "rut", "kospi", "kosdaq"):  # 토스증권과 같게: 5일 = 5거래일 전 종가, 1·3개월 = 오늘(한국 날짜)에서 30·90일 전 그날(쉬는 날이면 그 전 거래일) 종가
            today = pd.Timestamp(datetime.now(KST).date())
            o.update(d5=chg(pd.to_datetime(s.index[-6])), m1=chg(today - pd.Timedelta(days=30)), m3=chg(today - pd.Timedelta(days=90)))
        if col == "usdkrw":
            o["peak"] = {"date": s.idxmax(), "value": round(float(s.max()), 2)}
            o["mdd"] = round((last / float(s.max()) - 1) * 100, 2)
        out[col.lower()] = o
    return out or None


def build_ism():
    # ISM 제조업지수 달마다 + SK하이닉스·삼성전자 분기 영업이익률(= 영업이익 ÷ 매출, DART 연결) 같은 날짜축에
    p = os.path.join(DATA, "ism_mfg.csv")
    if not os.path.exists(p):
        return None
    d = pd.read_csv(p, dtype={"month": str}).sort_values("month")
    nz = lambda v: [None if pd.isna(a) else float(a) for a in v]
    last = d.iloc[-1]
    out = {"x": [m + "-01" for m in d["month"]], "url": list(d["source_url"]), **{k: nz(d[k]) for k, _ in ISM_COLS},
           "dir": last.get("pmi_dir"), "rate": last.get("pmi_rate"), "trend": None if pd.isna(last.get("pmi_trend")) else int(last["pmi_trend"]),
           "prev": None if pd.isna(last.get("pmi_prev")) else float(last["pmi_prev"])}
    mid = {"Q1": "02-15", "Q2": "05-15", "Q3": "08-15", "Q4": "11-15"}  # 분기 가운데 달에 점
    for k in ("hynix", "samsung"):
        qp = os.path.join(DATA, f"{k}_quarterly.csv")
        if os.path.exists(qp):
            q = pd.read_csv(qp, dtype={"quarter": str, "rcept_no": str}).dropna(subset=["op_income"]).sort_values("quarter")
            out[k] = {"x": [f"{s[:4]}-{mid[s[4:]]}" for s in q["quarter"]], "q": [f"{s[2:4]}년 {s[5]}분기" for s in q["quarter"]],
                      "y": [round(o / r * 100, 1) for o, r in zip(q["op_income"], q["revenue"])],
                      "url": [f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={n}" for n in q["rcept_no"]]}
    return out


def build_hynix_inv():
    # 재고일수(주) = 분기 말 재고자산 ÷ 그 분기 매출 × 13주 (하나증권 'SK하이닉스 재고일수 추이'와 같은 방식, README)
    path = os.path.join(DATA, "hynix_quarterly.csv")
    if not os.path.exists(path):
        return None
    d = pd.read_csv(path, dtype={"quarter": str, "rcept_no": str}).sort_values("quarter")
    d = d[d["quarter"] >= "2019"]  # 영업이익률용으로 2016년부터 받지만 재고일수 차트는 전처럼 2019년~
    jo = lambda c: [round(v / 1e12, 2) for v in d[c]]
    return {"q": [f"{s[2:4]}.{s[5]}Q" for s in d["quarter"]], "revenue": jo("revenue"), "inventory": jo("inventory"),
            "weeks": [round(i / r * 13, 1) for i, r in zip(d["inventory"], d["revenue"])],
            "url": [f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={n}" for n in d["rcept_no"]]}


# ---------- 주식 공급: 미국 기업 주식 순발행(연준) · 미국 IPO(나스닥 IPO 달력) ----------
def fetch_equity_supply():
    # 순발행 = 새로 찍은 주식(IPO·증자) − 사라진 주식(자사주 매입·현금 인수합병). 연준 자금순환표(Z.1) 미국 비금융 기업, 분기 합계(백만 달러)
    net = fred_series("BOGZ1FU103164103Q", "1946-01-01") / 100  # fred_series는 %→bp(×100)로 돌려주므로 되돌림. 연준 자료는 1946년 4분기부터
    net.rename("usd_mil").rename_axis("date").to_csv(os.path.join(DATA, "us_equity_net.csv"))
    # IPO: 나스닥 IPO 달력에서 공모가가 정해진(priced) 건. 처음엔 2000년부터 채우고, 이후엔 지난달~다음 달만 다시 받음
    path, upath = os.path.join(DATA, "us_ipo.csv"), os.path.join(DATA, "us_ipo_upcoming.csv")
    old = pd.read_csv(path, dtype={"deal": str, "date": str}) if os.path.exists(path) else None
    if old is not None and old["date"].min() > "2008-12-31":
        old = None
    this = pd.Period(datetime.now(KST).strftime("%Y-%m"), "M")
    usd = lambda s: float(s.replace("$", "").replace(",", "")) if s else None
    day = lambda s: pd.to_datetime(s, format="%m/%d/%Y").strftime("%Y-%m-%d")
    rows, up = [], []
    for m in pd.period_range("2000-01" if old is None else this - 1, this + 1, freq="M"):
        d = requests.get(f"https://api.nasdaq.com/api/ipo/calendar?date={m}", headers={**BROWSER_UA, "Accept": "application/json"},
                         timeout=30).json()["data"]
        for r in (d.get("priced") or {}).get("rows") or []:
            rows.append({"deal": r["dealID"], "date": day(r["pricedDate"]), "name": r["companyName"],
                         "ticker": r["proposedTickerSymbol"], "usd": usd(r["dollarValueOfSharesOffered"])})
        for r in ((d.get("upcoming") or {}).get("upcomingTable") or {}).get("rows") or []:
            up.append({"date": day(r["expectedPriceDate"]), "name": r["companyName"], "ticker": r["proposedTickerSymbol"],
                       "price": r["proposedSharePrice"], "usd": usd(r["dollarValueOfSharesOffered"])})
        time.sleep(0.5)
    df = pd.DataFrame(rows)
    if old is not None:
        df = pd.concat([old, df]).drop_duplicates("deal", keep="last")
    df.sort_values(["date", "deal"]).to_csv(path, index=False)
    pd.DataFrame(up, columns=["date", "name", "ticker", "price", "usd"]).drop_duplicates().to_csv(upath, index=False)  # 예정 목록은 매번 새로


def build_equity_supply():
    # 순발행은 분기 그대로(억 달러). IPO는 달마다 공모 금액 합계(억 달러)·건수, 올해 누적 = 1월~지금 합계 (README)
    np_, ip, upath = (os.path.join(DATA, f) for f in ("us_equity_net.csv", "us_ipo.csv", "us_ipo_upcoming.csv"))
    if not os.path.exists(np_) or not os.path.exists(ip):
        return None
    n = pd.read_csv(np_, dtype={"date": str})
    i = pd.read_csv(ip, dtype={"date": str})
    i["m"] = i["date"].str[:7]
    months = [str(p) for p in pd.period_range(i["m"].min(), datetime.now(KST).strftime("%Y-%m"), freq="M")]
    g = i.groupby("m")["usd"].agg(["sum", "count"]).reindex(months, fill_value=0)
    yr = datetime.now(KST).year
    ysum = lambda y: (round(i.loc[i["date"].str[:4] == str(y), "usd"].sum() / 1e8), int((i["date"].str[:4] == str(y)).sum()))
    u = pd.read_csv(upath, dtype=str).fillna("") if os.path.exists(upath) else pd.DataFrame()
    if len(u):  # 예정일이 며칠 지난 건 빼기(가격이 정해지면 위 priced 쪽으로 옮겨 감)
        u = u[u["date"] >= (datetime.now(KST) - timedelta(days=3)).strftime("%Y-%m-%d")]
    # 달마다 공모 금액 큰 3곳(막대를 누르면 화면에 회사 이름, 26.11.24 사용자 요청)
    top = {m: [[r["name"], r["ticker"], round(r["usd"] / 1e8, 1)] for _, r in d.nlargest(3, "usd").iterrows()]
           for m, d in i.dropna(subset=["usd"]).fillna({"ticker": ""}).groupby("m")}
    return {"net": {"x": list(n["date"]), "y": [round(v / 100) for v in n["usd_mil"]]},
            "ipo": {"x": [m + "-01" for m in months], "y": [round(v / 1e8, 1) for v in g["sum"]], "n": [int(c) for c in g["count"]],
                    "top": [top.get(m, []) for m in months]},
            "ytd": ysum(yr), "prev": ysum(yr - 1), "year": yr,
            "upcoming": u.sort_values("date").to_dict("records") if len(u) else []}


def _steps(s):
    # 기준금리처럼 계단 모양인 값 → 바뀐 날만 [날짜, 값] (바뀐 날엔 이전 값·새 값 두 점이라 선이 계단으로 그려짐)
    out, prev = [], None
    for d, v in s.items():
        if prev is None:
            out.append([d, v])
        elif v != prev:
            out += [[d, prev], [d, v]]
        prev = v
    return out


def build_policy():
    # 미국 기준금리 목표 범위(FRED) · 한국 기준금리(한국은행) — 시장 탭 '1. 금리'의 국채 금리 아래 칸
    out = {}
    up, lo = _csv_series("rate_fedupper.csv", "fedupper"), _csv_series("rate_fedlower.csv", "fedlower")
    if up is not None and lo is not None:
        h = _steps(up.round(2))
        h.append([up.index[-1], round(float(up.iloc[-1]), 2)])
        out["us"] = {"latest": round(float(up.iloc[-1]), 2), "lower": round(float(lo.iloc[-1]), 2), "date": up.index[-1], "hist": h,
                     "source": "FRED (DFEDTARU·DFEDTARL)"}
    kr = _csv_series("kr_base_rate.csv", "rate")
    if kr is not None:
        today = datetime.now(KST).strftime("%Y-%m-%d")
        h = _steps(kr)
        h.append([today, float(kr.iloc[-1])])
        out["kr"] = {"latest": float(kr.iloc[-1]), "date": kr.index[-1], "hist": h, "source": "한국은행", "url": KR_BASE_URL}
    for k, f, c, src in (("eu", "rate_ecb.csv", "ecb", "FRED (ECBDFR, 예금금리)"), ("jp", "rate_boj.csv", "boj", "BIS 정책금리 통계")):
        s = _csv_series(f, c)
        if s is not None:
            out[k] = {"latest": round(float(s.iloc[-1]), 2), "date": s.index[-1], "hist": _steps(s.round(2)) + [[s.index[-1], round(float(s.iloc[-1]), 2)]], "source": src}
    ts = _csv_series("rate_t10y2y.csv", "t10y2y")
    if ts is not None:
        out["t10y2y"] = {"latest": round(float(ts.iloc[-1]), 2), "date": ts.index[-1]}
    return out or None


def _fw_chain(px, t, effr, upper):
    """CME FedWatch 방식: 회의마다 기준금리(목표 범위 위쪽) 확률 분포.
    px = {"YYYY-MM": 그 달 평균 예상 금리(100 − 선물가격)}. 회의 다음 달에 회의가 없으면 그 달 값이 곧 회의 뒤 금리,
    아니면 회의 달 평균 = (회의일까지 일수 × 회의 전 금리 + 나머지 일수 × 회의 뒤 금리) ÷ 그 달 일수 를 풀어서 구함.
    회의 뒤 − 회의 전 변화를 25bp 단위 둘로 나눠(예: +0.82번 → 0번 18%·1번 82%) 앞 회의 분포에 곱해 나감"""
    mmonths = {d[:7] for d in config.FOMC_DATES}
    dist, rb, out = {round(upper, 2): 1.0}, effr, []
    for ds in [d for d in config.FOMC_DATES if d > t]:
        D = pd.Timestamp(ds)
        ym, nxt = ds[:7], (D + pd.offsets.MonthBegin(1)).strftime("%Y-%m")
        if nxt not in mmonths and nxt in px:
            ra = px[nxt]
        elif ym in px:
            N = D.days_in_month
            ra = (px[ym] - D.day / N * rb) / ((N - D.day) / N)
        else:
            break
        step = (ra - rb) / 0.25
        k = int(step // 1)
        p = step - k
        nd = {}
        for lv, q in dist.items():
            for lv2, w in ((lv + k * 0.25, 1 - p), (lv + (k + 1) * 0.25, p)):
                if w > 1e-9:
                    nd[round(lv2, 2)] = nd.get(round(lv2, 2), 0) + q * w
        dist, rb = nd, ra
        out.append((ds, dist))
    return out


def build_fedwatch():
    path = os.path.join(DATA, "fed_futures.csv")
    effr, up = _csv_series("rate_fedfunds.csv", "fedfunds"), _csv_series("rate_fedupper.csv", "fedupper")
    if not os.path.exists(path) or effr is None or up is None:
        return None
    f = pd.read_csv(path, dtype={"date": str, "month": str})
    by = {d: dict(zip(g["month"], (100 - g["price"]).round(4))) for d, g in f.groupby("date")}
    dates = sorted(by)

    def tgt(t):  # 그날 결정까지 들어간 목표 범위 위쪽(적용일 = 다음 날)
        return float(up[up.index <= (pd.Timestamp(t) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")].iloc[-1])

    def at(t):
        # 회의 날 선물 종가는 결정이 나온 뒤 값 → 출발 금리는 다음 날(적용일) 목표 범위. 실효금리(EFFR)는 하루 늦게 나오니
        # 'EFFR이 나온 날의 목표 범위'에서 지금 목표 범위까지 바뀐 만큼 같이 움직였다고 봄(26.12.11 고침: 전엔 t의 목표와 비교해 하루 늦은 EFFR이면 인상이 한 번 더 들어감)
        e = effr[effr.index <= t]
        u1 = tgt(t)
        return _fw_chain(by[t], t, float(e.iloc[-1]) + u1 - float(up[up.index <= e.index[-1]].iloc[-1]), u1)

    def mean(dist):
        return round(sum(l * q for l, q in dist.items()), 3)
    t = dates[-1]
    now = at(t)[:8]
    if not now:
        return None
    levels = sorted({l for _, dist in now for l, q in dist.items() if q >= 0.01})  # 어느 회의든 1% 넘는 금리만 칸으로
    paths = {"now": {"date": t, "x": [d for d, _ in now], "y": [mean(x) for _, x in now]}}
    for key, days in (("w1", 7), ("m1", 30)):
        c = [d for d in dates if d <= (pd.Timestamp(t) - pd.Timedelta(days=days)).strftime("%Y-%m-%d")]
        r = at(c[-1])[:8] if c else []
        if r:
            paths[key] = {"date": c[-1], "x": [d for d, _ in r], "y": [mean(x) for _, x in r]}
    # 여태까지: 약 3·6·12개월 뒤 월물의 예상 평균 금리(100 − 가격) 흐름과 실제 실효 기준금리(EFFR)
    T = pd.Timestamp(t)
    lines = []
    for mo in (3, 6, 12):
        ym = (T + pd.DateOffset(months=mo)).strftime("%Y-%m")
        g = f[f["month"] == ym]
        if len(g):
            lines.append({"month": ym, "x": list(g["date"]), "y": [round(100 - p, 3) for p in g["price"]]})
    e = effr[effr.index >= dates[0]]
    # 반기 금리인상 전망(사용자 요청 26.12.26): 다음 회의가 든 반기(1~6월 / 7~12월)의 마지막 회의 뒤 예상 금리 − 그 반기 앞 마지막 회의 뒤 금리, 0.25%p = 1번.
    # 반기가 끝나면 저절로 다음 반기로. 일요일 밤 거래만 있는 날(주말 날짜)은 뺌
    nx = now[0][0]
    h0 = nx[:4] + ("-01-01" if nx[5:7] <= "06" else "-07-01")
    h1 = nx[:4] + ("-06-30" if nx[5:7] <= "06" else "-12-31")
    prev, end = max(d for d in config.FOMC_DATES if d < h0), max(d for d in config.FOMC_DATES if d <= h1)
    hk = []
    for d in dates:
        if pd.Timestamp(d).weekday() > 4:
            continue
        r = {m: mean(x) for m, x in at(d)}
        if end in r and (d >= prev or prev in r):
            hk.append((d, round((r[end] - (r[prev] if d < prev else tgt(d))) / 0.25, 2)))
    half = {"label": f"{nx[2:4]}년 {'상' if nx[5:7] <= '06' else '하'}반기", "end": end, "x": [a for a, _ in hk], "y": [b for _, b in hk]} if hk else None
    return {"date": t, "half": half, "upper": round(tgt(t), 2), "effr": round(float(effr[effr.index <= t].iloc[-1]), 2),
            "levels": levels, "table": [{"date": d, "p": [round(dist.get(l, 0) * 100, 1) for l in levels], "exp": mean(dist)} for d, dist in now],
            "paths": paths, "lines": lines, "effr_hist": {"x": list(e.index), "y": [round(float(v), 2) for v in e.values]}}


def build_move():
    path = os.path.join(DATA, "move.csv")
    if not os.path.exists(path):
        return None
    s = pd.read_csv(path, dtype={"date": str}).sort_values("date").set_index("date")["move"]
    yr = s[pd.to_datetime(s.index) >= pd.Timestamp(s.index[-1]) - pd.Timedelta(days=365)]
    return {"x": list(s.index), "y": [round(float(a), 2) for a in s.values],
            "last": round(float(s.iloc[-1]), 2), "last_date": s.index[-1], "prev": round(float(s.iloc[-2]), 2),
            "max_1y": {"date": yr.idxmax(), "value": round(float(yr.max()), 1)},
            "median_all": round(float(s.median()), 1), "since": s.index[0],
            "pct_rank": round(float((s < s.iloc[-1]).mean() * 100))}


def build_hy():
    path = os.path.join(DATA, "hy_spread.csv")
    if not os.path.exists(path):
        return None
    h = pd.read_csv(path, dtype={"date": str}).sort_values("date").dropna()
    s = h.set_index("date")["hy"]
    yr = s[pd.to_datetime(s.index) >= pd.Timestamp(s.index[-1]) - pd.Timedelta(days=365)]
    last = float(s.iloc[-1])
    d = lambda days: None if _level_at(s, days) is None else round(last - _level_at(s, days), 2)  # noqa: E731
    sd = pd.to_datetime(s.index)

    def peak(ser, idx, a, b):
        w = ser[(idx >= pd.Timestamp(a)) & (idx <= pd.Timestamp(b))]
        return None if w.empty else {"date": w.idxmax(), "value": round(float(w.max()), 2)}

    events = []
    for a, b, label in config.HY_EVENTS:
        p = peak(s, sd, a, b)
        if p:
            events.append({"label": label, **p})
    # 장기(1986~) Baa 스프레드: 주간(금요일)으로 줄여서 화면 데이터를 가볍게
    long, long_events = None, []
    bpath = os.path.join(DATA, "baa_spread.csv")
    if os.path.exists(bpath):
        bb = pd.read_csv(bpath, dtype={"date": str}).dropna()
        bs = pd.Series(bb["baa"].values, index=pd.to_datetime(bb["date"]))
        wk = bs.resample("W-FRI").last().dropna()
        long = {"x": [d.strftime("%Y-%m-%d") for d in wk.index], "y": [round(float(v), 2) for v in wk.values]}
        for a, b, label, desc, hy_txt, hy_url in config.LONG_EVENTS:
            pb = peak(bs, bs.index, a, b)
            if not pb:
                continue
            pb["date"] = pb["date"].strftime("%Y-%m-%d")
            ph = peak(s, sd, a, b)  # 최근 3년 안의 사건이면 하이일드 실제 최고치도 계산
            long_events.append({"label": label, "desc": desc, "baa": pb,
                                "hy": f"{ph['value']:.2f}% ({ph['date'][5:].replace('-', '/')})" if ph else hy_txt,
                                "hy_url": "https://fred.stlouisfed.org/series/BAMLH0A0HYM2" if ph else hy_url})
    return {"x": list(s.index), "y": [round(float(a), 2) for a in s.values], "last": round(last, 2),
            "last_date": s.index[-1], "d1w": d(7), "d1m": d(30),
            "min_1y": {"date": yr.idxmin(), "value": round(float(yr.min()), 2)},
            "max_1y": {"date": yr.idxmax(), "value": round(float(yr.max()), 2)},
            "box_top": config.HY_BOX_TOP, "events": events, "long": long, "long_events": long_events,
            "baa_last": None if long is None else long["y"][-1]}


def reader_score(v, rule):
    """config 점수표(cuts)로 1~5점"""
    for i, c in enumerate(rule["cuts"]):
        if (v <= c) if rule.get("low") else (v >= c):
            return 5 - i
    return 1


def reader_bands(rule):
    """화면에 보여줄 5점→1점 구간 글자"""
    c = [f"{x:g}" for x in rule["cuts"]]
    if rule.get("low"):
        return [f"{c[0]} 이하"] + [f"{c[i]}~{c[i + 1]}" for i in range(3)] + [f"{c[3]} 초과"]
    return [f"{c[0]} 이상"] + [f"{c[i + 1]}~{c[i]}" for i in range(3)] + [f"{c[3]} 미만"]


def reader_label(avg):
    """엑셀과 같은 판정: 1 이하 공포, 2 이하 불안, 3 이하 중립, 4 이하 과열, 그 위 광기"""
    for lim, name in zip((1, 2, 3, 4), config.READER_LABELS):
        if avg <= lim:
            return name
    return config.READER_LABELS[4]


def _csv_series(name, col, since=None):
    path = os.path.join(DATA, name)
    if not os.path.exists(path):
        return None
    d = pd.read_csv(path, dtype={"date": str}).dropna(subset=[col]).sort_values("date")
    s = pd.Series(d[col].values.astype(float), index=d["date"].values)
    return s[s.index >= since] if since else s


def _item(key, s, rule, digits=2, extra=None):
    """지표 1개: 최근 값·점수·구간·차트용 기록"""
    if s is None or s.empty:
        return {"key": key, "value": None}
    v = round(float(s.iloc[-1]), digits)
    sc = reader_score(v, rule)
    return {"key": key, "value": v, "date": s.index[-1], "score": sc, "label": config.READER_LABELS[sc - 1],
            "bands": reader_bands(rule), "cuts": rule["cuts"], "low": bool(rule.get("low")),
            "x": list(s.index), "y": [round(float(a), digits) for a in s.values], **(extra or {})}


def _pc_item():
    # 풋/콜: 점수 = CNN 5일 평균 풋/콜 비율을 엑셀 점수표(CONTRA_RULES)에 댐. CBOE 하루치 '주식만'·'전체(맨 위 줄)'는 비교용 선
    extra = None
    cb = _csv_series("putcall.csv", "equity")
    if cb is not None and len(cb):
        tot = _csv_series("putcall.csv", "total").reindex(cb.index)
        extra = {"lx": list(cb.index), "ldate": cb.index[-1], "lines": [
            {"name": "주식만", "c": "--g1", "v": float(cb.iloc[-1]), "y": cb.round(2).tolist()},
            {"name": "전체", "c": "--g2", "v": None if pd.isna(tot.iloc[-1]) else float(tot.iloc[-1]),
             "y": [None if pd.isna(a) else round(float(a), 2) for a in tot]}]}
    return _item("putcall", _csv_series("putcall_cnn.csv", "ratio5"), config.CONTRA_RULES["putcall"], 2, extra)


def _aaii_hist():
    # AAII 자세히 보기: 1987년~ 주마다 강세·중립·약세(%)와 전체 평균
    d = pd.read_csv(os.path.join(DATA, "aaii.csv"), dtype={"date": str}).sort_values("date")
    return {"hist": {"d": d["date"].tolist(), **{k: d[c].round(1).tolist() for k, c in (("b", "bullish"), ("n", "neutral"), ("r", "bearish"), ("s", "spread"))}},
            "avg": [round(float(d[c].mean()), 1) for c in ("bullish", "neutral", "bearish")]}


def _hy_item():
    s = _csv_series("hy_spread.csv", "hy")
    if s is None or s.empty:
        return {"key": "hy", "value": None}
    r = config.HY_READER
    yr = s[pd.to_datetime(s.index) >= pd.Timestamp(s.index[-1]) - pd.Timedelta(days=365)]
    last, lo, hi = float(s.iloc[-1]), float(yr.min()), float(yr.max())
    if last <= r["low"]:
        sc, why = 5, f"{r['low']:g}% 이하"
    elif hi >= r["high"] and last <= hi - r["step"]:
        sc, why = 1, f"{r['high']:g}%를 넘었다가 1년 고점 {hi:.2f}%에서 {r['step']:g}%p 이상 내려옴"
    elif last > r["high"]:
        sc, why = 2, f"{r['high']:g}%를 넘어 오르는 중"
    elif last >= lo + r["step"]:
        sc, why = 4, f"1년 최저점 {lo:.2f}%보다 {r['step']:g}%p 이상 오름"
    else:
        sc, why = 3, f"{r['low']:g}~{r['high']:g}% 박스권 (1년 최저점 {lo:.2f}% 근처)"
    return {"key": "hy", "value": round(last, 2), "date": s.index[-1], "score": sc, "label": config.READER_LABELS[sc - 1],
            "why": why, "bands": [f"{r['low']:g}% 이하", f"1년 바닥 +{r['step']:g}%p", f"{r['low']:g}~{r['high']:g}% 박스",
                                  f"{r['high']:g}% 넘어 상승", f"{r['high']:g}% 넘은 뒤 고점 −{r['step']:g}%p"],
            "cuts": [r["low"], r["high"]], "x": list(s.index), "y": [round(float(a), 2) for a in s.values]}


def _summary(items):
    sc = [i["score"] for i in items if i.get("value") is not None and i.get("in_score", True)]
    if not sc:
        return None
    avg = round(sum(sc) / len(sc), 2)
    return {"score": avg, "label": reader_label(avg), "n": len(sc),
            "n_all": sum(1 for i in items if i.get("in_score", True))}


def build_readers():
    # 역발상 판독기: 사람들 마음(심리)이 한쪽으로 쏠렸는지
    margin = None
    mpath = os.path.join(DATA, "margin_debt.csv")
    if os.path.exists(mpath):
        m = pd.read_csv(mpath).sort_values("month")
        yoy = (m["debit"] / m["debit"].shift(12) - 1) * 100  # 1년(12개월) 전 대비 %
        ok = yoy.notna() & (m["month"] >= "1998-01")
        margin = pd.Series(yoy[ok].values, index=(pd.to_datetime(m["month"][ok]) + pd.offsets.MonthEnd(0)).dt.strftime("%Y-%m-%d").values)
        last_debit = float(m["debit"].iloc[-1])
        debits = [round(float(a) / 1000, 1) for a in m["debit"][ok]]  # 표용, 십억 달러
    contra = [
        _item("aaii", _csv_series("aaii.csv", "spread", since="2015-01-01"), config.CONTRA_RULES["aaii"], 1, _aaii_hist()),
        _pc_item(),
        _item("vix", _csv_series("vix.csv", "vix", since="2017-01-01"), config.CONTRA_RULES["vix"], 2),  # 판독기 칸은 전처럼 2017년~
        _item("margin", margin, config.CONTRA_RULES["margin"], 1,
              {"debit_b": round(last_debit / 1000, 1), "debits": debits} if margin is not None else None),
        _hy_item(),
    ]
    # 차트 판독기: S&P500 차트가 얼마나 달아올랐는지 (이격도·RSI는 S&P500 지수 종가로 계산)
    chart = []
    sp = _csv_series("sp500.csv", "sp500")
    br_since = None
    for key in ("above200", "above50"):
        b = _csv_series("sp500_breadth.csv", key)
        chart.append(_item(key, b, config.CHART_RULES[key], 1))
        br_since = br_since or (b.index[0] if b is not None and len(b) else None)
    direction = None
    if sp is not None and len(sp) > 260:
        ma200, ma50 = sp.rolling(200).mean(), sp.rolling(50).mean()
        gap200, gap50 = ((sp / ma200 - 1) * 100).dropna(), ((sp / ma50 - 1) * 100).dropna()
        rsi = wilder_rsi(sp, config.RSI_DAYS).dropna()
        chart += [_item("gap200", gap200, config.CHART_RULES["gap200"], 2),
                  _item("rsi", rsi, config.CHART_RULES["rsi"], 2),
                  _item("gap50", gap50, config.CHART_RULES["gap50"], 2, {"in_score": False})]
        # 방향성 (엑셀 '시장 방향성' 표): 지수가 200일선 위인지, 200일선·50일선이 20거래일 전보다 올라갔는지
        direction = {"date": sp.index[-1], "close": round(float(sp.iloc[-1]), 2),
                     "ma200": round(float(ma200.iloc[-1]), 2), "ma50": round(float(ma50.iloc[-1]), 2),
                     "above200": bool(sp.iloc[-1] > ma200.iloc[-1]),
                     "ma200_up": bool(ma200.iloc[-1] > ma200.iloc[-21]), "ma50_up": bool(ma50.iloc[-1] > ma50.iloc[-21])}
    else:
        chart += [{"key": k, "value": None} for k in ("gap200", "rsi")]
    # 장기(실적): S&P500 12개월 예상 P/E
    pe = None
    ppath = os.path.join(DATA, "sp500_pe.csv")
    if os.path.exists(ppath):
        p = pd.read_csv(ppath, dtype={"date": str}).sort_values("date")
        if len(p):
            pe = _item("pe", pd.Series(p["pe"].values.astype(float), index=p["date"].values), config.PE_RULE, 1)
            last = p.iloc[-1]
            pe.update({"avg5": float(last["avg5"]), "avg10": float(last["avg10"]), "url": last["url"],
                       "urls": list(p["url"]), "earn_yield": round(100 / float(last["pe"]), 2)})
    return {"contra": {"items": contra, "summary": _summary(contra)},
            "chart": {"items": chart, "summary": _summary(chart), "direction": direction, "pe": pe,
                      "breadth_since": br_since}}


def _arrow(chg, cuts):
    """변화량 → (화살표, 방향 +1/0/−1)"""
    if chg is None:
        return None, None
    if chg >= cuts[0]:
        return "↑", 1
    if chg >= cuts[1]:
        return "↗", 1
    if chg > cuts[2]:
        return "→", 0
    if chg > cuts[3]:
        return "↘", -1
    return "↓", -1


def _chg(s, days, pct):
    """s의 마지막 값과 days일 전(그 직전 값) 비교. pct=True면 %, 아니면 차이"""
    if s is None or len(s) < 2:
        return None
    idx = pd.to_datetime(s.index)
    prev = s[idx <= idx[-1] - pd.Timedelta(days=days)]
    if prev.empty:
        return None
    a, b = float(s.iloc[-1]), float(prev.iloc[-1])
    return round((a / b - 1) * 100, 1) if pct else round(a - b, 2)


def _match_phase(signs):
    """(금리, 실적, 주가) 방향과 가장 가까운 국면. 자료 없는 칸(None)은 빼고 비교, 동점이면 둘 다"""
    dist = {p: sum(abs(s - e) for s, e in zip(signs, pat) if s is not None) for p, pat in config.PHASES.items()}
    best = min(dist.values())
    return [p for p, d in dist.items() if d == best]


def _sp_fwd_eps(sp, *files):
    # S&P500 12개월 예상 EPS = FactSet 보고서 전날 S&P500 종가 ÷ 예상 P/E (files = data/ 의 date·pe 열 CSV, 있는 것만)
    ps = [os.path.join(DATA, f) for f in files if os.path.exists(os.path.join(DATA, f))]
    if sp is None or not ps:
        return None
    spi = pd.Series(sp.values, index=pd.to_datetime(sp.index))
    pe = pd.concat([pd.read_csv(p, dtype={"date": str}) for p in ps]).drop_duplicates("date").sort_values("date")
    vals = {}
    for d, v in zip(pe["date"], pe["pe"]):
        before = spi[spi.index < pd.Timestamp(d)]
        if len(before):
            vals[d] = round(float(before.iloc[-1]) / float(v), 1)
    return pd.Series(vals)


SEASON_LB = 6  # 주식 4계 자동 연표: 달마다 지난 6달 변화로 판정(3달은 너무 자주 바뀜 — 26.12.14 받은 표와 견줘 정함)
SEASON_CUT = (0.25, 3.0, 5.0)  # 화살표: 금리 ±0.25%p · 실적 ±3% · 주가 ±5% 넘게 움직이면 ↑/↓, 아니면 →


def _season_months(rate, eps, px, start="2020-01"):
    # 달마다(그달 마지막 값, 빈 달은 앞 값) 지난 SEASON_LB달 변화 → 화살표(+1/0/−1). 계절 = 주가 × 실적:
    # 주가↑·실적↑ = 실적장세(여름) · 주가↑·실적 그 밖 = 금융장세(봄) · 주가↓·실적↓ = 역실적장세(겨울) · 주가↓·실적 그 밖 = 역금융장세(가을) · 주가 → = 전달 계절 그대로
    # 금리 화살표는 판정에 안 쓰고 같이 보여 줌(이론상 봄 ↓ · 가을 ↑)
    mo = lambda s: pd.Series(s.values, index=pd.to_datetime(s.index)).resample("ME").last().ffill().to_period("M")  # noqa: E731
    r, e, p = mo(rate), mo(eps), mo(px)
    rows, prev = [], None
    for m in p.index:
        b = m - SEASON_LB
        if not all(x in s.index for s in (r, e, p) for x in (m, b)):
            continue
        ch = (r[m] - r[b], (e[m] / e[b] - 1) * 100, (p[m] / p[b] - 1) * 100)
        a = [1 if c >= c0 else -1 if c <= -c0 else 0 for c, c0 in zip(ch, SEASON_CUT)]
        prev = prev if a[2] == 0 else ("summer" if a[1] == 1 else "spring") if a[2] == 1 else ("winter" if a[1] == -1 else "autumn")
        if str(m) >= start:
            rows.append({"m": str(m), "ch": [round(float(c), 2) for c in ch], "a": a, "s": prev})
    return rows


def _evenodd(s, first=2000):
    # 다 끝난 해마다 수익률(그해 마지막 종가 ÷ 전해 마지막 종가 − 1)과 그해 가장 크게 빠진 폭(전해 마지막 종가부터 이어 본 고점 대비 최저), 짝수해·홀수해 묶음
    s = pd.Series(s.values, index=pd.to_datetime(s.index))
    ye, yrs = s.groupby(s.index.year).last(), {}
    for y in range(first, s.index[-1].year + 1):
        seg = pd.concat([pd.Series([ye[y - 1]]), s[s.index.year == y].reset_index(drop=True)])
        yrs[y] = (round((float(ye[y]) / float(ye[y - 1]) - 1) * 100, 1), round(float((seg / seg.cummax() - 1).min()) * 100, 1))
    done = [y for y in yrs if y < s.index[-1].year]
    g = lambda par: [yrs[y] for y in done if y % 2 == par]  # noqa: E731
    med = lambda v: round(float(pd.Series(v).median()), 1)  # noqa: E731
    return {"first": first, "last": done[-1], "now": {"y": s.index[-1].year, "ret": yrs[s.index[-1].year][0], "dd": yrs[s.index[-1].year][1]},
            **{k: {"n": len(g(par)), "down": sum(v[0] < 0 for v in g(par)), "ret": med([v[0] for v in g(par)]), "dd": med([v[1] for v in g(par)])}
               for k, par in (("even", 0), ("odd", 1))}}


def build_seasons():
    # 주식 4계 자동 연표(26.12.14 사용자 요청 '한국·미국 나눠서 알아서 최신화'): 한국 = 국고채 3년 · 코스피 ÷ 거래소 PER(지난 실제 이익) · 코스피,
    # 미국 = 미국채 2년 · S&P500 12개월 예상 EPS(FactSet) · S&P500. + 짝수해·홀수해(받은 글 '2020·2022·2024·2026 힘들었다')
    with open(os.path.join(DOCS, "market.json"), encoding="utf-8") as f:
        M = json.load(f)
    ks = _load_px("kospi", "kospi_long.csv")
    kd = pd.Series(ks.values, index=pd.to_datetime(ks.index))
    k3 = pd.Series({d: v for d, v in M["rates"]["kr3y"]["hist"]}).sort_index()
    kb = _load_px("kr3y", "kr_bond.csv")
    k3 = pd.concat([k3, kb]).groupby(level=0).last().sort_index() if kb is not None else k3
    per = M["market"]["kospi_trailing"]["hist"]
    keps = pd.Series({d: float(kd[kd.index <= d].iloc[-1]) / v for d, v in per if v and (kd.index <= d).any()})
    sp = _load_px("sp500", "sp500_1950.csv", "sp500.csv")
    ue = _sp_fwd_eps(sp, "sp500_pe_hist.csv", "sp500_pe.csv")

    def hi(e):  # 실적이 우리 자료 중 가장 높았던 달 · 지금은 그 대비 몇 %(가을 질문 '사상 최대 실적인데…' 확인용, 26.12.16)
        m = pd.Series(e.values, index=pd.to_datetime(e.index)).resample("ME").last().dropna()
        return {"first": m.index[0].strftime("%Y-%m"), "max_m": m.idxmax().strftime("%Y-%m"), "pct": round((float(m.iloc[-1]) / float(m.max()) - 1) * 100, 1)}
    out = {"kr": _season_months(k3, keps, ks), "us": _season_months(_load_px("us2y", "rate_us2y.csv"), ue, sp),
           "evenodd": {"kr": _evenodd(ks), "us": _evenodd(sp)}, "hi": {"kr": hi(keps), "us": hi(ue)}}
    assert out["kr"][0]["m"] == "2020-01" and out["kr"][-1]["s"], out["kr"][:1]
    return out


def _lei_run(v):
    # 맨 끝에서 거꾸로: 전달보다 낮아진 달이 몇 달 이어졌나(+) · 오르거나 같은 달이 몇 달 이어졌나(−)
    down = v[-1] < v[-2]
    n = 0
    for i in range(len(v) - 1, 0, -1):
        if (v[i] < v[i - 1]) != down:
            break
        n += 1
    return n if down else -n


assert _lei_run([1, 3, 2, 1]) == 2 and _lei_run([3, 1, 2, 2]) == -2


def build_lei():
    # 경기선행지수 카드(🚦 시장 탭): 선행·동행 순환변동치 + 코스피 월말 종가 + 꼭대기 판정(규칙은 README)
    p = os.path.join(DATA, "lei.csv")
    if not os.path.exists(p):
        return None
    d = pd.read_csv(p, dtype={"month": str}).sort_values("month")
    ks = _load_px("kospi", "kospi_long.csv")
    km = pd.Series(ks.values, index=pd.to_datetime(ks.index)).resample("ME").last()
    km = km[km.index >= "2000-01-01"]
    lead = d["lead"].tolist()
    last24 = d.tail(24)
    pk = last24.loc[last24["lead"].idxmax()]
    k24 = km[km.index > pd.Timestamp(d["month"].iloc[-1] + "-01") - pd.DateOffset(months=24)]
    return {"m": d["month"].tolist(), "lead": lead, "coin": d["coin"].tolist(),
            "km": [x.strftime("%Y-%m") for x in km.index], "kv": [round(float(x), 2) for x in km.values],
            "run": _lei_run(lead), "crun": _lei_run(d["coin"].tolist()),
            "pk": {"m": pk["month"], "v": float(pk["lead"])}, "kpk": {"m": k24.idxmax().strftime("%Y-%m"), "v": round(float(k24.max()), 2)}}


def build_phase():
    sp = _csv_series("sp500.csv", "sp500")
    eps = _sp_fwd_eps(sp, "sp500_pe.csv")  # 예상 EPS = 보고서 전날 S&P500 종가 ÷ 예상 P/E
    us10, kr10 = _csv_series("rate_us10y.csv", "us10y"), _csv_series("rate_kr10y.csv", "kr10y")
    ff, ks = _csv_series("rate_fedfunds.csv", "fedfunds"), _csv_series("kospi.csv", "kospi")
    out = {}
    for mkt, rate, earn, px in (("us", us10, eps, sp), ("kr", kr10, None, ks)):
        m = {"rate_last": None if rate is None else round(float(rate.iloc[-1]), 2), "rate_date": None if rate is None else rate.index[-1],
             "price_last": None if px is None else round(float(px.iloc[-1]), 1), "price_date": None if px is None else px.index[-1],
             "eps_last": None if earn is None or earn.empty else float(earn.iloc[-1]), "eps_date": None if earn is None or earn.empty else earn.index[-1]}
        for lbl, days in (("3m", 91), ("1m", 30)):
            r, e, p = _chg(rate, days, False), _chg(earn, days, True), _chg(px, days, True)
            ar, ae, ap = _arrow(r, config.PHASE_RATE_CUTS), _arrow(e, config.PHASE_PCT_CUTS), _arrow(p, config.PHASE_PCT_CUTS)
            m[lbl] = {"rate": r, "eps": e, "price": p, "arrows": [ar[0], ae[0], ap[0]],
                      "phase": _match_phase((ar[1], ae[1], ap[1])) if None not in (ar[1], ap[1]) else []}
        if px is not None:  # 최고점 대비 하락률(%) — 주식 4계 카드에서 주가 방향(−10% 이하면 ↓)
            m["dd"] = {"pct": round((float(px.iloc[-1]) / float(px.max()) - 1) * 100, 1), "peak": round(float(px.max()), 1), "peak_date": px.idxmax()}
        out[mkt] = m
    if ff is not None:
        out["us"]["fedfunds"] = round(float(ff.iloc[-1]), 2)
        out["us"]["fedfunds_6m"] = _chg(ff, 182, False)
    if eps is not None and len(eps):
        out["us"]["eps_first"] = {"date": eps.index[0], "value": float(eps.iloc[0])}
    return out


def build_nps():
    path = os.path.join(DATA, "nps.csv")
    if not os.path.exists(path):
        return None
    n = pd.read_csv(path)
    latest = n["month"].max()
    cur = n[n["month"] == latest]
    tpath = os.path.join(DATA, "nps_target.json")
    target = json.load(open(tpath, encoding="utf-8")) if os.path.exists(tpath) else {}
    hist = {a: {"x": list(g.sort_values("month")["month"]), "y": list(g.sort_values("month")["pct"])}
            for a, g in n.groupby("asset")}
    return {"month": latest, "assets": cur[["asset", "trillion", "pct"]].to_dict("records"),
            "total": round(float(cur["trillion"].sum()), 1), "target": target, "history": hist,
            "band": config.NPS_BAND}


def build():
    prices = pd.read_csv(os.path.join(DATA, "prices.csv"), index_col=0)
    sp_path = os.path.join(DATA, "spreads.csv")
    spreads = pd.read_csv(sp_path, index_col=0) if os.path.exists(sp_path) else pd.DataFrame()
    cds = pd.read_csv(os.path.join(BASE, "cds_log.csv"), dtype=str).fillna("")
    cds["bp"] = pd.to_numeric(cds["bp"], errors="coerce")
    cds = cds.dropna(subset=["bp"])
    # 출처 없는 숫자는 쓰지 않음 (http 링크, 또는 'user:' = 사용자가 직접 준 자료 화면)
    cds = cds[cds["source_url"].str.startswith("http") | cds["source_url"].str.startswith("user:")]
    cds = cds.sort_values("date", kind="stable")
    ins_path = os.path.join(DATA, "insider_trades.csv")
    ins = pd.read_csv(ins_path, dtype={"date": str}).fillna({"text": ""}) if os.path.exists(ins_path) else None

    out = {"generated_at": now_kst(), "tickers": [], "gpu": [], "risk_rules": config.RISK,
           "cds_recovery": config.CDS_RECOVERY, "hidden": getattr(config, "HIDDEN_SECTIONS", [])}
    for t in config.TICKERS:
        tk = t["ticker"]
        p = prices[tk].dropna() if tk in prices else pd.Series(dtype=float)
        sp = spreads[t["bucket"]].dropna() if t["bucket"] in spreads else pd.Series(dtype=float)
        c = cds[cds["ticker"] == tk]
        cl = c.drop_duplicates("date", keep="last")
        cds_last = c.iloc[-1] if len(c) else None
        m1 = pct_change(p, 30)
        sp_last = float(sp.iloc[-1]) if len(sp) else None
        cds_bp = float(cds_last["bp"]) if cds_last is not None else None
        cds_date = cds_last["date"] if cds_last is not None else None
        color, reasons = risk_level(cds_bp, cds_date, sp_last, m1)
        out["tickers"].append({
            **t,
            "price": round(float(p.iloc[-1]), 2) if len(p) else None,
            "price_date": p.index[-1] if len(p) else None,
            "w1": pct_change(p, 7), "m1": m1,
            "spread": sp_last, "spread_date": sp.index[-1] if len(sp) else None,
            "spread_series": config.SPREAD_SERIES[t["bucket"]],
            "cds": cds_bp, "cds_date": cds_date,
            "risk": color, "risk_reasons": reasons,
            "insider": build_insider(tk, ins) if "." not in tk else {"rows": -1},
            "series": {
                "price": {"x": list(p.index), "y": [round(v, 2) for v in p.values]},
                "spread": {"x": list(sp.index), "y": [round(v, 1) for v in sp.values]},
                # 차트 선은 날짜당 1개(같은 날 여러 기사면 마지막=종가 기준). 출처 목록은 전부 보여줌
                "cds": {"x": list(cl["date"]), "y": [float(v) for v in cl["bp"]], "url": list(cl["source_url"])},
                "cds_sources": {"x": list(c["date"]), "y": [float(v) for v in c["bp"]],
                                "url": list(c["source_url"]), "note": list(c.get("note", [""] * len(c)))},
            },
        })

    gp = os.path.join(DATA, "gpu_prices.csv")
    if os.path.exists(gp):
        g = pd.read_csv(gp)
        for sku in config.GPU_SKUS:
            gs = g[g["sku"] == sku["sku"]]
            # 온디맨드(일반 클라우드) 우선, 없으면 커뮤니티(개인 공급자) 가격
            typ = "on_demand" if (gs["type"] == "on_demand").any() else "community"
            gs = gs[gs["type"] == typ].sort_values("date")
            s = pd.Series(gs["usd"].values, index=gs["date"].values)
            out["gpu"].append({
                **sku, "type": typ,
                "last": round(float(s.iloc[-1]), 2) if len(s) else None,
                "last_date": s.index[-1] if len(s) else None,
                "w1": pct_change(s, 7), "m1": pct_change(s, 30),
                "x": list(s.index), "y": [round(float(v), 3) for v in s.values],
            })

    out["cds_board"] = build_cds_board(cds)
    out["credit_growth"] = build_credit_growth()
    out["liquidity"] = build_liquidity()
    out["ind"] = build_ind()
    out["nps_stakes"] = build_nps_stakes()
    out["bubble"] = build_bubble()
    out["kr_semi_share"] = build_kr_semi_share()
    out["seibro_us"] = build_seibro_us()
    out["midterm"] = build_midterm()
    out["santa"] = build_santa()
    out["kosdaq_oddeven"] = build_kosdaq_oddeven()
    out["monthly_avg"] = build_monthly_avg()
    out["trade"] = build_trade()
    out["hs_exports"] = build_hs_exports()
    out["dram"] = build_dram()
    out["kofia"] = build_kofia()
    out["nps"] = build_nps()
    out["fg"] = build_fg()
    out["silicon"] = build_silicon()
    out["nebius"] = build_nebius()
    out["adr"] = build_adr()
    out["opinions"] = build_opinions()
    out["arr"] = build_arr()
    out["vix"] = build_vix()
    out["real10y"] = build_real10y()
    out["vkospi"] = build_vkospi()
    out["mdd"] = build_mdd()
    out["tv"] = build_tv()
    out["wti"] = build_wti()
    out["usmkt"] = build_usmkt()
    out["ism"] = build_ism()
    out["us_today"] = build_us_today()
    out["policy"] = build_policy()
    out["hynix_inv"] = build_hynix_inv()
    out["supply"] = build_equity_supply()
    out["kr_thermo"] = build_kr_thermo()
    out["idx_temp"] = build_idx_temp()
    out["mute"] = build_mute()
    ndx = _load_px("ndx", "ndx.csv")
    out["sp_path"] = build_path(_load_px("sp500", "sp500_1950.csv", "sp500.csv"))
    out["ndx_path"] = build_path(ndx)
    out["trump_term"] = build_term(ndx)
    out["bear"] = build_bear()
    out["seasons"] = build_seasons()
    out["lei"] = build_lei()
    out["fut"] = build_futures()
    out["kr_fwd"] = build_kr_fwd()
    tp = os.path.join(DATA, "kr_today.json")
    out["kr_today"] = json.load(open(tp, encoding="utf-8")) if os.path.exists(tp) else None
    out["kr_investors"] = build_kr_investors()
    out["fedwatch"] = build_fedwatch()
    out["move"] = build_move()
    out["hy"] = build_hy()
    out["readers"] = build_readers()
    out["phase"] = build_phase()

    with open(os.path.join(DOCS, "data.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))


def main():
    load_env()
    os.makedirs(DATA, exist_ok=True)
    status_path = os.path.join(DOCS, "status.json")
    try:
        with open(status_path, encoding="utf-8") as f:
            status = json.load(f)
    except Exception:  # noqa: BLE001
        status = {"sources": {}}
    status["last_run"] = now_kst()
    status["errors"] = []

    steps = [("주가(야후파이낸스)", fetch_prices), ("회사채 스프레드(FRED)", fetch_spreads),
             ("GPU 임대가격(Price of Compute)", fetch_gpu), ("GPU·LLM 토큰 지수(Silicon Data)", fetch_silicon),
             ("GPU 현물가격(네비우스)", fetch_nebius), ("D램 현물가격(TrendForce)", fetch_dram),
             ("미수금·반대매매(금융투자협회)", fetch_kofia), ("ADR 등락비율(adrinfo)", fetch_adr), ("공포·탐욕 지수(CNN)", fetch_fear_greed),
             ("내부자 매수·매도(Yahoo/SEC)", fetch_insiders), ("VIX 지수(Yahoo)", fetch_vix), ("VKOSPI(한국거래소 Open API)", fetch_vkospi_krx),("코스피 1990년~(네이버 금융)", fetch_kospi_long), ("거래대금(다음 금융)", fetch_trading_value),("MOVE 지수(Yahoo)", fetch_move), ("WTI 유가(Yahoo)", fetch_wti), ("미국채 10년물·달러인덱스·원달러 환율(Yahoo)", fetch_usmkt), ("오늘의 미국 증시: 지수·원유·금·비트코인(Yahoo)", fetch_us_today), ("미국 전체 종목 상승/하락·신고가/신저가·이평선(Finviz)", fetch_us_breadth), ("미국 국채 만기별 금리(미 재무부)", fetch_us_yields), ("미국 ETF: QQQ·SOXX·AI 인프라 등(Yahoo)", fetch_us_etfs), ("지수선물 일봉: 나스닥100·S&P500(Yahoo NQ=F·ES=F)", fetch_futures), ("연방기금 선물(Yahoo, 기준금리 시장 예상)", fetch_fed_futures), ("한국 기준금리(한국은행)", fetch_kr_base), ("SK하이닉스·삼성전자 분기 실적(OpenDART)", fetch_hynix_inventory), ("ISM 제조업지수(PR Newswire 보도자료)", fetch_ism), ("경기선행·동행지수 순환변동치(한국은행 ECOS)", fetch_lei), ("주식 공급: 미국 순발행(FRED)·IPO(나스닥)", fetch_equity_supply),("시장 온도계 폭(네이버 전종목 일별 시세)", fetch_kr_breadth), ("시장 온도계 수급(네이버 증권)", fetch_kr_flows), ("오늘의 지수·상승/하락 종목 수(네이버 증권)", fetch_kr_today), ("투자자별 매매동향(네이버 증권)", fetch_kr_investors),("코스피 선행 BPS·이익 전망(와이즈리포트, 상위 약 350개)", fetch_kospi_bps), ("코스닥 이익 전망(와이즈리포트, 상위 720개)", fetch_kosdaq_earn), ("시장 탭(밸류 신호등)", fetch_valmarket),("하이일드 스프레드(FRED)", fetch_hy), ("미국 M2·TGA·연준 자산·역레포(FRED)", fetch_liquidity), ("한국 국고채 3년·10년(네이버 증권)", fetch_kr_bond), ("버블 비교: 나스닥·반도체(Yahoo)·1920년대 다우(FRED)", fetch_bubble), ("반도체 두 회사 코스피 시총 비중(한국거래소 Open API)", fetch_kr_semi_share), ("서학개미 미국 주식 매수·매도(공공데이터포털·예탁결제원)", fetch_seibro_us),("중간선거 메모용 S&P500 1950~(Yahoo, 한 번만)", fetch_sp500_1950), ("미국 MMF 주간(ICI)", fetch_ici_mmf), ("국민연금 자산배분(기금운용본부)", fetch_nps), ("국민연금 지분율 변동(OpenDART)", fetch_nps_stakes), ("품목별 수출(관세청, 공공데이터포털)", fetch_hs_exports),
             ("투자자 심리 설문(AAII)", fetch_aaii), ("풋/콜 비율(CBOE)", fetch_putcall), ("신용잔고(FINRA)", fetch_margin),
             ("S&P500 이평선 위 종목 비율(Yahoo)", fetch_breadth), ("S&P500 예상 P/E(FactSet)", fetch_pe), ("S&P500 예상 P/E 옛 보고서(FactSet, 4계 연표)", fetch_pe_hist), ("금리(FRED)", fetch_rates), ("미국 기준금리 발표(연준)", fetch_fomc), ("일본 기준금리(BIS)", fetch_boj),
             ("화면 데이터 만들기", build)]
    morning = os.environ.get("US_CLOSE") == "1"  # 아침(미국 마감 뒤) 갱신: 밤사이 안 바뀌는 한국 이익 전망(약 9분)은 16시·20시에만 → 7:30 전에 끝나게(26.11.24 사용자 요청)
    for name, fn in steps:
        if morning and "와이즈리포트" in name:
            print(f"[건너뜀] {name} (아침 갱신)")
            status["sources"].setdefault(name, {})["skip"] = "아침 갱신엔 원래 건너뛰고 16시·20시에 받아요"  # 화면 맨 위 '안 받은 것'에 이유로 표시
            continue
        try:
            fn()
            status["sources"][name] = {"ok": True, "last_ok": now_kst()}
            print(f"[OK] {name}")
        except Exception as e:  # noqa: BLE001
            # 오류 글에 들어간 주소의 API 키는 가림(status.json은 공개 사이트에 올라감)
            msg = re.sub(r"(api_key|crtfc_key|serviceKey)=[^&\s'\"]+", r"\1=***", f"{type(e).__name__}: {e}")
            msg = re.sub(r"(ecos\.bok\.or\.kr/api/\w+/)[^/\s]+", r"\1***", msg)[:500]  # ECOS 는 키가 주소 안에 있음
            prev = status["sources"].get(name, {})
            status["sources"][name] = {"ok": False, "last_ok": prev.get("last_ok"), "error": msg}
            status["errors"].append(f"{name} 실패 — {msg}")
            print(f"[실패] {name}: {msg}")
            traceback.print_exc()

    # 화면 자료를 새로 만들었으면 '갱신됨'(한 곳 실패는 errors에 따로 적힘 — 전엔 한 곳만 실패해도 마지막 갱신일이 멈춰 보였음)
    if status["sources"].get("화면 데이터 만들기", {}).get("ok"):
        status["last_success"] = status["last_run"]
    names = {n for n, _ in steps} | {"공포·탐욕 지수(CNN)"}  # 이름이 바뀌었거나 없앤 단계의 옛 기록은 지움
    status["sources"] = {k: v for k, v in status["sources"].items() if k in names}
    with open(status_path, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)
    return 1 if status["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
