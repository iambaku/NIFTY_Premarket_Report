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
import re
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
    """Factual wording only: PCR has no universal bullish/bearish level."""
    if pcr is None:
        return ""
    return "(put OI higher than call OI)" if pcr >= 1 else "(call OI higher than put OI)"


# --------------------------------------------------------------- GIFT Nifty
def page_lines(url):
    """Download a web page and return its visible text as a list of lines."""
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                     timeout=(15, 40))
    r.raise_for_status()
    h = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", r.text)
    h = html.unescape(re.sub(r"(?s)<[^>]+>", "\n", h))
    return [ln.strip() for ln in h.splitlines() if ln.strip()]


def number_after(lines, label, lo, hi):
    """Find a line equal to `label` (optionally with ':') and return the first
    number within the next few lines (or on the same line) that lies in [lo, hi]."""
    pat = re.compile(rf"{re.escape(label)}\s*:?\s*(-?[\d,]+(?:\.\d+)?)?", re.I)
    for i, ln in enumerate(lines):
        m = pat.fullmatch(ln)
        if not m:
            continue
        cands = [m.group(1)] if m.group(1) else lines[i + 1:i + 5]
        for c in cands:
            try:
                v = float(c.replace(",", ""))
            except ValueError:
                continue
            if lo <= v <= hi:
                return v
    return None


def niftytrader_pcr():
    """Headline PCR, change-in-OI PCR and max pain from niftytrader.in."""
    lines = page_lines("https://www.niftytrader.in/nifty-put-call-ratio")
    pcr = number_after(lines, "PCR", 0.05, 6)
    if pcr is None:
        raise ValueError("PCR not found on page")
    return {
        "pcr": pcr,
        "chg_pcr": number_after(lines, "CHG IN OI PCR", -1e6, 1e6),
        "max_pain": number_after(lines, "Max Pain", 10000, 50000),
    }


def parse_gift(lines):
    """sgxnifty.org shows: 'Sgx Nifty' / 25,996.5 / +2.5 / 0.01%  -> (last, prev)."""
    for i, ln in enumerate(lines):
        if ln.lower() not in ("sgx nifty", "gift nifty") or i + 2 >= len(lines):
            continue
        try:
            last = float(lines[i + 1].replace(",", ""))
            m = re.search(r"([+\-\u2212\u25b2\u25bc])?\s*(\d+(?:\.\d+)?)", lines[i + 2])
            chg = float(m.group(2))
            if m.group(1) in ("-", "\u2212", "\u25bc"):
                chg = -chg
        except (ValueError, AttributeError):
            continue
        if 10000 < last < 60000 and abs(chg) < last * 0.05:
            return last, last - chg
    raise ValueError("GIFT Nifty value not found on page")


def gift_nifty():
    """GIFT Nifty (ex-SGX Nifty) via sgxnifty.org.
    NOTE: that site says it is NOT affiliated with SGX/NSE/NSE IX, so treat it
    as an unofficial indicator. Returns (last, previous_close)."""
    return parse_gift(page_lines("https://sgxnifty.org/"))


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
    head = "<b>🌏 GLOBAL CUES</b>"
    try:
        last, prev = gift_nifty()
        head += f"\nGIFT Nifty (sgxnifty.org, unofficial): {fmt_chg(last, prev)}"
        close = ctx.get("nifty_close")
        if close and abs(last / close - 1) < 0.05:
            gap = last - close
            head += f"\nImplied gap vs Nifty close: {gap:+,.0f} pts ({gap / close * 100:+.2f}%)"
    except Exception:
        head += "\nGIFT Nifty: ⚠️ unavailable, showing alternatives"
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
    a = src = None
    try:  # 1) NSE live option chain
        records = nse.get("/api/option-chain-indices?symbol=NIFTY")["records"]
        if not records.get("data"):
            raise ValueError("empty option chain")
        a, src = analyse_chain(records), "NSE live"
    except Exception:
        try:  # 2) NSE end-of-day F&O file
            records = fo_bhavcopy_records()
            a, src = analyse_chain(records), f"NSE EOD {records['asof']}, OI in lots"
        except Exception:
            pass
    nt = None
    try:  # 3) headline PCR from niftytrader.in
        nt = niftytrader_pcr()
    except Exception:
        pass
    if a is None and nt is None:
        raise RuntimeError("no options data source worked")

    f2 = lambda x: "n/a" if x is None else f"{x:.2f}"  # noqa: E731
    title = "<b>📊 OPTIONS: PCR & OI PROFILE</b>"
    if a:
        title += f" (expiry {esc(a['expiry'])})"
    out = [title]
    if nt:
        line = f"PCR (NiftyTrader): <b>{nt['pcr']:.2f}</b> {esc(pcr_mood(nt['pcr']))}"
        if nt.get("chg_pcr") is not None:
            line += f"\nChange-in-OI PCR: {nt['chg_pcr']:.2f}"
        out.append(line)
    if a:
        out.append(f"PCR ({esc(src)}): {f2(a['pcr_near'])} this expiry, "
                   f"{f2(a['pcr_all'])} all expiries")
    mp = (nt or {}).get("max_pain") or (a or {}).get("max_pain")
    if mp:
        out.append(f"Max Pain: <b>{int(mp):,}</b>")
    if a:
        for title2, key, tag in (("🧱 Resistance (top Call OI)", "resistance", "CE"),
                                 ("🛟 Support (top Put OI)", "support", "PE")):
            rows = [f"{k:>6} {tag}  OI {lakh(v[0]):>8}  chg {lakh(v[1]):>8}"
                    for k, v in a[key]]
            out.append(f"{title2}\n<pre>" + esc("\n".join(rows)) + "</pre>")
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
