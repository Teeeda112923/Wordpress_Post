"""緊急脆弱性の見張り（urgent_vuln_watch.py）の判定ルールの回帰テスト。

2026-12-21 運営者の決定:
  CVSS 9.5以上は無条件、9.0以上はKEV掲載かRedditで話題なら緊急。
  CVSSはCNA優先、なければNVD。v3.xがなければv4.0。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from urgent_vuln_watch import CISA_ADP_SOURCE, decide, load_vendors, pick_cvss, popular_match  # noqa: E402

VENDORS = load_vendors(Path(__file__).resolve().parents[1] / "data" / "urgent_vendors.txt")


def metric(source: str, score: float, version: str = "3.1") -> dict:
    return {"source": source, "cvssData": {"version": version, "baseScore": score}}


class DecideTest(unittest.TestCase):
    def test_95_is_unconditional(self) -> None:
        self.assertEqual(decide(9.8, False, 0), "CVSS9.5以上")
        self.assertEqual(decide(9.5, False, 0), "CVSS9.5以上")

    def test_9x_needs_kev_or_reddit(self) -> None:
        self.assertEqual(decide(9.1, False, 0), "")
        self.assertIn("KEV掲載", decide(9.1, True, 0))
        self.assertIn("Reddit話題", decide(9.0, False, 1))

    def test_below_9_never(self) -> None:
        self.assertEqual(decide(8.9, True, 10), "")
        self.assertEqual(decide(None, True, 10), "")

    def test_reddit_threshold(self) -> None:
        self.assertEqual(decide(9.2, False, 1, reddit_min=2), "")
        self.assertIn("Reddit話題", decide(9.2, False, 2, reddit_min=2))


class PickCvssTest(unittest.TestCase):
    def test_cna_preferred_over_nvd(self) -> None:
        metrics = {"cvssMetricV31": [metric("nvd@nist.gov", 9.8), metric("psirt@vendor.com", 9.1)]}
        score, version, source = pick_cvss(metrics)
        self.assertEqual(score, 9.1)
        self.assertTrue(source.startswith("CNA"))

    def test_v4_used_when_no_v3(self) -> None:
        metrics = {"cvssMetricV40": [metric("psirt@vendor.com", 9.3, "4.0")]}
        self.assertEqual(pick_cvss(metrics)[:2], (9.3, "4.0"))

    def test_cna_v4_beats_nvd_v3(self) -> None:
        metrics = {
            "cvssMetricV31": [metric("nvd@nist.gov", 9.8)],
            "cvssMetricV40": [metric("psirt@vendor.com", 8.7, "4.0")],
        }
        self.assertEqual(pick_cvss(metrics)[0], 8.7)

    def test_adp_is_last_resort(self) -> None:
        metrics = {"cvssMetricV31": [metric(CISA_ADP_SOURCE, 9.6)]}
        self.assertEqual(pick_cvss(metrics)[2], "CISA-ADP")

    def test_no_metrics(self) -> None:
        self.assertEqual(pick_cvss({})[0], None)


class PopularTest(unittest.TestCase):
    def test_cpe_vendor(self) -> None:
        self.assertEqual(popular_match(["fortinet:fortios"], "", VENDORS), "fortinet")

    def test_obscure_project_skipped(self) -> None:
        summary = ("A vulnerability was found in SourceCodester Online Store 1.0. "
                   "Affected is an unknown function of the file /admin/login.php. "
                   "The exploit has been disclosed to the public on GitHub.")
        self.assertEqual(popular_match([], summary, VENDORS), "")

    def test_description_fallback(self) -> None:
        self.assertTrue(popular_match([], "Cisco IOS XE Software allows RCE", VENDORS))


if __name__ == "__main__":
    unittest.main()
