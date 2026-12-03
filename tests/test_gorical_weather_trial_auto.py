"""Exercise the bounded official-result handoff and earliest weather origin."""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical import weather_trial_auto as auto
from race_ai.keirin_github_evidence_client import GitHubEvidenceError
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-12-03'
RACE = '202612032806'
OTHER = '202612038606'
PIN = 'a' * 40
HEAD = 'b' * 40
RESULT = 'c' * 64
CORRECTED = 'd' * 64
AT = datetime.fromisoformat('2026-12-03T10:55:00+09:00')
ORIGINAL = {'cutoff_at': '2026-12-03T10:31:00+09:00', 'evidence_sha256': 'f' * 64}


def index():
    return dict(originals={RACE: ORIGINAL, OTHER: ORIGINAL}, results={
        RACE: [{'evidence_sha256': RESULT, 'observed_at': '2026-12-03T10:44:00+09:00'},
               {'evidence_sha256': CORRECTED, 'observed_at': '2026-12-03T11:00:00+09:00'}],
        OTHER: [{'evidence_sha256': 'e' * 64, 'observed_at': '2026-12-03T10:44:00+09:00'}],
    })


def pair(run, minute, *, original=ORIGINAL):
    return (
        {'day_jst': DAY, 'race_id': RACE, 'cutoff_at': ORIGINAL['cutoff_at'],
         'source_record_sha256': digest(original)},
        {'run_id': run, 'readback_completed_at': f'2026-12-03T10:{minute}:00+09:00',
         'race_id': RACE, 'trial_sha256': '3' * 64},
    )


class AutomaticWeatherTrialTests(TestCase):
    def test_plan_binds_matching_venue_and_latest_available_revision(self):
        with patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)) as store:
            handoff = auto.result_plan(Path('.'), [DAY, '2026-12-02'], PIN, at=AT)
        store.assert_called_once()
        self.assertEqual(handoff['days'], [{'day': DAY, 'results': {RACE: RESULT}}])
        self.assertEqual(handoff['archive_commit'], PIN)

    def test_only_earliest_bound_independent_trial_counts_after_same_official_result(self):
        candidates = dict(
            [('65', pair('65', '14')), ('72', pair('72', '11')),
             ('80', pair('80', '08', original=dict(ORIGINAL, evidence_sha256='1' * 64)))],
        )
        def attest(_repo, run, _head, _key, **_options):
            return candidates[run]

        scored = Mock(return_value={'state': 'SCORED', 'result_revision_sha256': RESULT})
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=('65', '80', '72')),
              patch.object(auto, '_attest_trial', side_effect=attest),
              patch.object(auto, 'score_trial', scored),
              patch.object(auto, '_save_score', return_value={'state': 'SCORED', 'encrypted_score_sha256': '7' * 64,
                                                            'result_revision_sha256': RESULT})):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT)
        self.assertEqual(report['coverage']['scored_races'], 1)
        self.assertEqual(report['coverage']['later_paired_origins_skipped'], 1)
        self.assertEqual(report['races'][0]['origin']['run_id'], '72')
        scored.assert_called_once()
        self.assertEqual(scored.call_args.args[2], PIN)

    def test_changed_plan_or_result_version_cannot_publish_a_score(self):
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=('65',)),
              patch.object(auto, '_attest_trial', return_value=pair('65', '14')),
              patch.object(auto, 'score_trial', return_value={'state': 'SCORED', 'result_revision_sha256': CORRECTED}),
              patch.object(auto, '_save_score') as save):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT)
            self.assertEqual(report['coverage']['scored_races'], 0)
            invalid = dict(plan, days=[{'day': DAY, 'results': {RACE: CORRECTED}}])
            with self.assertRaises(ValueError):
                auto.score_plan(repo, invalid, HEAD, b'fixture', Path(output), now=AT)
        save.assert_not_called()

    def test_unavailable_possible_earlier_origin_holds_before_counting_a_later_pair(self):
        ignored = pair('72', '14')
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=('65', '72')),
              patch.object(auto, '_attest_trial',
                           side_effect=[GitHubEvidenceError('GITHUB_EVIDENCE_HTTP_404'), ignored]),
              patch.object(auto, 'score_trial') as score):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT)
        score.assert_not_called()
        self.assertEqual(report['coverage']['origin_availability_held'], 1)
        self.assertEqual(report['coverage']['scored_races'], 0)
