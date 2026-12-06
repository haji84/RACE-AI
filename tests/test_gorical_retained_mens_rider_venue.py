from datetime import datetime, timezone
import json
from pathlib import Path
import re
from subprocess import run
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import retained_mens_rider_venue as audit


class RetainedMensRiderVenueTests(unittest.TestCase):
    def test_fit_history_audit_checks_authenticated_t15_class_and_result_before_admission(self):
        day = '2026-11-21'
        prefix = '2026112111'
        registrations = ('012345', '012346')
        originals = {prefix + number: dict(race_id=prefix + number, evidence_sha256=audit.digest(number),
                                           cutoff_at=f'{day}T14:00:00+09:00', observed_at=f'{day}T13:43:00+09:00')
                     for number in ('01', '02', '03', '04', '05', '06')}
        originals[prefix + '05']['observed_at'] = f'{day}T13:46:00+09:00'
        results = {rid: [dict(evidence_sha256=audit.digest(rid), observed_at=f'{day}T14:10:00+09:00')]
                   for rid in originals}
        pins = {day: [[rid, original['evidence_sha256'], [results[rid][0]['evidence_sha256']]]
                      for rid, original in originals.items() if not rid.endswith('05')]}
        store = Mock(day=day, head=audit.ARCHIVE_PIN, index=dict(originals=originals, results=results))
        reader = Mock()

        def latest(_, original, versions, at):
            self.assertEqual(at, audit.FIT_FREEZE)
            rid = original['race_id']
            self.assertFalse(rid.endswith('05'))
            if rid.endswith('04'):
                raise ValueError(registrations[0])
            minute = '46' if rid.endswith('02') else '45'
            second = dict(car=2, status='FINISHED', rank=2) if rid.endswith('06') else dict(car=2, status='FALL_DNF', rank=None)
            return dict(race_id=rid, day=day, venue_code='11', cutoff_at=original['cutoff_at'],
                        source_admission_status='ADMITTED', result_admission_status='ADMITTED',
                        official_result_authenticated=True, source_verified_at=f'{day}T13:{minute}:00+09:00',
                        source_attestation_sha256=audit.digest('official origin'),
                        result_at=versions[0]['observed_at'], result_revision_evidence_sha256=versions[0]['evidence_sha256'],
                        riders=[{'car': car, 'official_registration_id': registration, 'competition_points': 90.0}
                                for car, registration in enumerate(registrations, 1)],
                        result_rows=[dict(car=1, status='FINISHED', rank=1), second])

        reader._latest.side_effect = latest
        now = datetime.fromisoformat('2026-12-07T05:30:00+09:00')
        with (patch.object(audit, 'FIT_HISTORY_DAYS', (day,)),
              patch.object(audit, 'FIT_HISTORY_MANIFEST_SHA256', audit.digest(pins)),
              patch.object(audit.records, 'RecordStore', return_value=store) as open_index,
              patch.object(audit, 'OfficialHistory', return_value=reader),
              patch.object(audit, '_card_class', side_effect=['S', 'L1', 'A12'])):
            report = audit.run_fit_history_audit(Path('.'), audit.ARCHIVE_PIN, b'key', now=now)
            open_index.assert_called_once_with(Path('.'), day, index_commit=audit.ARCHIVE_PIN, reuse_owner_key=True)
            with self.assertRaisesRegex(ValueError, 'FIT_SCOPE'):
                audit.run_fit_history_audit(Path('.'), 'a' * 40, b'key', now=now)

        self.assertEqual(report['counts']['index_candidates'], 5)
        self.assertEqual(report['counts']['t15_held_races'], 1)
        self.assertEqual(report['counts']['result_held_races'], 1)
        self.assertEqual(report['counts']['womens_excluded_races'], 1)
        self.assertEqual(report['counts']['mens_races'], 2)
        self.assertEqual(report['counts']['mens_numeric_finishes'], 3)
        self.assertEqual(report['counts']['unique_mens_registration_venue_pairs'], 2)
        self.assertEqual(report['counts']['strict_history_held_races'], 1)
        self.assertEqual(report['counts']['strict_fit_races'], 1)
        self.assertEqual(report['counts']['strict_fit_numeric_finishes'], 2)
        self.assertNotIn(registrations[0], json.dumps(report))
        self.assertNotIn(prefix + '01', json.dumps(report))

    def test_only_verified_known_mens_starts_contribute_to_venue_support(self):
        def store_for_day(_, day, **kwargs):
            self.assertEqual(kwargs, {'index_commit': audit.ARCHIVE_PIN, 'reuse_owner_key': True})
            venue = '11' if day == '2026-11-23' else '12'
            race_ids = [day.replace('-', '') + venue + number for number in ('01', '02', '03', '04')]
            unmatched = day.replace('-', '') + venue + '05'
            return Mock(day=day, head=audit.ARCHIVE_PIN, index_commit=audit.ARCHIVE_PIN,
                        index={'originals': {rid: {'race_id': rid, 'evidence_sha256': 'a' * 64}
                                             for rid in (*race_ids, unmatched)},
                               'results': {rid: [{'evidence_sha256': 'b' * 64}] for rid in race_ids}})

        primary, finished, retired = '012345', '012346', '012347'
        finishes = {1: (primary, 'FINISHED', 1), 2: (finished, 'FINISHED', 2), 3: (retired, 'FALL_DNF', None)}

        def latest(_, original, revisions, private, now):
            if original['race_id'].endswith('04'):
                raise ValueError('RAW_PRIVATE_ERROR_012345')
            return finishes

        def card_class(_, original, returned, private):
            self.assertEqual(returned, finishes)
            return {'01': 'S', '02': 'L1', '03': 'MIXED'}[original['race_id'][-2:]]

        days = ('2026-11-23', '2026-11-24')
        with (patch.object(audit, 'DAYS', days), patch.object(audit, 'EXPECTED_RACES', 8),
              patch.object(audit, 'EXPECTED_FINISHES', 16),
              patch.object(audit, 'SOURCE_INPUTS_SHA256', audit.digest(dict.fromkeys(days, 'c' * 64))),
              patch.object(audit.records, 'RecordStore', side_effect=store_for_day),
              patch.object(audit.history, 'archive_signature', return_value='c' * 64),
              patch.object(audit, '_prefetch'), patch.object(audit.history, '_latest_finishes', side_effect=latest),
              patch.object(audit, '_card_class', side_effect=card_class)):
            report = audit.run_audit(Path('.'), audit.ARCHIVE_PIN, b'key', now=datetime.now(timezone.utc))

        self.assertEqual(report['state'], 'AUDITED_RETAINED_SCOPE_WITH_HOLDS')
        self.assertEqual(report['counts']['indexed_originals'], 10)
        self.assertEqual(report['counts']['indexed_results'], 8)
        self.assertEqual(report['counts']['indexed_originals_without_result'], 2)
        self.assertEqual(report['counts']['authenticated_numeric_finishes'], 12)
        self.assertEqual(report['counts']['unique_mens_registration_venue_pairs'], 4)
        self.assertEqual(report['counts']['mens_numeric_finishes'], 4)
        self.assertEqual(report['counts']['result_held_races'], 2)
        self.assertEqual(report['counts']['class_held_races'], 2)
        self.assertEqual(report['counts']['womens_excluded_races'], 2)
        self.assertEqual(report['by_venue']['11']['numeric_finishes'], 2)
        self.assertEqual(report['by_class']['S']['races'], 2)
        self.assertEqual(report['source_expected_numeric_finishes'], 16)
        self.assertFalse(report['numeric_finish_count_matches_archive_projection'])
        for identifier in (*[primary, finished, retired], '202611231101'):
            self.assertNotIn(identifier, json.dumps(report))

    def test_mismatched_commit_is_rejected_before_opening_archive_or_key(self):
        with patch.object(audit.records, 'RecordStore') as store, self.assertRaises(ValueError):
            audit.run_audit(Path('.'), 'f' * 40, b'key', now=datetime.now(timezone.utc))
        store.assert_not_called()

    def test_mismatched_input_signatures_block_protected_replay(self):
        with (patch.object(audit.records, 'RecordStore', return_value=Mock(day=audit.DAYS[0])),
              patch.object(audit.history, 'archive_signature', return_value='b' * 64),
              patch.object(audit, '_prefetch') as prefetch, self.assertRaisesRegex(ValueError, 'SOURCE_SIGNATURE')):
            audit.run_audit(Path('.'), audit.ARCHIVE_PIN, b'key', now=datetime.now(timezone.utc))
        prefetch.assert_not_called()

    def test_class_uses_only_card_roster_bound_to_certified_result(self):
        metadata = {'race_id': '202611231101', 'cutoff_at': '2026-11-23T14:00:00+09:00'}
        args = dict(detail_raw=b'card', detail_sha256='d' * 64)
        store = Mock(day='2026-11-23')
        snapshot = {'race_id': metadata['race_id'], 'published_cutoff_at': metadata['cutoff_at'],
                    'competition': 'A1_A2', 'cutoff_source': {'bytes_sha256': args['detail_sha256']}}
        store.read.return_value = {'snapshot': snapshot, 'baseline_arguments': {'card_arguments': args}}
        finishes = {1: ('012345', 'FINISHED', 1), 2: ('012346', 'FINISHED', 2)}
        embedded = {'SJ0315': {'sensyuTypeInfo': [{'syaban': '1', 'sensyuRegistNo': '012345', 'kyuhan': 'Ａ級１班'},
                                                  {'syaban': '2', 'sensyuRegistNo': '012346', 'kyuhan': 'A級2班'}]}}
        with (patch.object(audit.receipt, '_body', return_value=object()),
              patch.object(audit.receipt, '_embedded', return_value=embedded)):
            self.assertEqual(audit._card_class(store, metadata, finishes, b'key'), 'A12')
            changed = dict(finishes)
            changed[2] = ('012347', 'FINISHED', 2)
            with self.assertRaises(ValueError):
                audit._card_class(store, metadata, changed, b'key')

    def test_workflow_audit_choice_rejects_combined_research_inputs(self):
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows/keirin-gorical-research.yml'
        text = workflow.read_text()
        self.assertIn('          - retained-mens-rider-venue\n', text)
        self.assertIn("id: official_replay\n        if: inputs.compare_line_formation_sensitivity != 'retained-mens-rider-venue'", text)
        audit_step = text.split('      - name: Audit registered', 1)[1].split('      - uses:', 1)[0]
        filter_expression = audit_step.split("jq -e '", 1)[1].split("' \"$GITHUB_EVENT_PATH\"", 1)[0]
        base = {'compare_line_formation_sensitivity': 'retained-mens-rider-venue',
                'index_commit': audit.ARCHIVE_PIN, 'official_replay_count': '12', 'screen_archive': 'false'}
        for changes, expected in (({}, 0), ({'day': '2026-11-22'}, 0), ({'day': audit.DAYS[0]}, 1),
                                  ({'audit_editorial_phase': 'true'}, 1),
                                  ({'official_replay_count': '96'}, 1)):
            with self.subTest(changes=changes):
                result = run(['jq', '-e', filter_expression], input=json.dumps({'inputs': base | changes}),
                             text=True, capture_output=True, check=False)
                self.assertEqual(result.returncode, expected)

    def test_audit_mode_routes_only_to_the_protected_job_and_rejects_screen_or_weather(self):
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows/keirin-gorical-research.yml'
        text = workflow.read_text()
        github = SimpleNamespace(event_name='workflow_dispatch', repository='haji84/RACE-AI',
                                 repository_id='1416489937', ref='refs/heads/main', ref_protected=True, run_attempt='1')
        inputs = dict(compare_line_formation_sensitivity='retained-mens-rider-venue', screen_archive=False,
                      weather_race_id='', weather_trial_run_id='', audit_editorial_phase=False,
                      audit_retained_phase=False, audit_prospective_checkpoints=False)

        def condition(block, indentation):
            folded = re.search(rf'^{indentation}if: >-\n((?:{indentation}  [^\n]*\n)+)', block, re.M).group(1)
            lines = [line.strip() for line in folded.splitlines()]
            return re.sub(r'!(?!=)', 'not ', ' '.join(lines).replace('&&', ' and ').replace('||', ' or '))

        def job_condition(name):
            block = re.search(rf'^  {name}:\n(.*?)(?=^  [\w-]+:\s*$|\Z)', text, re.M | re.S).group(1)
            return condition(block, '    ')

        def allowed(block, **changes):
            return eval(block, {'__builtins__': {}},
                        {'github': github, 'inputs': SimpleNamespace(**(inputs | changes)), 'startsWith': str.startswith})

        official = job_condition('official-replay')
        reject_step = text.split('      - name: Reject paired research outside official replay\n', 1)[1].split('        run:', 1)[0]
        reject = condition(reject_step, '        ')
        competing = [job_condition(name) for name in ('parameter-screen', 'weather-observation', 'weather-trial-score')]
        for changes in ({}, {'screen_archive': True}, {'weather_race_id': '202612057401'},
                        {'weather_trial_run_id': '12345678'}):
            with self.subTest(changes=changes):
                self.assertTrue(allowed(official, **changes))
                self.assertEqual(allowed(reject, **changes), bool(changes))
                self.assertFalse(any(allowed(guard, **changes) for guard in competing))
        self.assertTrue(allowed(official, compare_line_formation_sensitivity='false'))
        self.assertFalse(allowed(official, compare_line_formation_sensitivity='false', screen_archive=True))
        self.assertTrue(allowed(competing[0], compare_line_formation_sensitivity='false', screen_archive=True))
        self.assertTrue(allowed(competing[1], compare_line_formation_sensitivity='false', weather_race_id='202612057401'))
        self.assertTrue(allowed(competing[2], compare_line_formation_sensitivity='false', weather_trial_run_id='12345678'))
        github.ref_protected = False
        self.assertFalse(allowed(official))
