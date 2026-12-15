# -*- coding: utf-8 -*-
"""거래소 공식 종가로 바꾸기 (2026-12-15) — 시장 폭·한국 공포탐욕 계산 전에 적용.

왜 (2026-12-15 랩 대조로 발견)
  네이버 siseJson 일봉은 2026-09-14부터 약 81% 행의 종가가 거래소 공식 종가와 다르다(중간 0.5%, 상위 10% 2.2%↑).
  예: 삼성전자 12/11 네이버 179,500 / 공식 175,900. 네이버 자신의 12/14 '전일 대비 -700'도 175,900 기준.
  이 차이로 현황판 공포탐욕지수가 하루 최대 11점(12/02 24.2 → 정정 35.4), 200일선 위 비율이 최대 0.9%p 달랐다.
방법
  - 공식값 저장: data/board/krx_official/YYYY-MM-DD.csv.gz 하루 한 파일 (ticker, open, close, volume — 거래소 원래 값,
    수정주가 아님, 현황판 종목 + ETF 2개만). 하루 약 25KB — 한 파일에 쌓으면 매일 커밋마다 통째로 저장소에 남아 커진다.
    출처: GitHub FinanceData/fdr_krx_data_cache data/listing/krx/YYYY-MM-DD.csv (거래소 전 종목 표)
  - 매일 sync(): 저장 마지막 날 뒤 ~ 어제의 표를 받는다. 그 파일이 장 마감 확정값인지 확인하고 넣는다
    (그 파일의 마지막 반영 시각이 그날 16:00 이후 — GitHub 기록 / 막히면 네이버 '전일 대비' 기준 종가가 기준 3종목에서 같음).
    이 저장소 파일이 장중에 찍힌 날도 있었다(9/14·11/17·12/09 등) — 확인 없이 넣지 않는다.
  - apply(px): 네이버 일봉의 종가·거래량을 공식값으로. 수정주가 배율 f = 네이버 시가 ÷ 거래소 시가(시가는 두 출처가 같음)
    f가 1이면 그대로, 2% 이상 벗어나면 분할·병합으로 보고 종가×f·거래량÷f. 시가가 없는 날은 같은 종목 앞뒤 날의 f.
    0~2% 사이 애매한 f, 바꾼 종가가 30% 넘게 달라지는 행은 바꾸지 않는다. 공식값이 없는 날은 네이버 값 그대로(결과에 적음).
  기준(SINCE) 이전은 두 출처 차이가 수정주가 정도뿐이라 손대지 않는다.
"""
import datetime as dt
import io
import json
import os
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd

DATA = Path(__file__).resolve().parent.parent.parent / "data" / "board"
STORE = DATA / "krx_official"
SINCE = pd.Timestamp("2026-09-14")
RAW = "https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/master/data/listing/krx/%s.csv"
API = "https://api.github.com/repos/FinanceData/fdr_krx_data_cache/commits?path=data/listing/krx/%s.csv&per_page=1"
NAVER = "https://m.stock.naver.com/api/stock/%s/price?pageSize=10&page=1"
REF = ["005930", "000660", "005490"]
KST = dt.timezone(dt.timedelta(hours=9))
MAX_JUMP = 0.30


def _get(url, auth=False, timeout=30):
    h = {"User-Agent": "Mozilla/5.0"}
    if auth and os.environ.get("GITHUB_TOKEN"):
        h["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout).read()


def load(since=None):
    cols = ["date", "ticker", "open", "close", "volume"]
    fs = sorted(STORE.glob("*.csv.gz")) if STORE.exists() else []
    if since is not None:
        fs = [f for f in fs if f.name[:10] >= str(pd.Timestamp(since).date())]
    if not fs:
        return pd.DataFrame(columns=cols).astype({"date": "datetime64[ns]", "ticker": str})
    out = []
    for f in fs:
        d = pd.read_csv(f, dtype={"ticker": str})
        d.insert(0, "date", pd.Timestamp(f.name[:10]))
        out.append(d)
    return pd.concat(out, ignore_index=True)[cols]


def save_day(day, df, keep=None):
    """df(ticker, open, close, volume) → STORE/YYYY-MM-DD.csv.gz. keep: 남길 종목 목록"""
    STORE.mkdir(parents=True, exist_ok=True)
    if keep is not None:
        df = df[df["ticker"].isin(set(keep))]
    df[["ticker", "open", "close", "volume"]].sort_values("ticker").to_csv(
        STORE / ("%s.csv.gz" % day), index=False, compression={"method": "gzip", "mtime": 0})


def _final(day, close):
    """그날 표가 장 마감 확정값인지. 반환 (True/False/None, 이유)"""
    try:
        j = json.loads(_get(API % day.isoformat(), auth=True).decode("utf-8"))
        if j:
            t = dt.datetime.fromisoformat(j[0]["commit"]["committer"]["date"].replace("Z", "+00:00")).astimezone(KST)
            if t >= dt.datetime.combine(day, dt.time(16, 0), KST):
                return True, "마지막 반영 %s" % t.strftime("%m-%d %H:%M")
            return False, "마지막 반영 %s (16:00 전)" % t.strftime("%m-%d %H:%M")
    except Exception as e:
        why = "GitHub 조회 실패 %s" % str(e)[:40]
    else:
        why = "GitHub 기록 없음"
    try:
        for tk in REF:
            rows = sorted(json.loads(_get(NAVER % tk).decode("utf-8")), key=lambda r: r["localTradedAt"])
            nxt = [r for r in rows if r["localTradedAt"] > day.isoformat()]
            if not nxt:
                return None, why + " / 네이버 다음 거래일 없음"
            base = float(nxt[0]["closePrice"].replace(",", "")) - float(nxt[0]["compareToPreviousClosePrice"].replace(",", ""))
            if float(close.get(tk, -1)) != base:
                return False, why + " / 네이버 기준 종가 불일치 %s" % tk
        return True, "네이버 전일 대비 기준 종가 3종목 일치 (" + why + ")"
    except Exception as e:
        return None, why + " / 네이버 조회 실패 %s" % str(e)[:40]


def sync(today=None, save=True, keep=None):
    """저장 마지막 날 뒤 ~ 어제의 확정 표를 하루씩 저장. keep: 남길 종목. 반환 dict(새 날짜, 보류)"""
    today = today or dt.datetime.now(KST).date()
    have = sorted(f.name[:10] for f in STORE.glob("*.csv.gz")) if STORE.exists() else []
    d = (dt.date.fromisoformat(have[-1]) if have else SINCE.date() - dt.timedelta(days=1))
    new, hold = [], []
    while True:
        d += dt.timedelta(days=1)
        if d >= today:
            break
        if d.weekday() >= 5:
            continue
        try:
            c = pd.read_csv(io.BytesIO(_get(RAW % d.isoformat())), dtype={"Code": str}, index_col=0)
        except Exception as e:
            hold.append((str(d), "받기 실패 %s" % str(e)[:40]))
            break
        if (c["Close"].astype(str) == "-").all():
            continue                       # 휴장
        for k in ("Open", "Close", "Volume"):
            c[k] = pd.to_numeric(c[k], errors="coerce")
        ok, why = _final(d, c.set_index("Code")["Close"])
        if not ok:
            hold.append((str(d), why))
            break                          # 날짜가 비지 않게 — 다음 실행 때 이 날부터 다시
        if save:
            save_day(d, pd.DataFrame({"ticker": c["Code"], "open": c["Open"], "close": c["Close"],
                                      "volume": c["Volume"]}), keep)
        new.append((str(d), why))
    return {"새 날짜": new, "보류": hold}


def apply(px, store=None):
    """px(date, ticker, open, close, volume — 네이버 수정주가)의 SINCE 이후 종가·거래량을 공식값으로.
    반환 (새 px, 근거 dict)"""
    off = load(SINCE) if store is None else store
    px = px.copy()
    m = px["date"] >= SINCE
    x = px.loc[m].merge(off.rename(columns={"open": "kO", "close": "kC", "volume": "kV"}),
                        on=["date", "ticker"], how="left")
    x.index = px.index[m]
    fr = pd.Series(np.where((x["kO"] > 0) & (x["open"] > 0), x["open"] / x["kO"], np.nan), index=x.index)
    fr[np.abs(fr - 1) < 1e-6] = 1.0
    amb = (np.abs(fr - 1) >= 1e-6) & (np.abs(fr - 1) < 0.02)
    x["f"] = fr.mask(amb)
    x = x.sort_values(["ticker", "date"])
    g = x.groupby("ticker")["f"]
    ff, bf = g.ffill(), g.bfill()
    near = ff.where(bf.isna() | (np.abs(ff / bf - 1) < 1e-6), np.nan).fillna(bf.where(ff.isna()))
    f = x["f"].fillna(near).mask(amb.reindex(x.index))
    ok = x["kC"].notna() & (x["kC"] > 0) & f.notna()
    nc = x["kC"] * f
    jump = ok & (x["close"] > 0) & (np.abs(nc / x["close"] - 1) > MAX_JUMP)
    ok &= ~jump
    changed = ok & ((np.abs(nc - x["close"]) > 1e-6) | (np.abs(x["kV"] / f - x["volume"]) > 1e-6))
    px.loc[x.index[ok], "close"] = nc[ok].values
    px.loc[x.index[ok], "volume"] = (x["kV"] / f)[ok].values
    have = set(off["date"].dt.date.astype(str)) if len(off) else set()
    missing = sorted({str(d.date()) for d in px.loc[m, "date"].unique()} - have)
    info = {"기준": str(SINCE.date()), "바뀐 행": int(changed.sum()), "공식값 적용": int(ok.sum()),
            "건너뜀": {"공식값 없음": int(x["kC"].isna().sum()), "배율 애매": int(amb.sum()),
                     "배율 못 정함": int((x["kC"].notna() & f.isna()).sum()), "30% 넘게 바뀜": int(jump.sum())},
            "공식값 없는 날": missing[-5:]}
    return px, info
