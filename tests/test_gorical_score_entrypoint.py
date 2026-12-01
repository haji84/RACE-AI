import unittest

from scripts.keirin_gorical_score import _has_official_revision


class GoricalScoreEntrypointTests(unittest.TestCase):
    def test_hold_for_latest_official_revision_is_retained_even_when_score_is_empty(self):
        self.assertTrue(_has_official_revision(dict(verified_originals=1, result_revisions_in_index=2, scored=0)))
        self.assertTrue(_has_official_revision(dict(verified_originals=1, result_revisions_in_index=1, scored=1)))
        self.assertFalse(_has_official_revision(dict(verified_originals=1, result_revisions_in_index=0, scored=0)))
        self.assertFalse(_has_official_revision(dict(verified_originals=0, result_revisions_in_index=0, scored=0)))
