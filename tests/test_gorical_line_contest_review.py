from contextlib import redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai import keirin_official_run_history as codec
from race_ai.gorical import line_contest_study as study, line_hold_outcomes, score_privacy
from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical_line_contest_review as review
from scripts import keirin_gorical_line_hold_prospective_outcomes as producer, keirin_gorical_line_hold_reconcile as recovery
from scripts.keirin_gorical import _seal_metrics_report
from scripts.keirin_gorical_line_hold_result_plan import RetainedResultRevision
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
from tests import test_gorical_freeze as freeze_fixture


DAY = study.REGISTRATION['first_day']
BEFORE = datetime(2027, 2, 7, 14, 59, 59, tzinfo=timezone.utc)
CLOSED = datetime(2027, 2, 7, 15, tzinfo=timezone.utc)
ARCHIVE, RESULTS = 'a' * 40, 'b' * 40
REVISION = 'e' * 64
MODEL = 'gorical-fixture'
RACE = DAY.replace('-', '') + '2101'


class LineContestReviewTests(TestCase):
    @classmethod
    def setUpClass(cls):
        freeze_fixture.GoricalFreezeTests.setUpClass()
        cls.owner = freeze_fixture.GoricalFreezeTests

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        key = self.repo / OWNER_PUBLIC_KEY
        key.parent.mkdir(parents=True)
        key.write_bytes(self.owner.public)
        owner_pin = patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.owner.pin)
        owner_pin.start()
        self.addCleanup(owner_pin.stop)
        self.index, self.blobs, self.current, self.retained = {}, {}, {}, {}
        for target, name, replacement in (
            (recovery, '_index_at', self._index), (recovery, '_ancestor', Mock()),
            (review, 'reconciliation_candidates', self._current), (review.keeper, '_read_at', self._retained),
            (line_hold_outcomes, '_checked_prospective', self._checked_forecasts),
        ):
            mocked = patch.object(target, name, replacement)
            mocked.start()
            self.addCleanup(mocked.stop)
        for name, replacement in (('read_blob_bytes', self._blob), ('prefetch_pinned_blobs', Mock()), ('_cmd', Mock(return_value=(0, '')))):
            mocked = patch.object(review.archive, name, replacement)
            mocked.start()
            self.addCleanup(mocked.stop)

    def _current(self, _repo, _archive, _results, day, *, now):
        self.assertEqual(now, CLOSED)
        return self.current if day == DAY else {}

    def _index(self, _repo, _archive, day):
        return dict(origins=self.index if day == DAY else {})

    def _blob(self, _repo, pin, path, **_):
        self.assertEqual(pin, ARCHIVE)
        return self.blobs.get(path)

    def _retained(self, _repo, pin, origin):
        self.assertEqual(pin, ARCHIVE)
        return self.retained.get(origin)

    def _checked_forecasts(self, _repo, retained, day, pin, origin, private, now):
        self.assertEqual((pin, day, private, now), (ARCHIVE, DAY, self.owner.private, CLOSED))
        self.assertEqual(retained['binding']['origin_run_id'], origin)
        return retained['binding'], [], retained['contenders'], study.STUDY_SHA256

    def _store(self, origin='101', *, race=RACE, state='matched', comparison=True, model=MODEL,
               current_revision=REVISION, wrong_metadata=False, exclusion=None):
        args = SimpleNamespace(repo=self.repo, day=DAY, sealed_metrics=self.repo / f'{origin}.sealed.json')
        report = dict(dict.fromkeys(producer._PUBLIC_FIELDS),
                      schema=line_hold_outcomes.PROSPECTIVE_SCORE_SCHEMA, scope=line_hold_outcomes.PROSPECTIVE_SCOPE,
                      day_jst=DAY, origin_run_id=origin, result_commit=RESULTS, origin_code_sha='c' * 40, archive_commit=ARCHIVE,
                      cohort_forecasts=1, scored_races=int(state == 'matched'), provider_source_requests=0,
                      state_writes=0)
        row = dict(race_id=race, state=state)
        if exclusion:
            row['exclusion'] = exclusion
        outer_row = dict(row)
        if state == 'matched':
            row['scores'] = dict(trifecta=dict(hit1=0, hit4=1, brier=.7, log_loss=1.5, confidence=.3))
            outer_row['scores'] = row['scores']
            row['challenger_scores'] = dict(trifecta=dict(hit1=1, hit4=1, brier=.5, log_loss=.9, confidence=.5))
        details = dict(report, cases=[outer_row], scores={})
        if wrong_metadata:
            details['origin_code_sha'] = 'd' * 40
        if comparison:
            forecast = dict(model_version=model, config={'trials': 1000})
            details['contest_comparison'] = dict(contest_study_sha256=study.STUDY_SHA256, cohort_forecasts=1,
                                                  scored_races=int(state == 'matched'), cases=[row],
                                                  model_version=model, configuration_sha256=digest(forecast['config']))
            self.retained[origin] = dict(day_jst=DAY, proof={'contest_study_sha256': study.STUDY_SHA256},
                                         binding={key: report[key] for key in ('archive_commit', 'origin_run_id', 'origin_code_sha')},
                                         contenders={race: forecast})
        safe = _seal_metrics_report(args, report, details, score_privacy.OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE)
        summary, sealed = recovery._json(safe), args.sealed_metrics.read_bytes()
        args.sealed_metrics.unlink()
        summary_path, sealed_path = recovery._paths(DAY, origin, RESULTS)
        self.blobs.update({summary_path: summary, sealed_path: sealed})
        self.index[origin] = dict(result_commit=RESULTS, state_sha256=REVISION,
                                  report_sha256=sha256(summary).hexdigest(), metrics_cipher_sha256=sha256(sealed).hexdigest())
        self.current[origin] = RetainedResultRevision(current_revision, state == 'matched', True)

    def _review(self):
        return review.review_closed_study(self.repo, ARCHIVE, RESULTS, self.owner.private, now=CLOSED)

    def test_review_waits_for_exact_jst_close_without_reading_archive(self):
        self.assertEqual(review.review_opens_at(), CLOSED)
        with patch.object(review.archive, 'read_blob_bytes', side_effect=AssertionError):
            public, private = review.review_closed_study(self.repo, None, None, None, now=BEFORE)
        self.assertIsNone(private)
        self.assertEqual(public['state'], 'HOLD_STUDY_OPEN')

    def test_only_matched_current_witnessed_pairs_are_counted_and_metrics_are_private(self):
        self._store()
        self._store('102', race=RACE[:-1] + '2', comparison=False)
        self._store('103', race=RACE[:-1] + '3', state='missing')
        public, private = self._review()
        self.assertEqual((public['state'], public['paired_races'], public['paired_days']),
                         ('HOLD_INSUFFICIENT_PAIRED_RESULTS', 1, 1))
        self.assertEqual(public['coverage']['held_result_races'], 1)
        shown = json.dumps(public)
        for hidden in (RACE, MODEL, 'baseline', 'confidence', 'hit1_ci95'):
            self.assertNotIn(hidden, shown)
        group, = private['cohorts']
        self.assertEqual((group['baseline']['hit1'], group['challenger']['hit1']), (0, 1))
        self.assertEqual(group['origin_code_shas'], ['c' * 40])

    def test_duplicate_race_or_invalid_inner_binding_is_never_discounted(self):
        self._store()
        self._store('102')
        with self.assertRaisesRegex(ValueError, 'DUPLICATE_RACE'):
            self._review()
        self.index.pop('102')
        self.current.pop('102')
        self._store('103', race=RACE[:-1] + '3', wrong_metadata=True)
        with self.assertRaisesRegex(ValueError, 'PRIVATE_BINDING'):
            self._review()

    def test_changed_semantic_result_is_held_without_using_old_scores(self):
        self._store(current_revision='f' * 64)
        public, private = self._review()
        self.assertEqual((public['state'], public['paired_races']), ('HOLD_OUTCOME_RECONCILIATION', 0))
        self.assertEqual(public['coverage']['stale_study_origins'], 1)
        self.assertEqual(private['cohorts'], [])

    def test_current_cipher_cannot_skip_the_independent_contest_certificate(self):
        self._store()
        retained = self.retained['101']
        retained['proof'].clear()
        with self.assertRaisesRegex(ValueError, 'MISSING_STUDY_WITNESS'):
            self._review()
        retained['proof']['contest_study_sha256'] = study.STUDY_SHA256
        other = RACE[:-1] + '2'
        retained['contenders'][other] = retained['contenders'].pop(RACE)
        with self.assertRaisesRegex(ValueError, 'WITNESSED_COHORT'):
            self._review()

    def test_distinct_model_versions_never_get_a_pooled_candidate_grade(self):
        self._store()
        self._store('102', race=RACE[:-1] + '2', model='gorical-distinct')
        public, private = self._review()
        self.assertEqual((public['state'], public['paired_races']), ('HOLD_MULTIPLE_MODEL_COHORTS', 2))
        self.assertEqual([row['paired_races'] for row in private['cohorts']], [1, 1])

    def test_only_the_explicit_t15_exclusion_can_skip_a_held_outcome_in_the_eligibility_gate(self):
        self._store()
        for exclusion, expected in ((None, 'HOLD_UNRESOLVED_RESULTS'),
                                    (line_hold_outcomes.PUBLIC_T15_HOLD, 'ELIGIBLE_FOR_REVIEW')):
            with self.subTest(exclusion=exclusion):
                self._store('102', race=RACE[:-1] + '2', state='held', exclusion=exclusion)
                grade = dict(paired_races=1, state='ELIGIBLE_FOR_REVIEW')
                with patch.object(review, 'evaluate_contest_pairs', return_value=grade):
                    public, _ = self._review()
                self.assertEqual(public['state'], expected)

    def test_entrypoint_never_opens_owner_key_on_an_unprotected_runtime(self):
        with (patch.dict('os.environ', {}, clear=True), redirect_stdout(StringIO()),
              patch.object(review, '_owner_key') as key):
            self.assertEqual(review.main(['--repo', str(self.repo), '--preflight']), 1)
        key.assert_not_called()

    def test_closed_entrypoint_binds_and_encrypts_metrics(self):
        class ClosedClock(datetime):
            @classmethod
            def now(cls, _tz):
                return cls(2027, 2, 7, 15, tzinfo=timezone.utc)

        self._store()
        output = StringIO()
        path = self.repo / 'period.sealed.json'
        env = dict(GITHUB_RUN_ATTEMPT='1', RUNNER_ENVIRONMENT='github-hosted', GITHUB_WORKSPACE=str(self.repo),
                   GITHUB_SHA='d' * 40)
        with (patch.dict('os.environ', env, clear=True), redirect_stdout(output),
              patch.object(review, 'datetime', ClosedClock), patch.object(review, '_require_protected_replay'),
              patch.object(review, '_owner_key', return_value=self.owner.private),
              patch.object(review.official, 'fetch_partial_head', return_value=ARCHIVE),
              patch.object(recovery, '_fetch_results', return_value=RESULTS)):
            self.assertEqual(review.main(['--repo', str(self.repo), '--sealed-metrics', str(path)]), 0)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary['evaluation_code_sha'], env['GITHUB_SHA'])
        self.assertNotIn('cohorts', summary)
        metrics = score_privacy.open_score_metrics(path.read_bytes(), self.owner.private, study.REGISTRATION['last_day'],
                                                   report_ref=summary['evidence_sha256'],
                                                   scope=score_privacy.PROSPECTIVE_CONTEST_PERIOD_SCOPE)
        self.assertEqual(metrics['cohorts'][0]['challenger']['hit1'], 1)
