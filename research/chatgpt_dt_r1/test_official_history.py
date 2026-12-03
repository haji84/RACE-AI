"""Synthetic encrypted-archive boundaries for DT-R1's official prior form."""
from copy import deepcopy
from datetime import date, datetime
from hashlib import sha256
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_nationwide_cipher_history import GitCipherFetchTimeout
from research.chatgpt_dt_r1 import official_history, official_inputs
from research.chatgpt_dt_r1.features import FEATURE_INDEX
from research.chatgpt_dt_r1.official_phase_source_audit import OfficialPhaseFieldAudit
from research.chatgpt_dt_r1.policy import digest
from tests.test_keirin_learned_official_inputs import _original


DAY, AT = '2030-01-15', '2030-01-15T02:01:00+00:00'
PRIOR = '2030-01-14'
HEAD = 'a' * 40


def stamp(day, time):
    return day + 'T' + time + ':00+00:00'


def prior_race(target, day=PRIOR, number='01'):
    original = deepcopy(target)
    race_id = day.replace('-', '') + target['race_id'][8:10] + number
    original.update(race_id=race_id, day_jst=day, producer_run_id='1', producer_commit='b' * 40)
    # Move the native profile/card evidence clocks together onto the prior date.
    snapshot = original['snapshot']
    snapshot.update(race_id=race_id, as_of=stamp(day, '02:00'), published_cutoff_at=stamp(day, '03:00'))
    for page in [*snapshot['source_pages'], snapshot['cutoff_source']]:
        page['captured_at'] = stamp(day, '02:00')
    original['baseline']['published_cutoff_at'] = snapshot['published_cutoff_at']
    field = [dict(car=r['car'], registration_id=r['athlete_id']) for r in snapshot['riders']]
    proof = original['origin_receipts']['baseline_origin']
    proof.update(race_id=race_id, official_cutoff_at=snapshot['published_cutoff_at'],
                 latest_server_evidence_at=stamp(day, '02:01'), minimum_margin_seconds=65)
    for i, role in enumerate(('producer', 'readback'), 1):
        proof.update({role + '_archive_sha256': str(i) * 64, role + '_commit': 'b' * 40,
                      role + '_run_id': i, role + '_job_id': i, role + '_artifact_id': i})
    proof['evidence_sha256'] = digest({k: v for k, v in proof.items() if k != 'evidence_sha256'})
    meta = dict(race_id=race_id, cutoff_at=snapshot['published_cutoff_at'], observed_at=stamp(day, '02:02'),
                producer_run_id='1', producer_commit='b' * 40, baseline_cipher_sha256='a' * 64,
                evidence_sha256='2' * 64)
    result = dict(schema='RACE_AI_KEIRIN_OFFICIAL_SP_FINAL_ORDER_V1', race_id=race_id, status='FINAL_NORMAL',
                  refund_status='NONE', official_cutoff_at=snapshot['published_cutoff_at'],
                  source_updated_at=stamp(day, '04:00'), observed_at=stamp(day, '04:01'), source_sha256='3' * 64,
                  starters=field, finishes=[dict(r, status='FINISHED', place=i) for i, r in enumerate(field, 1)])
    replay = dict(official_result=result, origin_receipts=original.pop('origin_receipts'),
                  arms={'rival-private': 'must not be included'})
    first = dict(race_id=race_id, observed_at=stamp(day, '04:02'), evidence_sha256='4' * 64)
    return race_id, original, meta, replay, first


class OfficialHistoryTests(unittest.TestCase):
    def setUp(self):
        self.payload, self.target = _original()
        self.scope = SimpleNamespace(head=HEAD, day=DAY, repo='existing-authorized-reader')
        self.indexes, self.replays, self.captures = {}, {}, {}
        self.stub_archive = patch.object(records, 'RecordStore', side_effect=self.read_day).start()
        self.stub_replay = patch.object(records, '_replay_saved_result', side_effect=self.replay).start()
        self.addCleanup(patch.stopall)
        self.history = official_history.OfficialHistory(self.scope, b'fixture-only')

    def read_day(self, repo, day, *, index_commit, reuse_owner_key=False):
        self.assertEqual((repo, index_commit), (self.scope.repo, HEAD))
        self.assertLess(day, DAY)
        return SimpleNamespace(head=index_commit, day=day, index_commit=index_commit,
                               index=self.indexes.get(day, dict(originals={}, results={})))

    def test_prior_store_reuses_the_key_only_at_the_fixed_archive(self):
        prior = self.history._store(PRIOR)
        self.assertEqual((prior.head, prior.day), (HEAD, PRIOR))
        self.assertIs(prior, self.history._store(PRIOR))
        self.stub_archive.assert_called_once_with(
            self.scope.repo, PRIOR, index_commit=HEAD, reuse_owner_key=True)

    def replay(self, store, original_meta, revision, pem, *, strict_archive_reads=False):
        self.assertEqual(pem, b'fixture-only')
        self.assertTrue(strict_archive_reads)
        original, replay = self.replays[revision['race_id'], revision['evidence_sha256']]
        self.assertEqual(original_meta['race_id'], original['race_id'])
        capture = self.captures.get(revision['evidence_sha256'], {})
        return deepcopy(original), deepcopy(replay), deepcopy(capture)

    def add(self, race, *, versions=()):
        rid, original, meta, replay, first = race
        index = self.indexes.setdefault(original['day_jst'], dict(originals={}, results={}))
        index['originals'][rid] = meta
        index['results'][rid] = [first, *(version for version, _ in versions)]
        self.replays[rid, first['evidence_sha256']] = original, replay
        for version, corrected in versions:
            self.replays[rid, version['evidence_sha256']] = original, corrected

    def test_correction_after_input_clock_is_not_read_and_reproduction_is_deterministic(self):
        race = prior_race(self.target)
        late = dict(race[-1], observed_at=stamp(DAY, '02:02'), evidence_sha256='5' * 64)
        self.add(race, versions=[(late, None)])
        args = self.history.arguments(self.payload, self.target, AT)
        rows = args['history_records']
        self.assertEqual(len(rows), 1)
        row, = rows
        self.assertEqual((row['available_at'], row['source_verified_at'], row['result_at']),
                         (stamp(PRIOR, '02:00'), stamp(PRIOR, '02:01'), stamp(PRIOR, '04:02')))
        self.assertTrue(all(r['half_lap_seconds'] is None and r['sb_mark'] is None for r in row['result_rows']))
        forecast_input = official_inputs.prepare(self.payload, self.target, prediction_at=AT, **args,
            source_verifier=lambda packet: dict(verified=True, independent=True, verifier='synthetic',
                payload_sha256=digest(packet), receipt_sha256='6' * 64))
        self.assertEqual(forecast_input['features'][0, FEATURE_INDEX['history_missing']], 0)
        self.assertNotIn('rival-private', str(rows))
        self.assertEqual(self.history.arguments(self.payload, self.target, AT)['history_records'], rows)
        self.stub_replay.assert_called_once()

    def test_research_lookback_replays_the_exact_added_days_and_target_clock(self):
        recent = prior_race(self.target)
        eight_days = prior_race(self.target, '2030-01-07')
        fourteen_days = prior_race(self.target, '2030-01-01')
        fifteen_days = prior_race(self.target, '2029-12-31')
        late = prior_race(self.target, '2030-01-06')
        late[-1]['observed_at'] = stamp(DAY, '02:02')
        version_after_target = dict(eight_days[-1], observed_at=stamp(DAY, '02:02'), evidence_sha256='7' * 64)
        for race in (recent, fourteen_days, fifteen_days, late):
            self.add(race)
        self.add(eight_days, versions=[(version_after_target, None)])
        target = official_inputs.verification_payload(self.payload, self.target, prediction_at=AT)['normalized_input']

        ordinary = self.history.arguments(self.payload, self.target, AT)
        explicit = self.history._arguments_for_target(target, AT, lookback_days=7)
        extended = self.history._arguments_for_target(target, AT, lookback_days=14)
        self.assertEqual([row['race_id'] for row in ordinary['history_records']], [recent[0]])
        self.assertEqual(explicit['history_records'], ordinary['history_records'])
        self.assertEqual([row['race_id'] for row in extended['history_records']],
                         [fourteen_days[0], eight_days[0], recent[0]])
        self.assertEqual([call.args[1]['race_id'] for call in self.stub_replay.call_args_list],
                         [recent[0], fourteen_days[0], eight_days[0]])
        days = [call.args[1] for call in self.stub_archive.call_args_list]
        self.assertEqual(len(days), len(set(days)))
        self.assertNotIn('2029-12-31', days)

        authenticated, receipt = official_inputs._history(
            extended['history_records'], target, AT, extended['history_verifier'])
        self.assertEqual(authenticated, extended['history_records'])
        self.assertEqual(receipt['status'], 'INDEPENDENTLY_VERIFIED')
        for unsupported in (True, 7.0, 13, 21, '14'):
            with self.subTest(unsupported=unsupported), self.assertRaises(ValueError):
                self.history._arguments_for_target(target, AT, lookback_days=unsupported)

    def test_expanded_receipt_has_a_distinct_scope_for_identical_history(self):
        self.add(prior_race(self.target))
        target = official_inputs.verification_payload(self.payload, self.target, prediction_at=AT)['normalized_input']
        ordinary = self.history._arguments_for_target(target, AT)
        extended = self.history._arguments_for_target(target, AT, lookback_days=14)
        self.assertEqual(extended['history_records'], ordinary['history_records'])
        packet = dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=AT,
                      target_race_id=target['race_id'], target_input_sha256=target['input_sha256'],
                      identity_namespace=official_inputs.IDENTITY_NAMESPACE, history_records=ordinary['history_records'])
        original = ordinary['history_verifier'](packet)
        binding = dict(policy=official_history.POLICY, archive_commit=HEAD, payload_sha256=digest(packet))
        self.assertEqual(original['receipt_sha256'], digest(binding))
        expanded = extended['history_verifier'](packet)
        self.assertEqual(expanded['receipt_sha256'], digest(dict(binding,
            selection_policy='DT_R1_OFFICIAL_BOUNDED_RESEARCH_LOOKBACK_V1', lookback_days=14)))
        self.assertNotEqual(expanded['receipt_sha256'], original['receipt_sha256'])
        self.assertEqual(self.history.arguments(self.payload, self.target, AT)['history_verifier'](packet), original)
        self.stub_replay.assert_called_once()

    def test_authenticated_roster_preselection_preserves_history_and_falls_back_on_unknown(self):
        included = prior_race(self.target)
        disjoint = prior_race(self.target, number='02')
        unknown = prior_race(self.target, number='03')
        future = prior_race(self.target, number='04')
        for race, new_digest in ((disjoint, '7'), (unknown, '8'), (future, '9')):
            race[2]['evidence_sha256'] = new_digest * 64
        for roster in (disjoint[1]['snapshot']['riders'], disjoint[3]['official_result']['starters'],
                       disjoint[3]['official_result']['finishes']):
            for index, rider in enumerate(roster, 1):
                key = 'athlete_id' if 'athlete_id' in rider else 'registration_id'
                rider[key] = f'{123450 + index:06d}'
        future[-1]['observed_at'] = stamp(DAY, '02:02')
        for race in (included, disjoint, unknown, future):
            self.add(race)
        target = official_inputs.verification_payload(self.payload, self.target, prediction_at=AT)['normalized_input']
        expected = self.history._arguments_for_target(target, AT)
        self.assertEqual([row['race_id'] for row in expected['history_records']], [included[0], unknown[0]])
        self.assertEqual(self.stub_replay.call_count, 3)
        self.stub_replay.reset_mock()
        selected = official_history.OfficialHistory(self.scope, b'fixture-only', preselect_by_verified_roster=True)
        by_race = {race[0]: race[1] for race in (included, disjoint)}

        def read_original(meta, key):
            self.assertEqual(key, b'fixture-only')
            if meta['race_id'] == unknown[0]:
                raise KeyError('malformed fixture')
            return by_race[meta['race_id']]

        prior_store = selected._store(PRIOR)
        with patch.object(prior_store, 'read', create=True, side_effect=read_original) as read, \
                patch.object(official_history.archive, 'prefetch_pinned_blobs') as prefetch:
            actual = selected._arguments_for_target(target, AT)
            self.assertEqual(actual['history_records'], expected['history_records'])
            requested = [call.args[0]['race_id'] for call in read.call_args_list]
            self.assertEqual(requested, [included[0], disjoint[0], unknown[0]])
            replayed = [call.args[1]['race_id'] for call in self.stub_replay.call_args_list]
            self.assertEqual(replayed, [included[0], unknown[0]])
            warmed = set().union(*(call.args[2] for call in prefetch.call_args_list))
            self.assertNotIn(official_history.archive._refs(disjoint[0])[0], warmed)
            self.assertIn(official_history.archive._refs(included[0])[0], warmed)
            other = dict(target, riders=[{'official_registration_id': '123451'}])
            result = selected._arguments_for_target(other, AT)
            self.assertEqual([row['race_id'] for row in result['history_records']], [disjoint[0]])
            self.assertEqual(read.call_count, 3)
        packet = dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=AT,
                      target_race_id=target['race_id'], target_input_sha256=target['input_sha256'],
                      identity_namespace=official_inputs.IDENTITY_NAMESPACE, history_records=actual['history_records'])
        self.assertEqual(actual['history_verifier'](packet), expected['history_verifier'](packet))

    def native_capture(self, race, *, renderer=True, corrupt_registration=False, wrong_digest=False,
                       timing_values=None, back_marks=None):
        final = race[-2]['official_result']
        rows = [dict(syaban=str(rider['car']), sensyuRegistNo=rider['registration_id'],
                     tyaku=str(rider['place'] or ''), kojinStateItemSubData=[],
                     agari='１２．４０' if i == 0 else 'NaN' if i == 2 else '11.9', back='B' if i == 0 else '')
                for i, rider in enumerate(final['finishes'])]
        if timing_values is None:
            final['finishes'][1]['status'] = 'FALL_FINISHED'
            rows[1]['kojinStateItemSubData'] = [{'kojinState': '落車'}]
            rows[3].pop('agari')
            final['finishes'][-1].update(status='OTHER_DNF', place=None)
            rows[-1].update(tyaku='', kojinStateItemSubData=[{'kojinState': '棄権'}])
        else:
            for i, row in enumerate(rows):
                if i < len(timing_values):
                    row['agari'] = timing_values[i]
                else:
                    row.pop('agari')
        if back_marks is not None:
            for row, marker in zip(rows, back_marks):
                row['back'] = marker
        if corrupt_registration:
            rows[0]['sensyuRegistNo'] = '000000'
        script = '/sp/static/js/SJ0326_v.js' if renderer else '/sp/static/js/SJ0326_other.js'
        raw = (f'<html><head><script src="{script}"></script></head><body><script>var jsonData = {{}};'
               "jsonData['SJ0326'] = " + json.dumps(dict(resultCd=0, tyakujyunItemSubData=rows)) +
               ';</script></body></html>').encode()
        final['source_sha256'] = '0' * 64 if wrong_digest else sha256(raw).hexdigest()
        self.captures[race[-1]['evidence_sha256']] = {'raw_result': raw}

    def test_paired_half_lap_reuses_one_authentication_with_identical_projections(self):
        race = prior_race(self.target)
        self.native_capture(race)
        late = dict(race[-1], observed_at=stamp(DAY, '02:02'), evidence_sha256='5' * 64)
        self.add(race, versions=[(late, None)])
        control = official_history.OfficialHistory(self.scope, b'fixture-only', include_half_lap=True)
        expected = [history.arguments(self.payload, self.target, AT)
                    for history in (self.history, control)]
        self.stub_replay.reset_mock()
        baseline = official_history.OfficialHistory(self.scope, b'fixture-only')
        half_lap = baseline.with_half_lap(self.scope)
        for history, prior in zip((baseline, half_lap), expected):
            pair = history.arguments(self.payload, self.target, AT)
            self.assertEqual(pair['history_records'], prior['history_records'])
            target = official_inputs.verification_payload(self.payload, self.target, prediction_at=AT)['normalized_input']
            proof = dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=AT,
                         target_race_id=target['race_id'], target_input_sha256=target['input_sha256'],
                         identity_namespace=official_inputs.IDENTITY_NAMESPACE, history_records=pair['history_records'])
            self.assertEqual(pair['history_verifier'](proof), prior['history_verifier'](proof))
        self.stub_replay.assert_called_once()

    def test_failed_half_lap_projection_leaves_paired_baseline_authenticated(self):
        race = prior_race(self.target)
        self.native_capture(race)
        self.add(race)
        half_lap = self.history.with_half_lap(self.scope)
        with patch.object(official_history, 'verified_half_laps', side_effect=RuntimeError('fixture parser failure')):
            baseline = self.history.arguments(self.payload, self.target, AT)
            comparison = half_lap.arguments(self.payload, self.target, AT)
        row, = baseline['history_records']
        self.assertTrue(all(finish['half_lap_seconds'] is None for finish in row['result_rows']))
        self.assertEqual(comparison['history_records'], [])
        self.stub_replay.assert_called_once()

    def test_opt_in_projects_only_the_same_verified_subject_at_available_clock(self):
        race = prior_race(self.target)
        self.native_capture(race)
        late = dict(race[-1], observed_at=stamp(DAY, '02:02'), evidence_sha256='5' * 64)
        self.add(race, versions=[(late, None)])
        self.add(prior_race(self.target, DAY, '02'))
        self.add(prior_race(self.target, '2030-01-16', '03'))
        timed = official_history.OfficialHistory(self.scope, b'fixture-only', include_half_lap=True)
        args = timed.arguments(self.payload, self.target, AT)
        row, = args['history_records']
        self.assertEqual(row['result_rows'][0]['half_lap_seconds'], 12.4)
        self.assertTrue(all(rider['half_lap_seconds'] is None for rider in row['result_rows'][1:4]))
        self.assertIsNone(row['result_rows'][-1]['half_lap_seconds'])
        self.assertTrue(all(rider['sb_mark'] is None and rider['final_lap_seconds'] is None
                            for rider in row['result_rows']))
        self.assertEqual(row['riders'][0]['official_registration_id'],
                         race[-2]['official_result']['finishes'][0]['registration_id'])
        projected = official_inputs.verification_payload(self.payload, self.target, prediction_at=AT)['normalized_input']
        packet = dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=AT, target_race_id=projected['race_id'],
                      target_input_sha256=projected['input_sha256'], identity_namespace=official_inputs.IDENTITY_NAMESPACE,
                      history_records=args['history_records'])
        timed_receipt = args['history_verifier'](packet)
        featured = official_inputs.prepare(self.payload, self.target, prediction_at=AT, **args,
            source_verifier=lambda packet: dict(verified=True, independent=True, verifier='synthetic',
                payload_sha256=digest(packet), receipt_sha256='6' * 64))
        self.assertGreater(featured['features'][0, FEATURE_INDEX['history_half_lap_mean']], 0.)
        self.assertEqual(featured['features'][0, FEATURE_INDEX['history_final_lap_mean']], 0.)
        self.assertEqual(featured['features'][0, FEATURE_INDEX['history_sb_missing']], 1.)
        self.assertEqual(timed_receipt['receipt_sha256'], digest(dict(
            policy=official_history.HALF_LAP_POLICY, archive_commit=HEAD, payload_sha256=digest(packet))))
        ordinary = self.history.arguments(self.payload, self.target, AT)
        ordinary_row, = ordinary['history_records']
        self.assertTrue(all(rider['half_lap_seconds'] is None for rider in ordinary_row['result_rows']))
        ordinary_receipt = ordinary['history_verifier'](dict(packet, history_records=ordinary['history_records']))
        self.assertNotEqual(ordinary_receipt['verifier'], timed_receipt['verifier'])
        self.assertNotEqual(ordinary_receipt['receipt_sha256'], timed_receipt['receipt_sha256'])
        self.assertEqual(self.stub_replay.call_count, 2)

    def test_invalid_capture_bindings_leave_only_finish_history(self):
        for fault in ('wrong_digest', 'corrupt_registration', 'renderer', 'absent'):
            with self.subTest(fault=fault):
                race = prior_race(self.target)
                if fault == 'renderer':
                    self.native_capture(race, renderer=False)
                elif fault == 'absent':
                    self.captures.clear()
                else:
                    self.native_capture(race, **{fault: True})
                self.add(race)
                history = official_history.OfficialHistory(self.scope, b'fixture-only',
                                                            include_half_lap=True, include_back=True)
                row, = history.arguments(self.payload, self.target, AT)['history_records']
                self.assertEqual(row['result_rows'][0]['rank'], 1)
                self.assertTrue(all(rider['half_lap_seconds'] is None for rider in row['result_rows']))
                self.assertIsNone(row['official_back_leader_car'])

    def test_back_is_a_verified_checkpoint_not_a_finish_or_start_marker(self):
        race = prior_race(self.target)
        self.native_capture(race, back_marks=('', 'B'))
        late = dict(race[-1], observed_at=stamp(DAY, '02:02'), evidence_sha256='5' * 64)
        self.add(race, versions=[(late, None)])
        self.add(prior_race(self.target, DAY, '02'))
        self.add(prior_race(self.target, '2030-01-16', '03'))
        history = official_history.OfficialHistory(self.scope, b'fixture-only', include_back=True)
        args = history.arguments(self.payload, self.target, AT)
        row, = args['history_records']
        self.assertEqual(row['official_back_leader_car'], row['result_rows'][1]['car'])
        self.assertTrue(all(r['sb_mark'] is None and r['half_lap_seconds'] is None for r in row['result_rows']))
        target = official_inputs.verification_payload(self.payload, self.target, prediction_at=AT)['normalized_input']
        packet = dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=AT, target_race_id=target['race_id'],
                      target_input_sha256=target['input_sha256'], identity_namespace=official_inputs.IDENTITY_NAMESPACE,
                      history_records=args['history_records'])
        receipt = args['history_verifier'](packet)
        self.assertEqual(receipt['verifier'], 'official-archive-back-replay')
        self.assertEqual(receipt['receipt_sha256'], digest(dict(
            policy=official_history.BACK_POLICY, archive_commit=HEAD, payload_sha256=digest(packet))))
        self.stub_replay.assert_called_once()
        ordinary, = self.history.arguments(self.payload, self.target, AT)['history_records']
        self.assertEqual(ordinary, {key: value for key, value in row.items() if key != 'official_back_leader_car'})
        both = official_history.OfficialHistory(self.scope, b'fixture-only', include_half_lap=True, include_back=True)
        combined = both.arguments(self.payload, self.target, AT)
        combined_packet = dict(packet, history_records=combined['history_records'])
        combined_receipt = combined['history_verifier'](combined_packet)
        self.assertEqual(combined_receipt['verifier'], 'official-archive-back-half-lap-replay')
        self.assertEqual(combined_receipt['receipt_sha256'], digest(dict(
            policy=official_history.BACK_HALF_LAP_POLICY, archive_commit=HEAD, payload_sha256=digest(combined_packet))))

    def test_unadvanced_conflict_withholds_back_until_an_authenticated_new_revision(self):
        race = prior_race(self.target)
        self.native_capture(race)
        conflict = dict(race[-1], observed_at=stamp(PRIOR, '04:04'), evidence_sha256='5' * 64)
        other = deepcopy(race[-2])
        other['official_result']['observed_at'] = stamp(PRIOR, '04:03')
        self.native_capture((*race[:3], other, conflict), back_marks=('', 'B'))
        later = dict(race[-1], observed_at=stamp(DAY, '02:02'), evidence_sha256='6' * 64)
        valid = deepcopy(other)
        valid['official_result'].update(source_updated_at=stamp(PRIOR, '04:05'), observed_at=stamp(DAY, '02:01'))
        self.native_capture((*race[:3], valid, later), back_marks=('', 'Ｂ'))
        # Vary verified source bytes for the advanced correction.
        self.assertNotEqual(other['official_result']['source_sha256'], valid['official_result']['source_sha256'])
        self.add(race, versions=[(conflict, other), (later, valid)])
        history = official_history.OfficialHistory(self.scope, b'fixture-only',
                                                    include_half_lap=True, include_back=True)
        row, = history.arguments(self.payload, self.target, AT)['history_records']
        self.assertEqual(self.stub_replay.call_count, 2)
        self.assertIsNone(row['official_back_leader_car'])
        self.assertEqual((row['result_rows'][0]['rank'], row['result_rows'][0]['half_lap_seconds']), (1, 12.4))
        self.assertEqual(row['result_revision_evidence_sha256'], conflict['evidence_sha256'])
        corrected, = history.arguments(self.payload, self.target, stamp(DAY, '02:03'))['history_records']
        self.assertEqual(corrected['official_back_leader_car'], corrected['result_rows'][1]['car'])
        self.assertEqual(self.stub_replay.call_count, 3)

    def test_missing_ambiguous_and_unrecognized_back_are_unknown(self):
        for markers in (('', ''), ('B', 'B'), ('B', 'S')):
            with self.subTest(markers=markers):
                race = prior_race(self.target)
                self.native_capture(race, back_marks=markers)
                self.add(race)
                history = official_history.OfficialHistory(self.scope, b'fixture-only', include_back=True)
                row, = history.arguments(self.payload, self.target, AT)['history_records']
                self.assertIsNone(row['official_back_leader_car'])

    def test_research_timing_uses_training_range_and_keeps_existing_audit_counts(self):
        race = prior_race(self.target)
        self.native_capture(race, timing_values=('120.00', '120.01', '999.99', '0'))
        self.add(race)
        timed = official_history.OfficialHistory(self.scope, b'fixture-only', include_half_lap=True)
        row, = timed.arguments(self.payload, self.target, AT)['history_records']
        seconds = [item['half_lap_seconds'] for item in row['result_rows']]
        self.assertEqual(seconds, [120.] + [None] * (len(seconds) - 1))
        audit = OfficialPhaseFieldAudit()
        self.assertEqual(audit.add(self.captures[race[-1]['evidence_sha256']]['raw_result'],
                                   race[-2]['official_result']), row['result_rows'][0]['car'])
        counts = audit.report()['native_observations']
        self.assertEqual((counts['back_leader_races'], counts['agari_timed_races'], counts['agari_timed_riders']),
                         (1, 1, 3))

    def test_unadvanced_timing_revision_drops_timing_without_discarding_finish(self):
        race = prior_race(self.target)
        self.native_capture(race)
        revision = dict(race[-1], observed_at=stamp(PRIOR, '04:04'), evidence_sha256='5' * 64)
        corrected = deepcopy(race[-2])
        correction = (*race[:3], corrected, revision)
        self.native_capture(correction, renderer=False)
        self.add(race, versions=[(revision, corrected)])
        timed = official_history.OfficialHistory(self.scope, b'fixture-only', include_half_lap=True)
        row, = timed.arguments(self.payload, self.target, AT)['history_records']
        self.assertEqual(row['result_revision_evidence_sha256'], revision['evidence_sha256'])
        self.assertEqual(row['result_rows'][0]['rank'], 1)
        self.assertTrue(all(r['half_lap_seconds'] is None for r in row['result_rows']))

    def test_projection_policy_is_preserved_across_days_and_isolates_shared_cache(self):
        race = prior_race(self.target)
        self.native_capture(race)
        self.add(race)
        before = datetime.fromisoformat(stamp(PRIOR, '04:01'))
        after = datetime.fromisoformat(stamp(PRIOR, '04:03'))
        store = SimpleNamespace(head=HEAD, day=PRIOR, repo=self.scope.repo, index=self.indexes[PRIOR])
        official_folder, base_folder = f'{records.ROOT}/{PRIOR}', f'{official_history.archive.ROOT}/{PRIOR}'
        branches = f'040000 tree {"e" * 40}\t{official_folder}\n040000 tree {"f" * 40}\t{base_folder}'
        cache = official_history.ArchiveHistoryCache(self.scope.repo, b'fixture-only')

        def git_command(repo, _no_replace, operation, *arguments):
            self.assertEqual((repo, operation), (self.scope.repo, 'ls-tree'))
            return 0, '' if '-r' in arguments else branches

        with patch.object(official_history.archive, '_cmd', side_effect=git_command):
            for agari, back in ((False, False), (True, False), (False, True), (True, True), (False, False)):
                expected = 12.4 if agari else None
                history = official_history.OfficialHistory(self.scope, b'fixture-only', shared_replays=cache,
                                                            include_half_lap=agari, include_back=back)
                row = history._latest(store, race[2], [race[-1]], after)
                self.assertEqual(row['result_rows'][0]['half_lap_seconds'], expected)
                next_day = history.for_day(SimpleNamespace(head=HEAD, day='2030-01-16', repo=self.scope.repo))
                self.assertIsNone(next_day._latest(store, race[2], [race[-1]], before))
                row = next_day._latest(store, race[2], [race[-1]], after)
                self.assertEqual(row['result_rows'][0]['half_lap_seconds'], expected)
                if back:
                    self.assertEqual(row['official_back_leader_car'], row['result_rows'][0]['car'])
                else:
                    self.assertNotIn('official_back_leader_car', row)
        self.assertEqual(self.stub_replay.call_count, 4)

    def test_invalid_order_of_future_revisions_does_not_erase_an_available_result(self):
        race = prior_race(self.target)
        late = dict(race[-1], observed_at=stamp(DAY, '02:04'), evidence_sha256='5' * 64)
        earlier_late = dict(late, observed_at=stamp(DAY, '02:03'), evidence_sha256='6' * 64)
        self.add(race, versions=[(late, None), (earlier_late, None)])
        row, = self.history.arguments(self.payload, self.target, AT)['history_records']
        self.assertEqual(row['result_revision_evidence_sha256'], race[-1]['evidence_sha256'])
        self.stub_replay.assert_called_once()

    def test_fixed_archive_reuse_rechecks_clock_and_never_shares_other_pins(self):
        race = prior_race(self.target)
        self.add(race)
        earlier, later = stamp(PRIOR, '04:01'), stamp(PRIOR, '04:03')
        row, = self.history.arguments(self.payload, self.target, AT)['history_records']
        another = self.history.for_day(SimpleNamespace(head=HEAD, day='2030-01-16', repo=self.scope.repo))
        prior_store = another._store(PRIOR)
        self.assertEqual(another._day, date(2030, 1, 16))
        self.assertIsNone(another._latest(prior_store, race[2], [race[-1]], datetime.fromisoformat(earlier)))
        self.assertEqual(another._latest(prior_store, race[2], [race[-1]], datetime.fromisoformat(later)), row)
        self.stub_replay.assert_called_once()
        with self.assertRaises(ValueError):
            self.history.for_day(SimpleNamespace(head='b' * 40, day='2030-01-16', repo=self.scope.repo))

    def test_cross_pin_reuse_requires_identical_trees_and_conditioned_ancestry(self):
        race = prior_race(self.target)
        self.add(race)
        other_head = 'c' * 40
        prior_folder = f'{records.ROOT}/{PRIOR}'
        baseline_folder = f'{official_history.archive.ROOT}/{PRIOR}'
        _, form_path = official_history.archive._form_refs(race[0])
        before = datetime.fromisoformat(stamp(PRIOR, '04:01'))
        after = datetime.fromisoformat(stamp(PRIOR, '04:03'))

        for changed_tree, related_parent, count in ((False, True, 1), (True, True, 2), (False, False, 2)):
            with self.subTest(changed_tree=changed_tree, related_parent=related_parent):
                def git_command(repo, _no_replace, op, *arguments, **kwargs):
                    self.assertEqual(repo, self.scope.repo)
                    if op == 'merge-base':
                        ancestor, head = arguments[1:]
                        self.assertEqual(ancestor, 'd' * 40)
                        return (0 if head == HEAD or related_parent else 1), ''
                    head = arguments[1]
                    if '-r' in arguments:
                        return 0, form_path
                    official_tree = 'e' * 40 if head == HEAD or not changed_tree else 'f' * 40
                    return 0, f'040000 tree {official_tree}\t{prior_folder}\n040000 tree {"1" * 40}\t{baseline_folder}'

                cache = official_history.ArchiveHistoryCache(self.scope.repo, b'fixture-only')
                self.assertIsNone(cache.for_store(self.scope, b'another-key'))
                self.stub_replay.reset_mock()
                rows = []
                with (patch.object(official_history.archive, '_cmd', side_effect=git_command),
                      patch.object(official_history.archive, 'read_blob_bytes',
                                   return_value=json.dumps({'previous_archive_commit': 'd' * 40}).encode())):
                    for head in (HEAD, other_head):
                        scope = SimpleNamespace(head=head, day=DAY, repo=self.scope.repo)
                        store = SimpleNamespace(head=head, day=PRIOR, repo=scope.repo, index=self.indexes[PRIOR])
                        history = official_history.OfficialHistory(scope, b'fixture-only', shared_replays=cache)
                        self.assertIsNone(history._latest(store, race[2], [race[-1]], before))
                        rows.append(history._latest(store, race[2], [race[-1]], after))
                self.assertEqual(rows[0], rows[1])
                self.assertIsNotNone(rows[0])
                self.assertEqual(self.stub_replay.call_count, count)

    def test_prefetch_selects_prior_ciphertexts_and_never_changes_replayed_history(self):
        race = prior_race(self.target)
        future = dict(race[-1], observed_at=stamp(DAY, '02:04'), evidence_sha256='5' * 64)
        self.add(race, versions=[(future, None)])
        with patch.object(official_history.archive, 'prefetch_pinned_blobs',
                          side_effect=GitCipherFetchTimeout('fixture timeout')) as prefetch:
            first = self.history.arguments(self.payload, self.target, AT)['history_records']
            self.assertEqual(self.history.arguments(self.payload, self.target, AT)['history_records'], first)
        prefetch.assert_called_once()
        repo, head, paths, directories = prefetch.call_args.args
        self.assertEqual((repo, head), (self.scope.repo, HEAD))
        official_prefix = f'{records.ROOT}/{PRIOR}'
        self.assertIn(f'{official_prefix}/{race[2]["evidence_sha256"]}.sealed.json', paths)
        self.assertIn(f'{official_prefix}/{race[-1]["evidence_sha256"]}.sealed.json', paths)
        self.assertNotIn(f'{official_prefix}/{future["evidence_sha256"]}.sealed.json', paths)
        self.assertFalse(any(path.endswith('/' + DAY) for path in directories))
        self.assertEqual(len(first), 1)
        self.stub_replay.assert_called_once()

    def test_optional_conditioned_archive_transport_failure_remains_a_history_failure(self):
        store = SimpleNamespace(repo='archive', head=HEAD)
        payload = dict(race_id='203001149801', producer_run_id='1', producer_commit='b' * 40,
            cohort_sha256='a' * 64, baseline_cipher_sha256='c' * 64, conditioned_cipher_sha256='d' * 64,
            baseline=dict(prediction_sha256='e' * 64))
        receipt = {key: payload[key] for key in ('producer_run_id', 'producer_commit', 'cohort_sha256')}
        with (patch.object(records.archive, '_read_at', return_value=receipt),
              patch.object(records.archive, 'read_blob_bytes', return_value=b'baseline'),
              patch.object(records.archive, '_read_conditioned_at',
                           side_effect=GitCipherFetchTimeout('GIT_COMMAND_OR_REMOTE_UNAVAILABLE'))):
            self.assertEqual(records.archived_original(store, payload), (b'baseline', None))
            with self.assertRaises(GitCipherFetchTimeout):
                records.archived_original(store, payload, strict_archive_reads=True)

    def test_invalid_latest_admissible_revision_cannot_fall_back(self):
        race = prior_race(self.target)
        revision = dict(race[-1], observed_at=stamp(PRIOR, '04:05'), evidence_sha256='5' * 64)
        broken = deepcopy(race[-2])
        broken['official_result']['finishes'][0]['registration_id'] = '000001'
        self.add(race, versions=[(revision, broken)])
        self.assertEqual(self.history.arguments(self.payload, self.target, AT)['history_records'], [])
        self.assertEqual(self.stub_replay.call_count, 2)
        self.assertEqual(self.history.arguments(self.payload, self.target, AT)['history_records'], [])
        self.assertEqual(self.stub_replay.call_count, 2)

    def test_correction_must_advance_official_update_and_use_different_bytes(self):
        race = prior_race(self.target)
        revision = dict(race[-1], observed_at=stamp(PRIOR, '04:05'), evidence_sha256='5' * 64)
        corrected = deepcopy(race[-2])
        final = corrected['official_result']
        final.update(source_updated_at=stamp(PRIOR, '04:02'),
                     observed_at=stamp(PRIOR, '04:03'), source_sha256='7' * 64)
        final['finishes'][0]['place'], final['finishes'][1]['place'] = 2, 1
        self.add(race, versions=[(revision, corrected)])
        row, = self.history.arguments(self.payload, self.target, AT)['history_records']
        self.assertEqual(row['result_revision_evidence_sha256'], revision['evidence_sha256'])
        self.assertEqual(row['result_rows'][0]['rank'], 2)
        final['source_sha256'] = race[-2]['official_result']['source_sha256']
        self.history = official_history.OfficialHistory(self.scope, b'fixture-only')
        self.assertEqual(self.history.arguments(self.payload, self.target, AT)['history_records'], [])

    def test_archive_timeout_does_not_admit_a_smaller_snapshot(self):
        self.add(prior_race(self.target))
        self.stub_replay.side_effect = GitCipherFetchTimeout('fixture timeout')
        with self.assertRaises(GitCipherFetchTimeout):
            self.history.arguments(self.payload, self.target, AT)

    def test_packet_rejects_changed_target_and_changed_result_even_when_input_sha_is_same(self):
        self.add(prior_race(self.target))
        args = self.history.arguments(self.payload, self.target, AT)
        projected = official_inputs.verification_payload(self.payload, self.target, prediction_at=AT)['normalized_input']
        packet = dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=AT, target_race_id=projected['race_id'],
                      target_input_sha256=projected['input_sha256'], identity_namespace=official_inputs.IDENTITY_NAMESPACE,
                      history_records=args['history_records'])
        check = args['history_verifier']
        self.assertEqual(check(packet)['payload_sha256'], digest(packet))
        altered = deepcopy(packet)
        altered['history_records'][0]['result_rows'][0]['rank'] = 9
        with self.assertRaises(ValueError):
            check(altered)
        with self.assertRaises(ValueError):
            check(dict(packet, target_race_id=packet['target_race_id'][:-2] + '02'))
        with self.assertRaises(ValueError):
            check(dict(packet, prediction_at=datetime.fromisoformat(AT).replace(second=1).isoformat()))
