"""The size comparison of a risky task is shown once, not in the reason and again after it."""

from __future__ import annotations

import unittest

from devtruth.config import ProjectConfig
from devtruth.work_items import _assess_risk


def item(files: int) -> dict:
    return {"git": {"files": [f"src/{i}.py" for i in range(files)], "files_count": files, "commit_count": 1}}


class RiskRankTests(unittest.TestCase):
    def test_rank_in_a_reason_is_not_repeated_separately(self) -> None:
        risk = _assess_risk(item(9), [1, 2, 3, 4, 9], ProjectConfig())
        self.assertIn("larger than 4 of 5", " ".join(risk["reasons"]))
        self.assertIsNone(risk["rank_text"])

    def test_rank_is_kept_when_no_reason_carries_it(self) -> None:
        risk = _assess_risk(item(2), [1, 2, 3, 4, 9], ProjectConfig())
        self.assertEqual(risk["rank_text"], "larger than 1 of 5 tasks in the overview")


if __name__ == "__main__":
    unittest.main()
