# Self-check with made-up companies; runs before every collection, needs no keys and no network.
import datetime as dt, json, os, pathlib, tempfile
HERE = pathlib.Path(__file__).parent
os.environ["STORE"] = str(HERE / "example")
os.environ.pop("DATA", None)
import collect
from collect import TODAY, call_day, same_call, YT, MEDIA, _num, cap_text, chatter_hits, seeded, clean, follow, follow_queries, mention_re, nse_kind, parse_feed, parse_fred, pct, table

assert pct(110, 100) == 10.0 and pct(None, 1) is None
assert parse_fred("DATE,X\n2026-12-15,3.10\n2026-12-16,.\n") == ("2026-12-15", 3.1)
assert parse_fred("DATE,X\n2026-12-16,.\n") is None
assert clean("<p>A &amp;  B</p>", 10) == "A & B"
assert table([], ["a"]) == "_none_\n" and "| 1 |" in table([{"a": 1}], ["a"])
assert _num("1.5") == 1.5 and _num(float("nan")) is None and _num(None) is None
k = lambda d, x="": nse_kind({"desc": d, "attchmntText": x})
assert k("Analysts/Institutional Investor Meet/Con. Call Updates", "Transcript of the earnings call held on Nov 5") == "call transcript"
assert k("Analysts/Institutional Investor Meet/Con. Call Updates", "Schedule of earnings call on Feb 2") == "scheduled"
assert k("Investor Presentation", "Q3 FY27 deck") == "investor presentation"
assert k("Outcome of Board Meeting", "approved the unaudited financial results") == "results"
assert k("Board Meeting Intimation", "to consider financial results") == "scheduled"
assert k("Copy of Newspaper Publication", "notice") is None
r = mention_re(["Gamma Robotics", "GAMA"])
assert r.search("gamma robotics rallies") and r.search("long $GAMA") and not r.search("a gama ray, GAMAX")
h = chatter_hits([("X|@a", "Alpha Widgets wins a large order", "t", "l"), ("news|b", "widget demand rises", "t2", "l2")])
assert [x["about"] for x in h["ALPHA.NS"]] == ["company", "industry"]
assert all(s in follow() for s in ("GAMA", "ZORB", "BETA.NS")) and follow_queries()
try:
    parse_feed(b"<html><body>blocked</body></html>")
    raise AssertionError("an HTML page must not pass as a feed")
except ValueError:
    pass
assert len(parse_feed(b'<rss version="2.0"><channel><item><title>x</title></item></channel></rss>').entries) == 1
assert parse_feed(b'<rss version="2.0"><channel></channel></rss>').entries == []  # an empty feed is still a feed
assert not seeded({}, "X") and not seeded({"X": []}, "X") and seeded({"X": {"key": "k"}}, "X")
assert seeded({"X": {"none": TODAY}}, "X") and not seeded({"X": {"none": "2026-01-01"}}, "X")
assert cap_text("a" * 10, 20) == "a" * 10 and "section cut" in cap_text("line\n" * 50, 40)
assert YT.search("https://youtu.be/abcdefghijk").group(1) == "abcdefghijk" and YT.search("https://www.youtube.com/live/abcdefghijk?si=1")
assert MEDIA.search("https://x.com/q3-call.mp3") and not MEDIA.search("https://x.com/q3-call.pdf")
# a recording note only stands in for the transcript of the same call
assert call_day("Transcript of the earnings call held on 14th November, 2026") == "2026-11-14"
assert call_day("Audio recording of the call held on November 14, 2026") == "2026-11-14" and call_day("held on 14-11-2026") == "2026-11-14"
assert call_day("Audio recording of the earnings call") is None
rec = {"symbol": "X", "at": "2026-11-15T10:00:00+00:00", "filed": "2026-11-15", "call_on": "2026-11-14"}
assert same_call(rec, dt.date(2026, 11, 19), "Transcript of the call held on 14th November, 2026")
assert not same_call(rec, dt.date(2026, 11, 19), "Transcript of the investor meet held on 18th November, 2026")
assert same_call(dict(rec, call_on=None), dt.date(2026, 11, 19), "Transcript") and not same_call(dict(rec, call_on=None), dt.date(2026, 11, 25), "Transcript")


# a recording that fails for a passing reason (small file, host down) stays eligible; NOT_A_CALL is final
class _R:
    def __init__(self, j=None, content=b"x"):
        self._j, self.content = j, content

    def json(self):
        return self._j


ROWS = [{"symbol": "AAA", "attchmntFile": "https://n/a.pdf", "an_dt": "19-Dec-2026 10:00:00", "desc": "Analysts/Institutional Investor Meet/Con. Call Updates",
         "attchmntText": "Audio recording of the earnings call"},
        {"symbol": "BBB", "attchmntFile": "https://n/b.pdf", "an_dt": "19-Dec-2026 10:00:00", "desc": "Analysts/Institutional Investor Meet/Con. Call Updates",
         "attchmntText": "Audio recording of the earnings call"}]


class _S:
    headers = {}

    def get(self, url, **kw):
        return _R(ROWS) if "corporate-announcements" in url else _R(content=b"https://c/" + url[-5:].encode() + b".mp3")


def _media(links):
    if "a.pdf" in links[0]:
        raise RuntimeError("media too small to be a call")
    return {"text": "audio"}, links[0]


with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.requests.Session, collect.media_part, collect.gem, collect.CFG.get("watchlist"), collect.universe, collect.time.sleep)
    collect.D, collect.requests.Session, collect.media_part = pathlib.Path(tmp), _S, _media
    collect.gem, collect.CFG["watchlist"], collect.universe, collect.time.sleep = (lambda *a, **k: "NOT_A_CALL"), ["AAA.NS", "BBB.NS"], (lambda: []), (lambda s: None)
    try:
        for n in (1, 2, 3):
            st = collect.call_audio()
            assert ("https://n/a.pdf" in st["done"]) == (n == 3), (n, st)  # retried until the third failure
            assert "https://n/b.pdf" in st["done"]  # heard and not a call: final at once
    finally:
        collect.D, collect.requests.Session, collect.media_part, collect.gem, collect.CFG["watchlist"], collect.universe, collect.time.sleep = old

# call recordings: one the cap left out stays in line after NSE's 2-day window has moved on, and a heard one is labelled
with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.requests.Session, collect.media_part, collect.gem, collect.CFG.get("watchlist"), collect.universe, collect.time.sleep, list(ROWS))
    collect.D, collect.requests.Session, collect.media_part = pathlib.Path(tmp), _S, (lambda links: ({"text": "audio"}, links[0]))
    collect.gem, collect.CFG["watchlist"], collect.universe, collect.time.sleep = (lambda *a, **k: "Revenue was 5%"), ["AAA.NS", "BBB.NS"], (lambda: []), (lambda s: None)
    try:
        ROWS[:] = [dict(r, an_dt=f"{collect.NOW - dt.timedelta(days=3):%d-%b-%Y} 10:00:00") for r in ROWS]
        st = collect.call_audio(cap=1)
        assert len(st["queue"]) == 1 and len(st["log"]) == 1, st
        ROWS.clear()
        st = collect.call_audio(cap=1)
        assert not st["queue"] and len(st["log"]) == 2, st
        assert "Numbers are not checked" in (pathlib.Path(tmp) / st["log"][0]["file"]).read_text()
        ROWS.extend(old[-1])
        # the transcript of a call already heard is still read, and marked as the final note
        done, todo = set(), []
        filed = f"{collect.NOW:%d-%b-%Y} 10:00:00"
        class _T(_S):
            def get(self, url, **kw):
                return _R([{"symbol": "AAA", "an_dt": filed, "desc": "Analysts/Institutional Investor Meet/Con. Call Updates",
                            "attchmntText": "Transcript of the earnings call", "attchmntFile": "https://n/t.pdf"}] if "corporate-announcements" in url else [])
        collect.CFG["watchlist"] = ["AAA.NS"]
        collect.calls_india(_T(), done, todo, [], {"AAA": {"key": "x"}})
        assert [t["key"] for t in todo] == ["https://n/t.pdf"] and todo[0]["heard"], todo
    finally:
        collect.D, collect.requests.Session, collect.media_part, collect.gem, collect.CFG["watchlist"], collect.universe, collect.time.sleep = old[:-1]
        ROWS[:] = old[-1]

# figures in a call note must be in its transcript
SRC = "Revenue was INR 6,420 crores, up 29.0%. EBITDA margin came at 24. 5 percent. We guide for 100 to 200 basis points. " * 40
assert collect.wrong_figures("1. Q2 FY27 revenue ₹6,420 crore (+29%), margin 24.5%, 3 plants, by 2028", SRC) == []
assert collect.wrong_figures("Revenue ₹6,240 crore, margin 24.8%, tax 9%, 45 stores", SRC) == ["24.8", "45", "6,240", "9"]
old = (collect.gem, collect.time.sleep)
collect.time.sleep = lambda s: None
try:
    collect.gem = lambda parts, **k: "Revenue ₹6,420 crore, margin 24.8%"
    out = collect.numbers_checked("Revenue ₹6,240 crore, margin 24.8%", SRC)
    assert "6,420" in out and "24.8" not in out and "figure removed" in out, out
    collect.gem = lambda parts, **k: 1 / 0  # Gemini down: the wrong figures still go
    assert "6,240" not in collect.numbers_checked("Revenue ₹6,240 crore", SRC)
    assert collect.numbers_checked("Revenue ₹5 crore", "scan").startswith("_Numbers not checked")
finally:
    collect.gem, collect.time.sleep = old

# the evening run sweeps the feeds once
old = {k: getattr(collect, k) for k in ("feeds", "nifty500", "new_pages", "movers", "nse", "nse_closes", "filing_notes", "call_audio", "calls", "us", "closes", "jsave", "archive", "SLOT")}
swept = []
try:
    for k in old:
        setattr(collect, k, lambda *a, **kw: None)
    collect.feeds = lambda: swept.append(1)
    collect.us = lambda: collect.feeds()
    collect.evening()
    assert len(swept) == 1
finally:
    for k, v in old.items():
        setattr(collect, k, v)

# filings mode: a failed NSE warm-up or slide download must not stop the other symbols
class _F:
    headers = {}

    def get(self, url, **kw):
        if "corporate-announcements" in url:
            return _R([])
        raise ConnectionError("NSE down")


with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.requests.Session, collect.CFG.get("filings"), collect.time.sleep)
    since = str(collect.NOW.date() - collect.dt.timedelta(days=5))
    collect.D, collect.requests.Session, collect.time.sleep = pathlib.Path(tmp), _F, (lambda s: None)
    collect.CFG["filings"] = {"AAA": {"since": since, "kinds": ["results"], "pages": {"x-1": [1]}}, "BBB": {"since": since, "kinds": ["results"]}}
    try:
        (pathlib.Path(tmp) / "filings" / "AAA").mkdir(parents=True)
        (pathlib.Path(tmp) / "filings" / "AAA" / "index.json").write_text('{"x-1": {"url": "https://n/x.pdf"}}')
        collect.filings()
        assert (pathlib.Path(tmp) / "filings" / "BBB" / "index.json").exists()
    finally:
        collect.D, collect.requests.Session, collect.CFG["filings"], collect.time.sleep = old

# NSE official closes parsers
b = collect.parse_bhav("SYMBOL, SERIES, DATE1, PREV_CLOSE, CLOSE_PRICE, TTL_TRD_QNTY\nALPHA, EQ, 21-Dec-2026, 1000.00, 1014.50, 12000\nALPHA, BL, 21-Dec-2026, 1, 2, 3\nXYZ, N1, 21-Dec-2026, 1, 2, 3\n")
assert b == {"ALPHA": (1014.5, 1.45, 12000.0)}, b
mv = collect.movers({"AAA.NS": "A (X)", "BBB.NS": "B (X)", "CCC.NS": "C (X)", "ZZZ.NS": "not in the file"},
                    {"date": "2026-12-22", "eq": {"AAA": (10, 2.5, 1), "BBB": (5, -50.0, 1), "CCC": (7, -1.0, 1), "DDD": (9, 9.0, 1)}})
assert (mv["date"], mv["breadth"], mv["up"][0]["symbol"], mv["down"][0]["symbol"]) == ("2026-12-22", "1 up / 2 down", "AAA.NS", "BBB.NS"), mv
assert "split" in mv["down"][0]["name"] and "split" not in mv["down"][1]["name"]
ix = collect.parse_idx('"Index Name","Index Date","Closing Index Value","Points Change","Change(%)"\n"Nifty 50","21-12-2026","20500.50","-166","-0.646"\n"Bad","x","-","-","-"\n')
assert ix == {"Nifty 50": (20500.50, -0.65)}, ix

# a rerun on the same IST date keeps the first run's window
assert collect.digest_start({"last_digest": "B", "digest_from": {collect.TODAY: "A"}}) == "A"
assert collect.digest_start({"last_digest": "B", "digest_from": {"2000-01-01": "A"}}) == "B"

collect.SLOT = "-pm"
assert collect.digest_start({"last_digest": "B", "digest_from": {collect.TODAY: "A"}}) == "B"  # evening window is separate
collect.SLOT = ""

import tempfile
with tempfile.TemporaryDirectory() as d:
    f = collect.pathlib.Path(d) / "x.md"; f.write_text("old")
    collect.archive(f); f.write_text("new")
    assert [p.read_text() for p in (f.parent / "archive").iterdir()] == ["old"] and f.read_text() == "new"

print("self-check ok")

# call history: quotes and numbers must come from the transcript
T = "Thanks. We expect Widget 2 to leave the plant in the first quarter of 2026, and revenue was $120 million, up 40%."
assert collect.quote_ok("We expect Widget 2 to leave the plant in the first quarter of 2026", collect.norm(T))
assert not collect.quote_ok("We expect Widget 2 to ship next year without delay", collect.norm(T))
rec = collect.check_record({"verdict": "Revenue $120 million, up 40%, margin 37%", "kpis": [], "promises": [
    {"what": "Widget 2", "quote": "expect Widget 2 to leave the plant in the first quarter"}, {"what": "x", "quote": "never said this at all on the call"}]}, T)
assert len(rec["promises"]) == 1 and rec["check"] == {"dropped": 1, "unseen_numbers": ["37"]}

# filing notes: each PDF is read once, a failed one is left out (and retried), nothing is guessed
with tempfile.TemporaryDirectory() as tmp:
    import io, pypdf
    old = (collect.D, collect.get, collect.gem, collect.time.sleep)
    collect.D, collect.time.sleep = pathlib.Path(tmp), lambda s: None
    buf = io.BytesIO(); w = pypdf.PdfWriter(); w.add_blank_page(72, 72); w.write(buf)
    collect.get = lambda url, **k: type("R", (), {"content": b"<html>denied" if "bad" in url else buf.getvalue()})
    asked = []  # calls: a.pdf note, a.pdf check, b.pdf unreadable, then b.pdf note and check on the second run
    collect.gem = lambda parts, **k: asked.append(1) or ("UNREADABLE" if len(asked) == 3 else "**Board** approved a plant for Rs 10 crore on 1 Jan.")
    ann = [{"symbol": "X", "date": "23-Dec-2026 10:00:00", "subject": "Updates", "file": f"https://n/{f}"} for f in ("a.pdf", "b.pdf", "bad.pdf", "c.zip")]
    try:
        collect.filing_notes(ann)
        n = collect.jload(collect.D / "filing_notes" / "notes.json", {})
        assert list(n) == ["https://n/a.pdf"] and n["https://n/a.pdf"]["note"].startswith("Board approved") and len(asked) == 3
        collect.filing_notes(ann)  # a.pdf is not read again; b.pdf now works
        assert len(asked) == 5 and len(collect.jload(collect.D / "filing_notes" / "notes.json", {})) == 2
    finally:
        collect.D, collect.get, collect.gem, collect.time.sleep = old

# news details: only from source text; an invented number or a home-page link with nothing to read leaves the headline alone
with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.article_text, collect.gem)
    collect.D = pathlib.Path(tmp)
    (collect.D / "digest").mkdir(); (collect.D / "inbox").mkdir()
    (collect.D / "digest" / f"{TODAY}.md").write_text(
        "## News, policy, filings\n### Top stories\n- **Delta buys JV**: Pays Rs 520 crore. [Paper](https://m.com/a)\n- **Fed holds**: No change. [Wire](https://c.com/b)\n"
        "- **Oil falls**: On peace. [Site](https://site.example)\n### Filings and deals\n- **Skip me**: x [y](https://z.com/1)\n## X mood\n- **Not news**: x\n")
    collect.article_text = lambda u: "Delta will pay 520.5 crore for the 49% stakes. " * 5
    seen_asks = []
    collect.gem = lambda parts, **k: seen_asks.append(parts[0]["text"]) or ("[3]" if "PAIR 1" in parts[0]["text"] else json.dumps([
        {"story": 1, "source": 1, "detail": "It buys the 49% stakes."}, {"story": 2, "source": 1, "detail": "Rates stay at 4.5%."}, {"story": 9, "source": 1, "detail": "x"}]))
    try:
        collect.news_details()
        n = list(collect.jload(collect.D / "news_details" / f"{TODAY}.json", {}).values())
        assert [x["s"] for x in n] == ["It buys the 49% stakes.", "", ""] and n[0]["h"] == "Delta buys JV: Pays Rs 520 crore." and n[0]["src"]["u"] == "https://m.com/a"
        assert "Oil falls" not in seen_asks[0] and "Skip me" not in seen_asks[0]
        collect.news_details()
        assert len(seen_asks) == 2  # the ask and the second look; stories already looked at are not asked again
    finally:
        collect.D, collect.article_text, collect.gem = old

# US timer check: one digest per US close
import us_due
at = lambda s: collect.dt.datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=collect.dt.timezone.utc)
built = lambda s: [f"# Market digest\nBuilt {s} UTC. 9 new items"]
assert us_due.verdict(at("2026-12-22 20:30"), []).startswith("skip")  # Tuesday 15:30 in New York
assert us_due.verdict(at("2026-12-22 21:05"), []).startswith("skip")  # closing prices not settled
assert us_due.verdict(at("2026-12-22 21:20"), built("2026-12-22 02:41")) == "due"  # only yesterday's digest
assert us_due.verdict(at("2026-12-23 02:41"), built("2026-12-22 21:20")).startswith("skip")  # late timer, already done
assert us_due.verdict(at("2026-12-22 21:20"), built("2026-12-22 19:00")) == "due"  # built mid-session: does not count
assert us_due.verdict(at("2026-07-14 20:20"), []) == "due"  # summer time closes an hour earlier in UTC
assert us_due.verdict(at("2026-12-19 18:00"), built("2026-12-18 22:15")).startswith("skip")  # Saturday, Friday's digest exists
assert us_due.verdict(at("2026-12-19 21:20"), built("2026-12-18 22:15")) == "due"  # Saturday evening uploads

# Sensex flagged when Yahoo disagrees with official Nifty; closes() never goes back in time
o = {"^BSESN": {"date": "2026-12-23", "1d%": -0.56}, "^NSEI": {"date": "2026-12-23", "1d%": 0.24, "src": "NSE"}}
collect.sensex_check(o); assert "warn" in o["^BSESN"]
o = {"^BSESN": {"date": "2026-12-23", "1d%": 0.16}, "^NSEI": {"date": "2026-12-23", "1d%": 0.24, "src": "NSE"}}
collect.sensex_check(o); assert "warn" not in o["^BSESN"]
with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.markets)
    collect.D = pathlib.Path(tmp)
    (collect.D / "closes").mkdir()
    collect.jsave(collect.D / "closes" / "latest.json", {"markets": {"GAMA": {"close": 2, "date": "2026-12-22"}, "OLD": {"close": 1, "date": "2026-12-01"}}})
    collect.markets = lambda: {"GAMA": {"close": 1, "date": "2026-12-21"}, "X.NS": {"close": 5, "date": "2026-12-23"}}
    try:
        collect.closes()
        m = collect.jload(collect.D / "closes" / "latest.json", {})["markets"]
        assert m["GAMA"]["date"] == "2026-12-22" and m["X.NS"]["close"] == 5 and "OLD" in m
    finally:
        collect.D, collect.markets = old

# news refresh: one Gemini call, writes <date>-news.md, keeps an earlier one, leaves the digest window alone
with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.feeds, collect.gem)
    collect.D, collect.feeds = pathlib.Path(tmp), (lambda: None)
    calls = []
    collect.gem = lambda parts, **k: calls.append(1) or "### Top stories\n- **x**: y [s](https://a)"
    (collect.D / "inbox").mkdir()
    collect.jsave(collect.D / "state.json", {"last_digest": "2026-12-24T00:00:00+00:00"})
    (collect.D / "inbox" / "2026-12-24.jsonl").write_text(
        '{"kind": "news", "source": "news: x", "title": "A", "summary": "", "link": "u", "seen_at": "2026-12-24T10:00:00+00:00"}\n'
        '{"kind": "news", "source": "news: x", "title": "B", "summary": "", "link": "u", "seen_at": "2026-12-23T10:00:00+00:00"}\n')
    try:
        collect.news(); collect.news()
        out = list((collect.D / "digest").glob("*-news.md"))
        assert len(calls) == 2 and len(out) == 1 and "1 news items" in out[0].read_text() and not out[0].read_text().splitlines()[1].startswith("Built")
        assert len(list((collect.D / "digest" / "archive").glob("*"))) == 1
        assert collect.jload(collect.D / "state.json", {})["last_digest"] == "2026-12-24T00:00:00+00:00"
    finally:
        collect.D, collect.feeds, collect.gem = old
import re as _re
assert _re.search(r'"news": news\b', pathlib.Path(collect.__file__).read_text())  # the mode is reachable from the command line

# questions: only the named fields are filled in, the braces of an answer's shape stay
collect.PROMPTS["shape"] = '{"a": {"<x>": 1}} for {sym}'
assert collect.ask("shape", sym="{odd}") == '{"a": {"<x>": 1}} for {odd}' and collect.ask("shape").endswith("{sym}")
assert collect.base("item") == "Example instructions. Themes: first theme; second theme. Example question."

# items another collector adds while a digest is being built reach the next digest, once
with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.SLOT)
    collect.D = pathlib.Path(tmp)
    (collect.D / "inbox").mkdir()
    row = lambda link, at: json.dumps({"kind": "report", "source": "s", "title": "t", "summary": "", "link": link, "seen_at": at}) + "\n"
    (collect.D / "inbox" / f"{TODAY}.jsonl").write_text(row("own-old", "2026-01-01T00:00:00+00:00") + row("own-new", "2099-01-01T00:00:00+00:00"))
    (collect.D / "inbox" / f"{TODAY}-other.jsonl").write_text(row("side-1", "2026-01-01T00:00:00+00:00"))
    try:
        st = {"last_digest": "2026-06-01T00:00:00+00:00"}
        links = lambda: [i["link"] for i in collect.since_last_digest(st)]
        assert links() == ["side-1", "own-new"] or links() == ["own-new", "side-1"]
        assert "side-1" in links()  # the same digest built again
        collect.SLOT = "-pm"
        assert links() == ["own-new"]
    finally:
        collect.D, collect.SLOT = old

# a publication without a feed: its newest issue is read once
with tempfile.TemporaryDirectory() as tmp:
    old = (collect.D, collect.get)
    collect.D = pathlib.Path(tmp)
    page = f'<meta property="og:title" content="Issue 7 | Weekly"><p>menu</p><p>Out {collect.NOW:%b %d, %Y} By A Writer {"word " * 200}</p><p>Notes at the end</p>'
    collect.get = lambda url, **k: type("R", (), {"text": '<a href="https://w.example/7/">' if url.endswith("list") else page})
    c = {"source": "Weekly", "list": "https://w.example/list", "link": 'href="(https://w[.]example/[0-9]+/)"', "published": r"Out ([A-Z][a-z]{2} \d{1,2}, \d{4})", "end": "Notes at the end", "drop": "^\\s*By A Writer "}
    try:
        got = collect.new_page(c)
        assert got[0]["title"] == "Issue 7" and got[0]["content"].startswith("word") and "Notes" not in got[0]["content"], got
        assert collect.new_page(c) == []
    finally:
        collect.D, collect.get = old

# run.sh shows one word and keeps the rest in the store; save.sh survives another job saving at the same moment
import shutil, subprocess
if shutil.which("git") and shutil.which("bash"):
    with tempfile.TemporaryDirectory() as tmp:
        t = pathlib.Path(tmp)
        sh = lambda cmd, **k: subprocess.run(["bash", "-c", cmd], cwd=t, capture_output=True, text=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "TOKEN": "", "WAIT": "0", **k})
        sh("git init -q --bare -b main hub; git clone -q hub a; cd a; git config user.name x; git config user.email x@x; mkdir data; echo 1 > data/f; git add .; git commit -qm 1; git push -q origin HEAD:main; cd ..; git clone -q hub b")
        sh("cd b; git config user.name y; git config user.email y@y; echo 2 > data/other; git add .; git commit -qm 2; git push -q origin HEAD:main")
        for f in ("run.sh", "save.sh"):
            shutil.copy(HERE / f, t / f)
        (t / "collect.py").write_text("import sys; print('SECRET NAME'); sys.exit(sys.argv[1] == 'bad')")
        good, bad = sh("./run.sh ok", STORE=str(t / "a")), sh("./run.sh bad", STORE=str(t / "a"))
        assert (good.stdout + good.stderr, bad.stdout + bad.stderr, bad.returncode) == ("started\nfinished\n", "started\nfailed\n", 1), (good, bad)
        s = sh("./save.sh ok", STORE=str(t / "a"))
        assert s.stdout + s.stderr == "saved\n", s
        files = sh("git -C hub ls-tree -r --name-only main").stdout
        assert "data/other" in files and files.count(".log") == 2, files
        s = sh("rm -rf hub; ./save.sh ok", STORE=str(t / "a"))
        assert s.returncode == 1 and s.stdout + s.stderr == "not saved\n", s
# a post scraper that answers with nothing is reported, not taken for a quiet day
old = (collect.requests.post, os.environ.get("APIFY_TOKEN"))
collect.requests.post, os.environ["APIFY_TOKEN"] = (lambda *a, **k: type("R", (), {"ok": True, "json": lambda self: []})()), "x"
try:
    assert collect.safe("posts", collect.tweets) is None and "no posts" in collect.STATUS["posts"]
finally:
    collect.requests.post = old[0]
    os.environ.pop("APIFY_TOKEN") if old[1] is None else None
print("all checks ok")
