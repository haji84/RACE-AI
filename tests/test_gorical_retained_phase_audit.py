from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical import retained_phase_audit as audit
from research.chatgpt_dt_r1.policy import digest


ROSTER = {1: 'official:012345', 2: 'official:023456', 3: 'official:034567'}
FINISH = [1, 2, 3]


def source(case, *, home=True):
    def witness(phase, car):
        return dict(phase=phase, first_car=car, second_car=3, basis='archived_visual_witness',
                    public_page='source-fixture', seconds_in_digest=2.5)

    return dict(
        race_id=case.visual_id, B_car=2, published_B_car=2, B_leader_registration='023456',
        B_basis='visually_observed', corner_basis='visually_observed', corner_car=1, source_page='source-fixture',
        checkpoints=[witness('back', 2), witness('corner', 1)] + ([witness('home', 1)] if home else []),
    )


class RetainedPhaseAuditTests(unittest.TestCase):
    def test_exact_b_linkage_and_separate_corner_and_home_provenance(self):
        labels, holds = audit._labels(source(audit.CASES[0]), ROSTER, 2)
        self.assertEqual(labels, {'FINAL_BACK': 2, 'FOURTH_CORNER': 1, 'FINAL_HOME': 1})
        self.assertEqual(holds, ())
        row = source(audit.CASES[0])
        row['B_leader_registration'] = '012345'
        wrong_identity, held = audit._labels(row, ROSTER, 2)
        wrong_back, held_back = audit._labels(source(audit.CASES[0]), ROSTER, 1)
        self.assertEqual(wrong_identity, wrong_back)
        self.assertEqual(wrong_back, {'FOURTH_CORNER': 1, 'FINAL_HOME': 1})
        self.assertEqual(held, ('final_back_identity_held',))
        self.assertEqual(held_back, ('final_back_official_mark_mismatch',))

    def test_ambiguous_or_unreviewed_home_does_not_fill_another_phase(self):
        row = source(audit.CASES[0])
        row['checkpoints'].append(dict(row['checkpoints'][-1], first_car=2))
        labels, holds = audit._labels(row, ROSTER, 2)
        self.assertEqual(labels, {'FINAL_BACK': 2, 'FOURTH_CORNER': 1})
        self.assertEqual(holds, ('final_home_visual_witness_held',))
        row = source(audit.CASES[1], home=False)
        row['checkpoints'].append(dict(row['checkpoints'][0], phase='bell'))
        labels, holds = audit._labels(row, ROSTER, 2)
        self.assertEqual(labels, {'FINAL_BACK': 2, 'FOURTH_CORNER': 1})
        self.assertEqual(holds, ())

    def test_public_source_tamper_is_held_before_official_access(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'changed.json'
            path.write_text('{"races":[]}')
            with patch.object(audit.records, 'RecordStore') as official:
                with self.assertRaisesRegex(ValueError, 'SOURCE_BLOB_MISMATCH'):
                    audit.run_retained_phase_audit('.', audit.INDEX, b'fixture', path)
                official.assert_not_called()

    def test_retrospective_pipeline_forecasts_before_truth_and_reports_aggregate_only(self):
        rows = {case.race_id: source(case, home=(i == 0)) for i, case in enumerate(audit.CASES)}
        originals = {case.race_id: dict(race_id=case.race_id, evidence_sha256=case.original_sha256,
                                        cutoff_at=case.day + 'T18:00:00+09:00') for case in audit.CASES}
        results = {case.race_id: [dict(evidence_sha256=case.result_sha256, observed_at=case.day + 'T22:00:00+09:00')]
                   for case in audit.CASES}
        events = []
        prediction = {phase: {'leader': {'1': 0.7, '2': 0.2, '3': 0.1}} for phase in audit.PHASES}
        entrants = [dict(number=number, rider_id=rider_id) for number, rider_id in ROSTER.items()]

        def bundle(_store, race_id, **kwargs):
            events.append(('input', kwargs['at']))
            return SimpleNamespace(card={'race_id': race_id, 'entrants': entrants}, history=[],
                                   comparison_proof={'input_sha256': 'a' * 64})

        def verify_latest(_store, original, _versions, _at):
            events.append(('result', original['race_id']))
            return dict(original, result_revision_evidence_sha256=results[original['race_id']][0]['evidence_sha256'],
                        source_original_evidence_sha256=original['evidence_sha256'], result_source_sha256='b' * 64)

        with (patch.object(audit, '_read_source', return_value=rows),
              patch.object(audit.records, 'RecordStore', return_value=SimpleNamespace(
                  head=audit.INDEX, index={'originals': originals, 'results': results})),
              patch.object(audit.records, 'prefetch_original_sources'),
              patch.object(audit, 'OfficialHistory') as history,
              patch.object(audit, 'VenueStore'),
              patch.object(audit, '_source_bundle', side_effect=bundle),
              patch.object(audit, 'predict', return_value=dict(model_version='fixture', phases=prediction)),
              patch.object(audit, 'official_history_record',
                           return_value=dict(finish=FINISH, back_leader=2, entrants=entrants))):
            history.return_value._latest.side_effect = verify_latest
            report = audit.run_retained_phase_audit('.', audit.INDEX, b'fixture', 'unused')
            full_events = list(events)
            results[audit.CASES[-1].race_id] = []
            partial = audit.run_retained_phase_audit('.', audit.INDEX, b'fixture', 'unused')
        self.assertEqual([item[0] for item in full_events], ['input'] * 3 + ['result'] * 3)
        self.assertTrue(all(item[1].endswith('08:45:00+00:00') for item in full_events[:3]))
        self.assertEqual({phase: row['scored'] for phase, row in report['phases'].items()},
                         dict(INITIAL=0, BELL=0, FINAL_HOME=1, FINAL_BACK=3, FOURTH_CORNER=3, GOAL=0))
        self.assertEqual(report['phases']['FINAL_HOME']['missing_reference'], 2)
        self.assertIsNone(report['phases']['FINAL_HOME']['scores'])
        self.assertEqual(report['phases']['FINAL_BACK']['scores']['model']['hit1'], 0)
        self.assertEqual(report['phases']['FOURTH_CORNER']['scores']['model']['hit1'], 3)
        self.assertEqual(partial['state'], 'HELD_INCOMPLETE_COHORT')
        self.assertEqual(partial['phases']['FOURTH_CORNER']['scored'], 2)
        self.assertTrue(all(phase['scores'] is None for phase in partial['phases'].values()))
        self.assertEqual(report['verified_video_timing'], 0)
        self.assertEqual(report['genuine_pre_cutoff_gorical_originals'], 0)
        self.assertNotIn(audit.CASES[0].race_id, str(report))
        self.assertNotIn('official:012345', str(report))
        self.assertEqual(report['evidence_sha256'], digest({k:v for k,v in report.items() if k != 'evidence_sha256'}))
