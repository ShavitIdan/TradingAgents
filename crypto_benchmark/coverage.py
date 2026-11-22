"""Archive recent news/social samples and check their historical date coverage."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .universe import _tls_context

SOURCES = ("yahoo", "reddit", "stocktwits")
_ATOM = {"a": "http://www.w3.org/2005/Atom"}


def _timestamp(value) -> str | None:
    try:
        parsed = (datetime.fromtimestamp(value, UTC) if isinstance(value, (int, float))
                  and not isinstance(value, bool) else datetime.fromisoformat(str(value).replace("Z", "+00:00")))
        return parsed.astimezone(UTC).isoformat() if parsed.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def parse_items(source: str, raw: bytes) -> list[dict]:
    if source == "yahoo":
        from tradingagents.dataflows.vendors.yahoo.news import _extract_article_data

        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError("Yahoo news must be a list")
        items = []
        for row in rows:
            article = _extract_article_data(row)
            published = article["pub_date"]
            items.append({"published_at": _timestamp(published.isoformat()) if published else None,
                          "title": article["title"], "body": article["summary"],
                          "url": article["link"]})
        return items
    if source == "stocktwits":
        rows = json.loads(raw)["messages"]
        if not isinstance(rows, list):
            raise ValueError("StockTwits messages must be a list")
        return [{"published_at": _timestamp(row.get("created_at")), "title": "",
                 "body": row.get("body") or "", "url": None} for row in rows]
    if source != "reddit":
        raise ValueError(f"unknown source: {source}")
    root = ET.fromstring(raw)
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("Reddit response is not an Atom feed")
    items = []
    for entry in root.findall("a:entry", _ATOM):
        link = next((node.get("href") for node in entry.findall("a:link", _ATOM)
                     if node.get("rel", "alternate") == "alternate"), None)
        items.append({"published_at": _timestamp(entry.findtext("a:published", None, _ATOM)),
                      "title": entry.findtext("a:title", "", _ATOM),
                      "body": entry.findtext("a:content", "", _ATOM), "url": link})
    return items


def window_counts(items: list[dict], dates: list[date]) -> list[dict]:
    observed = [datetime.fromisoformat(row["published_at"]) for row in items if row["published_at"]]
    return [{"analysis_date": day.isoformat(),
             "window_start": (day - timedelta(days=7)).isoformat(),
             "window_end_inclusive": day.isoformat(),
             "eligible_count": sum(datetime.combine(day - timedelta(days=7), datetime.min.time(), UTC)
                                   <= timestamp < datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC)
                                   for timestamp in observed),
             "oldest_observed_at": min(observed).isoformat() if observed else None,
             "newest_observed_at": max(observed).isoformat() if observed else None,
             "complete_window_coverage": False, "historical_pit_ready": False}
            for day in dates]


def _fetch_yahoo(ticker: str) -> bytes:
    script = ("import json,sys,yfinance as yf; "
              "print(json.dumps(yf.Ticker(sys.argv[1]).get_news(count=20), allow_nan=False))")
    result = subprocess.run([sys.executable, "-c", script, ticker], check=True,
                            capture_output=True, timeout=15)
    return result.stdout


def _source_url(source: str, ticker: str) -> str:
    base = ticker.removesuffix("-USD")
    if source == "yahoo":
        return f"yfinance.Ticker({ticker}).get_news(count=20)"
    if source == "stocktwits":
        return f"https://api.stocktwits.com/api/2/streams/symbol/{base}.X.json"
    from tradingagents.dataflows.vendors.reddit import subreddits_for

    query = urlencode({"q": base, "restrict_sr": "on", "sort": "new", "t": "week", "limit": 100})
    return f"https://www.reddit.com/r/{'+'.join(subreddits_for(ticker))}/search.rss?{query}"


def _fetch(source: str, ticker: str, url: str) -> bytes:
    if source == "yahoo":
        return _fetch_yahoo(ticker)
    request = Request(url, headers={"User-Agent": "tradingagents/0.2 (+https://github.com/TauricResearch/TradingAgents)"})
    with urlopen(request, context=_tls_context(), timeout=15) as response:
        raw = response.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError("source response exceeds 5 MiB")
    return raw


def capture_coverage(tickers: str, dates: str, output: Path) -> dict:
    names = [name.strip() for name in tickers.split(",")]
    if (not names or any(not re.fullmatch(r"[A-Z0-9]{1,20}-USD", name) for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("tickers must be unique explicit crypto symbols such as BTC-USD,ETH-USD")
    values = dates.split(",")
    days = [date.fromisoformat(value) for value in values]
    if (len(set(days)) != len(days) or any(day.isoformat() != value for day, value in zip(days, values, strict=True))
            or any(day >= datetime.now(UTC).date() for day in days)):
        raise ValueError("dates must be unique completed UTC dates in YYYY-MM-DD format")
    if output.exists():
        raise FileExistsError(f"refusing to overwrite coverage archive: {output}")
    records = []
    for ticker in names:
        for source in SOURCES:
            url = _source_url(source, ticker)
            record = {"ticker": ticker, "source": source, "request": url,
                      "status": "unavailable", "error": None, "items": [],
                      "raw_response_text": None, "raw_sha256": None,
                      "raw_format": "yfinance_returned_json_not_http_body" if source == "yahoo" else "http_body_utf8",
                      "sampling": "recent_quote_feed_only_no_search_fallback" if source == "yahoo" else "recent_feed_sample"}
            try:
                raw = _fetch(source, ticker, url)
                record["raw_sha256"] = hashlib.sha256(raw).hexdigest()
                record["raw_response_text"] = raw.decode("utf-8")
                items = parse_items(source, raw)
                json.dumps(items, allow_nan=False)
                record["items"] = items
                record["status"] = "ok" if record["items"] else "empty"
            except (OSError, ValueError, TypeError, KeyError, AttributeError,
                    ET.ParseError, subprocess.SubprocessError) as exc:
                record["error"] = type(exc).__name__
                record["http_status"] = getattr(exc, "code", None)
            record["fetched_at"] = datetime.now(UTC).isoformat()
            record["item_count"] = len(record["items"])
            record["unknown_publication_count"] = sum(not row["published_at"] for row in record["items"])
            record["windows"] = window_counts(record["items"], days)
            records.append(record)
    available = sum(record["status"] != "unavailable" for record in records)
    result = {"schema_version": 1, "kind": "recent_text_source_preflight",
              "captured_at": datetime.now(UTC).isoformat(), "tickers": names, "dates": values,
              "status": "complete" if available == len(records) else "partial" if available else "unavailable",
              "historical_pit_ready": False, "news_social_gate": "blocked_missing_historical_archives",
              "sources": records,
              "warnings": ["Current retrieval does not establish availability at a historical decision time.",
                           "Eligible publication counts are sample counts, not complete historical coverage.",
                           "The window matches upstream: analysis date minus seven days through that date inclusive.",
                           "Archives are not injected into the model graph. No models or screening APIs were called."]}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
        handle.write("\n")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tickers", required=True)
    parser.add_argument("--dates", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = capture_coverage(args.tickers, args.dates, args.output)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"Coverage capture failed: {exc}\n")
    print(f"Saved {result['status']} source archive to {args.output}")
    print("Historical news/social gate BLOCKED. Current captures are not historical archives.")
    for source in result["sources"]:
        counts = ", ".join(f"{row['analysis_date']}={row['eligible_count']}" for row in source["windows"])
        print(f"{source['ticker']} {source['source']}: {source['status']}; eligible items {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
