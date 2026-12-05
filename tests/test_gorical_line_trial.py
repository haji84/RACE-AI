from copy import deepcopy
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1.policy import digest
from race_ai.gorical import line_trial, model, official


def _row(day):
    return dict(
        race_id=f'202612{day:02d}2801', day=f'2026-12-{day:02d}', venue_code='28',
        cutoff_at=f'2026-12-{day:02d}T00:48:00Z', source_verified_at=f'2026-12-{day:02d}T00:25:00Z',
        available_at=f'2026-12-{day:02d}T00:24:00Z', source_attestation_sha256='c' * 64,
        input_sha256='e' * 64, pre_cutoff_authenticated=True, source_available_at_verified=True,
        source_admission_status='ADMITTED', lines_known=True, lines_applicable=True, line_status='KNOWN',
        line_groups=[[1, 2, 3], [4, 5, 6], [7]], published_line_groups=[[1, 2, 3], [4, 5, 6], [7]],
        riders=[dict(car=car, official_registration_id=f'{car:06d}', competition_points=80)
                for car in range(1, 8)],
        result_admission_status='ADMITTED', official_result_authenticated=True,
        result_at=f'2026-12-{day:02d}T01:45:00Z', source_original_evidence_sha256='a' * 64,
        result_revision_evidence_sha256='b' * 64,
        result_rows=[dict(car=car, rank=car, status='FINISHED') for car in range(1, 8)])


def _inputs(target, raw, at='2026-12-08T00:33:00Z'):
    card = official.official_race(target, '2026-12-08T00:33:00Z')
    card['inputs_as_of'] = at
    return official.OfficialInputs(
        card, [result for row in raw if (result := official.official_history_record(row, at))],
        dict(target=target, history_args=dict(history_records=raw)),
        dict(normalized_card_sha256=target['input_sha256'],
             source_attestation_sha256=target['source_attestation_sha256'],
             history_snapshot_sha256='d' * 64))


def _observations(raw):
    return [dict(race_id=row['race_id'], source_original_sha256='a' * 64,
                 result_revision_sha256='b' * 64, front_car=1, rear_car=2,
                 observed_at=row['day'] + 'T01:20:00Z', source_sha256='f' * 64,
                 observable=True, gap_m=8.0, nearest_ahead_m=8.0, choice='STAYED_IN_FOLLOW') for row in raw]


class GoricalLineTrialTests(unittest.TestCase):
    def fit(self, inputs, observations, *, reviewed_at='2026-12-07T02:00:00Z', approved=True):
        packet = dict(schema=line_trial.SCHEMA, reviewed_at=reviewed_at, observations=observations)
        packet['evidence_sha256'] = digest(packet)
        with (patch.object(line_trial, '_REVIEWED_PACKET_DIGESTS', {packet['evidence_sha256']} if approved else set()),
              patch.object(line_trial.checkpoint_annotations, '_APPROVED_VIDEO_DERIVATIVES', {'f' * 64})):
            return line_trial.fit_observed_following(inputs, packet)

    def forecast(self, inputs, fit=None):
        result = model.predict(inputs.card, inputs.history, seed=441,
                               config=model.SimulationConfig(trials=640, max_trials=640), observed_line_follow=fit)
        del result['simulation']['elapsed_seconds']
        return result

    def test_reviewed_following_changes_line_action_only_after_final_back_and_changes_finish_law(self):
        raw = [_row(day) for day in range(2, 8)]
        inputs = _inputs(_row(8), raw)
        observations = [
            dict(row, front_car=front, rear_car=rear, choice=choice)
            for row in _observations(raw)
            for front, rear, choice in (
                (1, 2, 'STAYED_IN_FOLLOW'), (2, 3, 'LEFT_FOLLOW'),
                (4, 5, 'LEFT_FOLLOW'), (5, 6, 'LEFT_FOLLOW'),
            )
        ]
        active = self.fit(inputs, observations)
        self.assertIsNotNone(active)
        candidate, baseline = self.forecast(inputs, active), self.forecast(inputs)
        self.assertEqual(candidate['model_version'], model.LINE_FOLLOW_VERSION)
        self.assertEqual(candidate['coverage']['reviewed_following_adjusted_pairs'], 4)
        self.assertNotEqual(candidate['training_sha256'], baseline['training_sha256'])
        for phase in model.PHASES[:4]:
            self.assertEqual(candidate['phases'][phase], baseline['phases'][phase])
        self.assertNotEqual(candidate['phases']['FOURTH_CORNER']['action_share'],
                            baseline['phases']['FOURTH_CORNER']['action_share'])
        self.assertNotEqual(candidate['trifecta'], baseline['trifecta'])

    def test_weak_late_missing_and_wrong_line_evidence_keeps_champion(self):
        raw = [_row(day) for day in range(2, 5)]
        rows = _observations(raw)
        target = _row(8)
        conf = [[2, 1, 3], [4, 5, 6], [7]]
        for inputs, observations, settings in (
            (_inputs(target, raw), rows[:2], {}),
            (_inputs(target, raw), rows, {'approved': False}),
            (_inputs(target, raw), rows, {'reviewed_at': '2026-12-08T00:33:00Z'}),
            (_inputs(dict(target, line_status='CONTESTED'), raw), rows, {}),
            (_inputs(dict(target, line_groups=conf, published_line_groups=conf), raw), rows, {}),
            (_inputs(target, raw, at='2026-12-08T00:33:01Z'), rows, {}),
            (_inputs(target, raw), [dict(row, observable=False) for row in rows], {}),
        ):
            fit = self.fit(inputs, observations, **settings)
            self.assertIsNone(fit)
            self.assertEqual(self.forecast(inputs, fit), self.forecast(inputs))

    def test_duplicate_stays_idempotent_and_conflict_or_corrected_revision_is_held(self):
        raw = [_row(day) for day in range(2, 5)]
        rows = _observations(raw)
        target = _row(8)
        inputs = _inputs(target, raw)
        fitter = self.fit(inputs, rows)
        self.assertEqual(fitter.adjustments, self.fit(inputs, [*rows, deepcopy(rows[0])]).adjustments)
        self.assertIsNone(self.fit(inputs, [*rows, dict(rows[0], choice='LEFT_FOLLOW')]))
        replaced = [dict(raw[0], result_revision_evidence_sha256='7' * 64), *raw[1:]]
        self.assertIsNone(self.fit(_inputs(target, replaced), rows))
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_FOLLOW_CARD_BINDING'):
            self.forecast(_inputs(target, raw, at='2026-12-08T00:32:00Z'), fitter)
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_FOLLOW_HISTORY_BINDING'):
            self.forecast(_inputs(target, raw[1:]), fitter)
