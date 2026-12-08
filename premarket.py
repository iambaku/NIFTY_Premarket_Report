#!/usr/bin/env python3
"""Nifty pre-market briefing -> Telegram.

Sections: Nifty LTP (last close), India VIX, global cues (GIFT/SGX alternative), Crude,
FII/DII cash flows, PCR, Max Pain and OI profile (support/resistance).

Env vars: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID. If missing, prints to console.
Every section is isolated: if one source fails, the rest still get sent.
"""
import csv
import datetime as dt
import html
import io
import os
import sys
import time
import zipfile

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NSE_URL = "https://www.nseindia.com"


# ----------------------------------------------------------------- helpers
def esc(x):
    return html.escape(str(x))


def arrow(chg):
    return "🟢▲" if chg > 0 else ("🔴▼" if chg < 0 else "⚪")


def fmt_chg(last, prev, dec=2):
    if last is None:
        return "n/a"
    if not prev:
        return f"{last:,.{dec}f}"
    chg = last - prev
    pct = chg / prev * 100
    return f"{last:,.{dec}f}  {arrow(chg)} {chg:+,.{dec}f} ({pct:+.2f}%)"


def lakh(x):
    return f"{x / 1e5:,.1f}L"


# ------------------------------------------------------------ Yahoo Finance
def yahoo(symbol):
    """Return (last, previous_close) from Yahoo's public chart endpoint."""
    r = requests.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
        params={"interval": "1d", "range": "5d"},
        headers={"User-Agent": UA},
        timeout=20,
    )
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
    last = res["meta"].get("regularMarketPrice") or closes[-1]
    if closes and abs(last - closes[-1]) < 1e-9 and len(closes) >= 2:
        prev = closes[-2]
    else:
        prev = closes[-1] if closes else None
    return last, prev


# --------------------------------------------------------------------- NSE
class NSE:
    """NSE needs browser-like headers + cookies from a page visit first."""

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": NSE_URL + "/option-chain",
        })
        for page in ("/", "/option-chain"):
            try:
                self.s.get(NSE_URL + page, timeout=20)
            except Exception:
                pass

    def get(self, path, retries=3):
        err = None
        for i in range(retries):
            try:
                r = self.s.get(NSE_URL + path, timeout=25)
                r.raise_for_status()
                return r.json()
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(2 * (i + 1))
        raise err


def parse_indices(data):
    out = {}
    for row in data.get("data", []):
        if row.get("index") in ("NIFTY 50", "INDIA VIX"):
            out[row["index"]] = (float(row["last"]), float(row["previousClose"]))
    return out


def analyse_chain(records, top=3):
    """PCR, max pain and top OI strikes for the nearest expiry."""
    near = records["expiryDates"][0]
    spot = records.get("underlyingValue")
    ce, pe = {}, {}
    tot_ce = tot_pe = 0
    for row in records["data"]:
        c, p = row.get("CE"), row.get("PE")
        tot_ce += (c or {}).get("openInterest", 0)
        tot_pe += (p or {}).get("openInterest", 0)
        if row.get("expiryDate") != near:
            continue
        k = row["strikePrice"]
        if c:
            ce[k] = (c.get("openInterest", 0), c.get("changeinOpenInterest", 0))
        if p:
            pe[k] = (p.get("openInterest", 0), p.get("changeinOpenInterest", 0))

    ce_sum = sum(v[0] for v in ce.values())
    pe_sum = sum(v[0] for v in pe.values())
    strikes = sorted(set(ce) | set(pe))

    def pain(k):
        return (sum(ce.get(s, (0, 0))[0] * max(0, k - s) for s in strikes) +
                sum(pe.get(s, (0, 0))[0] * max(0, s - k) for s in strikes))

    return {
        "expiry": near,
        "spot": spot,
        "pcr_near": pe_sum / ce_sum if ce_sum else None,
        "pcr_all": tot_pe / tot_ce if tot_ce else None,
        "max_pain": min(strikes, key=pain) if strikes else None,
        "resistance": sorted(ce.items(), key=lambda kv: kv[1][0], reverse=True)[:top],
        "support": sorted(pe.items(), key=lambda kv: kv[1][0], reverse=True)[:top],
    }


def pcr_mood(pcr):
    if pcr is None:
        return ""
    if pcr >= 1.3:
        return "very high (put-heavy)"
    if pcr >= 1.0:
        return "mildly bullish side"
    if pcr >= 0.7:
        return "neutral to mildly bearish side"
    return "low (call-heavy)"


# --------------------------------------------------------------- GIFT Nifty
def gift_nifty():
    """Optional hook. SGX Nifty became GIFT Nifty (NSE IX) in July 2023 and has
    no stable free API. If you find a source, return (last, previous_close)."""
    raise NotImplementedError("no GIFT Nifty data source configured")


# name, Yahoo symbol, decimals  (alternatives to SGX/GIFT Nifty as overnight cues)
GLOBAL = [
    ("S&P 500 futures", "ES=F", 2),
    ("Nasdaq futures", "NQ=F", 2),
    ("Dow futures", "YM=F", 0),
    ("Nikkei 225", "%5EN225", 0),
    ("Hang Seng", "%5EHSI", 0),
    ("KOSPI", "%5EKS11", 2),
    ("Straits Times", "%5ESTI", 2),
    ("INDA (India ETF, US)", "INDA", 2),
    ("USD/INR", "INR=X", 2),
    ("Dollar Index", "DX-Y.NYB", 2),
    ("US 10Y yield %", "%5ETNX", 2),
    ("Gold", "GC=F", 0),
]


def fmt_short(last, prev, dec):
    chg = last - prev if prev else 0
    pct = chg / prev * 100 if prev else 0
    return f"{last:>10,.{dec}f} {arrow(chg)} {pct:+.2f}%"


# ------------------------------------------- F&O end-of-day bhavcopy (fallback)
def _d(text):
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return dt.date.min


def parse_fo_bhavcopy(text):
    """Convert NSE UDiFF F&O bhavcopy CSV into the same shape as the live
    option-chain API, so analyse_chain() works on both. OI is in lots."""
    cells, spot = {}, None
    for row in csv.DictReader(io.StringIO(text)):
        r = {k.strip(): (v or "").strip() for k, v in row.items() if k}
        if r.get("TckrSymb") != "NIFTY" or r.get("OptnTp") not in ("CE", "PE"):
            continue
        lot = float(r.get("NewBrdLotQty") or 0) or 1.0
        strike = int(round(float(r["StrkPric"])))
        exp = r["XpryDt"]
        spot = float(r.get("UndrlygPric") or 0) or spot
        cell = cells.setdefault((strike, exp), {"strikePrice": strike, "expiryDate": exp})
        cell[r["OptnTp"]] = {
            "openInterest": float(r["OpnIntrst"]) / lot,
            "changeinOpenInterest": float(r.get("ChngInOpnIntrst") or 0) / lot,
        }
    expiries = sorted({k[1] for k in cells}, key=_d)
    return {"expiryDates": expiries, "underlyingValue": spot, "data": list(cells.values())}


def fo_bhavcopy_records(max_back=7):
    """Previous-session Nifty option chain from NSE's public EOD archive."""
    today = dt.datetime.now(IST).date()
    for back in range(max_back + 1):
        d = today - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        url = ("https://nsearchives.nseindia.com/content/fo/"
               f"BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip")
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Referer": NSE_URL}, timeout=30)
            if r.status_code != 200:
                continue
            z = zipfile.ZipFile(io.BytesIO(r.content))
            rec = parse_fo_bhavcopy(z.read(z.namelist()[0]).decode("utf-8", "ignore"))
        except Exception:
            continue
        if rec["data"]:
            rec["asof"] = f"{d:%d-%b-%Y}"
            return rec
    raise RuntimeError("no F&O bhavcopy found")


# ---------------------------------------------------------------- sections
def sec_snapshot(nse, ctx):
    try:
        idx = parse_indices(nse.get("/api/allIndices"))
        nifty, vix = idx["NIFTY 50"], idx["INDIA VIX"]
    except Exception:
        nifty, vix = yahoo("%5ENSEI"), yahoo("%5EINDIAVIX")
    ctx["nifty_close"] = nifty[0]
    return ("<b>📈 MARKET SNAPSHOT</b>\n"
            f"Nifty 50 (last close): {fmt_chg(*nifty)}\n"
            f"India VIX: {fmt_chg(*vix)}")


def sec_global(nse, ctx):
    head = "<b>🌏 GLOBAL CUES</b> (GIFT/SGX Nifty alternative)"
    try:
        last, prev = gift_nifty()
        head += f"\nGIFT Nifty: {fmt_chg(last, prev)}"
    except Exception:
        pass
    rows = []
    for name, sym, dec in GLOBAL:
        try:
            last, prev = yahoo(sym)
            rows.append(f"{name:<21}{fmt_short(last, prev, dec)}")
        except Exception:
            rows.append(f"{name:<21}{'n/a':>10}")
    return head + "\n<pre>" + esc("\n".join(rows)) + "</pre>"


def sec_crude(nse, ctx):
    brent, wti = yahoo("BZ=F"), yahoo("CL=F")
    return ("<b>🛢 CRUDE OIL</b>\n"
            f"Brent: ${fmt_chg(*brent)}\n"
            f"WTI: ${fmt_chg(*wti)}")


def sec_fiidii(nse, ctx):
    rows = nse.get("/api/fiidiiTradeReact")
    lines = []
    date = ""
    for r in rows:
        cat = r["category"].strip()
        net = float(str(r["netValue"]).replace(",", ""))
        buy = float(str(r["buyValue"]).replace(",", ""))
        sell = float(str(r["sellValue"]).replace(",", ""))
        date = r.get("date", date)
        lines.append(f"{cat:<8} Buy {buy:>9,.0f}  Sell {sell:>9,.0f}  "
                     f"Net {net:>+9,.0f} {arrow(net)}")
    return (f"<b>🏦 FII / DII (₹ Cr, {esc(date)})</b>\n<pre>"
            + esc("\n".join(lines)) + "</pre>")


def sec_oi(nse, ctx):
    src = "live"
    try:
        records = nse.get("/api/option-chain-indices?symbol=NIFTY")["records"]
        if not records.get("data"):
            raise ValueError("empty option chain")
    except Exception:
        records = fo_bhavcopy_records()
        src = f"EOD {records['asof']}, OI in lots"
    a = analyse_chain(records)
    f2 = lambda x: "n/a" if x is None else f"{x:.2f}"  # noqa: E731
    out = [f"<b>📊 OPTIONS: PCR & OI PROFILE</b> (expiry {esc(a['expiry'])}; {esc(src)})",
           f"PCR (this expiry): <b>{f2(a['pcr_near'])}</b> {esc(pcr_mood(a['pcr_near']))}",
           f"PCR (all expiries): {f2(a['pcr_all'])}",
           f"Max Pain: <b>{a['max_pain']:,}</b>"]
    for title, key, tag in (("🧱 Resistance (top Call OI)", "resistance", "CE"),
                            ("🛟 Support (top Put OI)", "support", "PE")):
        rows = [f"{k:>6} {tag}  OI {lakh(v[0]):>8}  chg {lakh(v[1]):>8}"
                for k, v in a[key]]
        out.append(f"{title}\n<pre>" + esc("\n".join(rows)) + "</pre>")
    return "\n".join(out)


def safe(name, fn, *args):
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        return f"<b>{esc(name)}</b>\n⚠️ unavailable ({esc(type(e).__name__)})"


def build_message():
    now = dt.datetime.now(IST)
    nse, ctx = NSE(), {}
    parts = [f"<b>🌅 NIFTY PRE-MARKET BRIEF</b>\n{now:%a, %d %b %Y, %H:%M} IST",
             safe("📈 MARKET SNAPSHOT", sec_snapshot, nse, ctx),
             safe("🌏 GLOBAL CUES", sec_global, nse, ctx),
             safe("🛢 CRUDE OIL", sec_crude, nse, ctx),
             safe("🏦 FII / DII", sec_fiidii, nse, ctx),
             safe("📊 OPTIONS", sec_oi, nse, ctx),
             "<i>Data is for information only, not trading advice.</i>"]
    return "\n\n".join(parts)


# ---------------------------------------------------------------- telegram
def send(text):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(text)
        return
    chunks, cur = [], ""
    for block in text.split("\n\n"):  # Telegram limit is 4096 chars
        if len(cur) + len(block) + 2 > 3900:
            chunks.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + block
    chunks.append(cur)
    for c in chunks:
        for attempt in range(1, 5):  # retry on slow/failed connections
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    data={"chat_id": chat, "text": c, "parse_mode": "HTML",
                          "disable_web_page_preview": "true"},
                    timeout=(15, 60),  # (connect, read) seconds
                )
                if r.ok:
                    break
                print(f"Telegram error (try {attempt}):", r.text, file=sys.stderr)
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    r.raise_for_status()  # bad token/chat id: retrying won't help
            except (requests.ConnectionError, requests.Timeout) as e:
                print(f"Network issue (try {attempt}): {e}", file=sys.stderr)
            if attempt == 4:
                raise SystemExit("Could not deliver message to Telegram")
            time.sleep(5 * attempt)


if __name__ == "__main__":
    send(build_message())
