import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from crypto_benchmark.coverage import capture_coverage, parse_items, window_counts

RSS = b'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>Bitcoin discussion</title><published>2026-11-08T01:00:00Z</published>
<content>Body</content><link href="https://reddit.com/post" rel="alternate"/>
</entry><entry><title>Unknown date</title></entry></feed>'''
STOCKTWITS = json.dumps({"messages": [
    {"created_at": "2026-11-08T12:00:00Z", "body": "BTC discussion"},
    {"created_at": "2026-11-09T00:00:00Z", "body": "Future"},
]}).encode()
YAHOO = json.dumps([{"content": {"title": "BTC headline", "summary": "Evidence",
                                "pubDate": "2026-11-08T22:00:00Z",
                                "canonicalUrl": {"url": "https://example.com/article"}}}]).encode()


class CoverageTests(unittest.TestCase):
    def test_parsers_preserve_text_dates_and_urls(self):
        reddit = parse_items("reddit", RSS)
        self.assertEqual(reddit[0], {"title": "Bitcoin discussion", "body": "Body",
                                     "published_at": "2026-11-08T01:00:00+00:00",
                                     "url": "https://reddit.com/post"})
        self.assertIsNone(reddit[1]["published_at"])
        self.assertEqual(parse_items("yahoo", YAHOO)[0], {
            "title": "BTC headline", "body": "Evidence", "url": "https://example.com/article",
            "published_at": "2026-11-08T22:00:00+00:00",
        })
        self.assertEqual(parse_items("stocktwits", STOCKTWITS)[0]["body"], "BTC discussion")

    def test_windows_exclude_future_and_unknown_publications(self):
        items = parse_items("stocktwits", STOCKTWITS) + parse_items("reddit", RSS)
        result = window_counts(items, [date(2026, 11, 1), date(2026, 11, 8)])
        self.assertEqual([row["eligible_count"] for row in result], [0, 2])
        self.assertEqual(result[1]["window_start"], "2026-11-01")
        self.assertFalse(result[1]["historical_pit_ready"])

    def test_capture_fetches_once_and_archives_exact_evidence(self):
        feeds = {"yahoo": YAHOO, "reddit": RSS, "stocktwits": STOCKTWITS}
        calls = []

        def fetch(source, ticker, url):
            calls.append((source, ticker))
            return feeds[source]

        with tempfile.TemporaryDirectory() as temp, patch("crypto_benchmark.coverage._fetch", fetch):
            output = Path(temp) / "coverage.json"
            capture_coverage("BTC-USD", "2026-11-01,2026-11-08", output)
            result = json.loads(output.read_text())
            self.assertEqual(calls, [("yahoo", "BTC-USD"), ("reddit", "BTC-USD"), ("stocktwits", "BTC-USD")])
            self.assertEqual(result["status"], "complete")
            self.assertFalse(result["historical_pit_ready"])
            self.assertEqual(result["news_social_gate"], "blocked_missing_historical_archives")
            for source in result["sources"]:
                raw = source["raw_response_text"].encode()
                self.assertEqual(raw, feeds[source["source"]])
                self.assertEqual(source["raw_sha256"], hashlib.sha256(raw).hexdigest())
            with self.assertRaises(FileExistsError):
                capture_coverage("BTC-USD", "2026-11-08", output)

    def test_unavailable_is_not_empty_or_neutral(self):
        def fetch(source, ticker, url):
            if source == "yahoo":
                return b"[]"
            if source == "reddit":
                return b"<html>Not RSS</html>"
            raise TimeoutError("private diagnostic must not be exposed")

        with tempfile.TemporaryDirectory() as temp, patch("crypto_benchmark.coverage._fetch", fetch):
            output = Path(temp) / "coverage.json"
            result = capture_coverage("BTC-USD", "2026-11-08", output)
            self.assertEqual([r["status"] for r in result["sources"]], ["empty", "unavailable", "unavailable"])
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["sources"][2]["error"], "TimeoutError")
            self.assertEqual(result["sources"][1]["raw_response_text"], "<html>Not RSS</html>")
            self.assertNotIn("private diagnostic", output.read_text())

    def test_validation_precedes_network_and_output(self):
        with tempfile.TemporaryDirectory() as temp, patch("crypto_benchmark.coverage._fetch") as fetch:
            output = Path(temp) / "coverage.json"
            for tickers, days in [("BTC-USD,BTC-USD", "2026-11-08"), ("../BTC", "2026-11-08"),
                                 ("BTC-USD", "20261108"), ("BTC-USD", "2099-01-01"),
                                 ("BTC-USD", "2026-11-08,2026-11-08")]:
                with self.subTest(tickers=tickers, days=days), self.assertRaises(ValueError):
                    capture_coverage(tickers, days, output)
            fetch.assert_not_called()
            self.assertFalse(output.exists())

    def test_cli_rejects_bad_dates(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "coverage.json"
            result = subprocess.run([sys.executable, "-m", "crypto_benchmark.coverage",
                                     "--tickers", "BTC-USD", "--dates", "invalid", "--output", str(output)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("Coverage capture failed", result.stderr)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
