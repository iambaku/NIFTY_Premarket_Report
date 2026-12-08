#!/usr/bin/env python3
"""Nifty pre-market briefing -> Telegram.

Sections: Nifty LTP (last close), India VIX, GIFT Nifty (ex-SGX), Crude,
FII/DII cash flows, PCR, Max Pain and OI profile (support/resistance).

Env vars: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID. If missing, prints to console.
Every section is isolated: if one source fails, the rest still get sent.
"""
import datetime as dt
import html
import os
import sys
import time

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
    """SGX Nifty was replaced by GIFT Nifty (NSE IX) in July 2023.

    There is no stable, free, official JSON API for it, so this is a hook.
    Return (last, previous_close) from whatever source you choose to plug in.
    """
    raise NotImplementedError("no GIFT Nifty data source configured")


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


def sec_gift(nse, ctx):
    try:
        last, prev = gift_nifty()
    except NotImplementedError:
        return "<b>🌏 GIFT NIFTY (ex-SGX)</b>\n⚠️ no data source configured"
    txt = f"<b>🌏 GIFT NIFTY (ex-SGX)</b>\n{fmt_chg(last, prev)}"
    if ctx.get("nifty_close"):
        gap = last - ctx["nifty_close"]
        txt += f"\nImplied gap vs Nifty close: {gap:+,.0f} pts ({gap / ctx['nifty_close'] * 100:+.2f}%)"
    return txt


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
    data = nse.get("/api/option-chain-indices?symbol=NIFTY")
    a = analyse_chain(data["records"])
    out = [f"<b>📊 OPTIONS: PCR & OI PROFILE</b> (expiry {esc(a['expiry'])})",
           f"PCR (this expiry): <b>{a['pcr_near']:.2f}</b> {esc(pcr_mood(a['pcr_near']))}",
           f"PCR (all expiries): {a['pcr_all']:.2f}",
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
             safe("🌏 GIFT NIFTY", sec_gift, nse, ctx),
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
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": c, "parse_mode": "HTML",
                  "disable_web_page_preview": "true"},
            timeout=20,
        )
        if not r.ok:
            print("Telegram error:", r.text, file=sys.stderr)
            r.raise_for_status()


if __name__ == "__main__":
    send(build_message())
