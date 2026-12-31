"""Is the US digest due? GitHub starts timers 3-5 hours late, so the US timer fires hourly from early on and this
lets one run through: the US market has closed and no digest has been built since that close.
Prints "due" or "skip: <why>". Standard library only, so the check runs before anything is installed."""
import datetime as dt, os, pathlib, re
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


def verdict(now, digests):
    ny = now.astimezone(NY)
    close = ny.replace(hour=16, minute=10, second=0, microsecond=0)  # 10 minutes for the closing prices to settle
    if ny.weekday() < 5 and ny.replace(hour=9, minute=30, second=0, microsecond=0) <= ny < close:
        return "skip: the US market has not closed"
    if ny < close:
        close -= dt.timedelta(days=1)  # weekends count too: podcasts still come in
    for text in digests:
        m = re.search(r"^Built (\d{4}-\d\d-\d\d \d\d:\d\d) UTC", text, re.M)
        if m and dt.datetime.strptime(m[1], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc) >= close:
            return f"skip: digest already built {m[1]} UTC"
    return "due"


if __name__ == "__main__":
    folder = pathlib.Path(os.environ["STORE"]) / os.environ.get("DATA", "data") / "digest"
    print(verdict(dt.datetime.now(dt.timezone.utc), [f.read_text() for f in sorted(folder.glob("*.md"))[-5:]]))
