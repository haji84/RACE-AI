from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import shadow_archive as shadow
from race_ai.gorical.prospective_rollup import summarize_matched_days
from research.chatgpt_dt_r1.policy import digest
from tests.test_keirin_nationwide_cipher_history import git


STUDY = dict(study_sha256='a' * 64, first_day='2026-12-03', last_day='2026-12-09')
DAYS = [(date.fromisoformat(STUDY['first_day']) + timedelta(days=i)).isoformat() for i in range(7)]


def evaluation(pin, *, at='2026-12-09T15:00:01+00:00', version='gorical-motion-v3'):
    daily = [dict(day_jst=day, records_read=1, verified_unmatched_skipped=0, prepared_races=1,
                  eligible_matches=int(i < 2), prepared_by_arm={'dt_r1': 1},
                  status='MATCHED_PROSPECTIVE_MODELS_SCORED' if i < 2 else 'HELD_OFFICIAL_RESULTS_FOR_MATCHED_ORIGINALS',
                  origin_holds={}, settlement_holds={}, comparison_holds={},
                  input_evaluation_sha256='c' * 64) for i, day in enumerate(DAYS)]
    identity = (version, 'dt_r1', 'chatgpt-dt-r1', 'a' * 64, 'b' * 64)
    metric = dict(hit1=0, hit4=1, log_loss=1., brier=.5, confidence=.6)
    exacta = dict(metric, hit2=metric['hit4'])
    del exacta['hit4']
    groups = summarize_matched_days({day: {identity: {'trifecta': [(metric, dict(metric, log_loss=1.2))],
                                                      'exacta': [(exacta, exacta)]}}
                                     for day in DAYS[:2]})
    report = dict(schema='GORICAL_MATCHED_OFFICIAL_PERIOD_V1',
                  scope='REPLAY_OF_OFFICIAL_RESULTS_FOR_INDEPENDENT_PRE_CUTOFF_MATCHED_INPUTS',
                  first_day=DAYS[0], last_day=DAYS[-1], days=daily, prepared_races=7, eligible_matches=2,
                  paired_jst_days=2, status='MATCHED_RESULTS_SCORED',
                  confidence_interval_method='PAIRED_JST_DAY_BOOTSTRAP', model_comparisons=groups)
    proof = dict(report=report, code_sha='b' * 40, official_index_commit=pin)
    return dict(proof, observed_at=at, evaluation_sha256=digest(proof))


class MatchedPeriodArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        parent = Path(temp.name)
        backing, self.writer, self.reader = (parent / name for name in ('archive.git', 'writer', 'reader'))
        git(parent, 'init', '--bare', '-b', archive.BRANCH, str(backing))
        git(parent, 'clone', str(backing), str(self.writer))
        git(self.writer, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'Existing branch')
        git(self.writer, 'push', 'origin', f'HEAD:refs/heads/{archive.BRANCH}')
        git(parent, 'clone', str(backing), str(self.reader))
        self.pin = official.fetch_partial_head(self.writer, with_ancestry=True, synthetic_local=True)

    def test_exact_receipt_is_durable_idempotent_and_preserved_across_correction(self):
        scope = shadow.period_review_scope(self.writer, self.pin, STUDY)
        self.assertEqual(scope, shadow.ordered_mc_review_scope(self.writer, self.pin, STUDY))
        original = evaluation(self.pin)
        saved = shadow.append_matched_period_review(self.writer, self.pin, STUDY, scope, original, synthetic_local=True)
        self.assertTrue(saved['written'])
        tip = official.fetch_partial_head(self.reader, with_ancestry=True, synthetic_local=True)
        retained = shadow.read_matched_period_review(self.reader, tip, STUDY, scope)
        self.assertEqual(retained['evaluation'], original)
        self.assertEqual(retained['evidence_sha256'], saved['retained_evidence_sha256'])
        repeated = shadow.append_matched_period_review(self.reader, tip, STUDY, scope, evaluation(tip), synthetic_local=True)
        self.assertEqual(repeated, dict(saved, written=False))

        code, amended = archive._push_archive_files(self.writer, tip,
            {f'{official.ROOT}/{DAYS[0]}/index.json': b'{"fixture_correction":true}\n'}, 'fixture: amend official index')
        self.assertEqual(code, 0)
        old = shadow.append_matched_period_review(self.reader, self.pin, STUDY, scope, original, synthetic_local=True)
        self.assertEqual(old, dict(written=False, state='HELD_MATCHED_PERIOD_REVIEW_SCOPE_CHANGED'))
        corrected_scope = shadow.period_review_scope(self.reader, amended, STUDY)
        self.assertNotEqual(corrected_scope, scope)
        corrected = evaluation(amended, version='gorical-motion-v3-adaptive-p1-v1')
        after = shadow.append_matched_period_review(self.reader, amended, STUDY, corrected_scope, corrected, synthetic_local=True)
        self.assertTrue(after['written'])
        self.assertEqual(shadow.read_matched_period_review(self.reader, after['archive_commit'], STUDY, scope), retained)
        self.assertEqual(shadow.read_matched_period_review(self.reader, after['archive_commit'], STUDY,
                                                          corrected_scope)['evaluation'], corrected)

    def test_incomplete_forged_or_unclosed_eval_does_not_write(self):
        scope = shadow.period_review_scope(self.writer, self.pin, STUDY)
        for mutation in ('early', 'missing_day', 'duplicated_day', 'private_row', 'private_stat', 'bad_version',
                         'bad_count', 'bad_digest'):
            with self.subTest(mutation=mutation):
                candidate = deepcopy(evaluation(self.pin))
                report = candidate['report']
                if mutation == 'early':
                    candidate['observed_at'] = '2026-12-09T14:59:59+00:00'
                if mutation == 'missing_day':
                    report['days'].pop()
                if mutation == 'duplicated_day':
                    report['days'][0] = report['days'][1]
                if mutation == 'private_row':
                    report['days'][0]['origin_holds']['private_race_12345'] = 1
                if mutation == 'private_stat':
                    report['model_comparisons'][0]['scores']['trifecta']['gorical']['private_ticket'] = 1
                if mutation == 'bad_version':
                    report['model_comparisons'][0]['gorical_model_version'] = 'gorical-motion-v3-private-12345'
                if mutation == 'bad_count':
                    report['eligible_matches'] = 10
                if mutation != 'bad_digest':
                    candidate['evaluation_sha256'] = digest({key: candidate[key] for key in
                                                             ('report', 'code_sha', 'official_index_commit')})
                else:
                    candidate['evaluation_sha256'] = 'd' * 64
                with self.assertRaises(ValueError):
                    shadow.append_matched_period_review(self.writer, self.pin, STUDY, scope, candidate, synthetic_local=True)
        self.assertIsNone(shadow.read_matched_period_review(self.reader, self.pin, STUDY, scope))
