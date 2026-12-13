"""Fetch ONLY the "<today> 9:25 am" row from the Chartink Backtest section (free plan = delayed)."""
import json, os, re, time
from datetime import datetime, timezone
from .config import IST, CHARTINK_POLL_EVERY
from .util import now_ist, past, wait_until, log

TICKER = re.compile(r"^[A-Z][A-Z0-9&\-]{1,19}$")
META = {"SMALLCAP", "MIDCAP", "LARGECAP", "MICROCAP", "MEGACAP", "ENERGY", "SERVICES", "INDUSTRIALS",
        "FINANCIALS", "TEXTILES", "FMCG", "REALTY", "MEDIA", "BANK", "BANKS", "MISCELLANEOUS", "HEALTHCARE",
        "CHEMICALS", "METALS", "AUTO", "INDICES", "INDEX", "TELECOM", "IT", "UTILITIES", "MATERIALS",
        "INFRASTRUCTURE", "PHARMA", "CEMENT", "POWER", "DEFENCE", "RETAIL", "CONSUMER", "CAPITAL",
        "COMMODITIES", "DIVERSIFIED", "NA", "N/A"}


def parse_ts(ts):
    if isinstance(ts, (int, float)):
        v = float(ts) / (1000.0 if ts > 1e12 else 1.0)
        return datetime.fromtimestamp(v, tz=timezone.utc).astimezone(IST)
    if isinstance(ts, str):
        s = ts.strip().lower()
        for fmt in ("%d-%m-%Y %I:%M %p", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                    "%d/%m/%Y %I:%M %p", "%d/%m/%Y %H:%M"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=IST)
            except Exception:
                pass
    return None


def extract_symbols(bucket):
    """Schema-tolerant: walks any nesting. Returns (symbols, dropped_tokens). Final validation
    against the Upstox instrument list happens in main (that is what removes sector/cap labels)."""
    cands = []

    def walk(x):
        if isinstance(x, dict):
            for k in ("nsecode", "nse_code", "symbol", "stock"):
                if isinstance(x.get(k), str):
                    cands.append(x[k].strip().upper())
                    return
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            has_num = any(isinstance(i, (int, float)) and not isinstance(i, bool) for i in x)
            for i, it in enumerate(x):
                if isinstance(it, str):
                    if not has_num or (i + 1 < len(x) and isinstance(x[i + 1], (int, float))):
                        cands.append(it.strip().upper())
                elif isinstance(it, (list, dict)):
                    walk(it)
        elif isinstance(x, str):
            cands.append(x.strip().upper())

    walk(bucket)
    keep, drop = [], []
    for c in cands:
        (keep if TICKER.match(c) and c not in META else drop).append(c)
    return list(dict.fromkeys(keep)), list(dict.fromkeys(drop))


CAPS = {"SMALLCAP", "MIDCAP", "LARGECAP", "MICROCAP", "MEGACAP"}


def extract_meta(bucket, symbols):
    """symbol -> {cap, sector} from the backtest table's Marketcap / Sector columns (best effort)."""
    symset, out = set(symbols), {}

    def walk(x):
        if isinstance(x, dict):
            sym = next((str(x[k]).strip().upper() for k in ("nsecode", "nse_code", "symbol", "stock") if isinstance(x.get(k), str)), None)
            if sym in symset:
                out[sym] = dict(cap=str(x.get("marketcap") or x.get("Marketcap") or ""), sector=str(x.get("sector") or x.get("Sector") or ""))
            else:
                for v in x.values():
                    walk(v)
        elif isinstance(x, list):
            cur = None
            for it in x:
                if isinstance(it, str):
                    u = it.strip().upper()
                    if it.strip() == u and u in symset:
                        cur = u; out.setdefault(cur, {})
                    elif cur and u in CAPS and "cap" not in out[cur]:
                        out[cur]["cap"] = it.strip()
                    elif cur and "cap" in out[cur] and "sector" not in out[cur]:
                        out[cur]["sector"] = it.strip()
                elif isinstance(it, (list, dict)):
                    walk(it)
    walk(bucket)
    return out


def find_row(payload, date_str, hh=9, mm=25):
    """Returns (label, bucket, all_labels) for the hh:mm row of date_str."""
    if not isinstance(payload, dict):
        return None, None, []
    meta = payload.get("metaData") or payload.get("metadata")
    agg = payload.get("aggregatedStockList") or payload.get("aggregated_stock_list")
    labels = []
    if isinstance(meta, list) and meta and isinstance(agg, list) and isinstance(meta[0], dict):
        times = meta[0].get("tradeTimes")
        if isinstance(times, list) and len(times) == len(agg):
            for ts, bucket in zip(times, agg):
                dt = parse_ts(ts)
                if not dt:
                    continue
                labels.append(dt.strftime("%Y-%m-%d %H:%M"))
                if dt.strftime("%Y-%m-%d") == date_str and (dt.hour, dt.minute) == (hh, mm):
                    return dt.strftime("%d-%m-%Y %I:%M %p IST"), bucket, labels
    return None, None, labels


def collect_payloads():
    """One headless-browser visit to the scan page (taps 'Backtest Results'); returns the backtest JSON payloads seen."""
    from playwright.sync_api import sync_playwright
    url = os.getenv("CHARTINK_URL", "").strip()
    if not url:
        raise RuntimeError("CHARTINK_URL secret missing")
    payloads, urls = [], []
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        pg = br.new_context(viewport={"width": 1366, "height": 900}, user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")).new_page()

        def on_resp(r):
            try:
                if r.request.resource_type in ("xhr", "fetch") and ("backtest" in r.url.lower() or "process" in r.url.lower()):
                    d = r.json()
                    if isinstance(d, dict):
                        payloads.append(d)
                        urls.append(r.url)
            except Exception:
                pass

        pg.on("response", on_resp)
        pg.goto(url, wait_until="domcontentloaded", timeout=45_000)
        pg.wait_for_timeout(4_000)
        try:                                           # same as you tapping "Backtest Results" on the scan page
            pg.get_by_text("Backtest Results", exact=False).first.click(timeout=4_000)
            pg.wait_for_timeout(3_000)
        except Exception:
            pass
        try:
            pg.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.65)")
            pg.wait_for_timeout(3_500)
        except Exception:
            pass
        br.close()
    return payloads, urls


def fetch_925(date_str=None):
    """Returns dict(label, bucket, diag); label is None if today's 9:25 backtest row is not there yet."""
    date_str = date_str or now_ist().strftime("%Y-%m-%d")
    payloads, urls = collect_payloads()
    diag = dict(n_payloads=len(payloads), urls=urls[:5], labels_seen=[])
    for pl in payloads:
        label, bucket, labels = find_row(pl, date_str)
        diag["labels_seen"] = labels[-6:] or diag["labels_seen"]
        if label and bucket is not None:
            return dict(label=label, bucket=bucket, diag=diag)
    return dict(label=None, bucket=None, diag=diag)


def fetch_history(hh=9, mm=25):
    """Every past day's 9:25 row that the backtest page still holds -> {YYYY-MM-DD: bucket}."""
    out = {}
    for pl in collect_payloads()[0]:
        meta = pl.get("metaData") or pl.get("metadata")
        agg = pl.get("aggregatedStockList") or pl.get("aggregated_stock_list")
        if isinstance(meta, list) and meta and isinstance(agg, list) and isinstance(meta[0], dict):
            times = meta[0].get("tradeTimes")
            if isinstance(times, list) and len(times) == len(agg):
                for ts, bucket in zip(times, agg):
                    dt = parse_ts(ts)
                    if dt and (dt.hour, dt.minute) == (hh, mm) and bucket:
                        out[dt.strftime("%Y-%m-%d")] = bucket
    return out


def poll_925(start_hms, deadline_hms, every=CHARTINK_POLL_EVERY):
    """Poll until today's 9:25 row exists. Returns dict or None on deadline."""
    wait_until(start_hms)
    n = 0
    while True:
        n += 1
        try:
            res = fetch_925()
            if res["label"]:
                res["polls"], res["found_at"] = n, now_ist().strftime("%H:%M:%S")
                log(f"Chartink 9:25 row found on poll #{n}")
                return res
            log(f"poll #{n}: 9:25 row not there yet (labels seen: {res['diag']['labels_seen'][-2:]})")
        except Exception as e:
            log(f"poll #{n} warning: {e}")
        if past(deadline_hms):
            return None
        time.sleep(every)
