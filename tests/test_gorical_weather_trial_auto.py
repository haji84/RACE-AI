"""Exercise the bounded official-result handoff and earliest weather origin."""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import ANY, Mock, patch

from race_ai.gorical import weather_trial_auto as auto
from race_ai.keirin_github_evidence_client import GitHubEvidenceError
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-12-03'
RACE = '202612032806'
RACE2 = '202612032807'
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


def pair(run, minute, *, original=ORIGINAL, race=RACE):
    return (
        {'day_jst': DAY, 'race_id': race, 'cutoff_at': original['cutoff_at'],
         'source_record_sha256': digest(original)},
        {'run_id': run, 'readback_completed_at': f'2026-12-03T10:{minute}:00+09:00',
         'race_id': race, 'trial_sha256': '3' * 64},
    )


class AutomaticWeatherTrialTests(TestCase):
    def setUp(self):
        self.retained = self.enterContext(patch.object(auto, 'find_retained_score', return_value=None))
        self.retained_trials = self.enterContext(patch.object(auto, 'read_day_trials', return_value={}))
        self.retained_scores = self.enterContext(patch.object(auto, 'read_score', return_value=None))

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

    def test_retained_exact_case_skips_scoring_and_sealing(self):
        expected = [dict(race_id=RACE, trial_sha256='3' * 64, result_revision_sha256=RESULT)]
        receipt = dict(run_id='90', artifact_id=123, artifact_zip_sha256='8' * 64, scope_sha256=digest(expected))
        self.retained.return_value = receipt
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=('65',)),
              patch.object(auto, '_attest_trial', return_value=pair('65', '14')),
              patch.object(auto, 'score_trial') as score,
              patch.object(auto, '_save_score') as save):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT)
            self.assertEqual(list(Path(output).iterdir()), [])
        self.retained.assert_called_once_with(repo, ANY, expected, HEAD)
        score.assert_not_called()
        save.assert_not_called()
        self.assertEqual(report['state'], 'REUSED_PUBLISHED_WEATHER_SCOPE')
        self.assertEqual(report['coverage']['reused_races'], 1)
        self.assertEqual(report['coverage']['scored_races'], 0)
        self.assertEqual(report['retained_score'], receipt)

    def test_retained_trial_can_be_scored_without_actions_artifacts(self):
        trial_pin = 'f' * 40
        self.retained_trials.return_value = {'65': pair('65', '14')}
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=()),
              patch.object(auto, '_attest_trial') as live,
              patch.object(auto, 'score_trial', return_value={'state': 'SCORED', 'result_revision_sha256': RESULT}) as score,
              patch.object(auto, '_save_score', return_value={'state': 'SCORED'})):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT, trial_index=trial_pin)
        live.assert_not_called()
        self.retained_trials.assert_called_once_with(repo, trial_pin, DAY, HEAD, b'fixture')
        score.assert_called_once_with(repo, pair('65', '14')[0], PIN, b'fixture', at=AT)
        self.assertEqual(report['state'], 'SCORED')
        self.assertEqual(report['races'][0]['origin']['run_id'], '65')

    def test_archived_score_reuses_exact_scope_before_contacting_the_artifacts_api(self):
        trial_pin = 'f' * 40
        expected = [dict(race_id=RACE, trial_sha256='3' * 64, result_revision_sha256=RESULT)]
        receipt = dict(run_id='90', artifact_id=123, artifact_zip_sha256='8' * 64, scope_sha256=digest(expected),
                       source='encrypted_git', score_archive_commit=trial_pin)
        self.retained_scores.return_value = receipt
        self.retained_trials.return_value = {'65': pair('65', '14')}
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=()),
              patch.object(auto, 'score_trial') as score):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT, trial_index=trial_pin)
        self.retained_scores.assert_called_once_with(repo, trial_pin, HEAD, expected, b'fixture')
        self.retained.assert_not_called()
        score.assert_not_called()
        self.assertEqual(report['retained_score'], receipt)

    def test_unavailable_retained_receipt_holds_before_scoring(self):
        self.retained.side_effect = GitHubEvidenceError('GITHUB_EVIDENCE_UNAVAILABLE')
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=('65',)),
              patch.object(auto, '_attest_trial', return_value=pair('65', '14')),
              patch.object(auto, 'score_trial') as score,
              patch.object(auto, '_save_score') as save):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT)
        score.assert_not_called()
        save.assert_not_called()
        self.assertEqual(report['state'], 'HELD_WEATHER_SCORE_SCOPE_UNAVAILABLE')
        self.assertEqual(report['coverage']['scored_races'], 0)

    def test_retained_subset_skips_republishing_when_second_result_cannot_be_scored(self):
        data = index()
        data['originals'][RACE2] = dict(ORIGINAL, cutoff_at='2026-12-03T10:52:00+09:00')
        data['results'][RACE2] = [{'evidence_sha256': CORRECTED, 'observed_at': '2026-12-03T10:54:00+09:00'}]
        candidates = [pair('65', '14'), pair('72', '11', original=data['originals'][RACE2], race=RACE2)]
        subset = [dict(race_id=RACE, trial_sha256='3' * 64, result_revision_sha256=RESULT)]
        receipt = dict(run_id='90', artifact_id=123, artifact_zip_sha256='8' * 64, scope_sha256=digest(subset))
        self.retained.side_effect = [None, receipt]
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=data, head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=('65', '72')),
              patch.object(auto, '_attest_trial', side_effect=candidates),
              patch.object(auto, 'score_trial', side_effect=[
                  {'state': 'SCORED', 'result_revision_sha256': RESULT}, {'state': 'NOT_SCORED'}]),
              patch.object(auto, '_save_score',
                           return_value={'state': 'SCORED', 'result_revision_sha256': RESULT}) as save):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=AT)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=AT)
        full, partial = (call.args[2] for call in self.retained.call_args_list)
        self.assertEqual([row['race_id'] for row in full], [RACE, RACE2])
        self.assertEqual(partial, subset)
        self.assertEqual(report['state'], 'REUSED_PUBLISHED_WEATHER_SCOPE')
        self.assertEqual(report['coverage']['reused_races'], 1)
        self.assertEqual(report['coverage']['scored_races'], 0)
        self.assertEqual(report['coverage']['official_pair_held'], 1)
        self.assertEqual(report['races'], [])
        save.assert_not_called()

    def test_new_official_revision_is_a_different_retained_scope(self):
        now = datetime.fromisoformat('2026-12-03T11:01:00+09:00')
        with (TemporaryDirectory() as output,
              patch.object(auto.records, 'RecordStore', return_value=SimpleNamespace(index=index(), head=PIN)),
              patch.object(auto, 'find_candidate_runs', return_value=('65',)),
              patch.object(auto, '_attest_trial', return_value=pair('65', '14')),
              patch.object(auto, 'score_trial', return_value={'state': 'SCORED', 'result_revision_sha256': CORRECTED}),
              patch.object(auto, '_save_score', return_value={'state': 'SCORED', 'result_revision_sha256': CORRECTED})):
            repo = Path('.')
            plan = auto.result_plan(repo, (DAY,), PIN, at=now)
            report = auto.score_plan(repo, plan, HEAD, b'fixture', Path(output), now=now)
        self.retained.assert_called_once_with(
            repo, ANY, [dict(race_id=RACE, trial_sha256='3' * 64, result_revision_sha256=CORRECTED)], HEAD)
        self.assertEqual(report['state'], 'SCORED')
        self.assertEqual(report['coverage']['scored_races'], 1)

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
