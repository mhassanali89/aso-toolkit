#!/usr/bin/env python3
"""Offline unit tests for keyword_research.py — no network calls.

Run:
    cd scripts && python3 -m unittest test_keyword_research -v
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import keyword_research as kr


class TestScale(unittest.TestCase):
    def test_clamps_low(self):
        self.assertEqual(kr._scale(-5, 0, 50), 1)

    def test_clamps_high(self):
        self.assertEqual(kr._scale(1000, 0, 50), 100)

    def test_degenerate_range_returns_1(self):
        self.assertEqual(kr._scale(10, 5, 5), 1)

    def test_midpoint(self):
        self.assertEqual(kr._scale(25, 0, 50), 50)


class TestValidateMetadata(unittest.TestCase):
    def test_within_limits_no_issues(self):
        result = kr.validate_metadata(title="Voice Memos", subtitle="Quick Recorder", keywords="audio,dictate,transcript")
        self.assertTrue(result["ok"])
        self.assertEqual(result["issues"], [])

    def test_over_limit_flagged(self):
        result = kr.validate_metadata(title="x" * 31)
        self.assertFalse(result["ok"])
        self.assertIn("title is 31/30 — over the limit", result["issues"][0])

    def test_cross_field_duplication_flagged(self):
        result = kr.validate_metadata(title="Voice Notes", subtitle="Notes app", keywords="voice,memo")
        self.assertFalse(result["ok"])
        joined = " ".join(result["issues"])
        self.assertIn("notes", joined)

    def test_short_words_ignored(self):
        # 2-letter words like "to"/"do" shouldn't trigger false-positive
        # duplication warnings.
        result = kr.validate_metadata(title="Zen To Do", subtitle="To Do Better")
        self.assertTrue(result["ok"])


class TestResolveAppId(unittest.TestCase):
    def test_raw_numeric_id(self):
        self.assertEqual(kr.resolve_app_id("324684580"), "324684580")

    def test_app_store_url(self):
        url = "https://apps.apple.com/us/app/spotify/id324684580"
        self.assertEqual(kr.resolve_app_id(url), "324684580")

    def test_garbage_raises(self):
        with self.assertRaises(ValueError):
            kr.resolve_app_id("not-a-url-or-id")


class TestPlatform(unittest.TestCase):
    def test_ios_uses_software_entity(self):
        with patch("keyword_research._request_with_retry") as mock_req:
            mock_req.return_value = {"results": []}
            kr.itunes_search("term", use_cache=False, platform="ios")
            self.assertEqual(mock_req.call_args[0][1]["entity"], "software")

    def test_macos_uses_macsoftware_entity(self):
        with patch("keyword_research._request_with_retry") as mock_req:
            mock_req.return_value = {"results": []}
            kr.itunes_search("term", use_cache=False, platform="macos")
            self.assertEqual(mock_req.call_args[0][1]["entity"], "macSoftware")

    def test_unknown_platform_rejected(self):
        with self.assertRaises(ValueError):
            kr.itunes_search("term", use_cache=False, platform="tvos")

    def test_rank_history_records_platform(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            with patch("keyword_research.itunes_search") as mock_search, \
                 patch("keyword_research.time.sleep"):
                mock_search.return_value = [{"trackId": 42}]
                kr.track_ranks(42, ["term1"], record=True, db_path=str(db_path), platform="macos")
            rows = kr.rank_history_for(42, db_path=str(db_path), platform="macos")
            self.assertEqual(len(rows), 1)
            ios_rows = kr.rank_history_for(42, db_path=str(db_path), platform="ios")
            self.assertEqual(len(ios_rows), 0)


class TestFindAppRank(unittest.TestCase):
    @patch("keyword_research.itunes_search")
    def test_finds_position(self, mock_search):
        mock_search.return_value = [{"trackId": 111}, {"trackId": 222}, {"trackId": 333}]
        rank, out_of = kr.find_app_rank("term", app_id=222, use_cache=False)
        self.assertEqual(rank, 2)
        self.assertEqual(out_of, 3)

    @patch("keyword_research.itunes_search")
    def test_not_found_returns_none(self, mock_search):
        mock_search.return_value = [{"trackId": 111}]
        rank, out_of = kr.find_app_rank("term", app_id=999, use_cache=False)
        self.assertIsNone(rank)
        self.assertEqual(out_of, 1)


class TestShareOfVoice(unittest.TestCase):
    @patch("keyword_research.time.sleep")
    @patch("keyword_research.itunes_search")
    def test_visibility_score_ranks_leader_highest(self, mock_search, mock_sleep):
        # App A always #1, App B always last, across two terms.
        mock_search.return_value = [{"trackId": 1}, {"trackId": 2}, {"trackId": 3}]
        matrix, scores = kr.share_of_voice(
            [("A", 1), ("B", 3)], ["term1", "term2"], max_results=3, use_cache=False
        )
        self.assertGreater(scores["A"], scores["B"])
        self.assertEqual(matrix["A"]["term1"], 1)
        self.assertEqual(matrix["B"]["term1"], 3)

    @patch("keyword_research.time.sleep")
    @patch("keyword_research.itunes_search")
    def test_app_not_present_scores_zero_contribution(self, mock_search, mock_sleep):
        mock_search.return_value = [{"trackId": 1}]
        _, scores = kr.share_of_voice([("Absent", 999)], ["term1"], max_results=3, use_cache=False)
        self.assertEqual(scores["Absent"], 0.0)


class TestRequestEncoding(unittest.TestCase):
    def test_spaces_encoded_as_percent20_not_plus(self):
        # Apple's search endpoint intermittently 404s on +-encoded spaces
        # ("ai+note+taker") while %20 works reliably — regression test for
        # that fix.
        with patch("keyword_research.requests.get") as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {"results": []}
            kr._request_with_retry(kr.ITUNES_SEARCH_URL, {"term": "ai note taker", "country": "us"})
            called_url = mock_get.call_args[0][0]
            self.assertIn("ai%20note%20taker", called_url)
            self.assertNotIn("+", called_url)


class TestCacheAndHistory(unittest.TestCase):
    def test_search_cache_roundtrip_avoids_second_network_call(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            with patch("keyword_research._request_with_retry") as mock_req:
                mock_req.return_value = {"results": [{"trackId": 1, "trackName": "X"}]}
                first = kr.itunes_search("term", use_cache=True, db_path=str(db_path))
                self.assertEqual(mock_req.call_count, 1)
                second = kr.itunes_search("term", use_cache=True, db_path=str(db_path))
                self.assertEqual(mock_req.call_count, 1)  # served from cache
                self.assertEqual(first, second)

    def test_rank_history_records_and_reads_back(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "test.db"
            with patch("keyword_research.itunes_search") as mock_search, \
                 patch("keyword_research.time.sleep"):
                mock_search.return_value = [{"trackId": 42}]
                kr.track_ranks(42, ["term1", "term2"], record=True, db_path=str(db_path))
            rows = kr.rank_history_for(42, db_path=str(db_path))
            self.assertEqual(len(rows), 2)
            terms_seen = {r[0] for r in rows}
            self.assertEqual(terms_seen, {"term1", "term2"})


if __name__ == "__main__":
    unittest.main()
