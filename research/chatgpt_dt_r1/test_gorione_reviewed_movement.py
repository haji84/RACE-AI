import json
from hashlib import sha256
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research.chatgpt_dt_r1 import gorione_reviewed_movement as intake


RACE = '20261130-35-01'
URL = 'https://www.winticket.jp/keirin/hiratsuka/raceresult/2026113035/1/1'
OTHER = 'https://keirin.kdreams.jp/hiratsuka/racedetail/3520261130010001/?pageType=showResult'
DECISION = 'b' * 64
REVIEW = '2026-12-01T09:20:00+09:00'
RIDER = '015000'


class GorioneReviewedMovementTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for folder in ('observed-results', 'replay-analysis', 'reviews'):
            (self.root / folder).mkdir(mode=0o700)
        self.raw_replay = dict(schema='KEIRIN_REPLAY_NUMERIC_REVIEW_V1',
                               race_id=RACE, source_ref=URL, decision_sha256=DECISION,
                               status='NEEDS_INDEPENDENT_REVIEW', source_media_saved=False,
                               eligible_for_training=False, duration_ms=80000,
                               observed_at_utc='2026-11-30T09:45:00Z')
        self.result = dict(schema='KEIRIN_WINTICKET_SETTLED_RIDERS_V1',
                           race_id=RACE, source_url=URL, decision_sha256=DECISION,
                           status='RESULT_OBSERVED', recorded_b=1,
                           observed_at='2026-11-30T09:31:00Z',
                           riders=[dict(car=i, status='finished', finish_rank=i,
                                        registration=f'{14999+i:06}') for i in range(1, 8)])
        self.review = dict(race_id=RACE, race_date='2026-11-30',
                           winticket_result_page=URL, other_result_page=OTHER,
                           authorization_receipt_sha256=DECISION, observed_at=REVIEW,
                           source_media_retained=False, availability='retrospective_after_event',
                           independent_visual_readback='separate phase observation', result_order=list(range(1, 8)),
                           field_size=7, visual_back_car=1, published_back_car=1,
                           visual_fourth_corner_car=1, registration_no=RIDER,
                           back_range_s=[30., 32.], fourth_corner_range_s=[45., 47.])

    def write(self, folder, name, value):
        raw = json.dumps(value).encode()
        digest = sha256(raw).hexdigest()
        path = self.root / folder / ((name or digest) + '.json')
        path.write_bytes(raw)
        return path, digest

    def receipts(self):
        self.review['numeric_replay_sha256'] = self.write('replay-analysis', RACE, self.raw_replay)[1]
        self.review['winticket_result_receipt_sha256'] = self.write('observed-results', RACE, self.result)[1]
        return self.write('reviews', None, self.review)[0]

    def test_review_becomes_prior_rider_evidence_only_after_review_on_later_day(self):
        p = self.receipts()
        label = intake.read_review(p, self.root, decision_sha256=DECISION)
        self.assertEqual(label.registration, RIDER)
        self.assertEqual(label.held_to_corner, True)
        self.assertEqual(intake.prior_rider_form([label], '2026-12-01T09:20:00+09:00', [RIDER]), {})
        self.assertEqual(intake.prior_rider_form([label], '2026-12-02T09:00:00+09:00', [RIDER]),
                         {RIDER: (1, 1)})

    def test_unsigned_and_mismatched_result_stay_out(self):
        self.review['independent_visual_readback'] = False
        p = self.receipts()
        with self.assertRaisesRegex(ValueError, 'REVIEW_UNCONFIRMED'):
            intake.read_review(p, self.root, decision_sha256=DECISION)
        self.review['independent_visual_readback'] = 'separate phase observation'
        self.result['recorded_b'] = 2
        p = self.receipts()
        with self.assertRaisesRegex(ValueError, 'RESULT_MISMATCH'):
            intake.read_review(p, self.root, decision_sha256=DECISION)

    def test_outcome_is_not_a_pre_same_day_feature_and_legacy_holdout_stays_out(self):
        fact = intake.read_review(self.receipts(), self.root, decision_sha256=DECISION)
        self.assertEqual(intake.prior_rider_form([fact], '2026-11-30T20:00:00+09:00', [RIDER]), {})
        with self.assertRaisesRegex(ValueError, 'WINDOW_OVERLAP'):
            intake.split_plan('2026-11-22', '2026-12-01', '2026-12-02')
        self.assertEqual(intake.split_plan('2026-11-23', '2026-12-01', '2026-12-02'),
                         ('2026-11-23', '2026-12-01', '2026-12-02'))

    def test_causal_gorione_fit_waits_for_valid_snapshot_and_outcome(self):
        fact = intake.read_review(self.receipts(), self.root, decision_sha256=DECISION)
        registrations = {1: RIDER, 2: '016000', 3: '017000'}
        base = dict(day='2026-12-02', model_id=intake.gorione.MODEL, model_sha256=intake.gorione.MODEL_SHA,
                    input_sha256='f'*64, status='READY', cohort='prospective',
                    inputs_as_of='2026-12-02T09:00:00+09:00', prediction_at='2026-12-02T09:01:00+09:00',
                    cutoff_at='2026-12-02T10:00:00+09:00',
                    trifectas=[dict(cars=list(seq), probability=1/6) for seq in permutations([1, 2, 3], 3)],
                    exactas=[dict(cars=list(seq), probability=1/6) for seq in permutations([1, 2, 3], 2)])
        cases = []
        for venue in range(35, 38):
            for number in range(1, 11):
                rid = f'20261202{venue:02}{number:02}'
                forecast = dict(base, race_id=rid)
                result = dict(race_id=rid, day=base['day'], result_status='VERIFIED_NORMAL', top3=[1, 2, 3],
                              probability_evidence=dict(result_at='2026-12-02T10:30:00+09:00', cipher_sha256='a'*64))
                cases.append((forecast, registrations, result))
        windows = dict(train_start='2026-11-23', calibration_start='2026-12-03', evaluation_start='2026-12-04')
        with self.assertRaisesRegex(ValueError, 'NO_INFORMATION'):
            intake.fit_candidate(cases, [], **windows)
        fit = intake.fit_candidate(cases, [fact], **windows)
        self.assertGreater(fit['coefficient'], 0)
        self.assertEqual(fit['training_rows'], 30)
        self.assertFalse(fit['production_promoted'])
        with self.assertRaisesRegex(ValueError, 'CANDIDATE_SCOPE'):
            intake.project_candidate(cases[0][0], registrations, [fact], fit)
        future = dict(base, day='2026-12-04', race_id='202612043501',
                      inputs_as_of='2026-12-04T09:00:00+09:00', prediction_at='2026-12-04T09:01:00+09:00',
                      cutoff_at='2026-12-04T10:00:00+09:00')
        projection = intake.project_candidate(future, registrations, [fact], fit)
        self.assertGreater(sum(p for order, p in projection.items() if order[0] == 1), 1/3)
        self.assertAlmostEqual(sum(projection.values()), 1.)
        cases[0][2]['probability_evidence']['result_at'] = '2026-12-03T10:30:00+09:00'
        with self.assertRaisesRegex(ValueError, 'FIT_OUTCOME'):
            intake.fit_candidate(cases, [fact], **windows)
