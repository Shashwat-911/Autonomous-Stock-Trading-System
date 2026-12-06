"""Fetch the Render execution owner's public session log for archival."""
import argparse
from datetime import date
from html.parser import HTMLParser
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
RENDER_URL = "https://autonomous-stock-trader.onrender.com"


class SessionLogParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self._depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "div" and dict(attrs).get("class") == "log-content":
            self._depth += 1

    def handle_endtag(self, tag):
        if tag == "div" and self._depth:
            self._depth -= 1

    def handle_data(self, data):
        if self._depth:
            self.parts.append(data)


def _write_log(day: str, content: str) -> Path:
    name = "session_" + day.replace("-", "_") + ".txt"
    path = ROOT / "outputs" / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.strip() + "\n", encoding="utf-8")
    return path


def fetch_private_session_log(day: str, fetcher=None) -> Path:
    """Recover a session log backed up in the verified private evidence store."""
    date.fromisoformat(day)
    name = "session_" + day.replace("-", "_") + ".txt"
    if fetcher is None:
        from analytics.private_evidence import fetch_private_text as fetcher
    content = fetcher("logs/" + name).strip()
    if "LIVE PAPER TRADING" not in content:
        raise ValueError("Private evidence log is not a completed trading-session log")
    return _write_log(day, content)


def fetch_session_log(day: str, opener=urllib.request.urlopen, sleep=time.sleep, attempts: int = 6) -> Path:
    date.fromisoformat(day)
    name = "session_" + day.replace("-", "_") + ".txt"
    url = f"{RENDER_URL}/logs/{name}"
    errors = []
    for attempt in range(attempts):
        try:
            with opener(urllib.request.Request(url, headers={"User-Agent": "session-archive"}), timeout=60) as response:
                page = response.read().decode("utf-8", errors="replace")
            parser = SessionLogParser()
            parser.feed(page)
            content = "".join(parser.parts).strip()
            if name not in page or "LIVE PAPER TRADING" not in content:
                raise ValueError("Render log is missing or is not a completed trading-session log")
            return _write_log(day, content)
        except (OSError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            errors.append(type(exc).__name__)
            if attempt + 1 < attempts:
                sleep(min(60, 10 * (attempt + 1)))
    raise RuntimeError("Unable to archive Render session log after retries: " + ",".join(errors))


def archive_session_log(day: str, allow_missing: bool = False, opener=urllib.request.urlopen,
                        sleep=time.sleep, private_fetcher=None) -> Path | None:
    try:
        return fetch_session_log(day, opener=opener, sleep=sleep)
    except RuntimeError as render_exc:
        if os.getenv("GIT_TOKEN", "").strip():
            try:
                return fetch_private_session_log(day, fetcher=private_fetcher)
            except Exception as private_exc:
                if not allow_missing:
                    raise RuntimeError(f"{render_exc}; private fallback failed: {type(private_exc).__name__}") from None
        if allow_missing:
            print(f"[WARN] Session log unavailable for {day} ({render_exc}); continuing report without log archive.")
            return None
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="Trading date in YYYY-MM-DD, New York time")
    parser.add_argument("--allow-missing", action="store_true",
                        help="Warn and continue if Render slept before log archival")
    args = parser.parse_args()
    path = archive_session_log(args.date, allow_missing=args.allow_missing)
    if path is not None:
        print("Archived Render session log:", path.name)


if __name__ == "__main__":
    main()
