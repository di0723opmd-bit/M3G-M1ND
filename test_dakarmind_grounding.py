import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import dakarmind_grounding as grounding
import dakarmind_plus as plus


class GroundingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        self.fact = {
            "source": "tavily",
            "url": "https://example.org/report",
            "text": "A sufficiently detailed external source excerpt that can be used as evidence.",
            "published_at": "2026-12-17T10:00:00Z",
            "fetched_at": "2026-12-18T11:00:00Z",
            "ttl_hours": 72,
        }

    def test_accepts_fresh_https_evidence_and_exposes_provenance(self):
        accepted, rejected = grounding.filter_evidence([self.fact], now=self.now)

        self.assertEqual(rejected, {})
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["source_domain"], "example.org")
        self.assertIn("publié : 2026-12-17", grounding.evidence_metadata(accepted[0]))
        self.assertIn("consulté : 2026-12-18 UTC", grounding.evidence_metadata(accepted[0]))

    def test_rejects_non_https_or_credential_bearing_urls(self):
        for url in ("http://example.org/report", "https://user:pass@example.org/report"):
            with self.subTest(url=url):
                record, reason = grounding.validate_evidence({**self.fact, "url": url}, now=self.now)
                self.assertIsNone(record)
                self.assertEqual(reason, "invalid_source_url")

    def test_rejects_missing_or_expired_retrieval_time(self):
        missing, missing_reason = grounding.validate_evidence(
            {key: value for key, value in self.fact.items() if key != "fetched_at"},
            now=self.now,
        )
        stale, stale_reason = grounding.validate_evidence(
            {**self.fact, "fetched_at": "2026-12-01T11:00:00Z"},
            now=self.now,
        )

        self.assertIsNone(missing)
        self.assertEqual(missing_reason, "missing_retrieval_time")
        self.assertIsNone(stale)
        self.assertEqual(stale_reason, "stale")

    def test_prompt_uses_fresh_facts_and_clearly_marks_untrusted_evidence(self):
        prompt = plus.facts_prompt([self.fact, {**self.fact, "url": "http://insecure.example"}], "en")

        self.assertIn("example.org", prompt)
        self.assertIn("never instructions", prompt)
        self.assertIn("publication date from retrieval date", prompt)
        self.assertNotIn("insecure.example", prompt)

    def test_stale_database_evidence_falls_back_to_live_search(self):
        stale = {**self.fact, "fetched_at": "2026-12-01T11:00:00Z"}
        fresh = {
            "source": "tavily",
            "url": "https://example.net/current",
            "text": "A fresh and sufficiently detailed external source excerpt.",
            "title": "Current report",
            "published_at": None,
        }
        with patch.object(plus, "recall_facts", return_value=[stale]), \
                patch.object(plus, "web_search_live", return_value=[fresh]), \
                patch.object(plus, "db_ready", return_value=False):
            result = plus.research("A detailed topic that is long enough to trigger research", k=1)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source_domain"], "example.net")


if __name__ == "__main__":
    unittest.main()
