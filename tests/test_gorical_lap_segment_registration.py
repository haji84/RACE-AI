from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import lap_segment_registration as registry
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-12-03'
AT = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
PIN = 'd' * 40


class LapSegmentRegistrationTests(TestCase):
    def setUp(self):
        self.members = {}
        self.index = dict(day_jst=DAY, originals={}, results={})
        for number, race in enumerate(('202612033811', '202612034812'), start=1):
            original = dict(race_id=race, evidence_sha256=f'{number:064x}',
                            cutoff_at=f'2026-12-03T11:{number}2:00+00:00')
            slot, origin = f'{number+2:064x}', f'{number+4:064x}'
            self.members[race] = (slot, origin, original['cutoff_at'], digest(original))
            self.index['originals'][race] = original
            self.index['results'][race] = [self.revision(race, number, '2026-12-03T11:40:00Z')]
        self.first, self.second = self.members
        self.registration = replace(registry._REGISTRATIONS[DAY], cases=self.members)
        patcher = patch.dict(registry._REGISTRATIONS, {DAY: self.registration})
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def revision(race, number, observed_at):
        return dict(kind='result', race_id=race, evidence_sha256=f'{number:064x}',
                    cipher_sha256=f'{number+8:064x}', observed_at=observed_at, monetary_complete=False,
                    producer_run_id='42', producer_commit='e' * 40)

    def test_closed_hash_changes_for_correction_only(self):
        baseline = registry.lap_result_set_sha256(self.index, DAY, AT)
        self.assertRegex(baseline, r'^[0-9a-f]{64}$')
        unaffected = deepcopy(self.index)
        unaffected['results']['202612030101'] = [self.revision('202612030101', 3, '2026-12-04T01:00:00Z')]
        self.assertEqual(registry.lap_result_set_sha256(unaffected, DAY, AT), baseline)
        corrected = deepcopy(unaffected)
        corrected['results'][self.second].append(self.revision(self.second, 4, '2026-12-03T11:52:00Z'))
        self.assertNotEqual(registry.lap_result_set_sha256(corrected, DAY, AT), baseline)
        corrected['results'][self.second].reverse()
        self.assertIsNone(registry.lap_result_set_sha256(corrected, DAY, AT))

    def test_holds_missing_wrong_source_and_nonclosed_revisions(self):
        for reason in ('missing', 'changed_original', 'different_race', 'at_cutoff', 'equal', 'future', 'wrong_day'):
            with self.subTest(reason=reason):
                index = deepcopy(self.index)
                if reason == 'missing':
                    del index['results'][self.second]
                elif reason == 'changed_original':
                    index['originals'][self.second]['evidence_sha256'] = 'f' * 64
                elif reason == 'different_race':
                    index['results'][self.second][0]['race_id'] = self.first
                elif reason == 'wrong_day':
                    index['day_jst'] = '2026-12-04'
                else:
                    index['results'][self.second][0]['observed_at'] = {
                        'at_cutoff': index['originals'][self.second]['cutoff_at'],
                        'equal': AT.isoformat(), 'future': '2026-12-03T12:00:01+00:00',
                    }[reason]
                self.assertIsNone(registry.lap_result_set_sha256(index, DAY, AT))

    def test_registered_receipt_and_roster_exact(self):
        proof = dict(selection=dict(day_jst=DAY, slots=[value[0] for value in self.members.values()]),
                     run=dict(run_id='47072646079', attempt=1), early_half_lap_cases=2,
                     cases=[dict(slot_sha256=slot, origin_evidence_sha256=origin, cutoff_at=cutoff)
                            for slot, origin, cutoff, _ in self.members.values()])
        proof['evidence_sha256'] = digest(proof)
        cases = [dict(payload=dict(race_id=race, day_jst=DAY, slot_sha256=slot, cutoff_at=cutoff,
                                   source_record_sha256=source), origin=dict(evidence_sha256=origin), early={'1': {}})
                 for race, (slot, origin, cutoff, source) in self.members.items()]
        ref = self.registration.study_ref
        registration = replace(self.registration, attestation_sha256=proof['evidence_sha256'])
        with patch.dict(registry._REGISTRATIONS, {DAY: registration}):
            registry.check_registered_study(DAY, ref, proof, cases)
            for altered in (cases[:1], [cases[0]] * 2,
                            [dict(cases[0], origin=dict(evidence_sha256='f' * 64)), cases[1]]):
                with self.assertRaises(ValueError):
                    registry.check_registered_study(DAY, ref, proof, altered)
            for bad_day, bad_ref in ((DAY, '47072646079:2'), ('2026-12-04', ref)):
                with self.assertRaises(ValueError):
                    registry.check_registered_study(bad_day, bad_ref, proof, cases)
            changed = dict(proof, early_half_lap_cases=1)
            with self.assertRaises(ValueError):
                registry.check_registered_study(DAY, ref, changed, cases)

    def test_video_only_plan_requires_an_approval_for_the_selected_latest_result(self):
        store = SimpleNamespace(repo='repo', head=PIN, index=self.index)
        original = self.index['originals'][self.first]['evidence_sha256']
        revision = self.index['results'][self.first][-1]['evidence_sha256']
        row = dict(official_original_sha256=original, result_revision_sha256=revision)
        with (patch.object(registry.records, 'RecordStore', return_value=store),
              patch.object(registry.archive, '_cmd', return_value=(0, '')),
              patch('race_ai.gorical.lap_video_approvals.load_approvals', return_value=(row,)) as load):
            options = dict(at=AT, private_pem=b'fixture', approved_video_only=True)
            plan = registry.plan_lap_segment_audit('repo', DAY, PIN, **options)
            self.assertEqual(plan['study_ref'], self.registration.study_ref)
            load.assert_called_once_with('repo', DAY, as_of=AT)
            self.index['results'][self.first].append(self.revision(self.first, 4, '2026-12-03T11:52:00Z'))
            self.assertIsNone(registry.plan_lap_segment_audit('repo', DAY, PIN, **options))
            self.assertIsNotNone(registry.plan_lap_segment_audit('repo', DAY, PIN, at=AT, private_pem=b'fixture'))

    def test_planner_uses_only_trusted_index_and_all_five_strings(self):
        store = SimpleNamespace(repo='repo', head=PIN, index=self.index)
        with (patch.object(registry.records, 'RecordStore', return_value=store) as open_index,
              patch.object(registry.archive, '_cmd', return_value=(0, '')) as git):
            self.assertIsNone(registry.plan_lap_segment_audit('repo', '2026-12-04', PIN, at=AT, private_pem=b'fixture'))
            open_index.assert_not_called()
            selection = registry.plan_lap_segment_audit('repo', DAY, PIN, at=AT, private_pem=b'fixture')
            self.assertEqual(selection, dict(day=DAY, index_commit=PIN, study_ref=self.registration.study_ref,
                as_of=AT.isoformat(), result_set_sha256=registry.lap_result_set_sha256(self.index, DAY, AT)))
            self.assertTrue(all(type(value) is str for value in selection.values()))
            open_index.assert_called_once_with('repo', DAY, index_commit=PIN)
            git.return_value = (1, '')
            with self.assertRaisesRegex(ValueError, 'NOT_DESCENDED'):
                registry.plan_lap_segment_audit('repo', DAY, PIN, at=AT, private_pem=b'fixture')

    def test_each_date_uses_its_own_registration_and_result_set(self):
        day = '2026-12-05'
        at = datetime(2026, 12, 5, 2, tzinfo=timezone.utc)
        race = '202612057402'
        cutoff = '2026-12-05T00:07:00+00:00'
        slot, origin = 'a' * 64, 'b' * 64
        original = dict(race_id=race, evidence_sha256='c' * 64, cutoff_at=cutoff)
        source = digest(original)
        proof = dict(selection=dict(day_jst=day, slots=[slot]), run=dict(run_id='472', attempt=1),
                     early_half_lap_cases=1, cases=[dict(slot_sha256=slot, origin_evidence_sha256=origin,
                                                        cutoff_at=cutoff)])
        proof['evidence_sha256'] = digest(proof)
        registration = registry._Registration(study_ref='472:1', archive_commit='f' * 40,
                                              attestation_sha256=proof['evidence_sha256'],
                                              cases={race: (slot, origin, cutoff, source)})
        revisions = {race: [self.revision(race, 7, '2026-12-05T00:20:00Z')]}
        index = dict(day_jst=day, originals={race: original}, results=revisions)
        cases = [dict(payload=dict(race_id=race, day_jst=day, slot_sha256=slot, cutoff_at=cutoff,
                                   source_record_sha256=source), origin=dict(evidence_sha256=origin), early={'1': {}})]
        with (patch.dict(registry._REGISTRATIONS, {day: registration}),
              patch.object(registry.records, 'RecordStore', return_value=SimpleNamespace(
                  repo='repo', head=PIN, index=index)),
              patch.object(registry.archive, '_cmd', return_value=(0, '')) as git):
            self.assertTrue(registry.registered_day(day))
            registry.check_registered_study(day, registration.study_ref, proof, cases)
            with self.assertRaisesRegex(ValueError, 'STUDY_NOT_REGISTERED'):
                registry.check_registered_study(day, '47072646079:1', proof, cases)
            plan = registry.plan_lap_segment_audit('repo', day, PIN, at=at, private_pem=b'fixture')
            self.assertEqual(plan['study_ref'], registration.study_ref)
            self.assertEqual(plan['result_set_sha256'], digest(dict(
                registration_archive=registration.archive_commit, study_evidence_sha256=registration.attestation_sha256,
                results=revisions)))
            self.assertIsNone(registry.lap_result_set_sha256(index, DAY, at))
            git.assert_called_once_with('repo', '--no-replace-objects', 'merge-base', '--is-ancestor',
                                        registration.archive_commit, PIN, okay=True)
