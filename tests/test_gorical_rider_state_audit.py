from copy import deepcopy
from datetime import datetime, timezone
from pathlib import PurePosixPath
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import official, rider_state_audit as audit
from race_ai.gorical.freeze import _slot
from race_ai.gorical.model import predict
from research.chatgpt_dt_r1.policy import digest
from tests.test_gorical_model import card


DAY = '2026-10-08'
RACE = '202610080104'
PRIOR_RACE = '202610070102'
AT = '2026-10-08T00:40:00+00:00'
PIN = 'c' * 40


def example():
    target = dict(card(), race_id=RACE, inputs_as_of=AT)
    meta = dict(race_id=RACE, cutoff_at=target['cutoff_at'])
    raw = dict(day='2026-10-07', race_id=PRIOR_RACE, venue_code='28',
               cutoff_at='2026-10-07T01:00:00+00:00', result_at='2026-10-07T01:20:00+00:00',
               source_admission_status='ADMITTED', result_admission_status='ADMITTED',
               official_result_authenticated=True, result_revision_evidence_sha256='a' * 64,
               source_original_evidence_sha256='d' * 64,
               riders=[dict(car=n, official_registration_id=f'{100+n:06d}', competition_points=90)
                       for n in range(1, 8)],
               result_rows=[dict(car=n, rank=8-n, status='FINISHED') for n in range(1, 8)])
    target['entrants'] = [dict(number=n, rider_id=f'official:{100+n:06d}') for n in range(1, 8)]
    rows = [official.official_history_record(raw, AT)]
    source = official.OfficialInputs(target, rows, dict(original_meta=meta, history_args=dict(history_records=[raw])))
    forecast = predict(target, rows, seed=411)
    payload = dict(race_id=RACE, day_jst=DAY, input_at=AT, cutoff_at=target['cutoff_at'],
                   source_record_sha256=digest(meta), forecast=forecast, forecast_sha256=digest(forecast),
                   archive_commit=PIN, code_commit='b' * 40)
    return payload, source


def revision_reader(source, *, finish_changed=False):
    current, = source.comparison_args['history_args']['history_records']
    prior = deepcopy(current)
    prior.update(result_at='2026-10-07T01:18:00+00:00', result_revision_evidence_sha256='e' * 64)
    if finish_changed:
        prior['result_rows'][0]['rank'], prior['result_rows'][1]['rank'] = (
            prior['result_rows'][1]['rank'], prior['result_rows'][0]['rank'])
    original = {'race_id': PRIOR_RACE}
    revisions = [
        {'observed_at': prior['result_at'], 'evidence_sha256': prior['result_revision_evidence_sha256']},
        {'observed_at': current['result_at'], 'evidence_sha256': current['result_revision_evidence_sha256']},
        {'observed_at': AT, 'evidence_sha256': 'f' * 64},
    ]
    store = SimpleNamespace(index={'originals': {PRIOR_RACE: original}, 'results': {PRIOR_RACE: revisions}})
    return Mock(_store=Mock(return_value=store), _latest=Mock(return_value=prior)), store, original, revisions


def exact_reader(source):
    rows = source.comparison_args['history_args']['history_records']
    store = SimpleNamespace(index={
        'originals': {row['race_id']: dict(race_id=row['race_id'],
                      evidence_sha256=row['source_original_evidence_sha256']) for row in rows},
        'results': {row['race_id']: [dict(race_id=row['race_id'], observed_at=row['result_at'],
                    evidence_sha256=row['result_revision_evidence_sha256'])] for row in rows},
    })
    return Mock(_store=Mock(return_value=store)), store


class GoricalRiderStateAuditTests(unittest.TestCase):
    def test_official_revision_changes_the_ability_in_the_frozen_forecast(self):
        payload, source = example()
        proof = audit._state_effect(payload, source)
        self.assertEqual(proof['training_races'], 1)
        self.assertEqual(proof['riders_with_history'], 7)
        self.assertGreater(proof['changed_ability_riders'], 0)
        self.assertEqual(proof['official_revision_sha256'], 'a' * 64)
        self.assertNotEqual(proof['with_result_state_sha256'], proof['without_result_state_sha256'])

    def test_audit_distinguishes_republished_results_from_material_corrections(self):
        payload, source = example()
        for changed in (False, True):
            with self.subTest(changed=changed):
                reader, store, original, revisions = revision_reader(source, finish_changed=changed)
                proof = audit._state_effect(payload, source, reader=reader)
                effect, = proof['revision_checks']
                self.assertEqual(effect['previous_revision_sha256'], 'e' * 64)
                self.assertEqual(effect['forecast_revision_sha256'], 'a' * 64)
                self.assertEqual(effect['model_facts_changed'], changed)
                self.assertEqual(bool(effect['riders_changed']), changed)
                self.assertEqual(effect['with_forecast_revision_state_sha256'], proof['with_result_state_sha256'])
                reader._latest.assert_called_once_with(
                    store, original, revisions[:1], audit.clock(revisions[0]['observed_at']))

    def test_audit_reconstructs_a_prior_strict_result_when_the_forecast_used_no_result(self):
        payload, source = example()
        reader, *_ = revision_reader(source)
        current, = source.comparison_args['history_args']['history_records']
        current['result_rows'][0].update(status='DNF', rank=None)
        source.history.clear()
        payload['forecast'] = predict(source.card, source.history, seed=411)
        proof = audit._state_effect(payload, source, reader=reader)
        self.assertEqual(proof['training_races'], 0)
        effect, = proof['revision_checks']
        self.assertTrue(effect['model_facts_changed'])
        self.assertTrue(effect['previous_revision_admitted'])
        self.assertFalse(effect['forecast_revision_admitted'])
        self.assertGreater(effect['riders_changed'], 0)

    def test_identical_copy_has_no_numeric_state_change_when_other_results_arrived_between_versions(self):
        payload, source = example()
        reader, *_ = revision_reader(source)
        history_records = source.comparison_args['history_args']['history_records']
        for offset in range(1, 7):
            day = f'2026-10-{7 - offset:02d}'
            row = deepcopy(history_records[0])
            row.update(race_id=f"{day.replace('-', '')}0102", day=day,
                       cutoff_at=f'{day}T00:30:00+00:00',
                       result_at=f'2026-10-07T01:19:{offset:02d}+00:00')
            for finish in row['result_rows']:
                finish['rank'] = (finish['rank'] + offset - 1) % 7 + 1
            history_records.append(row)
            source.history.append(official.official_history_record(row, AT))
        payload['forecast'] = predict(source.card, source.history, seed=411)
        result, = audit._state_effect(payload, source, reader=reader)['revision_checks']
        self.assertFalse(result['model_facts_changed'])
        self.assertEqual(result['riders_changed'], 0)
        self.assertEqual(result['with_previous_revision_state_sha256'], result['with_forecast_revision_state_sha256'])

    def test_audit_cannot_reassign_a_revision_or_use_one_at_the_forecast_clock(self):
        payload, source = example()
        reader, _, _, revisions = revision_reader(source)
        revisions.pop(0)
        self.assertEqual(audit._state_effect(payload, source, reader=reader)['revision_checks'], [])
        reader._latest.assert_not_called()

        reader, _, _, revisions = revision_reader(source)
        revisions[1]['evidence_sha256'] = 'b' * 64
        proof = audit._state_effect(payload, source, reader=reader)
        self.assertEqual(proof['revision_checks'], [])
        self.assertEqual(proof['revision_checks_held'], 1)
        self.assertGreater(proof['changed_ability_riders'], 0)
        reader._latest.assert_not_called()

    def test_exact_revision_removes_only_the_requested_input_even_with_a_newer_race(self):
        payload, source = example()
        current, = source.comparison_args['history_args']['history_records']
        later = deepcopy(current)
        later.update(race_id='202610070103', result_at='2026-10-07T01:50:00Z',
                     result_revision_evidence_sha256='9' * 64, source_original_evidence_sha256='8' * 64)
        source.comparison_args['history_args']['history_records'].append(later)
        source.history.append(official.official_history_record(later, AT))
        payload['forecast'] = predict(source.card, source.history, seed=411)

        reader, store = exact_reader(source)
        store.index['results'][PRIOR_RACE].append(dict(
            race_id=PRIOR_RACE, observed_at='2026-10-08T00:41:00Z', evidence_sha256='7' * 64))
        proof = audit._state_effect(payload, source, reader=reader, result_revision_sha256='a' * 64)
        selected = proof['selected_revision']
        self.assertEqual(selected['result_revision_sha256'], 'a' * 64)
        self.assertEqual(selected['result_available_at'], current['result_at'])
        self.assertEqual(proof['training_races'], 2)
        without = predict(source.card, [source.history[1]], seed=411)['rider_state']
        self.assertEqual(selected['without_result_state_sha256'], audit._sha(without))
        self.assertGreater(proof['changed_ability_riders'], 0)

    def test_exact_revision_rejects_wrong_clock_superseded_and_nonoverlapping_results(self):
        for case in ('wrong', 'future', 'same-clock', 'superseded', 'no-overlap', 'not-adopted', 'index-clock'):
            with self.subTest(case=case):
                payload, source = example()
                current, = source.comparison_args['history_args']['history_records']
                if case in ('future', 'same-clock'):
                    current['result_at'] = AT if case == 'same-clock' else '2026-10-08T00:40:01+00:00'
                if case == 'no-overlap':
                    for rider in current['riders']:
                        rider['official_registration_id'] = '99' + rider['official_registration_id'][2:]
                projected = official.official_history_record(current, AT)
                source.history[:] = [projected] if projected is not None and case != 'not-adopted' else []
                payload['forecast'] = predict(source.card, source.history, seed=411)
                reader, store = exact_reader(source)
                if case == 'superseded':
                    store.index['results'][PRIOR_RACE].append(dict(
                        race_id=PRIOR_RACE, observed_at='2026-10-07T01:50:00Z', evidence_sha256='9' * 64))
                elif case == 'index-clock':
                    store.index['results'][PRIOR_RACE][0]['observed_at'] = '2026-10-07T01:19:00Z'
                proof = audit._state_effect(payload, source, reader=reader,
                                            result_revision_sha256='9' * 64 if case == 'wrong' else 'a' * 64)
                self.assertIsNone(proof['selected_revision'])
                self.assertEqual(proof['changed_ability_riders'], 0)

    def test_exact_revision_validates_scope_and_reports_only_its_effect(self):
        payload, source = example()
        slot = _slot(DAY, RACE)
        for invalid, slots in (('a' * 64, None), ('A' * 64, [slot])):
            with self.subTest(invalid=invalid), patch.object(audit, 'RecordStore') as store:
                with self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_STATE_AUDIT_SELECTED_REVISION'):
                    audit.audit_rider_states('.', DAY, PIN, b'fixture', at=audit.clock(AT), slots=slots,
                                             result_revision_sha256=invalid)
                store.assert_not_called()
        current = SimpleNamespace(head=PIN, index={'originals': {RACE: {'cutoff_at': payload['cutoff_at']}}})
        origin = {'latest_server_evidence_at': '2026-10-08T00:43:00+00:00', 'evidence_sha256': '2' * 64}
        row = {'slot_sha256': slot}
        reader, _ = exact_reader(source)
        for selected in ('a' * 64, '9' * 64):
            admitted = selected.startswith('a')
            with (
                self.subTest(admitted=admitted),
                patch.object(audit, 'RecordStore', return_value=current),
                patch.object(audit, '_origin_paths', return_value=['retained/' + slot + '.origin.json']),
                patch.object(audit, 'verify_day_records', return_value=iter(((row, b'cipher', origin),))),
                patch.object(audit, '_verified_payload', return_value=(row, payload)),
                patch.object(audit, '_cmd', return_value=(0, '')),
                patch.object(audit, 'OfficialHistory', return_value=reader),
                patch.object(audit, 'VenueStore'),
                patch.object(audit, '_source_bundle', return_value=source),
            ):
                report, details = audit.audit_rider_states('.', DAY, PIN, b'fixture',
                    at=audit.clock('2026-10-08T00:44:00+00:00'), slots=[slot], result_revision_sha256=selected)
            self.assertEqual(report['counts']['selected_revision_admitted'], int(admitted))
            self.assertEqual(report['counts']['selected_revision_effect_forecasts'], int(admitted))
            self.assertEqual(report['counts']['selected_revision_ability_riders_changed'] > 0, admitted)
            self.assertEqual(report['holds'].get('selected_revision_not_admitted', 0), int(not admitted))
            self.assertEqual(report['state'], 'OFFICIAL_RESULT_STATE_EFFECT_VERIFIED' if admitted else 'HELD')
            self.assertEqual(report['selected_scope_sha256'], digest(
                dict(day=DAY, slots=[slot], result_revision_sha256=selected)))
            self.assertNotIn(selected, str(report))
            self.assertNotIn(slot, str(report))
            self.assertEqual(report['details_sha256'], digest(details['records']))

    def test_held_clock_input_and_forecast_mismatches_are_not_admitted(self):
        original, source = example()
        altered = deepcopy(original)
        altered['forecast']['rider_state']['1']['baseline'] += .5
        wrong_training = deepcopy(original)
        wrong_training['forecast']['training_sha256'] = 'd' * 64
        for payload in (altered, wrong_training, dict(original, source_record_sha256='d' * 64)):
            with self.subTest(body=payload['source_record_sha256']), self.assertRaises(ValueError):
                audit._state_effect(payload, source)
        late = deepcopy(source)
        late.history[0]['available_at'] = AT
        with self.assertRaises(ValueError):
            audit._state_effect(original, late)

    def test_audit_uses_only_the_fixed_number_of_retained_slots(self):
        original_meta = {f'2026100801{n:02}': {'cutoff_at': f'2026-10-08T{n:02}:00:00Z'}
                         for n in range(1, 10)}
        paths = [str(PurePosixPath('retained', _slot(DAY, race) + '.origin.json'))
                 for race in reversed(tuple(original_meta)[1:])]
        with patch.object(audit, '_origin_paths', return_value=paths):
            slots = audit._earliest_retained('.', PIN, DAY, original_meta)
            nightly = audit._earliest_retained('.', PIN, DAY, original_meta, limit=2)
        self.assertEqual(slots, tuple(_slot(DAY, race) for race in tuple(original_meta)[1:1+audit.AUDIT_LIMIT]))
        self.assertEqual(nightly, slots[:2])

    def test_audit_never_uses_a_future_day(self):
        with self.assertRaises(ValueError):
            audit.audit_rider_states('.', '2026-10-09', PIN, b'fixture',
                                     at=datetime(2026, 10, 8, tzinfo=timezone.utc))

    def test_audit_enforces_the_maximum_read_budget(self):
        for limit in (0, audit.AUDIT_LIMIT + 1, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                audit.audit_rider_states('.', DAY, PIN, b'fixture',
                    at=datetime(2026, 10, 8, tzinfo=timezone.utc), limit=limit)

    def test_explicit_scope_rejects_invalid_slot_lists_before_opening_the_archive(self):
        slot = _slot(DAY, RACE)
        other = _slot(DAY, '202610080101')
        cases = (((), 1), ((slot, slot), 2), ((slot, other), 1),
                 ((slot.upper(),), 1), ((None,), 1), (slot, 1))
        for selection, limit in cases:
            with self.subTest(selection=selection, limit=limit), patch.object(audit, 'RecordStore') as store:
                with self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_STATE_AUDIT_SLOTS'):
                    audit.audit_rider_states('.', DAY, PIN, b'fixture',
                                             at=audit.clock(AT), limit=limit, slots=selection)
                store.assert_not_called()

    def test_explicit_scope_rejects_an_unretained_or_wrong_day_slot(self):
        slot = _slot(DAY, RACE)
        unretained = _slot(DAY, '202610080101')
        wrong_day = _slot('2026-10-07', PRIOR_RACE)
        current = SimpleNamespace(head=PIN, index={'originals': {
            RACE: {'cutoff_at': '2026-10-08T01:00:00Z'},
            '202610080101': {'cutoff_at': '2026-10-08T00:59:00Z'},
        }})
        for missing in (unretained, wrong_day):
            with (
                self.subTest(missing=missing),
                patch.object(audit, 'RecordStore', return_value=current),
                patch.object(audit, '_origin_paths', return_value=['retained/' + slot + '.origin.json',
                                                                   'retained/' + wrong_day + '.origin.json']),
                patch.object(audit, 'verify_day_records') as verify,
            ):
                with self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_STATE_AUDIT_SLOT_NOT_RETAINED'):
                    audit.audit_rider_states('.', DAY, PIN, b'fixture', at=audit.clock(AT), slots=(slot, missing))
                verify.assert_not_called()

    def test_explicit_scope_requires_verified_originals_for_every_slot(self):
        slot = _slot(DAY, RACE)
        current = SimpleNamespace(head=PIN, index={'originals': {RACE: {'cutoff_at': '2026-10-08T01:00:00Z'}}})
        row = dict(slot_sha256=slot)
        cases = (
            (),
            ((row, b'cipher-fixture', {'latest_server_evidence_at': AT}),),
            ((row, b'cipher-fixture', {'latest_server_evidence_at': '2026-10-08T00:20:00Z'}),),
        )
        for verified in cases:
            with (
                self.subTest(verified=bool(verified)),
                patch.object(audit, 'RecordStore', return_value=current),
                patch.object(audit, '_origin_paths', return_value=['retained/' + slot + '.origin.json']),
                patch.object(audit, 'verify_day_records', return_value=iter(verified)),
                patch.object(audit, '_verified_payload', side_effect=ValueError('FIXTURE_BAD_CIPHER')),
                patch.object(audit, 'VenueStore'),
            ):
                with self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_STATE_AUDIT_SLOT_NOT_VERIFIED'):
                    audit.audit_rider_states('.', DAY, PIN, b'fixture', at=audit.clock(AT), slots=(slot,))

    def test_independent_audit_uses_the_producer_index_and_original_input_clock(self):
        payload, source = example()
        index = 'd' * 40
        slot = _slot(DAY, RACE)
        earlier_race = '202610080101'
        earlier_slot = _slot(DAY, earlier_race)
        current = SimpleNamespace(head=index, index={'originals': {
            RACE: {'cutoff_at': payload['cutoff_at']},
            earlier_race: {'cutoff_at': '2026-10-08T00:50:00Z'},
        }})
        saved = SimpleNamespace(head=PIN)
        origin = dict(latest_server_evidence_at='2026-10-08T00:43:00+00:00', evidence_sha256='b' * 64)
        item = (dict(slot_sha256=slot), b'cipher-fixture', origin)
        for changed in (False, True):
            with self.subTest(changed=changed):
                reader, *_ = revision_reader(source, finish_changed=changed)
                with (
                    patch.object(audit, 'RecordStore', side_effect=(current, saved)) as open_store,
                    patch.object(audit, '_origin_paths', return_value=[
                        'retained/' + earlier_slot + '.origin.json', 'retained/' + slot + '.origin.json']),
                    patch.object(audit, 'verify_day_records', return_value=iter((item,))) as verify,
                    patch.object(audit, '_verified_payload', return_value=(item[0], payload)),
                    patch.object(audit, '_cmd', return_value=(0, '')) as git,
                    patch.object(audit, 'OfficialHistory', return_value=reader),
                    patch.object(audit, 'VenueStore'),
                    patch.object(audit, '_source_bundle', return_value=source) as load_source,
                ):
                    receipt, private = audit.audit_rider_states('.', DAY, index, b'fixture',
                        at=datetime(2026, 10, 8, 0, 44, tzinfo=timezone.utc), limit=1, slots=[slot])
                self.assertEqual(receipt['state'], 'OFFICIAL_RESULT_STATE_EFFECT_VERIFIED')
                self.assertEqual(receipt['counts']['verified_originals'], 1)
                self.assertEqual(receipt['counts']['states_changed_by_official_result'], 1)
                self.assertEqual(receipt['counts']['result_revision_pairs_read_back'], 1)
                self.assertEqual(receipt['counts']['equivalent_revisions_preserving_states'], int(not changed))
                self.assertEqual(receipt['counts']['material_result_revision_pairs_changing_states'], int(changed))
                self.assertEqual(receipt['selected_scope_sha256'], digest(dict(day=DAY, slots=[slot])))
                self.assertEqual(receipt['details_sha256'], digest(private['records']))
                self.assertNotIn('official_revision_sha256', receipt)
                self.assertNotIn(slot, str(receipt))
                self.assertNotIn('e' * 64, str(receipt))
                self.assertEqual([call.kwargs['index_commit'] for call in open_store.call_args_list], [index, PIN])
                self.assertEqual(verify.call_args.kwargs['slots'], (slot,))
                self.assertEqual(git.call_args.args[-2:], (PIN, index))
                self.assertIs(load_source.call_args.args[0], saved)
                self.assertEqual(load_source.call_args.kwargs['at'], AT)
