"""Collects public market data and writes everything to a private store. Usage: STORE=<folder> python collect.py <mode>

Nothing about what is collected is in this code: names, sources and limits come from STORE/config.yml, the questions put to
the language model from STORE/prompts.yml, and every result goes to STORE/data.

feeds  : sweep news, newsletter, podcast and official feeds into data/inbox/
india  : NSE movers, FII/DII flows, bulk/block deals, filings and calls into data/raw/
evening: india, then a digest of everything since the last one (evening_a and evening_b are its two halves)
us     : feeds, prices, mood gauges, X, summaries -> data/digest/<IST date>.md (on Fridays also data/weekly/)
news   : feeds and one news brief -> data/digest/<IST date>-news.md
calls  : new earnings calls, results and decks; audio: new call recordings (both also run inside india and us)
history_us: past US calls, one checked record each
closes, fundamentals, results, results_us, investors, filings, annual_reports: one data set each
probe  : check every direct feed; saves nothing
Every source is optional: a failure is written into the digest's status table, never fatal.
"""
import collections, csv, datetime as dt, html, io, json, math, os, pathlib, re, sys, time, urllib.parse

import feedparser, requests, yaml

STORE = pathlib.Path(os.environ["STORE"])
D = STORE / os.environ.get("DATA", "data")  # another folder name keeps a trial run apart from the real data
CFG = yaml.safe_load((STORE / "config.yml").read_text())
PROMPTS = yaml.safe_load((STORE / "prompts.yml").read_text())
UA = {"User-Agent": "feed-reader/1.0"}
BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36",
           "Accept-Language": "en-US,en;q=0.9"}
NOW = dt.datetime.now(dt.timezone.utc)
TODAY = (NOW + dt.timedelta(hours=5, minutes=30)).date().isoformat()  # IST date
GKEY = os.environ.get("GEMINI_API_KEY", "")
GMODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
GAPI = "https://generativelanguage.googleapis.com"
STATUS = {}


def ask(key, **kw):
    """A question from prompts.yml with its {fields} filled in; the other braces (JSON shapes) stay as they are."""
    return re.sub(r"\{(" + "|".join(kw) + r")\}", lambda m: str(kw[m[1]]), PROMPTS[key]) if kw else PROMPTS[key]


def safe(name, fn, *a):
    try:
        out = fn(*a)
        STATUS[name] = "ok"
        return out
    except Exception as e:  # one broken source must not stop the rest
        STATUS[name] = f"missing ({type(e).__name__}: {str(e)[:90]})"
        return None


def jload(p, default):
    return json.loads(p.read_text()) if p.exists() else default


def archive(p):
    """Collected data is never lost: move a file a run is about to rewrite into
    <folder>/archive/ first."""
    if p.exists():
        (p.parent / "archive").mkdir(parents=True, exist_ok=True)
        p.rename(p.parent / "archive" / f"{p.stem}-replaced-{NOW:%Y%m%d-%H%M}UTC{p.suffix}")


def jsave(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, default=str))


def clean(s, n):
    s = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", html.unescape(re.sub(r"<[^>]+>", " ", s or "")))  # podcast notes pad names with zero-width chars
    return re.sub(r"\s+", " ", s).strip()[:n]


def pct(a, b):
    return round((a / b - 1) * 100, 2) if a and b else None


def parse_fred(text):
    rows = [r.split(",") for r in text.strip().splitlines()[1:]]
    vals = [(d, float(v)) for d, v in rows if v not in (".", "")]
    return vals[-1] if vals else None


def get(url, headers=UA, **kw):
    r = requests.get(url, headers=headers, timeout=kw.pop("timeout", 40), **kw)
    r.raise_for_status()
    return r


# ---------- tracked names: who and what we follow everywhere ----------

def follow():
    """Every tracked name -> (name words, industry words). Watchlist names missing from 'follow' use their symbol."""
    f = CFG.get("follow") or {}
    return {s: ((f.get(s) or {}).get("n") or [s.removesuffix(".NS")], (f.get(s) or {}).get("ind") or [])
            for s in dict.fromkeys(CFG["watchlist"] + list(f))}


def follow_queries():
    q = lambda ws: " OR ".join(f'"{w}"' for w in ws)
    names = [n[0] for n, _ in follow().values()]
    inds = list(dict.fromkeys(w for _, i in follow().values() for w in i))
    k = CFG.get("news_terms_per_query", 6)
    return [q(names[i:i + k]) for i in range(0, len(names), k)] + [q(inds[i:i + k]) for i in range(0, len(inds), k)]


def mention_re(words):
    pats = [re.escape(w) if w.isupper() else "(?i:" + re.escape(w) + ")" for w in words]
    return re.compile(r"(?<![\w])\$?(?:" + "|".join(pats) + r")(?!\w)") if pats else None


def chatter_hits(docs):
    """docs: [(source, text, title, link)] -> {symbol: [hit]}, company mentions (max 12) before industry ones (max 5)."""
    out = {}
    for sym, (n, ind) in follow().items():
        rn, ri = mention_re(n), mention_re(ind)
        found = {"company": [], "industry": []}
        for src, text, title, link in docs:
            m = rn.search(text)
            about, m = ("company", m) if m else ("industry", ri.search(text) if ri else None)
            if m:
                found[about].append({"about": about, "src": src, "title": clean(title, 150), "link": link,
                                     "snip": clean(text[max(0, m.start() - 250):m.end() + 350], 600)})
        if found["company"] or found["industry"]:
            out[sym] = found["company"][:12] + found["industry"][:5]
    return out


# ---------- feeds ----------

def podcast_feed(name, state):
    feeds = state.setdefault("podcast_feeds", {})
    if name not in feeds:
        r = get("https://itunes.apple.com/search", params={"term": name, "entity": "podcast", "limit": 1}).json()
        feeds[name] = r["results"][0]["feedUrl"]
    return feeds[name]


def youtube_feed(handle, state):
    ids = state.setdefault("youtube_ids", {})
    if handle not in ids:
        h = handle
        if h.startswith("http"):  # a video link: oEmbed names its channel
            h = get("https://www.youtube.com/oembed", params={"url": h, "format": "json"}).json()["author_url"]
            print(f"youtube: {handle} -> {h}")
        page = get(h if h.startswith("http") else f"https://www.youtube.com/{h}", headers=BROWSER).text
        ids[handle] = re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', page).group(1)
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={ids[handle]}"


def parse_feed(content):
    f = feedparser.parse(content)
    if not f.entries and (f.bozo or not f.version):  # an HTML block page parses with no error but no feed version
        raise ValueError("not a feed")
    return f


def read_feed(url, source, kind, seen, limit=20, headers=UA):
    f = parse_feed(get(url, headers=headers).content)
    out, cutoff = [], NOW - dt.timedelta(days=3)
    for e in f.entries[:limit]:
        key = e.get("id") or e.get("link")
        when = e.get("published_parsed") or e.get("updated_parsed")
        if key in seen or (when and dt.datetime(*when[:6], tzinfo=dt.timezone.utc) < cutoff):
            continue
        seen[key] = NOW.isoformat()
        audio = next((l["href"] for l in e.get("links", []) if l.get("type", "").startswith("audio")), None)
        body = e.get("content", [{}])[0].get("value") if kind == "substack" else None
        out.append({"kind": kind, "source": source, "title": clean(e.get("title"), 300), "link": e.get("link"),
                    "published": e.get("published", ""), "summary": clean(e.get("summary"), 600),
                    "content": clean(body, 20000) if body else None, "audio": audio, "seen_at": NOW.isoformat()})
    return out


def feed_jobs(state):
    jobs = [(d if d.startswith("http") else f"https://{d}/feed", d.split("/")[2] if d.startswith("http") else d, "substack", UA)
            for d in CFG["substack"]]  # paid posts: the feed carries only the free preview, which is all we use
    jobs += [(f"https://news.google.com/rss/search?q={urllib.parse.quote(q + ' when:1d')}&hl=en-IN&gl=IN&ceid=IN:en",
              f"news: {q[:70]}", "news", UA) for q in CFG["news"] + follow_queries()]
    jobs += [(u, k, "official" if k.split()[0] in ("Fed", "RBI", "SEBI", "SEC", "BLS", "Federal") else "news", BROWSER)
             for k, u in CFG["rss"].items()]
    for name in CFG["podcasts"]:
        u = safe(f"podcast lookup: {name}", podcast_feed, name, state)
        if u:
            jobs.append((u, name, "podcast", UA))
    for h in CFG["youtube"]:
        u = safe(f"youtube lookup: {h}", youtube_feed, h, state)
        if u:
            jobs.append((u, h, "youtube", UA))
    return jobs


def probe():
    """Check every direct feed without touching saved state: status, items, newest title."""
    for url, source, kind, hdr in feed_jobs(jload(D / "state.json", {})):
        if "news.google" in url:
            continue
        try:
            f = parse_feed(get(url, headers=hdr).content)
            e = f.entries[0] if f.entries else {}
            print(f"PROBE ok   | {kind} | {source} | {len(f.entries)} items | {e.get('published', '')[:25]} | {clean(e.get('title'), 80)}")
        except Exception as ex:
            print(f"PROBE FAIL | {kind} | {source} | {type(ex).__name__}: {str(ex)[:120]}")


def feeds():
    state = jload(D / "state.json", {})
    seen = state.setdefault("seen", {})
    jobs = feed_jobs(state)
    new = []
    for url, source, kind, hdr in jobs:
        new += safe(f"{kind}: {source}", read_feed, url, source, kind, seen, 20, hdr) or []
        if "news.google" in url:
            time.sleep(3)  # Google News returns 429 on bursts
    if len(seen) > 8000:  # keep the dedupe list small
        state["seen"] = dict(sorted(seen.items(), key=lambda kv: kv[1])[-5000:])
    inbox = D / "inbox" / f"{NOW.date().isoformat()}.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    with inbox.open("a") as fh:
        for it in new:
            fh.write(json.dumps(it) + "\n")
    jsave(D / "state.json", state)
    print(f"feeds: {len(new)} new items")
    return new


# ---------- India ----------

def nifty500():
    cache = D / "nifty500.csv"
    for u in ("https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
              "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"):
        try:
            cache.write_bytes(get(u, headers=BROWSER).content)
            break
        except Exception:
            pass
    return list(csv.DictReader(cache.open()))  # shortcut: uses last good copy if both hosts block us


def movers(names, b, n=12):
    """Biggest moves in the latest finished NSE session. b = nse_closes(), so a job that starts after midnight IST
    still reports the right day (Yahoo's newest row is empty then)."""
    chg = sorted(((b["eq"][s[:-3]][1], s) for s in names if b["eq"].get(s[:-3], (0, None))[1] is not None), reverse=True)
    if not chg:
        raise RuntimeError("no Nifty 500 name in the NSE file")
    row = lambda c, s: {"symbol": s, "name": names[s] + (" [check: split or bonus?]" if c <= -20 else ""), "chg%": c}  # NSE's previous close is not adjusted
    return {"date": b["date"], "up": [row(*x) for x in chg[:n]], "down": [row(*x) for x in chg[::-1][:n]],
            "breadth": f"{sum(c > 0 for c, _ in chg)} up / {sum(c < 0 for c, _ in chg)} down"}


def nse():
    s = requests.Session()
    s.headers.update(BROWSER)
    s.get("https://www.nseindia.com", timeout=20)  # sets the cookies the API wants
    fii = s.get("https://www.nseindia.com/api/fiidiiTradeReact", timeout=20).json()
    deals = s.get("https://www.nseindia.com/api/snapshot-capital-market-largedeal", timeout=20).json()
    keep = ("symbol", "clientName", "buySell", "qty", "watp")
    ann = []
    for sym in [w[:-3] for w in CFG["watchlist"] if w.endswith(".NS")]:
        rows = safe(f"NSE filings {sym}", lambda: s.get("https://www.nseindia.com/api/corporate-announcements",
                    params={"index": "equities", "symbol": sym}, timeout=20).json()) or []
        ann += [{"symbol": sym, "date": a.get("an_dt"), "subject": a.get("desc"), "detail": clean(a.get("attchmntText"), 250),
                 "file": a.get("attchmntFile")} for a in rows[:4]
                if dt.datetime.strptime(a.get("an_dt", "01-Jan-2000")[:11], "%d-%b-%Y") >= NOW.replace(tzinfo=None) - dt.timedelta(days=7)]
        time.sleep(1)
    return {"fii_dii": fii, "announcements": ann, **{k: [{f: d.get(f) for f in keep} for d in deals.get(k, [])[:40]]
                               for k in ("BULK_DEALS_DATA", "BLOCK_DEALS_DATA")}}


def filing_notes(anns):
    """2-3 plain lines on what each filed PDF says, -> data/filing_notes/notes.json {pdf url: note}.
    Each PDF is read once and the note is checked against it in a second call (the first test had 3 wrong notes in 17); one that fails
    is left out and tried again next run. The PDF's text is kept in data/filing_notes/text/."""
    import base64
    from pypdf import PdfReader
    p = D / "filing_notes" / "notes.json"
    notes = jload(p, {})
    names = {k: v["n"][0] for k, v in (CFG.get("follow") or {}).items() if v.get("n")}
    stop_at = time.time() + 10 * 60  # GitHub minutes: whatever is left waits for the next run
    for a in anns:
        url = a.get("file") or ""
        if url in notes or not url.lower().endswith(".pdf") or time.time() > stop_at:
            continue

        def one():
            blob = get(url, headers=BROWSER, timeout=120).content
            if blob[:4] != b"%PDF":
                raise RuntimeError("not a PDF")
            text = "\n".join(f"=== page {i} ===\n{pg.extract_text() or ''}" for i, pg in enumerate(PdfReader(io.BytesIO(blob)).pages, 1))[:200000]
            if len(blob) <= 18e6:
                doc = {"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(blob).decode()}}
            elif len(text) > 3000:  # too large to send whole (scheme notices): its text is enough
                doc = {"text": text}
            else:
                raise RuntimeError(f"scanned PDF too large to read ({len(blob) / 1e6:.0f} MB)")
            tidy = lambda t: clean(t.replace("**", ""), 700)
            note = tidy(gem([doc, {"text": ask("filing", name=names.get(a["symbol"] + ".NS", a["symbol"]), date=a["date"][:11], subject=a["subject"])}], model=CM))
            if len(note) < 30 or "UNREADABLE" in note:
                raise RuntimeError("Gemini could not read it")
            time.sleep(6)  # free tier's per-minute limit
            note = tidy(gem([doc, {"text": ask("filing_check") + note}], model=CM)).removeprefix("Note: ")
            notes[url] = {"symbol": a["symbol"], "date": a["date"], "subject": a["subject"], "note": note}
            jsave(p, notes)
            txt = D / "filing_notes" / "text" / f"{pathlib.PurePosixPath(url).stem}.txt"
            txt.parent.mkdir(parents=True, exist_ok=True)
            txt.write_text(text)
        safe(f"filing note {a['symbol']} {url.rsplit('/', 1)[-1][:60]}", one)
        time.sleep(6)


def india(sweep=True):
    if sweep:
        feeds()
    STATUS.clear()  # feed status is reported by the US run; keep only India sources here
    lst = safe("Nifty 500 list", nifty500) or []
    names = {r["Symbol"] + ".NS": f'{r["Company Name"]} ({r["Industry"]})' for r in lst}
    out = {"nifty500_movers": safe("India movers", lambda: movers(names, nse_closes())) if names else None,
           "nse": safe("NSE flows and deals", nse), "status": STATUS}
    safe("filing notes", filing_notes, (out["nse"] or {}).get("announcements", []))
    safe("call recordings", call_audio)
    safe("earnings calls", calls, CFG.get("call_docs_cap", {}).get("india_job", 30))
    out["status"] = STATUS
    archive(D / "raw" / f"{TODAY}-india.json")
    jsave(D / "raw" / f"{TODAY}-india.json", out)


# ---------- US close + digest ----------

def markets():
    import yfinance as yf
    syms = list(CFG["markets"]) + CFG["watchlist"]
    df = yf.download(syms, period="2mo", progress=False, auto_adjust=False, threads=True)
    close, vol = df["Close"], df["Volume"]
    out, series = {}, {}
    for s in syms:
        c, v = close[s].dropna(), vol[s].dropna()
        series[s] = (c, v)
        if len(c) >= 2:
            out[s] = {"label": CFG["markets"].get(s, s), "close": round(float(c.iloc[-1]), 2),
                      "1d%": pct(c.iloc[-1], c.iloc[-2]), "5d%": pct(c.iloc[-1], c.iloc[-6]) if len(c) >= 6 else None,
                      "date": str(c.index[-1].date()),
                      "vol_x20d": round(float(v.iloc[-1] / v.iloc[-21:-1].mean()), 1) if len(v) > 21 and v.iloc[-21:-1].mean() else None}
    b = safe("NSE official closes", nse_closes)
    live = (NOW + dt.timedelta(hours=5, minutes=30)).hour < 16  # Yahoo's bar for today is intraday until the NSE close
    for s, (c, v) in series.items():
        if not b or s not in out or (out[s]["date"] > b["date"] and not (out[s]["date"] == TODAY and live)):
            continue  # NSE official close wins for Indian names unless Yahoo already has a newer finished session
        if s.endswith(".NS") and s[:-3] in b["eq"]:
            px, one, qty = b["eq"][s[:-3]]
        elif NSE_IDX.get(s) in b["idx"]:
            (px, one), qty = b["idx"][NSE_IDX[s]], None
        else:
            continue
        bd = dt.date.fromisoformat(b["date"])
        c, v = c[c.index.date < bd], v[v.index.date < bd]  # sessions before the NSE one
        out[s].update({"close": px, "1d%": one, "5d%": pct(px, c.iloc[-5]) if len(c) >= 5 else None, "date": b["date"], "src": "NSE",
                       "vol_x20d": round(qty / float(v.iloc[-20:].mean()), 1) if qty and len(v) >= 20 and v.iloc[-20:].mean() else None})
    sensex_check(out)
    return out


def sensex_check(out):
    """Sensex has no official source we can reach (BSE's API blocks runners), so flag Yahoo's value when it disagrees
    with NSE's official Nifty 50 for the same day."""
    sx, nf = out.get("^BSESN"), out.get("^NSEI")
    if not (sx and nf and nf.get("src") == "NSE" and sx["date"] == nf["date"] and sx["1d%"] is not None and nf["1d%"] is not None):
        return
    if abs(sx["1d%"] - nf["1d%"]) > 0.5:  # the two indices rarely differ by more than ~0.3 pt in a day
        sx["warn"] = f"Yahoo Sensex {sx['1d%']}% vs official Nifty 50 {nf['1d%']}%: likely wrong, use the reported close"
        STATUS["Sensex (Yahoo)"] = f"suspect ({sx['warn']})"


NSE_IDX = {"^NSEI": "Nifty 50", "^NSEMDCP50": "Nifty Midcap 50", "^NSEBANK": "Nifty Bank", "^CNXIT": "Nifty IT",
           "^CNXSC": "Nifty Smallcap 100", "^INDIAVIX": "India VIX"}


def parse_bhav(text):
    """NSE bhavcopy CSV -> {symbol: (close, 1d%, traded qty)}; equity series only."""
    out = {}
    for r in csv.DictReader(io.StringIO(text), skipinitialspace=True):
        r = {k.strip(): (v or "").strip() for k, v in r.items()}
        if r.get("SERIES") in ("EQ", "BE", "BZ", "SM", "ST") and r["SYMBOL"] not in out:
            c, p = float(r["CLOSE_PRICE"]), float(r["PREV_CLOSE"])
            out[r["SYMBOL"]] = (c, pct(c, p), float(r["TTL_TRD_QNTY"]))
    return out


def parse_idx(text):
    """NSE all-index close CSV -> {index name: (close, 1d%)}."""
    out = {}
    for r in csv.DictReader(io.StringIO(text), skipinitialspace=True):
        r = {k.strip(): (v or "").strip() for k, v in r.items()}
        try:
            out[r["Index Name"]] = (float(r["Closing Index Value"]), round(float(r["Change(%)"]), 2))
        except (KeyError, ValueError):
            pass
    return out


def nse_closes():
    """Official NSE closes for the latest session; Yahoo's Indian bars often arrive a day late."""
    day = dt.date.fromisoformat(TODAY)
    for back in range(7):
        d = day - dt.timedelta(days=back)
        if d.weekday() > 4 or (back == 0 and (NOW + dt.timedelta(hours=5, minutes=30)).hour < 18):
            continue  # today's file only after 6 PM IST: a file served mid-session is not a close
        r = requests.get(f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv", headers=BROWSER, timeout=30)
        if r.status_code != 200 or "SYMBOL" not in r.text[:200]:
            continue
        i = requests.get(f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv", headers=BROWSER, timeout=30)
        return {"date": d.isoformat(), "eq": parse_bhav(r.text), "idx": parse_idx(i.text) if i.status_code == 200 else {}}
    raise RuntimeError("no NSE bhavcopy in the last 7 days")


def closes():
    """Prices only (~1 min): data/closes/latest.json for a quick price refresh."""
    m = markets()
    for s, prev in jload(D / "closes" / "latest.json", {}).get("markets", {}).items():
        if s not in m or prev.get("date", "") > m[s].get("date", ""):
            m[s] = prev  # Yahoo sometimes serves an older bar; never go back in time
    out = {"asof": NOW.isoformat(timespec="minutes"), "markets": m, "status": STATUS}
    jsave(D / "closes" / "latest.json", out)
    jsave(D / "closes" / f"{NOW + dt.timedelta(hours=5, minutes=30):%Y-%m-%d_%H%M}IST.json", out)  # every run kept


def investor_prices():
    """Prices of the stocks the followed US investors own (data/13f/latest.json, see holdings_13f.py), so their old
    filings can be read against today's price -> data/13f/prices.json."""
    import yfinance as yf
    j = jload(D / "13f" / "latest.json", None)
    if not j:
        return {}
    want = {x["tk"] for x in j["common"] if x["tk"] and x["n"] >= 3}
    for f in j["funds"]:
        want |= {r["tk"] for r in [r for r in f["rows"] if r["tk"]][:15]}
        want |= {c["tk"] for c in [c for c in f["changes"] if c["tk"]][:15]}
    period, public = max(f["period"] for f in j["funds"]), max(f["filed"] for f in j["funds"])
    start = (dt.date.fromisoformat(period) - dt.timedelta(days=7)).isoformat()
    df = yf.download(sorted(want), start=start, auto_adjust=False, progress=False, threads=True)["Close"]
    out = {}
    for t in df:
        c = df[t].dropna()
        then = c[:period]
        if len(c) and len(then):
            seen = c[c.index > public]  # first close after the filings came out: what a follower could have paid
            out[t] = {"then": round(float(then.iloc[-1]), 2), "public": round(float(seen.iloc[0]), 2) if len(seen) else None, "now": round(float(c.iloc[-1]), 2), "date": str(c.index[-1].date()),
                      "chg%": pct(float(c.iloc[-1]), float(then.iloc[-1])),
                      "public%": pct(float(c.iloc[-1]), float(seen.iloc[0])) if len(seen) else None}
    if not out:
        raise RuntimeError("no prices returned")
    for t in [x["tk"] for x in j["common"] if not x["etf"] and x["n"] >= 4 and x["tk"] in out]:  # valuation of the widely owned ones
        try:
            i = yf.Ticker(t).info
            out[t].update(pe=_num(i.get("trailingPE")), fpe=_num(i.get("forwardPE")), hi52=_num(i.get("fiftyTwoWeekHigh")))
        except Exception:
            pass  # the price still shows without it
    jsave(D / "13f" / "prices.json", {"asof": NOW.isoformat(timespec="minutes"), "period": period, "public": public, "missing": sorted(want - set(out)), "px": out})
    return out


def us_movers():
    import yfinance as yf
    rows = lambda q: [{"symbol": x["symbol"], "name": x.get("shortName", ""), "chg%": round(x["regularMarketChangePercent"], 2),
                       "mcap_bn": round(x.get("marketCap", 0) / 1e9, 1)}
                      for x in yf.screen(q, count=25)["quotes"] if x.get("marketCap", 0) >= 3e8][:12]
    return {"up": rows("day_gainers"), "down": rows("day_losers")}


def mood(mkts):
    m = {}
    cnn = safe("CNN Fear & Greed", lambda: get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata", headers=BROWSER).json())
    if cnn:
        m["fear_greed"] = f'{round(cnn["fear_and_greed"]["score"])} {cnn["fear_and_greed"]["rating"]}'
    c = safe("Crypto Fear & Greed", lambda: get("https://api.alternative.me/fng/?limit=1").json()["data"][0])
    if c:
        m["crypto_fear_greed"] = f'{c["value"]} {c["value_classification"]}'
    f = safe("BTC funding (OKX)", lambda: get("https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP").json()["data"][0])
    if f:
        m["btc_funding_8h%"] = round(float(f["fundingRate"]) * 100, 4)
    for sid, label in CFG["fred"].items():
        v = safe(f"FRED {sid}", lambda s=sid: parse_fred(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={s}").text))
        if v:
            m[label] = f"{v[1]} ({v[0]})"
    for s in ("^VIX", "^INDIAVIX"):
        if s in mkts:
            m[CFG["markets"][s]] = mkts[s]["close"]
    return m


def log_mood(m):
    p = D / "series" / "sentiment.csv"
    rows = list(csv.DictReader(p.open())) if p.exists() else []
    prev = rows[-1] if rows else {}
    rows = [r for r in rows if r["date"] != TODAY] + [{"date": TODAY, **m}]
    cols = ["date"] + sorted({k for r in rows for k in r if k != "date"})
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="") as fh:
        w = csv.DictWriter(fh, cols)
        w.writeheader()
        w.writerows(rows)
    return prev


def tweets():
    tok = os.environ.get("APIFY_TOKEN")
    if not tok:
        raise RuntimeError("APIFY_TOKEN secret not set")
    # One run per 5-handle OR query: a single run stops around 50 posts on the free Apify plan
    since = f"{(NOW - dt.timedelta(days=1)):%Y-%m-%d}"
    hs = CFG["x_handles"]
    posts = []
    for chunk in (hs[i:i + CFG["x_chunk"]] for i in range(0, len(hs), CFG["x_chunk"])):
        r = requests.post(f"https://api.apify.com/v2/acts/{CFG['x_actor']}/run-sync-get-dataset-items",
                          headers={"Authorization": f"Bearer {tok}"}, timeout=300,
                          json={"searchTerms": ["(" + " OR ".join(f"from:{h}" for h in chunk) + f") -filter:replies since:{since}"],
                                "maxItems": CFG["x_per_chunk"], "queryType": "Latest"})
        if not r.ok:  # Apify puts the reason (credit, input) in the body
            raise RuntimeError(f"Apify {r.status_code}: {r.text[:160]}")
        posts += r.json()
    # every tracked name: US by cashtag, India by name (min likes filters spam)
    fl, k, ml = follow(), CFG.get("x_name_chunk", 6), CFG.get("x_name_min_likes", {})
    us_t = [f"${s}" for s in fl if "." not in s and s not in CFG.get("x_skip", [])]
    in_t = [f'"{fl[s][0][0]}"' for s in fl if s.endswith(".NS")]
    for terms, likes in ((us_t, ml.get("us", 50)), (in_t, ml.get("in", 2))):
        for i in range(0, len(terms), k):
            r = safe(f"X names {terms[i]}", lambda: requests.post(
                f"https://api.apify.com/v2/acts/{CFG['x_actor']}/run-sync-get-dataset-items",
                headers={"Authorization": f"Bearer {tok}"}, timeout=300,
                json={"searchTerms": ["(" + " OR ".join(terms[i:i + k]) + f") min_faves:{likes} -filter:replies since:{since}"],
                      "maxItems": CFG["x_per_chunk"], "queryType": "Top"}).json())
            posts += r if isinstance(r, list) else []
    if not posts:  # a scraper that turns us away still answers "succeeded" with nothing in it
        raise RuntimeError("no posts from any search: check the scraper's plan or terms")
    return [{"by": t.get("author", {}).get("userName") or t.get("author", {}).get("username"), "at": t.get("createdAt"), "text": clean(t.get("text"), 500),
             "likes": t.get("likeCount")} for t in posts if t.get("text")]


def fund_trades():
    """Day-to-day change in the daily holdings files listed in config `fund_files`."""
    out = []
    for fund, url in CFG["fund_files"].items():
        rows = [r for r in csv.DictReader(get(url, headers=BROWSER).text.splitlines()) if r.get("ticker")]
        new = {r["ticker"]: float(r["shares"].replace(",", "")) for r in rows}
        p = D / CFG.get("fund_folder", "funds") / f"{fund}.json"
        old = jload(p, {})
        if old:
            for t in sorted(set(new) | set(old)):
                a, b = old.get(t, 0), new.get(t, 0)
                if a != b and (not a or not b or abs(b / a - 1) > 0.005):  # ignore creation/redemption noise under 0.5%
                    out.append({"fund": fund, "ticker": t, "action": "new" if not a else "exit" if not b else "buy" if b > a else "sell",
                                "shares_chg": int(b - a), "chg%": pct(b, a) if a and b else ""})
        jsave(p, new)
        jsave(D / CFG.get("fund_folder", "funds") / "history" / f"{TODAY}-{fund}.json", new)  # every day's holdings kept
    return out


def gem(parts, search=False, model=None):
    """Gemini call. search=True turns on Google Search grounding and returns (text, [(title, url)])."""
    if not GKEY:
        raise RuntimeError("GEMINI_API_KEY secret not set")
    body = {"contents": [{"parts": parts}], "generationConfig": {"mediaResolution": "MEDIA_RESOLUTION_LOW"}}
    if search:
        body["tools"] = [{"google_search": {}}]
    model = model or GMODEL
    for n in range(4):
        r = requests.post(f"{GAPI}/v1beta/models/{model}:generateContent", headers={"x-goog-api-key": GKEY}, json=body,
                          timeout=180 if search else 420)
        if r.status_code == 503 and CFG.get("gemini_fallback_model"):  # main model overloaded: use the lighter one
            model = CFG["gemini_fallback_model"]
            time.sleep(5)
            continue
        if r.status_code in (429, 503):  # free tier: wait for the per-minute window
            if "PerDay" in r.text or "limit: 0" in r.text:  # daily quota or a feature the free tier lacks: waiting won't help
                raise RuntimeError(f"Gemini quota: {clean(r.text, 200)}")
            time.sleep(65)
            continue
        r.raise_for_status()
        c = r.json()["candidates"][0]
        text = "".join(p.get("text", "") for p in c["content"]["parts"]).strip()
        if not search:
            return text
        chunks = (c.get("groundingMetadata") or {}).get("groundingChunks") or []
        return text, [(g["web"].get("title", ""), g["web"].get("uri", "")) for g in chunks if g.get("web")]
    raise RuntimeError(f"Gemini rate limit: {clean(r.text, 300)}")


def gem_audio(url, mime=None):
    r = get(url, headers=BROWSER, timeout=900)
    audio = r.content
    mime = mime or (r.headers.get("content-type", "").split(";")[0] if r.headers.get("content-type", "").startswith(("audio/", "video/")) else "audio/mpeg")
    if len(audio) > 400e6:
        raise RuntimeError(f"media too large ({len(audio) / 1e6:.0f} MB)")
    h = {"x-goog-api-key": GKEY}
    start = requests.post(f"{GAPI}/upload/v1beta/files", timeout=60, json={"file": {"display_name": "episode"}},
                          headers={**h, "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                                   "X-Goog-Upload-Header-Content-Length": str(len(audio)),
                                   "X-Goog-Upload-Header-Content-Type": mime})
    start.raise_for_status()
    f = requests.post(start.headers["x-goog-upload-url"], data=audio, timeout=900,
                      headers={"X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize"}).json()["file"]
    while f.get("state") == "PROCESSING":
        time.sleep(10)
        f = get(f"{GAPI}/v1beta/{f['name']}", headers=h).json()
    return {"file_data": {"mime_type": f.get("mimeType", mime), "file_uri": f["uri"]}}


def base(key, **kw):
    """The standing instructions, then one question."""
    return ask("base", themes=CFG["themes"]) + ask(key, **kw)


def summarize(it):
    if it.get("done"):  # already read when it was collected
        return it["done"]
    if not GKEY:
        raise RuntimeError("GEMINI_API_KEY secret not set")
    if it["kind"] == "substack":
        part = {"text": f'{it["title"]}\n\n{it["content"] or it["summary"]}'}
    elif it["kind"] == "youtube":
        return summarize_video(it["link"])
    else:
        part = gem_audio(it["audio"])
    return gem([part, {"text": base("item")}])


CHUNK, VIDEO_LEFT = 1800, [float(os.environ.get("VIDEO_HOURS", 7)) * 3600]  # free tier reads ~8 h of YouTube a day; keep a margin


def summarize_video(url):
    """Long streams are read in 30-minute parts, then the notes are summarised once."""
    m = re.search(r'"lengthSeconds":"(\d+)"', get(url, headers=BROWSER).text)
    total = int(m.group(1)) if m else CHUNK
    if total > VIDEO_LEFT[0]:
        raise RuntimeError(f"skipped: {total // 60} min left over today's free video allowance")
    parts = range(0, total, CHUNK)
    notes = []
    for start in parts:
        end = min(start + CHUNK, total)
        q = base("item") if len(parts) == 1 else base("video_part", start=start // 60, end=end // 60)
        notes.append(gem([{"file_data": {"file_uri": url}, "video_metadata": {"fps": 0.1, "start_offset": f"{start}s",
                     "end_offset": f"{end}s"}}, {"text": q}]))
        VIDEO_LEFT[0] -= end - start
        time.sleep(30)  # free tier's tokens-per-minute
    return notes[0] if len(notes) == 1 else gem([{"text": "\n\n".join(notes)}, {"text": base("item")}])


SLOT = ""  # "-pm" in the evening India run: its own digest file (data/digest/<date>-pm.md) and window


def digest_start(state=None):
    """Start of today's digest window. A second `us` run on the same IST date (a late cron after a manual run)
    starts where the first did, so it rebuilds the full digest instead of overwriting it with a thinner one."""
    state = jload(D / "state.json", {}) if state is None else state
    return state.get("digest_from", {}).get(TODAY + SLOT) or state.get("last_digest", (NOW - dt.timedelta(days=1)).isoformat())


def inbox(days):
    """Items collected in the last few days that have any. <date>.jsonl is ours; <date>-<name>.jsonl comes from another collector."""
    files = sorted((D / "inbox").glob("*.jsonl"))
    keep = sorted({p.name[:10] for p in files})[-days:]
    return [{**i, "_file": p.stem} for p in files if p.name[:10] in keep for i in map(json.loads, p.read_text().splitlines())]


def since_last_digest(state):
    """What this digest covers. Another collector may save while a digest is being built, so its items are ticked off by link, not by time."""
    last, slot, used = digest_start(state), TODAY + SLOT, state.setdefault("side_items", {})
    items = []
    for i in inbox(5):
        if len(i.pop("_file")) == 10:
            if i["seen_at"] > last:
                items.append(i)
        elif used.setdefault(i["link"], slot) == slot:  # new, or already in this same digest when it is rebuilt
            items.append(i)
    state["side_items"] = dict(list(used.items())[-1000:])
    return items


def table(rows, cols):
    if not rows:
        return "_none_\n"
    return "\n".join(["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)] +
                     ["| " + " | ".join(str(r.get(c, "")) for c in cols) + " |" for r in rows]) + "\n"


# ---------- earnings calls, results and investor decks for every followed name ----------
# India: NSE filings (call transcripts, investor presentations, results) are read in full by Gemini.
# US: SEC is blocked from GitHub, so after each earnings date Gemini searches for the call and its coverage.
# Each document is read once (data/calls/state.json); the rest wait for the next run if the cap is hit.

def nse_kind(a):
    subj, text = (a.get("desc") or "").lower(), (a.get("attchmntText") or "").lower()
    if "transcript" in text:
        return "call transcript"
    if "presentation" in subj or "investor presentation" in text:
        return "investor presentation"
    if "financial result" in subj or ("outcome of board meeting" in subj and "result" in text):
        return "results"
    if "con. call" in subj or "investor meet" in subj or ("board meeting intimation" in subj and "result" in text):
        return "scheduled"
    return None


def seeded(seed, sym):
    """True once a name's first call has been queued, or a search found none in the last 30 days (then look again)."""
    v = seed.get(sym, "missing")
    if isinstance(v, dict) and "none" in v:
        return (NOW.date() - dt.date.fromisoformat(v["none"])).days < 30
    return v != "missing" and bool(v)


def calls_india(sess, done, todo, cal, seed):
    cutoff = NOW.replace(tzinfo=None) - dt.timedelta(days=10)
    for sym in [w[:-3] for w in CFG["watchlist"] if w.endswith(".NS")]:
        rows = safe(f"call filings {sym}", lambda: sess.get("https://www.nseindia.com/api/corporate-announcements",
                    params={"index": "equities", "symbol": sym}, timeout=20).json()) or []
        for a in rows[:25]:
            when = dt.datetime.strptime(a.get("an_dt", "01-Jan-2000")[:11], "%d-%b-%Y")
            kind, url = nse_kind(a), a.get("attchmntFile") or ""
            if when < cutoff or not kind:
                continue
            if kind == "scheduled":
                cal.append({"symbol": sym, "date": when.date().isoformat(), "event": "notice filed: " + clean(a.get("attchmntText"), 150)})
            elif url and url not in done:
                todo.append({"key": url, "symbol": sym, "date": when.date().isoformat(), "kind": kind,
                             "name": a.get("sm_name") or sym, "url": url,
                             "heard": kind == "call transcript" and audio_read_recently(sym, when.date(), a.get("attchmntText"))})
        if not seeded(seed, sym):  # first time we follow a name: also read its latest call transcript (last 100 days)
            old = safe(f"call history {sym}", lambda: sess.get("https://www.nseindia.com/api/corporate-announcements", timeout=30, params={
                "index": "equities", "symbol": sym, "from_date": f"{NOW - dt.timedelta(days=100):%d-%m-%Y}", "to_date": f"{NOW:%d-%m-%Y}"}).json())
            if old is not None:
                tr = [a for a in old if nse_kind(a) == "call transcript" and a.get("attchmntFile")]
                a = tr[0] if tr else None
                seed[sym] = {"none": TODAY} if not a else {"key": a["attchmntFile"], "symbol": sym, "kind": "call transcript", "url": a["attchmntFile"],
                                   "date": dt.datetime.strptime(a["an_dt"][:11], "%d-%b-%Y").date().isoformat(), "name": a.get("sm_name") or sym}
        ev = safe(f"event calendar {sym}", lambda: sess.get("https://www.nseindia.com/api/event-calendar",
                  params={"index": "equities", "symbol": sym}, timeout=20).json()) or []
        for e in ev:
            try:
                d = dt.datetime.strptime(e.get("date", "")[:11], "%d-%b-%Y").date()
            except ValueError:
                continue
            if NOW.date() <= d <= NOW.date() + dt.timedelta(days=45):
                cal.append({"symbol": sym, "date": d.isoformat(), "event": clean(e.get("purpose") or e.get("bm_desc"), 160)})
        time.sleep(1)


def us_dates(t):
    import yfinance as yf
    tk, out = yf.Ticker(t), set()
    df = safe(f"earnings dates {t}", lambda: tk.get_earnings_dates(limit=8))
    if df is not None and not df.empty:
        out |= {ts.date() for ts in df.index}
    c = safe(f"earnings calendar {t}", lambda: tk.calendar) or {}
    out |= {d.date() if isinstance(d, dt.datetime) else d for d in (c.get("Earnings Date") or []) if isinstance(d, dt.date)}
    return out


def calls_us(state, done, todo, cal):
    known = state.setdefault("us_dates", {})
    for t in [w for w in CFG["watchlist"] if "." not in w]:
        ds = us_dates(t) | {dt.date.fromisoformat(x) for x in known.get(t, [])}
        known[t] = sorted({d.isoformat() for d in ds if d >= NOW.date() - dt.timedelta(days=15)})
        for d in sorted(ds):
            if NOW.date() <= d <= NOW.date() + dt.timedelta(days=45):
                cal.append({"symbol": t, "date": d.isoformat(), "event": "earnings release and call"})
            elif NOW.date() - dt.timedelta(days=10) <= d < NOW.date() and f"{t}:{d}" not in done:
                todo.append({"key": f"{t}:{d}", "symbol": t, "date": d.isoformat(), "kind": "earnings call", "name": t})
        if not seeded(state.setdefault("seed", {}), t):  # first time we follow a name: also read its latest call
            tr = safe(f"fool {t}", fool_transcripts, t)
            if tr is not None:
                state["seed"][t] = {"none": TODAY} if not tr else {"key": f"{t}:{tr[0][0]}", "symbol": t, "date": tr[0][0].isoformat(), "kind": "earnings call", "name": t}
        time.sleep(1)


CM = CFG.get("gemini_calls_model")  # call documents use their own model, so they have their own free-tier daily quota

def fool_transcripts(sym):
    """[(date, url)] newest first, from the company's Motley Fool quote page (free public call transcripts)."""
    for ex in ("nasdaq", "nyse", "nysemkt"):
        r = requests.get(f"https://www.fool.com/quote/{ex}/{sym.lower()}/", headers=BROWSER, timeout=30)
        links = re.findall(r"/earnings/call-transcripts/(\d{4})/(\d{2})/(\d{2})/([a-z0-9-]+)/", r.text) if r.ok else []
        links = [x for x in links if f"-{sym.lower()}-" in f"-{x[3]}-"]  # the page also links other companies' calls
        if links:
            return sorted({(dt.date(int(y), int(m), int(d)), f"https://www.fool.com/earnings/call-transcripts/{y}/{m}/{d}/{slug}/")
                           for y, m, d, slug in links}, reverse=True)
    return []


def fool_text(url):
    page = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", get(url, headers=BROWSER, timeout=60).text, flags=re.S)
    body = re.search(r'class="[^"]*article-body[^"]*"[^>]*>(.*)', page, re.S)
    text = clean(body.group(1) if body else page, 200000)
    if len(text) < 3000:
        raise RuntimeError("transcript text not found on the page")
    return text[:150000]


def pdf_text(blob):
    import fitz
    with fitz.open(stream=blob, filetype="pdf") as doc:
        return " ".join(p.get_text() for p in doc)


FIGURE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")


def wrong_figures(note, source):
    """Figures in a call note that its transcript does not contain. Years, list numbers and small bare counts are left
    out, since a transcript spells those in words; anything with a decimal, %, x, bps or a currency sign is checked."""
    joined = re.sub(r"(?<=\d)\s*([.,])\s*(?=\d)", r"\1", source)  # PDF text can split a figure: "79. 1"
    have = {n.replace(",", "") for n in FIGURE.findall(source) + FIGURE.findall(joined)}
    have |= {n.rstrip("0").rstrip(".") for n in have if "." in n}
    bad = []
    for m in FIGURE.finditer(note):
        raw = m.group().rstrip(",")
        n = raw.replace(",", "")
        if n in have or ("." in n and n.rstrip("0").rstrip(".") in have):
            continue
        before, after = note[max(0, m.start() - 4):m.start()], note[m.start() + len(raw):][:5]
        measured = "." in n or re.search(r"[$₹€£]\s*$|Rs\.?\s*$", before) or re.match(r"\s?(%|x\b|bps|bn|mn|cr)", after)
        if not measured and (len(n) < 2 or int(n) <= 12 or 1990 <= int(n) <= 2060):
            continue
        if re.match(r"\.\s", after) and re.search(r"(^|\n)\s*$", before):  # "12. " starting a line
            continue
        bad.append(raw)
    return sorted(set(bad))


def numbers_checked(note, source):
    """The note with every figure checked against its transcript: Gemini gets one try at the wrong ones, then what is still not there is taken out."""
    if len(source) < 3000:
        return "_Numbers not checked: the filed transcript is a scan without readable text._\n" + note
    bad = wrong_figures(note, source)
    if not bad:
        return note
    time.sleep(10)
    fixed = safe("number repair", lambda: gem([{"text": ask("number_repair", figures=", ".join(bad)) + "\n\nNOTE:\n" + note
                                                 + "\n\nTRANSCRIPT:\n" + source[:400000]}], model=CM))
    if fixed and len(fixed) > 0.7 * len(note):  # a much shorter answer lost part of the note
        note = fixed
    left = wrong_figures(note, source)
    for n in left:
        note = re.sub(rf"(?<![\w.,]){re.escape(n)}(?![\d]|[.,]\d)", "[figure removed: not in the transcript]", note)
    print(f"numbers checked: {len(bad)} not in the transcript, {len(left)} removed after the repair", flush=True)
    return note


def read_doc(sess, it):
    if "url" in it:  # India: the filed PDF itself
        pdf = sess.get(it["url"], timeout=120).content
        if len(pdf) > 18e6:
            raise RuntimeError(f"PDF too large for inline read ({len(pdf) / 1e6:.0f} MB)")
        import base64
        text = gem([{"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(pdf).decode()}},
                    {"text": base("call", what=f"the {it['kind']} filed on NSE on {it['date']}", name=it["name"])}], model=CM)
        if it["kind"] == "call transcript":  # results and decks are in lakhs or crore tables that a note may restate, so only calls are checked
            text = numbers_checked(text, safe(f"text of {it['symbol']} transcript", pdf_text, pdf) or "")
        return text, [("NSE filing", it["url"])]
    tr = fool_transcripts(it["symbol"])
    day = dt.date.fromisoformat(it["date"])
    hit = next((t for t in tr if -2 <= (t[0] - day).days <= 6), None)
    if hit:
        body = fool_text(hit[1])
        text = gem([{"text": base("call", what=f"the transcript of the earnings call held on {it['date']}", name=it["symbol"]) + ask("segments")
                     + "\n\n" + body}], model=CM)
        note, *seg = re.split(r"(?=SEGMENTS_JSON:)", text, maxsplit=1)
        text = numbers_checked(note, body) + "\n" + "".join(seg)
        src = [("Motley Fool transcript", hit[1])]
    elif CFG.get("gemini_search"):
        text, src = gem([{"text": base("call", what="coverage of the earnings call", name=it["symbol"]) + ask("call_search", sym=it["symbol"], date=it["date"]) + ask("segments")}], search=True)
    else:
        raise RuntimeError("transcript not posted yet")
    if text.strip().startswith("NOT_FOUND"):
        raise RuntimeError("call not found yet")
    m = re.search(r"SEGMENTS_JSON:\s*(\{.*\})", text, re.S)
    if m:
        text = text[:m.start()].rstrip()
        seg = safe(f"segments {it['symbol']}", json.loads, m.group(1)) or {}
        if seg.get("usd_m") and seg.get("quarter_end"):
            f = D / "calls" / it["symbol"] / "segments.json"
            jsave(f, {**jload(f, {}), seg["quarter_end"]: seg["usd_m"]})
    return text, src[:6]


def us_segments_backfill(sym):
    """One-time: segment revenue for the last 4 quarters, read from the company's own call transcripts (verify before use)."""
    f = D / "calls" / sym / "segments.json"
    if f.exists():
        return
    data, src = {}, []
    for day, url in fool_transcripts(sym)[:4]:
        text = gem([{"text": ask("segments_history", sym=sym) + "\n\n" + fool_text(url)}], model=CM)
        m = re.search(r"\{.*\}", text, re.S)
        seg = json.loads(m.group(0)) if m else {}
        if re.match(r"\d{4}-\d{2}-\d{2}$", str(seg.get("quarter_end"))) and len(seg.get("usd_m") or {}) > 1:
            data[seg["quarter_end"]] = seg["usd_m"]
            src.append(url)
        time.sleep(10)
    jsave(f, data)
    jsave(D / "calls" / sym / "segments_sources.json", src)


# ---------- US call history: one structured, quote-checked record per past call ----------
# Each record holds: verdict, KPIs, guidance, promises, follow-up on earlier promises,
# between the lines. Every item carries the sentence it rests on; items whose quote is not in the transcript are dropped.
norm = lambda t: re.sub(r"[^a-z0-9]+", " ", html.unescape(t or "").lower()).strip()


def quote_ok(q, body):
    """True when the quote is in the (normalised) transcript; a long quote may lose a word or two at either end."""
    w = norm(q).split()
    return len(w) >= 5 and (" ".join(w) in body or (len(w) >= 12 and " ".join(w[2:-2]) in body))


def check_record(r, text):
    """Drop items without a real quote and list the numbers in verdict/KPIs that the transcript does not contain."""
    body, dropped = norm(text), 0
    for k in ("guidance", "promises", "followups", "between"):
        keep = [i for i in r.get(k) or [] if isinstance(i, dict) and quote_ok(i.get("quote"), body)]
        dropped += len(r.get(k) or []) - len(keep)
        r[k] = keep
    for k in ("demand", "margin", "tone"):
        if not quote_ok((r.get(k) or {}).get("quote"), body):
            r[k] = {"say": (r.get(k) or {}).get("say", ""), "quote": ""}
    nums = set(re.findall(r"\d+(?:\.\d+)?", text.replace(",", "")))
    said = json.dumps([r.get("verdict"), r.get("kpis")]).replace(",", "")
    r["check"] = {"dropped": dropped, "unseen_numbers": sorted({n for n in re.findall(r"\d+(?:\.\d+)?", said) if n not in nums and n.rstrip("0").rstrip(".") not in nums})}
    return r


def doc_text(url):
    """Text of a call page or a filed PDF (company letters and releases stand in where no transcript is public)."""
    if "fool.com/earnings/" in url:
        return fool_text(url)
    r = get(url, headers=BROWSER, timeout=90)
    if r.content[:4] == b"%PDF":
        import pypdf
        t = clean(" ".join(p.extract_text() or "" for p in pypdf.PdfReader(io.BytesIO(r.content)).pages), 150000)
    else:
        t = clean(re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", r.text, flags=re.S), 150000)
    if len(t) < 3000:
        raise RuntimeError(f"only {len(t)} characters of text on the page")
    return t


def history_one(sym, url, day=None):
    """Read one call into data/calls/<SYM>/history/<quarter_end>.json, told what the two calls before it promised."""
    d = D / "calls" / sym / "history"
    text = doc_text(url)
    slug = re.search(r"-q([1-4])-(20\d\d)-", url)
    old = [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))]
    before = [r for r in old if not day or r["call_date"] < day][-2:]
    prior = [f"[{r['quarter']}] {i['what']}: {i.get('target', '')} by {i.get('by', '')}" for r in before for i in r["promises"] + r["guidance"]]
    q = ask("call_history", sym=sym, prior="\n  Earlier calls promised (report only those this call speaks about):\n  " + "\n  ".join(prior) if prior else "")
    for attempt in (1, 2):  # the model breaks its JSON now and then: ask once more
        raw = gem([{"text": q + text}], model=CM)
        try:
            rec = json.JSONDecoder().raw_decode(raw[raw.index("{"):])[0]  # ignore anything it adds after the record
            break
        except ValueError:
            if attempt == 2:
                raise
    r = check_record(rec, text)
    if not re.match(r"\d{4}-\d{2}-\d{2}$", str(r.get("quarter_end"))) or not re.match(r"\d{4}-\d{2}-\d{2}$", str(r.get("call_date"))):
        raise RuntimeError(f"no clear quarter in the record ({r.get('quarter')}, {r.get('quarter_end')})")
    if len(r["kpis"]) < 3 and not r["guidance"]:
        raise RuntimeError("the page holds no real call text (only menus or a teaser)")
    r.update(url=url, slug_q=f"Q{slug.group(1)} {slug.group(2)}" if slug else "", chars=len(text), read_at=NOW.isoformat())
    f = d / f"{r['quarter_end']}.json"
    if f.exists() and jload(f, {}).get("chars", 0) >= len(text):
        return r  # the same quarter published twice: keep the fuller text
    jsave(f, r)
    return r


def history_us():
    """Past calls of every US watchlist name (all the transcripts listed, plus config history_urls), oldest first."""
    log = jload(D / "calls" / "history_state.json", {})
    since, left = dt.date.fromisoformat(str(CFG.get("history_from", "2024-10-01"))), CFG.get("history_cap", 60)
    for sym in [w for w in CFG["watchlist"] if "." not in w]:
        urls = [(str(d), u) for d, u in (safe(f"fool {sym}", fool_transcripts, sym) or []) if d >= since]
        urls += [(str(d), u) for d, u in (CFG.get("history_urls") or {}).get(sym, {}).items()]
        byq = {}
        for day, u in sorted(urls):  # the site republishes some old calls months later: keep the first page of each quarter
            q = re.search(r"-q[1-4]-20\d\d-", u)
            byq.setdefault(q.group(0) if q else u, (day, u))
        for day, u in sorted(byq.values()):
            if u in log or left <= 0:
                continue
            left -= 1
            r = safe(f"history {sym} {day}", history_one, sym, u, day)
            if r:
                log[u] = r["quarter_end"]
                print(sym, day, r["quarter"], r["quarter_end"], r["check"], {k: len(r[k]) for k in ("kpis", "guidance", "promises", "followups", "between")}, flush=True)
            else:
                print(sym, day, STATUS[f"history {sym} {day}"], flush=True)
            time.sleep(6)  # free-tier tokens per minute
    jsave(D / "calls" / "history_state.json", log)


def cap_text(t, n):
    """Cut one digest section at n characters with a visible note, so the sections after it survive the digest cap."""
    return t if len(t) <= n else t[:n].rsplit("\n", 1)[0] + f"\n_(section cut at {n:,} characters; full text in data/)_"


def read_since(files, budget=25000):
    """Full call notes, or a short head of each when there are many (e.g. a backfill), so the digest keeps its later sections."""
    texts = [f.read_text().strip() for f in files]
    if sum(map(len, texts)) > budget:
        per = max(400, budget // max(1, len(texts)))
        texts = [t[:per] + f"... (full note: data/calls/{f.parent.name}/{f.name})" if len(t) > per else t for t, f in zip(texts, files)]
    return "\n\n".join(texts) or "_nothing new_"


def calls(cap=None):
    """Reads new call documents (up to cap) and returns the digest section for everything read since the last digest.
    Runs in the evening India job (big cap) and again in the US job (small cap, so the digest stays on time)."""
    state = jload(D / "calls" / "state.json", {})
    done = set(state.get("done", []))
    sess = requests.Session()
    sess.headers.update(BROWSER)
    safe("NSE session", lambda: sess.get("https://www.nseindia.com", timeout=20))
    todo, cal = [], []
    seed = state.setdefault("seed", {})
    safe("calls India", calls_india, sess, done, todo, cal, seed)
    safe("calls US", calls_us, state, done, todo, cal)
    keys = {i["key"] for i in todo}
    todo += [i for i in seed.values() if i and "key" in i and i["key"] not in done and i["key"] not in keys]  # backlog: latest call of newly followed names
    held = {h.removesuffix(".NS") for h in CFG["held"]}
    order = ["call transcript", "earnings call", "results", "investor presentation"]
    todo.sort(key=lambda i: (i["symbol"] not in held, order.index(i["kind"])))  # holdings and calls first when capped
    read, cap = [], cap or CFG.get("call_docs_cap", {}).get("us_job", 10)
    log = state.setdefault("log", [])
    for it in todo[:cap]:
        r = safe(f"call read {it['symbol']} {it['kind']}", read_doc, sess, it)
        print(f"call {'ok' if r else 'skipped'}: {it['symbol']} {it['kind']} {it['date']}", flush=True)
        if not r:
            continue
        text, src = r
        links = " | ".join(f"[{(t or 'source')[:60]}]({u})" for t, u in src)
        final = "_Final note, from the transcript. It replaces the earlier note made from the recording._\n" if it.get("heard") else ""
        body = f"**{it['symbol']}: {it['kind']} ({it['date']})**\n{final}{text}\n_Sources: {links}_"
        f = D / "calls" / it["symbol"] / f"{it['date']}-{it['kind'].replace(' ', '-')}.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body + "\n")
        read.append(body)
        log.append({"at": NOW.isoformat(), "file": str(f.relative_to(D))})
        done.add(it["key"])
        state["done"], state["log"] = sorted(done)[-3000:], log[-500:]
        jsave(D / "calls" / "state.json", state)  # after every call, so a run cut short keeps what it has read
        if it["kind"] == "earnings call" and "fool.com" in src[0][1]:  # the new call joins the company's call history
            safe(f"history {it['symbol']}", history_one, it["symbol"], src[0][1])
        time.sleep(20)  # free-tier tokens per minute
    state["done"] = sorted(done)[-3000:]
    state["log"] = log[-500:]
    state["calendar"] = sorted({(c["date"], c["symbol"]): c for c in cal}.values(), key=lambda c: c["date"])
    state["waiting"] = [f"{i['symbol']} {i['kind']} ({i['date']})" for i in todo if i["key"] not in done]
    jsave(D / "calls" / "state.json", state)
    since = digest_start()
    aud = [e for e in jload(D / "calls" / "audio_state.json", {"log": []})["log"] if e["at"] > since and (D / e["file"]).exists()]
    files = [D / e["file"] for e in aud if e["tracked"]] + [D / e["file"] for e in state["log"] if e["at"] > since and (D / e["file"]).exists()]
    others = [e for e in aud if not e["tracked"]]
    md = "\n".join(["## Earnings calls, results and decks (followed companies)",
                     "### Coming up (next 45 days)", table(state["calendar"], ["date", "symbol", "event"]),
                     "### Read since the last digest", read_since(files),
                     "### Also heard: other companies (call recordings)",
                     read_since([D / e["file"] for e in others], 12000) if others else "_none_",
                     "### Waiting for the next run", ", ".join(state["waiting"]) or "_none_"])
    (D / "calls" / "latest.md").write_text(md + "\n")
    return md


# ---------- call recordings: notes the same day, without waiting for the transcript ----------
# SEBI LODR: listed companies post the call's audio/video recording link within 24 hours (usually an NSE
# "Analysts/Institutional Investor Meet/Con. Call Updates" filing). Each run scans the last 2 days of ALL NSE
# announcements, keeps recordings for tracked names (and, with `call_audio_wide`, a wider list), finds the media
# link inside the filed PDF (YouTube or an audio/video file, or a page that holds one), and Gemini listens to it.
MEDIA = re.compile(r"\.(mp3|m4a|mp4|wav|aac|ogg|webm|mov)(\?|$)", re.I)
DECOR = re.compile(r"hero|logo|header|banner|background|\bbg\b|intro|loop|promo|teaser", re.I)  # site decoration, not a call
CALLISH = re.compile(r"call|audio|record|con[-_ ]?call|earning|investor|analyst|meet|q[1-4]|fy\d\d|result|transcript", re.I)
YT = re.compile(r"(?:youtube\.com/(?:watch\?v=|live/|embed/|shorts/)|youtu\.be/)([\w-]{11})")


def pdf_links(blob):
    """URLs in a filed PDF: link annotations plus any URL in its text."""
    import io
    from pypdf import PdfReader
    out = []
    try:
        rd = PdfReader(io.BytesIO(blob))
        for pg in rd.pages[:6]:
            for a in pg.get("/Annots") or []:
                uri = ((a.get_object() or {}).get("/A") or {}).get("/URI")
                if uri:
                    out.append(str(uri))
            out += re.findall(r"https?://[^\s<>()\"']+", (pg.extract_text() or "").replace("\n", ""))
    except Exception:
        out += re.findall(rb"https?://[^\s<>()\"'\\]+", blob)
        out = [u.decode("latin-1") if isinstance(u, bytes) else u for u in out]
    return list(dict.fromkeys(u.rstrip(".,;") for u in out))


def media_part(links):
    """First playable source among the links -> a Gemini part."""
    for u in links:
        m = YT.search(u)
        if m:
            return {"file_data": {"file_uri": f"https://www.youtube.com/watch?v={m.group(1)}"}, "video_metadata": {"fps": 0.05}}, u
    for u in links:
        if MEDIA.search(u) and not DECOR.search(u):
            return checked_media(u), u
    for u in links:  # a company page that embeds the recording
        if re.search(r"nseindia|bseindia|sebi\.gov|mailto:", u, re.I):
            continue
        try:
            page = get(u, headers=BROWSER, timeout=30).text
        except Exception:
            continue
        inner = [requests.compat.urljoin(u, x) for x in re.findall(r"""(?:src|href)=["']([^"']+)["']""", page)]
        for x in inner:  # on a web page, only media whose name says it is the call (pages also carry logo and hero videos)
            if YT.search(x) or (MEDIA.search(x) and CALLISH.search(x.rsplit("/", 1)[-1]) and not DECOR.search(x)):
                return media_part([x])
    raise RuntimeError("no playable recording link in the filing")


def checked_media(u):
    head = requests.head(u, headers=BROWSER, timeout=30, allow_redirects=True)
    size = int(head.headers.get("content-length") or 0)
    if 0 < size < 1.5e6:  # a 15-minute mono call at 32 kbps is ~3.6 MB; under 1.5 MB is a clip, not the call
        raise RuntimeError(f"media too small to be a call ({size / 1e6:.1f} MB): {u[-60:]}")
    return gem_audio(u)


class NotACall(RuntimeError):
    """Gemini heard the media and it is not a call: final, never retried."""


def universe():
    """Other companies whose recordings are heard after the tracked ones: a list in the store, off unless config says so."""
    f = STORE / str(CFG.get("call_audio_wide") or "none")
    return [x.strip() for x in f.read_text().splitlines() if x.strip()] if f.exists() else []


def call_audio(cap=None):
    """Read new call recordings; returns markdown lines for the digest."""
    st = jload(D / "calls" / "audio_state.json", {"done": [], "log": []})
    done, tries = set(st["done"]), st.setdefault("tries", {})
    sess = requests.Session()
    sess.headers.update(BROWSER)
    sess.get("https://www.nseindia.com", timeout=20)
    rows = sess.get("https://www.nseindia.com/api/corporate-announcements", timeout=60, params={
        "index": "equities", "from_date": f"{NOW - dt.timedelta(days=CFG.get('call_audio_days', 2)):%d-%m-%Y}", "to_date": f"{NOW:%d-%m-%Y}"}).json()
    tracked = [w[:-3] for w in CFG["watchlist"] if w.endswith(".NS")]
    rank = {s: 0 for s in tracked}
    rank.update({s: 1 for s in universe() if s not in rank})
    known = {a.get("attchmntFile") for a in rows}
    oldest = NOW.date() - dt.timedelta(days=10)
    rows += [a for a in st.get("queue", []) if a["attchmntFile"] not in known
             and dt.datetime.strptime(a["an_dt"][:11], "%d-%b-%Y").date() >= oldest]  # tracked names not reached inside the 2-day window
    recs = [a for a in rows if a.get("symbol") in rank and a.get("attchmntFile") not in done
            and re.search(r"con\. ?call|investor meet", a.get("desc") or "", re.I)
            and re.search(r"audio|recording|video|webcast|youtube", a.get("attchmntText") or "", re.I)]
    recs.sort(key=lambda a: rank[a["symbol"]])
    cap = cap or CFG.get("call_audio_cap", 20)

    def save():  # after every recording, so a run cut short keeps what it has heard and what still waits
        st["done"], st["log"] = sorted(done)[-5000:], st["log"][-1000:]
        st["tries"] = {u: n for u, n in tries.items() if u not in done}
        st["waiting"] = [a["symbol"] for a in recs[cap:]]
        st["queue"] = [{k: a.get(k) for k in ("symbol", "attchmntFile", "an_dt", "desc", "attchmntText", "sm_name")}
                       for a in recs if rank[a["symbol"]] == 0 and a["attchmntFile"] not in done]
        jsave(D / "calls" / "audio_state.json", st)

    save()
    for a in recs[:cap]:
        sym, url = a["symbol"], a["attchmntFile"]
        when = dt.datetime.strptime(a["an_dt"][:11], "%d-%b-%Y").date().isoformat()
        def one():
            blob = sess.get(url, timeout=60).content
            links = pdf_links(blob) if blob[:4] == b"%PDF" else re.findall(r"https?://[^\s<>()\"']+", blob.decode("latin-1"))
            part, src = media_part(links)
            text = gem([part, {"text": ask("recording") + base("call", what=f"the recording of the call (filed on NSE {when})", name=a.get("sm_name") or sym) +
                           ask("recording_end")}], model=CM)
            if "NOT_A_CALL" in text[:40]:
                raise NotACall(f"not a call recording: {src[-60:]}")
            body = f"**{sym}: call recording ({when})**\n_From the recording. Numbers are not checked until the transcript is filed._\n{text}\n_Sources: [recording]({src}) | [NSE filing]({url})_"
            f = D / "calls" / sym / f"{when}-call-audio.md"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(body + "\n")
            return f
        f, final = None, False
        try:
            f = one()
        except NotACall as e:
            final = True
            print(f"call audio {sym}: {e}", flush=True)
        except Exception as e:  # no link yet, host down, quota: try again next run, up to 3 times
            print(f"call audio {sym} failed: {type(e).__name__}: {str(e)[:200]}", flush=True)
        print(f"call audio {'ok' if f else 'skipped'}: {sym} {when}", flush=True)
        tries[url] = tries.get(url, 0) + 1
        if f or final or tries[url] >= 3:  # its transcript still comes later either way
            done.add(url)
            tries.pop(url, None)
        if f:
            st["log"].append({"at": NOW.isoformat(), "file": str(f.relative_to(D)), "symbol": sym, "tracked": rank[sym] == 0,
                              "filed": when, "call_on": call_day(a.get("attchmntText"))})
        save()
        if f:
            time.sleep(30)  # an hour of audio is ~100k tokens: stay under the per-minute limit
    save()
    return st


MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def call_day(text):
    """The call date a filing names ("held on 14th November, 2026", "November 14, 2026", "14-11-2026"), else None."""
    t = (text or "").lower()
    for rx, order in ((r"(\d{1,2})(?:st|nd|rd|th)?[ ,.-]+([a-z]{3})[a-z]*[ ,.-]+(\d{4})", "dmy"),
                      (r"([a-z]{3})[a-z]*[ .-]+(\d{1,2})(?:st|nd|rd|th)?,?[ ]+(\d{4})", "mdy"),
                      (r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", "num")):
        for m in re.finditer(rx, t):
            try:
                if order == "num":
                    d, mo, y = int(m[1]), int(m[2]), int(m[3])
                elif order == "dmy":
                    d, mo, y = int(m[1]), MONTHS[m[2]], int(m[3])
                else:
                    d, mo, y = int(m[2]), MONTHS[m[1]], int(m[3])
                return dt.date(y, mo, d).isoformat()
            except (KeyError, ValueError):
                continue
    return None


def same_call(entry, filed, text):
    """Does a logged recording note cover the call this transcript filing is for?"""
    a, b = entry.get("call_on"), call_day(text)
    if a and b:  # both filings name the call date: they must agree
        return a == b
    rec = dt.date.fromisoformat(entry.get("filed") or entry["at"][:10])
    return 0 <= (filed - rec).days <= 5  # else: the recording was filed in the 5 days before the transcript


def audio_read_recently(sym, filed, text=None):
    st = jload(D / "calls" / "audio_state.json", {"log": []})
    return any(e["symbol"] == sym and same_call(e, filed, text) for e in st["log"])


def new_pages():
    """Newest issue of web publications that have no feed (config `pages`): listing page, link pattern, weekdays to look (IST)."""
    out = []
    for c in CFG.get("pages") or []:
        if (NOW + dt.timedelta(hours=5, minutes=30)).weekday() in c.get("days", range(7)):
            out += safe(f"page: {c['source']}", new_page, c) or []
    return out


def new_page(c):
    links = re.findall(c["link"], get(c["list"], headers=BROWSER).text)
    if not links:
        raise RuntimeError("no issue links on the listing page")
    url = links[0]
    state = jload(D / "state.json", {})
    seen = state.setdefault("seen", {})
    page = get(url, headers=BROWSER).text
    m = re.search(c["published"], page)
    pub = dt.datetime.strptime(m[1], c.get("date_format", "%b %d, %Y")).date() if m else None
    title = re.search(r'<meta property="og:title" content="([^"]+)"', page) or re.search(r"<title>([^<]+)", page)
    body = " ".join(html.unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in re.findall(r"<p[^>]*>(.*?)</p>", page, re.S))
    body = re.split(c["published"], body, maxsplit=1)[-1]
    body = re.split(c["end"], body)[0] if c.get("end") else body
    body = re.sub(c["drop"], "", body).strip() if c.get("drop") else body
    if url in seen or not pub or (NOW.date() - pub).days > 3 or len(body.split()) < 150:
        return []
    seen[url] = NOW.isoformat()
    jsave(D / "state.json", state)
    it = {"kind": "substack", "source": c["source"], "title": clean(html.unescape(title[1]).split(" | ")[0] if title else url, 300),
          "link": url, "published": pub.isoformat(), "summary": clean(body, 600), "content": clean(body, 20000), "audio": None, "seen_at": NOW.isoformat()}
    f = D / "inbox" / f"{NOW.date().isoformat()}.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        fh.write(json.dumps(it) + "\n")
    return [it]


def us():
    feeds()
    new_pages()
    state = jload(D / "state.json", {})
    items = since_last_digest(state)
    mk = safe("markets", markets) or {}
    mv = safe("US movers", us_movers)
    m = mood(mk)
    prev = log_mood(m)
    tw = safe("X posts (Apify)", tweets) or []
    fund_tr = safe("fund holdings diff", fund_trades) or []
    safe("Investor stock prices", investor_prices)
    safe("call recordings", call_audio, CFG.get("call_audio_cap_us_job", 8))
    call_md = safe("earnings calls", calls, CFG.get("call_docs_cap", {}).get("us_job", 10)) or "## Earnings calls, results and decks (followed companies)\n_failed this run_"
    archive(D / "raw" / f"{TODAY}{SLOT}-us.json")
    jsave(D / "raw" / f"{TODAY}{SLOT}-us.json", {"markets": mk, "movers": mv, "mood": m, "tweets": tw})
    ind = sorted((D / "raw").glob("*-india.json"))
    ind = jload(ind[-1], {}) if ind else {}

    media = [i for i in items if i["kind"] == "youtube"] + [i for i in items if i["kind"] == "podcast" and i.get("audio")]
    by_src = {}
    for i in media:
        by_src.setdefault(i["source"], []).append(i)
    media = [q[n] for n in range(max(map(len, by_src.values()), default=0)) for q in by_src.values() if n < len(q)]  # round-robin: every show gets one before any gets two
    reports = [i for i in items if i["kind"] == "report"]
    cap = len([i for i in items if i["kind"] == "substack"][:12]) + len(reports) + CFG["max_episodes_per_run"]
    longform = [i for i in items if i["kind"] == "substack"][:12] + reports + media  # episodes past the cap are still listed, with show notes
    summaries, said, stop_at = [], [], time.time() + 20 * 60  # shortcut: 20-min budget so the digest always lands; raise if summaries get skipped often
    done = jload(D / "summaries.json", {})  # a rebuilt digest reuses earlier summaries
    n = 0
    for it in longform:
        key = it["link"] or f"{it['source']}|{it['title']}"
        s, fresh = it.get("done") or done.get(key), False  # some items come already read: no wait, no cap
        if not s and time.time() < stop_at and n < cap:
            fresh = True
            n += 1
            s = safe(f"summary: {it['source']}", summarize, it)
            if s:
                done[key] = s
        print(f"summary {'ok' if s else 'skipped'}: {it['source']} | {it['title'][:60]}", flush=True)
        summaries.append(f"**{it['source']}: [{it['title']}]({it['link']})**\n{s or '(not summarized: ' + it['summary'][:300] + ')'}")
        if s:
            said.append((f"{it['kind']}|{it['source']}", s, it["title"], it["link"]))
            if fresh:
                time.sleep(30 if it["kind"] != "substack" else 12)  # keep under the free tier's per-minute limits
    jsave(D / "summaries.json", dict(list(done.items())[-1500:]))
    brief, short = news_brief(items)
    xmood = safe("X mood (Gemini)", gem, [{"text": base("x_mood") + "\n\n" + "\n".join(f'@{t["by"]}: {t["text"]}' for t in tw)}]) if tw else None

    docs = [(f'{i["kind"]}|{i["source"]}', f'{i["title"]}. {i["summary"]} {i.get("content") or ""}', i["title"], i["link"]) for i in items]
    docs += [(f"X|@{t['by']}", t["text"], t["text"], f"https://x.com/{t['by']}") for t in tw] + said
    hits = safe("tracked-name matching", chatter_hits, docs) or {}
    link = lambda u: "" if "news.google." in (u or "") else f"({u})"  # Google News redirect URLs cost ~150 tokens each
    hit_txt = "\n\n".join(f"### {sym} ({', '.join(follow()[sym][0])})\n" + "\n".join(
        f'- [{h["about"]}|{h["src"]}] {h["title"]} :: {h["snip"]} {link(h["link"])}' for h in hs) for sym, hs in hits.items())
    chat = safe("tracked names (Gemini)", gem, [{"text": base("names") + "\n\n" + hit_txt[:300000]}]) if hits else None
    if hits and not chat:
        chat = hit_txt[:15000]
    watch = sorted(CFG["watchlist"], key=lambda s: s not in CFG["held"])
    wrows = [{"symbol": s, "held": "yes" if s in CFG["held"] else "", **mk.get(s, {})} for s in watch]
    mrows = [{"name": v["label"], **v} for s, v in mk.items() if s not in CFG["watchlist"]]
    mood_rows = [{"gauge": k, "now": v, "prior": prev.get(k, "")} for k, v in m.items()]
    n5 = (ind or {}).get("nifty500_movers") or {}
    nse_d = (ind or {}).get("nse") or {}
    deals_all = [dict(d, type=t[:5]) for t in ("BULK_DEALS_DATA", "BLOCK_DEALS_DATA") for d in nse_d.get(t, [])]
    deals = deals_all[:30]
    status = {**(ind or {}).get("status", {}), **STATUS}
    bad = {k: v for k, v in status.items() if v != "ok"}

    md = [f"# Market digest {TODAY} (IST)", f"Built {NOW:%Y-%m-%d %H:%M} UTC. {len(items)} new items since the last digest.\n",
          "## Holdings and watch", table(wrows, ["symbol", "held", "close", "1d%", "5d%", "vol_x20d", "date"]),
          "### NSE filings, last 7 days (watched Indian names)", table(nse_d.get("announcements", []), ["symbol", "date", "subject", "detail", "file"]),
          "### Bulk/block deals in watched names", table([d for d in deals_all if d["symbol"] + ".NS" in CFG["watchlist"]], ["type", "symbol", "clientName", "buySell", "qty", "watp"]),
          cap_text(call_md, 30000),
          "## Tracked names: what is being said (company and industry)", cap_text(chat or "_nothing new on tracked names_", 20000),
          "## Markets", table(mrows, ["name", "close", "1d%", "5d%", "date"]),
          "## US movers (mcap > $0.3bn)", table((mv or {}).get("up", []) + (mv or {}).get("down", []), ["symbol", "name", "chg%", "mcap_bn"]),
          f"## India: Nifty 500 movers ({n5.get('date', 'no date')}: {n5.get('breadth', 'n/a')})", table(n5.get("up", []) + n5.get("down", []), ["symbol", "name", "chg%"]),
          "## India flows (NSE FII/DII, Rs cr)", table(nse_d.get("fii_dii", []), ["category", "date", "buyValue", "sellValue", "netValue"]),
          "## India bulk and block deals", table(deals, ["type", "symbol", "clientName", "buySell", "qty", "watp"]),
          "## Mood gauges", table(mood_rows, ["gauge", "now", "prior"]),
          "## News, policy, filings", brief, "## X mood and investor views", xmood or "_no X data_",
          "## Fund trades (daily holdings change)", table(fund_tr[:40], ["fund", "ticker", "action", "shares_chg", "chg%"]),
          "## Sources that failed this run", "\n".join(f"- {k}: {v}" for k, v in bad.items()) or "all ok",
          "## New posts and episodes", "\n\n".join(summaries) or "_nothing new_"]
    text = "\n".join(md)
    (D / "digest").mkdir(parents=True, exist_ok=True)
    archive(D / "digest" / f"{TODAY}{SLOT}.md")
    (D / "digest" / f"{TODAY}{SLOT}.md").write_text(text[:120000])  # shortcut: hard cap ~30k tokens (50-100 tracked names); raise if sections get cut
    state = {**jload(D / "state.json", {}), "side_items": state.get("side_items", {})}
    state["digest_from"] = dict(list({**state.get("digest_from", {}), TODAY + SLOT: digest_start(state)}.items())[-4:])
    state["last_digest"] = NOW.isoformat()
    jsave(D / "state.json", state)
    if NOW.weekday() == 4 and not SLOT:  # Friday US close = Saturday IST: weekly rollup for the synthesis
        safe("weekly rollup", weekly)


def news_brief(items):
    """Gemini's sorted news brief (Top stories, India today, Global today, Policy, Filings) from the news items given."""
    short = [i for i in items if i["kind"] in ("news", "official", "filing")]
    link = lambda u: "" if "news.google." in (u or "") else f"({u})"  # Google News redirect URLs cost ~150 tokens each
    lines = "\n".join(f'[{i["kind"]}|{i["source"]}] {i["title"]} :: {i["summary"][:200]} {link(i["link"])}' for i in short)
    brief = safe("news brief (Gemini)", gem, [{"text": base("news_brief") + "\n\n" + lines[:400000]}])
    if not brief:
        brief = "\n".join(f'- [{i["title"]}]({i["link"]}) ({i["source"]})' for i in short[:60])
    return brief, short


def news():
    """News-only refresh Feeds sweep, then one Gemini call sorts the news since
    the last digest into data/digest/<date>-news.md. Nothing else: no prices, X, podcasts or calls, and the
    digest window is left alone, so the next full run still covers every item."""
    feeds()
    last = jload(D / "state.json", {}).get("last_digest", (NOW - dt.timedelta(days=1)).isoformat())
    items = [i for i in inbox(2) if i["seen_at"] > last]
    brief, short = news_brief(items)
    p = D / "digest" / f"{TODAY}-news.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    archive(p)  # an earlier refresh of the same day is kept
    # no line starts with "Built", so us_due.py doesn't take this for the US digest
    p.write_text(f"# News refresh {TODAY} (IST)\nNews refresh at {NOW:%Y-%m-%d %H:%M} UTC: {len(short)} news items since the last digest.\n\n"
                 f"## News, policy, filings\n{brief}\n")


def evening_a():
    """Indian close: NSE flows, deals, filings, movers, recordings and calls. The feeds are swept once, by the second half."""
    india(sweep=False)


def evening_b():
    """A digest of everything since the last one in data/digest/<date>-pm.md, then closing prices."""
    global SLOT
    SLOT = "-pm"
    us()
    closes()


def evening():
    evening_a()
    STATUS.clear()
    evening_b()


def weekly():
    days = [p for p in sorted((D / "digest").glob("*.md")) if not p.stem.endswith("-news")][-10:]  # 5 mornings plus the evening (-pm) digests; news refreshes are already in them
    text = "\n\n".join(p.read_text() for p in days)
    out = gem([{"text": base("weekly") + "\n\n" + text}])
    (D / "weekly").mkdir(parents=True, exist_ok=True)
    archive(D / "weekly" / f"{TODAY}.md")
    (D / "weekly" / f"{TODAY}.md").write_text(f"# Weekly rollup {TODAY}\n\n{out}")



# ---------- news details ----------
NEWS_PARTS = ("Top stories", "Global today", "India today", "Policy and official")


def news_key(h):
    return re.sub(r"[^a-z0-9]+", "", h.lower())[:60]


def news_stories(md):
    """[(headline, link or "")] from a digest's news section."""
    out, on = [], False
    for line in md.splitlines():
        if line.startswith("#"):
            on = line.startswith("### ") and line[4:].strip().startswith(NEWS_PARTS)
        elif on and line.startswith("- "):
            m = re.search(r"\[[^\]]+\]\((https?://[^)]+)\)\s*$", line)
            h = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", (line[2:m.start()] if m else line[2:]).replace("**", ""))
            out.append((re.sub(r"\s+", " ", h).strip(), m.group(1) if m else ""))
    return out


def article_text(url):
    """What a news page shows everyone: its description, plus its paragraphs unless the page says it is paywalled."""
    page = get(url, headers=BROWSER, timeout=25).text
    d = re.search(r'<meta[^>]+(?:property|name)="(?:og:)?description"[^>]+content="([^"]*)"', page)
    paid = re.search(r'"isAccessibleForFree"\s*:\s*"?false', page, re.I)
    page = re.sub(r"<(script|style|noscript|nav|footer|aside)[^>]*>.*?</\1>", " ", page, flags=re.S)
    paras = [] if paid else [t for t in (clean(x, 1500) for x in re.findall(r"<p[^>]*>(.*?)</p>", page, re.S)) if len(t) > 60]
    return (clean(d.group(1), 600) + " " if d else "") + " ".join(paras)[:3000]


def unseen_numbers(text, source):
    nums = lambda t: set(re.findall(r"\d+(?:\.\d+)?", t.replace(",", "")))
    return nums(text) - nums(source)


def news_details():
    """1-2 lines of extra detail under the news stories that matter most -> data/news_details/<date>.json {key: {h, s, src, from}}.
    Written only from the article itself or the feed descriptions we collected; a story with nothing more to read, or whose
    detail has a number the source lacks, stays a headline (s = "")."""
    md = max((D / "digest").glob(f"{TODAY}*.md"), key=lambda p: p.stat().st_mtime).read_text()
    p = D / "news_details" / f"{TODAY}.json"
    out = jload(p, {})
    feed = [i for i in inbox(3)
            if i["kind"] in ("news", "official") and "news.google." not in (i["link"] or "") and len(i["summary"]) > 80]
    words = lambda t: {w for w in re.findall(r"[a-z0-9]{4,}", t.lower())}
    feed_words = [words(i["title"] + " " + i["summary"]) for i in feed]
    seen_in = collections.Counter(w for fw in feed_words for w in fw)
    score = lambda common: sum(math.log(len(feed) / seen_in[w]) for w in common)  # shared rare words count for more
    todo, asks = {}, []
    for h, u in news_stories(md):
        k = news_key(h)
        if k in out or k in todo:
            continue
        src = []
        if urllib.parse.urlparse(u).path.strip("/"):  # a real article link, not just the outlet's home page
            t = safe(f"article {urllib.parse.urlparse(u).netloc}", article_text, u)
            if t and len(t) > 150:
                src.append(("the article", u, t))
        w = words(h)
        near = [n for c, n in sorted(((score(w & fw), n) for n, fw in enumerate(feed_words) if len(w & fw) >= 3), reverse=True)[:3] if c >= 15]
        for n in near:
            i = feed[n]
            t = "" if src else safe(f"article {urllib.parse.urlparse(i['link']).netloc}", article_text, i["link"]) or ""  # Google News story: read a direct feed's article on it
            src.append((i["source"], i["link"], f'{i["title"]}. {i["summary"]} {t}'))
        todo[k] = (h, src)
        if src:
            asks.append(f"STORY {len(todo)}: {h}\n" + "\n".join(f"  SOURCE {j} ({s[0]}): {s[2]}" for j, s in enumerate(src, 1)))
    stories = list(todo.items())
    got = []
    if asks:
        names = ", ".join(v["n"][0] for v in (CFG.get("follow") or {}).values() if v.get("n"))
        ans = gem([{"text": base("news_details", names=names, most=max(4, len(asks) * 2 // 3)) + "\n\n" + "\n\n".join(asks)}], model=CM)
        got = json.loads(ans[ans.index("["):ans.rindex("]") + 1])
        # second look: a detail can end up under a similar story about another company
        pairs = []
        for n, g in enumerate(got, 1):
            try:
                h, src = stories[int(g["story"]) - 1][1]
                pairs.append(f"PAIR {n}\n  HEADLINE: {h}\n  DETAIL: {g['detail']}\n  SOURCE: {src[int(g['source']) - 1][2]}")
            except (KeyError, IndexError, ValueError, TypeError):
                pass
        ans = gem([{"text": ask("news_check") + "\n\n" + "\n\n".join(pairs)}], model=CM)
        drop = set(json.loads(ans[ans.index("["):ans.rindex("]") + 1]))
        for n in sorted(drop):
            print("news detail dropped, failed the second look:", str(got[n - 1])[:200] if 0 < n <= len(got) else n)
        got = [g for n, g in enumerate(got, 1) if n not in drop]
    for k, (h, _) in stories:
        out[k] = {"h": h, "s": "", "src": None}
    for g in got:
        try:
            k, (h, src) = stories[int(g["story"]) - 1]
            name, link, text = src[int(g["source"]) - 1]
        except (KeyError, IndexError, ValueError, TypeError):
            continue
        s = clean(str(g.get("detail")), 400)
        bad = unseen_numbers(s, text + " " + h)
        if bad:
            print(f"news detail dropped, number not in the source {sorted(bad)}: {h[:60]}")
            continue
        out[k] = {"h": h, "s": s, "src": {"t": name, "u": link}, "from": text}  # the text it was written from, kept so a line can be checked later
    jsave(p, out)
    print(f"news details: {sum(bool(out[k]['s']) for k in todo)} of {len(todo)} stories, {len(asks)} had something to read")


# ---------- fundamentals (weekly): screener-style numbers for every name we follow ----------

def _num(x):
    try:
        x = float(x)
        return None if x != x else x  # drop NaN
    except (TypeError, ValueError):
        return None


def fundamentals_one(sym):
    import yfinance as yf
    t = yf.Ticker(sym)
    info = t.info or {}
    fin = info.get("financialCurrency") or info.get("currency") or ("INR" if sym.endswith((".NS", ".BO")) else "USD")
    unit = 1e7 if fin == "INR" else 1e6  # statements: Rs crore or (for companies that report in USD) $ million
    munit = 1e7 if info.get("currency") == "INR" else 1e6  # market cap is in the trading currency
    def series(df, names, n):
        if df is None or getattr(df, "empty", True):
            return []
        for name in names:
            if name in df.index:
                s = df.loc[name].dropna()[:n][::-1]
                return [[str(k.date()), round(float(v) / unit, 1)] for k, v in s.items()]
        return []
    q, a = t.quarterly_income_stmt, t.income_stmt
    rev, op, ni = ["Total Revenue", "Operating Revenue"], ["EBITDA", "Normalized EBITDA", "Operating Income"], ["Net Income", "Net Income Common Stockholders"]
    cf = t.cashflow
    out = {
        "name": info.get("longName") or info.get("shortName") or sym,
        "unit": "Rs cr" if fin == "INR" else f"{fin} m", "cur": info.get("currency"), "fcur": fin,
        "mcap_unit": "Rs cr" if info.get("currency") == "INR" else "$ m",
        "sector": info.get("sector"), "industry": info.get("industry"),
        "about": clean(info.get("longBusinessSummary", ""), 700),
        "site": info.get("website"),
        "price": _num(info.get("currentPrice") or info.get("regularMarketPrice")),
        "mcap": round(_num(info.get("marketCap")) / munit, 0) if _num(info.get("marketCap")) else None,
        "pe": _num(info.get("trailingPE")), "fpe": _num(info.get("forwardPE")), "pb": _num(info.get("priceToBook")),
        "ev_ebitda": _num(info.get("enterpriseToEbitda")),
        "roe": _num(info.get("returnOnEquity")), "opm": _num(info.get("operatingMargins")), "npm": _num(info.get("profitMargins")),
        "de": _num(info.get("debtToEquity")), "div_yield": _num(info.get("dividendYield")),
        "rev_g": _num(info.get("revenueGrowth")), "eps_g": _num(info.get("earningsQuarterlyGrowth")),
        "hi52": _num(info.get("fiftyTwoWeekHigh")), "lo52": _num(info.get("fiftyTwoWeekLow")),
        "promoter": _num(info.get("heldPercentInsiders")), "inst": _num(info.get("heldPercentInstitutions")),
        "q_rev": series(q, rev, 6), "q_ebitda": series(q, op, 6), "q_pat": series(q, ni, 6),
        "y_rev": series(a, rev, 4), "y_pat": series(a, ni, 4),
        "y_fcf": series(cf, ["Free Cash Flow"], 4),
    }
    return out


def fundamentals():
    syms = list(dict.fromkeys(CFG.get("held", []) + CFG.get("watchlist", []) + CFG.get("fundamentals_extra", [])))
    out = {"asof": TODAY, "source": "Yahoo Finance via yfinance", "companies": {}}
    for s in syms:
        r = safe(f"fundamentals {s}", fundamentals_one, s)
        if r:
            out["companies"][s] = r
        time.sleep(1.5)
    out["status"] = STATUS
    jsave(D / "fundamentals" / "latest.json", out)
    jsave(D / "fundamentals" / f"{TODAY}.json", out)


def _xbrl_facts(xml):
    """Parse an NSE results XBRL file into contexts, facts and segment rows (no XML library needed)."""
    ctx = {}
    for cid, body in re.findall(r'<(?:\w+:)?context\b[^>]*\bid="([^"]+)"[^>]*>(.*?)</(?:\w+:)?context>', xml, re.S):
        g = lambda t: (re.search(rf"<(?:\w+:)?{t}>\s*([^<\s]+)", body) or [None, None])[1]
        st, en, ins = g("startDate"), g("endDate"), g("instant")
        mem = bool(re.search(r"(explicit|typed)Member", body))
        days = (dt.date.fromisoformat(en[:10]) - dt.date.fromisoformat(st[:10])).days if st and en else None
        ctx[cid] = {"st": st, "en": en or ins, "days": days, "mem": mem}
    facts = []
    for tag, attrs, val in re.findall(r"<[\w-]+:(\w+)\b([^>]*contextRef=\"[^\"]+\"[^>]*)>([^<]*)</", xml):
        c = re.search(r'contextRef="([^"]+)"', attrs).group(1)
        u = (re.search(r'unitRef="([^"]+)"', attrs) or [None, ""])[1]
        facts.append((tag, c, u, val.strip()))
    # older NSE files leave out the plain period contexts (OneD, FourD, OneI); rebuild them from the dates filed
    dates = {}
    for tag, c, u, v in facts:
        if tag in ("DateOfStartOfReportingPeriod", "DateOfEndOfReportingPeriod"):
            dates.setdefault(c, {})[tag[6:11]] = v[:10]
    for c in {f[1] for f in facts} - set(ctx):
        if not re.fullmatch(r"(One|Two|Three|Four|Five|Six)[DI]", c):
            continue
        d = dates.get(c) or {}
        if c.endswith("D") and d.get("Start") and d.get("EndOf"):
            st, en = d["Start"], d["EndOf"]
            ctx[c] = {"st": st, "en": en, "days": (dt.date.fromisoformat(en) - dt.date.fromisoformat(st)).days, "mem": False}
        elif c.endswith("I"):
            en = (dates.get(c[:-1] + "D") or dates.get("OneD") or {}).get("EndOf")
            if en:
                ctx[c] = {"st": None, "en": en, "days": None, "mem": False}
    return ctx, facts


def _pick(ctx, lo, hi):
    ids = [k for k, c in ctx.items() if not c["mem"] and c["days"] is not None and lo <= c["days"] <= hi]
    one = [k for k in ids if k.lower().startswith("one")]
    return (one or ids or [None])[0]


def _period(ctx, facts, cid, pref="one"):
    """Numeric facts for one context, money in Rs crore; plus segment revenue for the same period."""
    if not cid:
        return None
    out = {}
    for tag, c, u, v in facts:
        if c != cid or tag in out:
            continue
        try:
            x = float(v)
        except ValueError:
            continue
        out[tag] = round(x / 1e7, 2) if u.upper().startswith("INR") and "SHARE" not in u.upper() else x
    want = (ctx[cid]["st"], ctx[cid]["en"])
    names = {c: v for tag, c, u, v in facts if tag == "DescriptionOfReportableSegment" and v}
    num = lambda c: (re.search(r"Segment\w*?(\d+)[DI]?$", c) or [None, None])[1]
    bynum = {}
    for c, v in names.items():
        bynum.setdefault(num(c), v)
    nm = lambda c: names.get(c) or bynum.get(num(c))
    seg, seen = [], set()
    allc = [c for c in {c for tag, c, u, v in facts if tag == "SegmentRevenue"} if ctx.get(c, {}).get("mem") and nm(c)]
    # the period word in the context id (One = this quarter, Four = year to date) is reliable; dates in older files are not
    word = (re.match(r"[A-Z][a-z]+", cid) or [""])[0].lower()
    cands = [c for c in allc if word and c.lower().startswith(word)] or [c for c in allc if (ctx[c]["st"], ctx[c]["en"]) == want]
    cands.sort()
    for c in cands:
        n = nm(c)
        if n.lower() in seen:
            continue
        val = next((float(v) for tag, cc, u, v in facts if tag == "SegmentRevenue" and cc == c and v), None)
        if val is not None:
            seen.add(n.lower())
            seg.append([n, round(val / 1e7, 2)])
    out["_seg"] = seg
    out["_end"] = want[1]
    # balance sheet: instant facts (no dimension) dated at the period end
    bs = {}
    inst = {k for k, c in ctx.items() if not c["mem"] and c["days"] is None and (c["en"] or "")[:10] == (want[1] or "")[:10]}
    for tag, c, u, v in facts:
        if c in inst and tag not in bs and u.upper().startswith("INR"):
            try:
                bs[tag] = round(float(v) / 1e7, 2)
            except ValueError:
                pass
    if bs:
        out["_bs"] = bs
    return out


def _fallback_ctx(ctx, facts, iso, annual):
    """For older filings with other context names: among undimensioned periods that report revenue
    and end on the filing date, the year is the largest and the quarter the smallest."""
    rev = {c: float(v) for tag, c, u, v in facts if tag in ("RevenueFromOperations", "Income", "TotalIncome") and v.replace(".", "", 1).replace("-", "", 1).isdigit()}
    ids = [c for c in rev if c in ctx and not ctx[c]["mem"] and ctx[c]["days"] is not None]
    end = [c for c in ids if (ctx[c]["en"] or "")[:10] == iso] or ids
    return (max if annual else min)(end, key=lambda c: rev[c]) if end else None


def results_one(s, sym):
    base = "https://www.nseindia.com/api/"
    q, y = {}, {}
    def get(path, **p):
        for k in range(3):  # NSE sometimes answers with an HTML page; warm the cookie again and retry
            try:
                return s.get(base + path, params=p, timeout=30).json()
            except ValueError:
                time.sleep(4 + 4 * k)
                s.get("https://www.nseindia.com", timeout=20)
        return s.get(base + path, params=p, timeout=30).json()
    # 1) integrated filings (Feb 2025 onward)
    rows = []
    for page in (1, 2, 3):
        d = get("integrated-filing-results", index="equities", symbol=sym, page=page)
        batch = d.get("data", []) if isinstance(d, dict) else []
        rows += batch
        if len(batch) < 20:
            break
        time.sleep(0.7)
    fin = [r for r in rows if "Financial" in (r.get("type") or "") and r.get("xbrl")]
    bank = None
    def take(rows, key, cons_field, cons_val):
        by = {}
        for r in rows:
            k = r[key]
            if k not in by or (r.get(cons_field) or "").startswith(cons_val):
                by[k] = r
        return by
    by_q = take(fin, "qe_Date", "consolidated", "Consolidated")
    for qe, r in sorted(by_q.items(), key=lambda kv: dt.datetime.strptime(kv[0], "%d-%b-%Y"), reverse=True)[:12]:
        xml = s.get(r["xbrl"], timeout=60).text
        ctx, facts = _xbrl_facts(xml)
        p = _period(ctx, facts, _pick(ctx, 80, 100))
        if p:
            p["_cons"] = r.get("consolidated")
            q[p["_end"]] = p
        yr = _period(ctx, facts, _pick(ctx, 350, 380))
        if yr and yr.get("_end", "").endswith("03-31"):
            yr["_cons"] = r.get("consolidated")
            y[yr["_end"]] = yr
        time.sleep(0.8)
    # 2) legacy filings (to Dec 2024): fill quarters back to 9 and years back to 8
    for period, store, lo, hi, n in (("Quarterly", q, 80, 100, 12), ("Annual", y, 350, 380, 12)):
        if len(store) >= n:
            continue
        lst = get("corporates-financial-results", index="equities", symbol=sym, period=period)
        lst = lst if isinstance(lst, list) else []
        if lst and bank is None:
            bank = lst[0].get("bank")
        by = take([r for r in lst if r.get("xbrl", "").startswith("http")], "toDate", "consolidated", "Consolidated")
        for td, r in sorted(by.items(), key=lambda kv: dt.datetime.strptime(kv[0], "%d-%b-%Y"), reverse=True):
            if len(store) >= n:
                break
            iso = dt.datetime.strptime(td, "%d-%b-%Y").date().isoformat()
            if any(k.startswith(iso) for k in store):
                continue
            xml = s.get(r["xbrl"], timeout=60).text
            ctx, facts = _xbrl_facts(xml)
            # legacy files: OneD = the quarter, FourD = year to date (its dates are wrong, so go by id)
            cid = ("FourD" if period == "Annual" and "FourD" in ctx else "OneD" if "OneD" in ctx
                   else _fallback_ctx(ctx, facts, iso, period == "Annual"))
            p = _period(ctx, facts, cid, "four" if cid == "FourD" else "one")
            if p:
                p["_end"] = iso
                p["_cons"] = r.get("consolidated")
                store[iso] = p
            time.sleep(0.8)
        time.sleep(0.7)
    shp = get("corporate-share-holdings-master", index="equities", symbol=sym)
    holding = [[h.get("date"), _num(h.get("pr_and_prgrp")), _num(h.get("public_val"))] for h in (shp if isinstance(shp, list) else [])[:12]]
    order = lambda d: [d[k] for k in sorted(d)]
    return {"bank": bank, "quarters": order(q)[-12:], "years": order(y)[-12:], "holding": holding}


# US names: SEC EDGAR is blocked from GitHub, so statements come from Yahoo (about 5 quarters and 4 years),
# mapped to the NSE tag names. Values in $ million. Segments come from the call summaries
# (data/calls/<T>/segments.json, as stated in company releases found by search).
YQ = {"RevenueFromOperations": ["Total Revenue", "Operating Revenue"], "FinanceCosts": ["Interest Expense", "Interest Expense Non Operating"],
      "DepreciationDepletionAndAmortisationExpense": ["Reconciled Depreciation", "Depreciation And Amortization In Income Statement"],
      "OtherIncome": ["Other Non Operating Income Expenses", "Other Income Expense"], "ProfitBeforeTax": ["Pretax Income"],
      "TaxExpense": ["Tax Provision"], "ProfitLossForPeriod": ["Net Income", "Net Income Common Stockholders"],
      "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations": ["Basic EPS"], "_total_exp": ["Total Expenses"]}
YB = {"Equity": ["Stockholders Equity", "Common Stock Equity"], "EquityShareCapital": ["Common Stock", "Capital Stock"],
      "NonControllingInterest": ["Minority Interest"], "BorrowingsNoncurrent": ["Long Term Debt", "Long Term Debt And Capital Lease Obligation"],
      "BorrowingsCurrent": ["Current Debt", "Current Debt And Capital Lease Obligation"], "Assets": ["Total Assets"],
      "Liabilities": ["Total Liabilities Net Minority Interest"], "PropertyPlantAndEquipment": ["Net PPE"], "Goodwill": ["Goodwill"],
      "OtherIntangibleAssets": ["Other Intangible Assets"], "CapitalWorkInProgress": ["Construction In Progress"],
      "NoncurrentInvestments": ["Investments And Advances", "Long Term Equity Investment"], "CurrentInvestments": ["Other Short Term Investments"],
      "TradeReceivablesCurrent": ["Accounts Receivable", "Receivables"], "Inventories": ["Inventory"],
      "CashAndCashEquivalents": ["Cash And Cash Equivalents"]}
YC = {"CashFlowsFromUsedInOperatingActivities": ["Operating Cash Flow"], "CashFlowsFromUsedInInvestingActivities": ["Investing Cash Flow"],
      "CashFlowsFromUsedInFinancingActivities": ["Financing Cash Flow"], "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": ["Capital Expenditure"],
      "IncreaseDecreaseInCashAndCashEquivalents": ["Changes In Cash"]}


def _ycols(df, rows, eps=()):
    """yfinance statement -> {iso end date: {tag: value in $ million}}."""
    out = {}
    if df is None or getattr(df, "empty", True):
        return out
    for col in df.columns:
        d = {}
        for tag, names in rows.items():
            v = next((_num(df.at[n, col]) for n in names if n in df.index and _num(df.at[n, col]) is not None), None)
            if v is not None:
                d[tag] = round(v, 2) if tag in eps else round(v / 1e6, 2)
        if d:
            out[str(col.date())] = d
    return out


def results_us_one(sym):
    import yfinance as yf
    t = yf.Ticker(sym)
    eps = ("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",)
    segs = jload(D / "calls" / sym / "segments.json", {})
    def periods(inc, bs, cf=None):
        I, B, C = _ycols(inc, YQ, eps), _ycols(bs, YB), _ycols(cf, YC) if cf is not None else {}
        out = []
        for end in sorted(I):
            p = dict(I[end], **C.get(end, {}))
            te = p.pop("_total_exp", None)  # Ind AS 'Expenses' includes finance costs; Yahoo's total expenses does not
            if te is not None:
                p["Expenses"] = round(te + (p.get("FinanceCosts") or 0), 2)
            if "Expenses" not in p or "ProfitBeforeTax" not in p:
                continue  # Yahoo sometimes carries only revenue and EPS for the newest period: skip it rather than show a 100% margin
            p["_end"], p["_cons"] = end, "Consolidated (Yahoo Finance)"
            if end in B:
                b = B[end]
                if "Equity" in b and "EquityShareCapital" in b:
                    b["OtherEquity"] = round(b["Equity"] - b["EquityShareCapital"], 2)
                b["EquityAndLiabilities"] = b.get("Assets")
                p["_bs"] = b
            seg = next((v for k, v in segs.items() if abs((dt.date.fromisoformat(k) - dt.date.fromisoformat(end)).days) <= 20), None)
            if seg:
                p["_seg"] = [[n, v] for n, v in seg.items()]
            out.append(p)
        return out
    q = periods(t.quarterly_income_stmt, t.quarterly_balance_sheet)
    y = periods(t.income_stmt, t.balance_sheet, t.cashflow)
    if not q and not y:
        raise RuntimeError("no statements")
    return {"bank": None, "cur": "USD", "quarters": q[-12:], "years": y[-12:], "holding": []}


def results_us():
    out = jload(D / "results" / "latest.json", {"companies": {}})
    stop_at = time.time() + 12 * 60  # segment backfill is a one-time job; names left over are done next week
    for sym in [w for w in CFG["watchlist"] if "." not in w]:
        if GKEY and time.time() < stop_at:
            safe(f"segments backfill {sym}", us_segments_backfill, sym)
        r = safe(f"results {sym}", results_us_one, sym)
        print(f"results {sym}: {'ok' if r else STATUS.get('results ' + sym)} | segments {STATUS.get('segments backfill ' + sym, 'skipped')}", flush=True)
        if r:
            out["companies"][sym] = r
        time.sleep(1.5)
    out["status"] = {**out.get("status", {}), **STATUS}
    jsave(D / "results" / "latest.json", out)
    jsave(D / "results" / f"{TODAY}.json", out)  # every run kept


def results():
    syms = [x[:-3] for x in dict.fromkeys(CFG.get("held", []) + CFG.get("watchlist", []) + CFG.get("fundamentals_extra", []) + CFG.get("results_extra", [])) if x.endswith(".NS")]
    s = requests.Session()
    s.headers.update(BROWSER)
    s.get("https://www.nseindia.com", timeout=20)
    out = {"asof": TODAY, "source": "NSE results filings (XBRL), Rs crore; US names: Yahoo Finance, $ million", "companies": {}}
    for sym in syms:
        r = safe(f"results {sym}", results_one, s, sym)
        if r:
            out["companies"][sym] = r
        time.sleep(1)
    out["status"] = STATUS
    jsave(D / "results" / "latest.json", out)
    results_us()


def gtest():  # one plain and one search-grounded Gemini call, printing the full answer or error
    for model, search in [(GMODEL, False), ("gemini-3.5-flash-lite", False)] + [(m, True) for m in (GMODEL, CFG.get("gemini_search_model"), "gemini-3.5-flash-lite", "gemini-3.5-flash") if m]:
        r = requests.post(f"{GAPI}/v1beta/models/{model}:generateContent", headers={"x-goog-api-key": GKEY}, timeout=120,
                          json={"contents": [{"parts": [{"text": "Name the most recent Formula 1 drivers champion. One line."}]}],
                                **({"tools": [{"google_search": {}}]} if search else {})})
        print(model, "search" if search else "plain", r.status_code, r.text[:700], flush=True)


def fooltest():  # Motley Fool transcript discovery: every call listed for each US watchlist name
    for sym in [w for w in CFG["watchlist"] if "." not in w]:
        tr = safe(f"fool {sym}", fool_transcripts, sym) or []
        print(sym, len(tr), [(str(d), u.split("/")[-2]) for d, u in tr], flush=True)


def filings():
    """Filed documents as text for a research set (config.yml `filings`: {SYMBOL: {since: YYYY-MM-DD, kinds: [...]}}).
    NSE announcements -> data/filings/<SYMBOL>/<date>-<kind>-<n>.txt (one "=== page n ===" block per page) + index.json.
    `pages` {file stem: [page numbers]} also saves those deck pages as PNG, for slides whose numbers sit in charts."""
    from pypdf import PdfReader
    s = requests.Session()
    s.headers.update(BROWSER)
    safe("NSE session", lambda: s.get("https://www.nseindia.com", timeout=20))
    for sym, c in (CFG.get("filings") or {}).items():
        out = D / "filings" / sym
        out.mkdir(parents=True, exist_ok=True)
        idx = jload(out / "index.json", {})
        rows, end = [], NOW.date()
        since = dt.date.fromisoformat(str(c["since"]))
        while end > since:
            st = max(since, end - dt.timedelta(days=120))
            got = safe(f"filings list {sym} {st}", lambda: s.get("https://www.nseindia.com/api/corporate-announcements", timeout=30, params={
                "index": "equities", "symbol": sym, "from_date": f"{st:%d-%m-%Y}", "to_date": f"{end:%d-%m-%Y}"}).json()) or []
            rows += got
            end = st - dt.timedelta(days=1)
            time.sleep(1)
        for a in rows:
            url, kind = a.get("attchmntFile") or "", nse_kind(a)
            if kind == "scheduled" or not kind:  # media statements are filed as press releases
                kind = "press release" if "press release" in (a.get("desc") or "").lower() or "media statement" in (a.get("attchmntText") or "").lower() else None
            if not kind or kind not in c["kinds"] or not url.lower().endswith(".pdf") or url in {v["url"] for v in idx.values()}:
                continue
            day = dt.datetime.strptime(a["an_dt"][:11], "%d-%b-%Y").date().isoformat()
            stem = f"{day}-{kind.replace(' ', '-')}"
            n = sum(k.startswith(stem) for k in idx) + 1
            def one():
                blob = s.get(url, timeout=180).content
                (out / f"{stem}-{n}.txt").write_text("\n".join(f"=== page {i} ===\n{pg.extract_text() or ''}" for i, pg in enumerate(PdfReader(io.BytesIO(blob)).pages, 1)))
                idx[f"{stem}-{n}"] = {"url": url, "mb": round(len(blob) / 1e6, 1), "text": clean(a.get("attchmntText"), 200)}
            safe(f"filing {sym} {stem}-{n}", one)
            time.sleep(1)
        for stem, pages in (c.get("pages") or {}).items():
            want = [p for p in pages if not (out / f"{stem}-p{p}.png").exists()]
            def slides():
                import fitz
                doc = fitz.open(stream=s.get(idx[stem]["url"], timeout=180).content, filetype="pdf")
                for p in want:
                    doc[p - 1].get_pixmap(dpi=110).save(out / f"{stem}-p{p}.png")
            if want and stem in idx:
                safe(f"filing slides {sym} {stem}", slides)
        jsave(out / "index.json", idx)


def annual_reports():
    """Fetch official annual reports (BSE's public annual-report archive) for config.yml annual_reports
    {SYMBOL: bse scrip code} and keep only the financial-statement pages as text, for names whose
    exchange XBRL history is short. Output: data/annual_reports/<SYMBOL>/FY<yy>.txt + index.json."""
    from pypdf import PdfReader
    s = requests.Session()
    s.headers.update({**BROWSER, "Referer": "https://www.bseindia.com/"})
    keep = re.compile(r"statement of pro(?:fi|\W{0,3})t (?:and|&) loss|balance sheet as at|cash flow statement|statement of cash flows|segment information|operating segments", re.I)
    def keep_pages(blob):
        pages = []
        for n, pg in enumerate(PdfReader(__import__('io').BytesIO(blob)).pages, 1):
            t = pg.extract_text() or ""
            head = re.sub(r"\s+", " ", t.replace("\ufb01", "fi").replace("\ufb02", "fl"))[:900]  # PDFs use fi/fl ligatures
            body = re.sub(r"\s+", " ", t).lower()
            core = ("total income" in body and "total expenses" in body) or ("total assets" in body and "equity and liabilities" in body) \
                or ("operating activities" in body and "financing activities" in body)  # statement pages whose title text is garbled or missing
            if keep.search(head) or core:
                try:
                    t = pg.extract_text(extraction_mode="layout") or t  # keeps table rows on one line
                except Exception:
                    pass
                pages.append(f"=== page {n} ===\n{t}")
        return pages
    nse = requests.Session()
    nse.headers.update(BROWSER)
    try:
        nse.get("https://www.nseindia.com", timeout=20)
    except Exception:
        pass
    for sym, code in (CFG.get("annual_reports") or {}).items():
        out = D / "annual_reports" / sym
        out.mkdir(parents=True, exist_ok=True)
        idx = {}
        # NSE's annual-report list and any filing URLs named in config (BSE filing archive), identified by their text
        urls = list((CFG.get("annual_report_urls") or {}).get(sym, []))
        try:
            lst = nse.get("https://www.nseindia.com/api/annual-reports", params={"index": "equities", "symbol": sym}, timeout=30).json()
            lst = lst.get("data", lst) if isinstance(lst, dict) else lst
            idx["nse_list"] = [[x.get("fromYr"), x.get("toYr"), x.get("fileName")] for x in lst][:20]
            urls += [x.get("fileName") for x in lst if x.get("fileName", "").lower().endswith(".pdf")]
        except Exception as e:
            idx["nse_list"] = str(e)[:200]
        for u in dict.fromkeys(urls):
            key = re.sub(r"\W+", "_", u.rsplit("/", 1)[-1])[:60]
            if (out / f"{key}.layout.txt").exists():
                continue
            try:
                r = (nse if "nseindia" in u else s).get(u, timeout=120)
                if r.status_code != 200 or r.content[:4] != b"%PDF":
                    idx[key] = {"url": u, "status": r.status_code}
                    continue
                pages = keep_pages(r.content)
                (out / f"{key}.layout.txt").write_text("\n".join(pages))
                yrs = re.findall(r"31(?:st)?[ .,-]*(?:March|Mar|03)[ .,-]*(20\d\d)", "\n".join(pages))
                idx[key] = {"url": u, "status": 200, "pages": len(pages), "mb": round(len(r.content) / 1e6, 1),
                            "years": sorted(set(yrs))[-3:]}
            except Exception as e:
                idx[key] = {"url": u, "error": str(e)[:200]}
            time.sleep(2)
        for yy in range(int(CFG.get("annual_reports_from", 19)), int(TODAY[2:4]) + 1):
            if (out / f"FY{yy}.layout.txt").exists():
                continue
            url = f"https://www.bseindia.com/bseplus/annualreport/{code}/{code}03{yy:02d}.pdf"
            try:
                r = s.get(url, timeout=120)
                if r.status_code != 200 or r.content[:4] != b"%PDF":
                    idx[f"FY{yy}"] = {"url": url, "status": r.status_code}
                    continue
                pages = keep_pages(r.content)
                (out / f"FY{yy}.layout.txt").write_text("\n".join(pages))
                idx[f"FY{yy}"] = {"url": url, "status": 200, "pages": len(pages), "mb": round(len(r.content) / 1e6, 1)}
            except Exception as e:
                idx[f"FY{yy}"] = {"url": url, "error": str(e)[:200]}
            time.sleep(2)
        old = json.loads((out / "index.json").read_text()) if (out / "index.json").exists() else {}
        jsave(out / "index.json", {**old, **idx})


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "feeds"
    xtest = lambda: print(__import__("collections").Counter(t["by"] for t in safe("X posts (Apify)", tweets) or []),
                          len(safe("fund holdings diff", fund_trades) or []))  # test these two alone
    {"feeds": feeds, "india": india, "us": us, "weekly": weekly, "x": xtest, "fundamentals": fundamentals, "results": results, "annual_reports": annual_reports, "filings": filings, "results_us": results_us, "calls": lambda: print(calls(CFG.get("call_docs_cap", {}).get("india_job", 30))),
     "gtest": gtest, "fooltest": fooltest, "history_us": history_us, "probe": probe, "pages": lambda: print(len(new_pages())), "closes": closes, "investors": lambda: print(len(safe("Investor stock prices", investor_prices) or {})), "evening": evening, "evening_a": evening_a, "evening_b": evening_b, "news": news,
     "audio": lambda: print(json.dumps(call_audio(), indent=1)[:3000])}[mode]()
    if mode in ("us", "evening", "evening_b", "news"):  # after the digest is written, so a failure here cannot hold it up
        safe("news details", news_details)
    print(json.dumps(STATUS, indent=1))
