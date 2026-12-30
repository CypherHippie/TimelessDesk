"""GB-13: BRAIN Perps active-voter majority. Offline, temp DB."""
import os
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix="gb13_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(TMP, "t.sqlite")

import db  # noqa: E402
import desk  # noqa: E402


def votes(long=0, short=0, abstain=0):
    v = {}
    i = 0
    for _ in range(long):
        v["L%d" % i] = "LONG"; i += 1
    for _ in range(short):
        v["S%d" % i] = "SHORT"; i += 1
    for _ in range(abstain):
        v["A%d" % i] = "ABSTAIN"; i += 1
    return v


class TestTally(unittest.TestCase):
    def t(self, **kw):
        return desk.perps_vote_tally(votes(**kw))

    def test_4_long_1_short_3_abstain_long_passes(self):
        r = self.t(long=4, short=1, abstain=3)
        self.assertEqual(r["side"], "LONG")
        self.assertEqual(r["active"], 5)
        self.assertAlmostEqual(r["p"], 0.8)

    def test_1_long_4_short_3_abstain_short_passes(self):
        r = self.t(long=1, short=4, abstain=3)
        self.assertEqual(r["side"], "SHORT")
        self.assertAlmostEqual(r["p"], 0.8)

    def test_3_long_2_short_3_abstain_long_passes(self):
        r = self.t(long=3, short=2, abstain=3)
        self.assertEqual(r["side"], "LONG")
        self.assertAlmostEqual(r["p"], 0.6)

    def test_2_2_tie_skips(self):
        r = self.t(long=2, short=2, abstain=4)
        self.assertIsNone(r["side"])
        self.assertEqual(r["status"], "TIE")
        self.assertIn("long 2, short 2 of 4 active; 4 abstain", r["reason"])

    def test_2_long_0_short_below_quorum_skips(self):
        r = self.t(long=2, short=0, abstain=6)
        self.assertIsNone(r["side"])
        self.assertEqual(r["status"], "QUORUM")
        self.assertIn("insufficient quorum (long 2, short 0 of 2 active; need >=3", r["reason"])

    def test_1_long_1_short_below_quorum_skips(self):
        self.assertEqual(self.t(long=1, short=1, abstain=6)["status"], "QUORUM")

    def test_all_abstain_skips(self):
        self.assertEqual(self.t(abstain=8)["status"], "QUORUM")

    def test_3_of_3_passes_and_quorum_boundary(self):
        self.assertEqual(self.t(long=3, abstain=5)["side"], "LONG")
        self.assertEqual(self.t(short=3, abstain=5)["side"], "SHORT")

    def test_old_5_of_8_still_passes(self):
        self.assertEqual(self.t(long=5, short=3)["side"], "LONG")

    def test_list_input(self):
        self.assertEqual(desk.perps_vote_tally(["LONG"] * 4 + ["SHORT", "ABSTAIN"])["side"], "LONG")


class TestBrainPerpsIntegration(unittest.TestCase):
    """Drive BRAIN.perps with a stubbed VAULT PASS and check the logged decision."""

    def setUp(self):
        self.path = os.path.join(TMP, "i_%s.sqlite" % self._testMethodName)
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        self.brain = desk.Brain()
        self.brain.conn = self.conn

    def run_perps(self, v):
        flag = {"direction": None}
        # Build votes through the same vote dict by stubbing latest() lookups is complex;
        # instead patch the tally input by calling perps with crafted flag data is not
        # possible for all combinations, so exercise decision logging via tally directly.
        d = {"vault": {"verdict": "PASS", "reasons": []}, "flag": flag}
        orig = desk.perps_vote_tally
        desk.perps_vote_tally = lambda _v: orig(v)
        try:
            self.brain.perps("TAO", d)
        finally:
            desk.perps_vote_tally = orig
        return self.conn.execute("SELECT action, reason FROM decisions ORDER BY id DESC LIMIT 1").fetchone()

    def test_tie_logged_with_active_counts(self):
        row = self.run_perps(votes(long=2, short=2, abstain=4))
        self.assertEqual(row["action"], "SKIP")
        self.assertIn("no majority, tie (long 2, short 2 of 4 active; 4 abstain)", row["reason"])
        self.assertNotIn("of 8", row["reason"])

    def test_quorum_logged(self):
        row = self.run_perps(votes(long=2, short=0, abstain=6))
        self.assertEqual(row["action"], "SKIP")
        self.assertIn("insufficient quorum", row["reason"])

    def test_4v1_not_skipped_for_majority(self):
        row = self.run_perps(votes(long=4, short=1, abstain=3))
        if row is not None:
            self.assertNotIn("no majority", row["reason"])
            self.assertNotIn("insufficient quorum", row["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
