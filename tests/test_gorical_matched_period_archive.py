from copy import deepcopy
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import shadow_archive as shadow
from race_ai.gorical import score_privacy
from race_ai.gorical.prospective_rollup import summarize_common_matched_days, summarize_matched_days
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


def evaluation_with_common_cohort(pin):
    from race_ai.keirin_learned_order import MODEL_ID as codex_model

    exact = evaluation(pin)
    arms = [('dt_r1', 'chatgpt-dt-r1', 'a' * 64, 'b' * 64),
            ('codex', codex_model, 'c' * 64, 'd' * 64),
            ('gorione', 'chatgpt-dt-r1', 'e' * 64, 'f' * 64)]
    trifecta = dict(hit1=0, hit4=1, log_loss=1., brier=.5, confidence=.6)
    exacta = dict(hit1=1, hit2=1, log_loss=.7, brier=.3, confidence=.7)
    matched = {
        arm: {'trifecta': (trifecta, dict(trifecta, log_loss=1.2)),
              'exacta': (exacta, dict(exacta, log_loss=.9))}
        for arm in arms
    }
    for row in exact['report']['days'][:2]:
        row['prepared_by_arm'] = {arm[0]: 1 for arm in arms}
    exact['report']['common_cohort'] = summarize_common_matched_days({
        day: dict(prepared_races=int(i < 2), pairs=[('gorical-motion-v3', matched)] if i < 2 else [])
        for i, day in enumerate(DAYS)
    })
    exact['report']['model_comparisons'] = exact['report']['common_cohort']['cohorts'][0]['model_comparisons']
    exact['evaluation_sha256'] = digest({key: exact[key] for key in ('report', 'code_sha', 'official_index_commit')})
    return exact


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

    def test_public_projection_binds_counts_but_not_private_or_successive_metrics(self):
        exact = evaluation(self.pin)
        changed = deepcopy(exact)
        changed['report']['days'][0]['input_evaluation_sha256'] = 'e' * 64
        changed['report']['model_comparisons'][0]['scores']['trifecta']['gorical']['log_loss'] = 0.315879
        changed['evaluation_sha256'] = 'f' * 64
        published = score_privacy.public_matched_evaluation(exact)
        self.assertEqual(published, score_privacy.public_matched_evaluation(changed))
        report = published['report']
        self.assertEqual(report['model_comparisons'][0]['markets']['trifecta'],
                         {'paired_races': 2, 'paired_days': 2})
        self.assertEqual(report['days'][0]['eligible_matches'], 1)
        self.assertNotIn('input_evaluation_sha256', report['days'][0])
        self.assertNotIn('log_loss', str(report))
        self.assertNotIn('hit1_rate', str(report))
        self.assertNotIn('hit1_ci95', str(report))
        self.assertNotEqual(published['evaluation_sha256'], exact['evaluation_sha256'])

    def test_paired_hit1_fields_are_bounded_and_legacy_reports_still_verify(self):
        def rebind(record):
            record['evaluation_sha256'] = digest({key: record[key] for key in (
                'report', 'code_sha', 'official_index_commit',
            )})

        exact = evaluation(self.pin)
        shadow._check_matched_evaluation(exact, STUDY)
        legacy = deepcopy(exact)
        for market in legacy['report']['model_comparisons'][0]['scores'].values():
            del market['gorical_minus_existing_hit1_rate']
            del market['paired_jst_day_hit1_ci95']
        rebind(legacy)
        shadow._check_matched_evaluation(legacy, STUDY)
        self.assertEqual(score_privacy.public_matched_evaluation(legacy), score_privacy.public_matched_evaluation(exact))

        for changes in ({'gorical_minus_existing_hit1_rate': .5},
                        {'paired_jst_day_hit1_ci95': [0, 1.01]},
                        {'paired_jst_day_hit1_ci95': [.2, -.2]},
                        {'paired_jst_day_hit1_ci95': None}):
            with self.subTest(changes=changes):
                malformed = deepcopy(exact)
                malformed['report']['model_comparisons'][0]['scores']['trifecta'].update(changes)
                rebind(malformed)
                with self.assertRaisesRegex(ValueError, 'MATCHED_PERIOD_REVIEW_REPORT'):
                    shadow._check_matched_evaluation(malformed, STUDY)

        incomplete = deepcopy(exact)
        del incomplete['report']['model_comparisons'][0]['scores']['trifecta']['paired_jst_day_hit1_ci95']
        rebind(incomplete)
        with self.assertRaisesRegex(ValueError, 'MATCHED_PERIOD_REVIEW_REPORT'):
            shadow._check_matched_evaluation(incomplete, STUDY)

    def test_common_coverage_is_public_and_its_metrics_stay_in_the_exact_report(self):
        exact = evaluation_with_common_cohort(self.pin)
        common_group = exact['report']['common_cohort']['cohorts'][0]['model_comparisons'][0]
        common_group['scores']['trifecta']['gorical']['log_loss'] = 0.925717
        published = score_privacy.public_matched_evaluation(exact)
        self.assertEqual(published['report']['common_cohort']['paired_races'], 2)
        self.assertNotIn('cohorts', published['report']['common_cohort'])
        self.assertNotIn('0.925717', json.dumps(published))
        shadow._check_matched_evaluation(published, STUDY)

        for malformed in ('model', 'eligible', 'private', 'missing_scored_arm'):
            with self.subTest(malformed=malformed):
                candidate = deepcopy(published)
                common = candidate['report']['common_cohort']
                if malformed == 'model':
                    common['models'].remove('gorione')
                elif malformed == 'eligible':
                    common['days'][2]['prepared_races'] = 1
                    common['days'][2]['paired_races'] = 1
                    common.update(prepared_races=3, paired_races=3, paired_jst_days=3)
                elif malformed == 'private':
                    common['days'][0]['private_race_id'] = 'private'
                else:
                    candidate['report']['model_comparisons'].pop()
                candidate['evaluation_sha256'] = digest({key: candidate[key] for key in
                                                       ('report', 'code_sha', 'official_index_commit')})
                with self.assertRaises(ValueError):
                    shadow._check_matched_evaluation(candidate, STUDY)

    def test_common_private_groups_require_the_same_frozen_pairwise_model_version(self):
        exact = evaluation_with_common_cohort(self.pin)
        shadow._check_matched_evaluation(exact, STUDY)
        group = dict(exact['report']['common_cohort']['cohorts'][0]['model_comparisons'][0])
        group['model_file_sha256'] = 'e' * 64
        exact['report']['common_cohort']['cohorts'][0]['model_comparisons'] = [
            group, *exact['report']['common_cohort']['cohorts'][0]['model_comparisons'][1:]
        ]
        exact['evaluation_sha256'] = digest({key: exact[key] for key in
                                             ('report', 'code_sha', 'official_index_commit')})
        with self.assertRaises(ValueError):
            shadow._check_matched_evaluation(exact, STUDY)

    def test_owner_encrypted_metrics_pair_keeps_first_ciphertext_and_verifies_its_binding(self):
        from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        public_key = private.public_key()
        public_path = self.writer / OWNER_PUBLIC_KEY
        public_path.parent.mkdir(parents=True)
        public_path.write_bytes(public_key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        spki = sha256(public_key.public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
        exact = evaluation_with_common_cohort(self.pin)
        shadow._check_matched_evaluation(exact, STUDY)
        public = score_privacy.public_matched_evaluation(exact)
        scope = shadow.period_review_scope(self.writer, self.pin, STUDY)
        with patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', spki):
            def seal(value=public['evaluation_sha256']):
                return score_privacy.seal_score_metrics(self.writer, STUDY['last_day'], report_ref=value,
                    scope=score_privacy.PERIOD_METRICS_SCOPE, observed_at=public['observed_at'], metrics=exact)

            first, second = seal(), seal()
            self.assertNotEqual(first, second)
            with self.assertRaisesRegex(ValueError, 'METRICS_BINDING'):
                shadow.append_matched_period_review(self.writer, self.pin, STUDY, scope, public,
                    encrypted_metrics=seal('f' * 64), synthetic_local=True)
            saved = shadow.append_matched_period_review(self.writer, self.pin, STUDY, scope, public,
                encrypted_metrics=first, synthetic_local=True)
            repeated = shadow.append_matched_period_review(self.reader, self.pin, STUDY, scope, public,
                encrypted_metrics=second, synthetic_local=True)
            self.assertTrue(saved['written'])
            self.assertEqual(repeated, dict(saved, written=False))
            head = saved['archive_commit']
            receipt = shadow.read_matched_period_review(self.reader, head, STUDY, scope)
            self.assertEqual(receipt['metrics_cipher_sha256'], sha256(first).hexdigest())
            self.assertNotIn('log_loss', json.dumps(receipt))
            self.assertEqual(receipt['evaluation']['report']['common_cohort']['paired_races'], 2)
            self.assertNotIn('cohorts', receipt['evaluation']['report']['common_cohort'])
            metrics_path = shadow._matched_path(STUDY, scope).removesuffix('.json') + '.metrics.sealed.json'
            self.assertEqual(archive.read_blob_bytes(self.reader, head, metrics_path, max_bytes=codec.MAX_CIPHER_BYTES),
                             first)
            key_bytes = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption())
            self.assertEqual(codec.decrypt_evidence(first, key_bytes)['metrics'], exact)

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
