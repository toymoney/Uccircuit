"""News, announcements, board meetings, corporate actions. Every source is best-effort and its
success/failure is recorded, so a silent miss never looks like 'no news'."""
import re, xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import pandas as pd
import requests
from .util import now_ist
from .universe import NSE_HEADERS

POS = ["order", "bags", "wins", "contract", "merger", "amalgamat", "acqui", "stake", "buyback", "bonus", "split",
       "approval", "usfda", "upgrade", "preferential", "open offer", "block deal", "record profit", "net profit",
       "partnership", "expansion", "capacity", "defence", "target price", "demerger", "turnaround"]
NEG = ["resign", "fraud", "penalty", "sebi order", "default", "downgrade", "net loss", "pledge", "raid",
       "probe", "shutdown", "insolvency", "show cause", "fire at"]


def classify(text):
    t = text.lower()
    return [k for k in POS if k in t], [k for k in NEG if k in t]


def google_news(symbol, name, hours=72):
    q = requests.utils.quote(f'"{name or symbol}" OR {symbol} NSE stock')
    r = requests.get(f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en", timeout=15,
                     headers={"User-Agent": NSE_HEADERS["User-Agent"]})
    r.raise_for_status()
    out, cutoff = [], pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=hours)
    for it in ET.fromstring(r.content).iter("item"):
        t = pd.to_datetime(it.findtext("pubDate"), utc=True, errors="coerce")
        if pd.isna(t) or t < cutoff:
            continue
        out.append(dict(title=(it.findtext("title") or "").strip(), published=str(t), src="news"))
    return out[:15]


def nse_session():
    s = requests.Session()
    s.headers.update(NSE_HEADERS)
    s.get("https://www.nseindia.com", timeout=15)
    return s


def nse_events(s, symbol):
    base = "https://www.nseindia.com/api/"
    res = {}
    for k, ep in (("ann", "corporate-announcements?index=equities&symbol="),
                  ("meet", "corporate-board-meetings?index=equities&symbol="),
                  ("act", "corporates-corporateActions?index=equities&symbol=")):
        r = s.get(base + ep + symbol, timeout=15)
        r.raise_for_status()
        j = r.json()
        res[k] = j if isinstance(j, list) else (j.get("data") or [])
    return res


def nse_quote(s, symbol):
    url, hdr = "https://www.nseindia.com/api/quote-equity?symbol=" + symbol, {"Referer": f"https://www.nseindia.com/get-quotes/equity?symbol={symbol}"}
    r = s.get(url, headers=hdr, timeout=15)
    if r.status_code in (401, 403):
        s.get(hdr["Referer"], timeout=15)            # this endpoint wants the quote page's cookies as well
        r = s.get(url, headers=hdr, timeout=15)
    r.raise_for_status()
    j = r.json()
    info, ii, si, pi, pre = (j.get(k) or {} for k in ("info", "industryInfo", "securityInfo", "priceInfo", "preOpenMarket"))
    band = str(pi.get("pPriceBand", "")).strip()
    try:
        band_v = float(band)
    except Exception:
        band_v = 0.0 if band.lower().startswith("no") else None
    surv = si.get("surveillance") or {}
    return dict(nse_sector=ii.get("sector") or ii.get("macro") or "", nse_industry=ii.get("basicIndustry") or ii.get("industry") or info.get("industry") or "",
                price_band_nse=band_v, surveillance=str(surv.get("surv") or "") if isinstance(surv, dict) else str(surv),
                issued_size=float(si.get("issuedSize") or 0), is_fno=bool(info.get("isFNOSec")),
                preopen_iep=pre.get("IEP"), preopen_vol=pre.get("totalTradedVolume"), preopen_final=pre.get("finalPrice"))


def _d(x):
    return pd.to_datetime(x, dayfirst=True, errors="coerce")


def summarize(news, nse):
    now = pd.Timestamp(now_ist().replace(tzinfo=None))
    heads, pos, neg = [], 0, 0
    for n in news:
        p, g = classify(n["title"])
        pos += bool(p); neg += bool(g)
        heads.append(n["title"])
    ann = []
    meet_soon = act_soon = False
    meet_txt = act_txt = ""
    if nse:
        for a in nse.get("ann", [])[:10]:
            txt = f"{a.get('desc', '')} {a.get('attchmntText', '')}"
            t = _d(a.get("an_dt"))
            if pd.notna(t) and now - t <= pd.Timedelta(hours=48):
                p, g = classify(txt)
                pos += bool(p); neg += bool(g)
                ann.append(str(a.get("desc", ""))[:90])
        for m in nse.get("meet", [])[:10]:
            t = _d(m.get("bm_date"))
            if pd.notna(t) and -1 <= (t - now).days <= 3:
                meet_soon, meet_txt = True, f"{m.get('bm_purpose', '')} {t.date()}"
        for a in nse.get("act", [])[:10]:
            t = _d(a.get("exDate"))
            if pd.notna(t) and -1 <= (t - now).days <= 7:
                act_soon, act_txt = True, f"{a.get('subject', '')} ex {t.date()}"
    return dict(news_n=len(news), ann_48h=len(ann), cat_pos=pos, cat_neg=neg, catalyst_score=pos - 2 * neg,
                board_meeting_soon=meet_soon, board_meeting=meet_txt, corp_action_soon=act_soon, corp_action=act_txt,
                headlines=" | ".join((ann + heads)[:4]))


def gather_all(symbols, names):
    """-> (summary_by_symbol, raw_by_symbol, source_status)"""
    status = dict(news_ok=0, nse_ok=0, nsq_ok=0, n=len(symbols), nsq_err=[])
    try:
        sess = nse_session()
    except Exception:
        sess = None

    def one(sym):
        news, nse, raw = [], None, {}
        try:
            news = google_news(sym, names.get(sym, ""))
            status["news_ok"] += 1
        except Exception:
            pass
        if sess is not None:
            try:
                nse = nse_events(sess, sym)
                status["nse_ok"] += 1
            except Exception:
                nse = None
        nq = {}
        if sess is not None and not (len(status["nsq_err"]) >= 3 and status["nsq_ok"] == 0):   # endpoint blocked from this IP: stop retrying
            try:
                nq = nse_quote(sess, sym)
                status["nsq_ok"] += 1
            except Exception as e:
                nq = {}
                if len(status["nsq_err"]) < 3:
                    status["nsq_err"].append(f"{type(e).__name__}: {str(e)[:110]}")
        raw = dict(news=news, nse=nse, nse_quote=nq)
        s = summarize(news, nse)
        s.update(nq)
        s["events_src"] = f"news={'Y' if news is not None else 'N'},nse={'Y' if nse else 'N'}"
        return sym, s, raw

    summ, raws = {}, {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for sym, s, raw in ex.map(one, symbols):
            summ[sym], raws[sym] = s, raw
    return summ, raws, status
