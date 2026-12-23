#!/usr/bin/env python3
"""
Politikernas avkastning: hur det gick för aktierna som ledamöter i USA:s kongress köpt och sålt.

Källa: Hugging Face-datasetet austin-starks/congressional-stock-trades (House + Senate, 2012–), byggt ur de
officiella anmälningarna (PTR) med OCR och kontroll. Kurser: Yahoo (dagliga, split-justerade), 20 aktier per anrop.

Måttet per affär: aktiens utveckling 12 månader efter affären minus S&P 500 (SPY) under samma tid, i
procentenheter. För en försäljning räknas det omvänt (en aktie som föll efter försäljningen = ett bra beslut).
"Kopiera"-måttet räknar från dagen affären blev offentlig, alltså vad man själv hade fått genom att följa efter.

Skriver:
  <ut>/politicians/summary.json        rankning för tre perioder
  <ut>/politicians/m/<bioguide>.json   varje ledamots affärer med avkastning

Körs dagligen av .github/workflows/politicians.yml. Lokalt: python politician_returns.py <ut-mapp> [--max-tickers N]
"""
import bisect
import collections
import datetime as dt
import json
import os
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request

import pyarrow.parquet as pq

DATASET = "austin-starks/congressional-stock-trades"
TREE = f"https://huggingface.co/api/datasets/{DATASET}/tree/main/data/political_trade_events"
RESOLVE = f"https://huggingface.co/datasets/{DATASET}/resolve/main/"
LEGISLATORS = [
    "https://unitedstates.github.io/congress-legislators/legislators-current.json",
    "https://unitedstates.github.io/congress-legislators/legislators-historical.json",
]
SPARK = "https://query1.finance.yahoo.com/v7/finance/spark"
UA = {"User-Agent": "Mozilla/5.0 (Prisbevakning; politician returns)"}

HORIZON = 365          # dagar efter affären
MIN_TRADES = 10        # färre avslutade affärer → ingen plats i rankningen
CLIP = 100.0           # en enskild affär räknas högst ±100 procentenheter, så att en jättevinst inte avgör allt
STALE_DAYS = 7         # kurs som är äldre än så vid ett datum = saknas (avnoterad, uppköpt)
BENCH = "SPY"
TICKER = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")
PARTY = {"Democrat": "D", "Republican": "R", "Independent": "I"}


def get(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=90) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001 — nätfel: försök igen med paus
            if i == tries - 1:
                raise
            print(f"  försöker igen ({e})", file=sys.stderr)
            time.sleep(3 * (i + 1))


def day(v):
    """date/datetime → ordinaltal (dagar), så att jämförelser och uppslag blir enkla."""
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        v = v.date()
    return v.toordinal()


def iso(n):
    return dt.date.fromordinal(n).isoformat()


# ── Data ───────────────────────────────────────────────────────────────────

def load_trades(cache_dir):
    files = sorted(f["path"] for f in json.loads(get(TREE)) if f["path"].endswith(".parquet"))
    rows = []
    for path in files:
        local = os.path.join(cache_dir, os.path.basename(path))
        with open(local, "wb") as fh:
            fh.write(get(RESOLVE + path))
        rows += pq.read_table(local).to_pylist()
    print(f"{len(rows)} händelser i {len(files)} filer")
    return rows


def load_members():
    out = {}
    for url in LEGISLATORS:
        for p in json.loads(get(url)):
            bio = p["id"].get("bioguide")
            if not bio:
                continue
            term = p["terms"][-1]
            name = p["name"].get("official_full") or f'{p["name"].get("first", "")} {p["name"].get("last", "")}'.strip()
            out.setdefault(bio, {
                "name": name,
                "party": PARTY.get(term.get("party"), (term.get("party") or "")[:1]),
                "state": term.get("state", ""),
                "chamber": "senate" if term.get("type") == "sen" else "house",
            })
    return out


def stock_trades(rows):
    """Gällande versioner av köp/försäljningar av aktier med en amerikansk ticker; samma affär i flera rader slås ihop."""
    merged = {}
    for r in rows:
        if r["supersededAt"] is not None or not r["memberId"] or r["action"] not in ("purchase", "sale"):
            continue
        if r["assetTypeCode"] not in (None, "", "ST"):
            continue
        t = (r["ticker"] or "").strip().upper()
        if not TICKER.match(t) or not r["transactionDate"]:
            continue
        key = (r["memberId"], t, day(r["transactionDate"]), r["action"])
        m = merged.get(key)
        if m is None:
            merged[key] = {
                "member": r["memberId"], "name": r["displayName"], "chamber": r["chamber"],
                "ticker": t, "yahoo": t.replace(".", "-"), "action": r["action"],
                "d": key[2], "pub": day(r["availableAt"]) or key[2],
                "lo": r["amountLow"] or 0, "hi": r["amountHigh"] or 0, "url": r["sourceUrl"],
            }
        else:
            m["lo"] += r["amountLow"] or 0
            m["hi"] += r["amountHigh"] or 0
            m["pub"] = min(m["pub"], day(r["availableAt"]) or m["pub"])
    return list(merged.values())


def load_prices(symbols, chunk=20):
    """Yahoo spark: dagliga stängningskurser (split-justerade) 15 år bakåt, 20 aktier per anrop."""
    out = {}
    symbols = sorted(set(symbols))
    for i in range(0, len(symbols), chunk):
        part = symbols[i:i + chunk]
        q = urllib.parse.urlencode({"symbols": ",".join(part), "range": "15y", "interval": "1d"})
        try:
            data = json.loads(get(f"{SPARK}?{q}"))
        except Exception as e:  # noqa: BLE001
            print(f"  kurser saknas för {part[0]}…: {e}", file=sys.stderr)
            continue
        for res in data.get("spark", {}).get("result") or []:
            resp = (res.get("response") or [None])[0] or {}
            ts = resp.get("timestamp") or []
            closes = ((resp.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            days, vals = [], []
            for t, c in zip(ts, closes):
                if c is None or c <= 0:
                    continue
                d = dt.datetime.fromtimestamp(t, dt.timezone.utc).date().toordinal()
                if days and d <= days[-1]:
                    continue
                days.append(d)
                vals.append(c)
            if len(days) > 20:
                out[res["symbol"]] = (days, vals)
        if (i // chunk) % 25 == 0:
            print(f"  kurser {min(i + chunk, len(symbols))}/{len(symbols)}")
        time.sleep(0.25)
    return out


def price(series, d):
    """Senaste stängningskurs på eller före dag d; None om den är äldre än STALE_DAYS eller före första kursen."""
    days, vals = series
    i = bisect.bisect_right(days, d) - 1
    if i < 0 or d - days[i] > STALE_DAYS:
        return None
    return vals[i]


def change(series, a, b):
    pa, pb = price(series, a), price(series, b)
    return None if pa is None or pb is None else (pb / pa - 1) * 100


# ── Beräkning ──────────────────────────────────────────────────────────────

def score_trades(trades, prices, today):
    spy = prices[BENCH]
    last = spy[0][-1]
    for t in trades:
        s = prices.get(t["yahoo"])
        sign = 1 if t["action"] == "purchase" else -1
        t.update(r12=None, x12=None, c12=None, rnow=None, xnow=None)
        if s is None:
            continue
        end = t["d"] + HORIZON
        if end <= today:
            r = change(s, t["d"], end)
            b = change(spy, t["d"], end)
            if r is not None and b is not None:
                t["r12"] = r
                t["x12"] = sign * (r - b)
            cend = t["pub"] + HORIZON
            if cend <= today:
                rc, bc = change(s, t["pub"], cend), change(spy, t["pub"], cend)
                if rc is not None and bc is not None:
                    t["c12"] = sign * (rc - bc)
        r, b = change(s, t["d"], min(last, s[0][-1])), change(spy, t["d"], min(last, s[0][-1]))
        if r is not None and b is not None and s[0][-1] >= last - STALE_DAYS:
            t["rnow"] = r
            t["xnow"] = sign * (r - b)


def clip(v):
    return max(-CLIP, min(CLIP, v))


def r1(v):
    return None if v is None else round(v, 1)


def stats(ts):
    xs = [clip(t["x12"]) for t in ts]
    cs = [clip(t["c12"]) for t in ts if t["c12"] is not None]
    buys = [t["r12"] for t in ts if t["action"] == "purchase"]
    best = max(ts, key=lambda t: t["x12"])
    worst = min(ts, key=lambda t: t["x12"])
    return {
        "n": len(ts),
        "b": sum(t["action"] == "purchase" for t in ts),
        "s": sum(t["action"] == "sale" for t in ts),
        "avg": r1(statistics.fmean(xs)),
        "med": r1(statistics.median(xs)),
        "hit": round(100 * sum(x > 0 for x in xs) / len(xs)),
        "copy": r1(statistics.fmean(cs)) if cs else None,
        "buyRet": r1(statistics.fmean(buys)) if buys else None,
        "best": [best["ticker"], r1(best["x12"]), iso(best["d"]), best["action"][0]],
        "worst": [worst["ticker"], r1(worst["x12"]), iso(worst["d"]), worst["action"][0]],
    }


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "out"
    max_tickers = int(sys.argv[sys.argv.index("--max-tickers") + 1]) if "--max-tickers" in sys.argv else None
    os.makedirs(os.path.join(out, "politicians", "m"), exist_ok=True)
    cache = os.path.join(out, ".cache")
    os.makedirs(cache, exist_ok=True)

    rows = load_trades(cache)
    snapshot = max((r["availableAt"] for r in rows if r["availableAt"]), default=None)
    members = load_members()
    trades = stock_trades(rows)
    tickers = [t for t, _ in collections.Counter(t["yahoo"] for t in trades).most_common(max_tickers)]
    print(f"{len(trades)} aktieaffärer, {len(tickers)} tickers")
    prices = load_prices(tickers + [BENCH])
    if BENCH not in prices:
        sys.exit("ingen kurs för SPY — avbryter")
    if max_tickers:
        keep = set(tickers)
        trades = [t for t in trades if t["yahoo"] in keep]

    today = dt.date.today().toordinal()
    score_trades(trades, prices, today)
    done = [t for t in trades if t["x12"] is not None]
    print(f"{len(done)} affärer har ett helt år efter sig och kurser")

    by_member = collections.defaultdict(list)
    for t in trades:
        by_member[t["member"]].append(t)

    windows = {}
    for key, years in (("all", None), ("y5", 5), ("y3", 3)):
        start = dt.date(2012, 1, 1).toordinal() if years is None else today - years * 365
        rows_out = []
        for mid, ts in by_member.items():
            ok = [t for t in ts if t["x12"] is not None and t["d"] >= start]
            if len(ok) < MIN_TRADES:
                continue
            info = members.get(mid, {})
            rows_out.append({
                "id": mid, "name": info.get("name") or ts[0]["name"], "party": info.get("party", ""),
                "state": info.get("state", ""), "ch": info.get("chamber") or ts[0]["chamber"], **stats(ok),
            })
        rows_out.sort(key=lambda r: (-r["avg"], -r["n"]))
        everyone = [t for t in done if t["d"] >= start]
        windows[key] = {"from": iso(start), "rows": rows_out, "congress": stats(everyone) if everyone else None}

    summary = {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source": {"dataset": f"https://huggingface.co/datasets/{DATASET}", "snapshot": str(snapshot)[:10]},
        "horizonDays": HORIZON, "benchmark": BENCH, "minTrades": MIN_TRADES, "clip": CLIP,
        "trades": len(trades), "scored": len(done),
        "tickers": {"priced": sum(1 for t in tickers if t in prices), "missing": sum(1 for t in tickers if t not in prices)},
        "windows": windows,
    }
    with open(os.path.join(out, "politicians", "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, separators=(",", ":"))

    fields = ["ticker", "action", "date", "published", "amountLow", "amountHigh", "r12", "x12", "c12", "rNow", "xNow", "url"]
    for mid, ts in by_member.items():
        info = members.get(mid, {})
        ts.sort(key=lambda t: -t["d"])
        doc = {
            "id": mid, "name": info.get("name") or ts[0]["name"], "party": info.get("party", ""),
            "state": info.get("state", ""), "ch": info.get("chamber") or ts[0]["chamber"], "fields": fields,
            "trades": [[t["ticker"], t["action"][0], iso(t["d"]), iso(t["pub"]), t["lo"], t["hi"],
                        r1(t["r12"]), r1(t["x12"]), r1(t["c12"]), r1(t["rnow"]), r1(t["xnow"]), t["url"]] for t in ts],
        }
        with open(os.path.join(out, "politicians", "m", f"{mid}.json"), "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"klart: {len(windows['all']['rows'])} ledamöter i rankningen, {len(by_member)} ledamotsfiler")


if __name__ == "__main__":
    main()
