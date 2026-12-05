from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import freeze, publication, shadow_archive
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import clock, digest
from tests import test_gorical_freeze as fixture
from tests import test_gorical_settlement as settlement_fixture


class GoricalPublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settlement_fixture.GoricalSettlementTests.setUpClass()

    def setUp(self):
        witness = settlement_fixture.GoricalSettlementTests()
        witness.setUp()
        self.addCleanup(witness.doCleanups)
        self.witness = witness
        self.records = [(witness.row, witness.raw, witness.proof)]
        self.result = witness.result
        self.indexed_result = dict(observed_at=self.result['result_at'],
                                   evidence_sha256=self.result['result_revision_evidence_sha256'])
        self.original = witness.original
        self.original['observed_at'] = fixture.START.isoformat()
        # The fixture was sealed before the official metadata got this clock.
        def previous_version(payload):
            payload.update(source_record_sha256=digest(self.original), schema=freeze.LEGACY_SCHEMA)
            payload.pop('ticket_selection')

        self.records = [self.reseal(previous_version)]
        self.at = fixture.CUTOFF + timedelta(minutes=10)

    def reseal(self, mutate):
        from race_ai.keirin_official_run_history import decrypt_evidence, seal_evidence

        row, raw, proof = self.records[0]
        payload = decrypt_evidence(raw, self.witness.private)
        mutate(payload)
        payload['forecast_sha256'] = digest(payload['forecast'])
        sealed = seal_evidence(payload, self.witness.public, fixture.DAY, payload['seal_started_at'])
        row = dict(row, cipher_sha256=sha256(sealed).hexdigest())
        proof = dict(proof, cipher_sha256=row['cipher_sha256'])
        proof.pop('evidence_sha256')
        return row, sealed, dict(proof, evidence_sha256=digest(proof))

    @contextmanager
    def _pinned_reader(self):
        snapshot = dict(race_id=fixture.RACE, published_cutoff_at=fixture.CUTOFF.isoformat(),
                        riders=[{'car': car} for car in range(1, 8)])
        store = Mock(head=fixture.COMMIT, day=fixture.DAY, repo='.', index=dict(
            originals={fixture.RACE: self.original}, results={fixture.RACE: [self.indexed_result]}))
        store.read.return_value = {'snapshot': snapshot}
        with (patch.object(shadow_archive, 'verify_day_records', return_value=iter(self.records)) as verify,
              patch.object(official, 'RecordStore', return_value=store) as open_store,
              patch.object(OfficialHistory, '_latest', return_value=self.result)):
            yield verify, open_store

    def build(self):
        with self._pinned_reader() as (verify, open_store):
            packet = publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                                                      self.witness.private, at=self.at)
        self.assertEqual(verify.call_args.args, ('.', fixture.COMMIT, fixture.DAY))
        self.assertEqual(open_store.call_args.kwargs['index_commit'], fixture.COMMIT)
        return packet

    def test_dry_run_reads_verified_cipher_once_and_never_displays_historical_first_rows(self):
        from scripts import keirin_gorical_pages_preview as pages

        repo = Path(pages.__file__).resolve().parents[1]
        for at, eligible, results in ((fixture.CUTOFF - timedelta(minutes=10), 1, 0),
                                      (fixture.CUTOFF + timedelta(minutes=10), 0, 1)):
            with (self.subTest(at=at), TemporaryDirectory() as runner,
                  patch.dict(os.environ, {'RUNNER_TEMP': runner}),
                  patch.object(pages, '_odds_snapshot', return_value=(None, None)),
                  patch.object(pages, 'datetime') as runtime, self._pinned_reader() as (verify, read)):
                runtime.now.return_value = at + timedelta(seconds=1)
                result = pages._render_report(repo, fixture.DAY, fixture.COMMIT, self.witness.private, at,
                                              'c' * 40, display_dry_run=True)
                verify.assert_called_once()
                read.assert_called_once_with(repo, fixture.DAY, index_commit=fixture.COMMIT, reuse_owner_key=True)
                receipt = result['display_dry_run']
                self.assertEqual(receipt['preview_packet_sha256'], result['packet_sha256'])
                self.assertEqual((receipt['eligible_races'], receipt['verified_historical_results_held']), (eligible, results))
                self.assertEqual(list(Path(runner).iterdir()), [])

    def test_exact_projection_and_result_at_as_of(self):
        packet = self.build()
        self.assertEqual(publication.checked_packet(packet), packet)
        row, = packet['races']
        self.assertEqual(row['verified_at'], self.witness.proof['latest_server_evidence_at'])
        self.assertEqual(row['starter_cars'], list(range(1, 8)))
        self.assertEqual((len(row['trifecta']), len(row['exacta'])), (4, 2))
        self.assertEqual((row['result_status'], row['result_top3']), ('VERIFIED', [1, 2, 3]))
        row['forecast_sha256'] = 'f' * 64
        with self.assertRaises(ValueError):
            publication.checked_packet(packet)

    def test_scoped_projection_passes_only_the_requested_slots_to_origin_verification(self):
        slots = {self.records[0][0]['slot_sha256']}
        with self._pinned_reader() as (verify, _):
            packet = publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                                                      self.witness.private, at=self.at, slots=slots)
        self.assertEqual(verify.call_args.kwargs['slots'], slots)
        self.assertEqual([row['race_id'] for row in packet['races']], [fixture.RACE])

    def test_preview_counts_placing_probabilities_against_the_same_saved_trifecta_law(self):
        cases = [self.records[0]]

        def inconsistent(payload):
            rows = payload['forecast']['marginals']
            row = next(item for item in rows.values() if abs(item['ranks'][1] - item['ranks'][2]) > 1e-9)
            row['ranks'][1], row['ranks'][2] = row['ranks'][2], row['ranks'][1]
            row['top2'] = row['win'] + row['ranks'][1]

        cases.append(self.reseal(inconsistent))

        def oversized_cumulative(payload):
            payload['forecast']['marginals']['1']['top3'] = 10 ** 400

        cases.append(self.reseal(oversized_cumulative))
        for record, passed in zip(cases, (1, 0, 0), strict=True):
            with self.subTest(passed=passed):
                self.records = [record]
                evidence = {}
                with (self._pinned_reader(), patch('race_ai.gorical.preservation.frozen_slots', return_value=set())):
                    preview = publication.build_preview_packet(
                        '.', fixture.DAY, fixture.COMMIT, self.witness.private, at=self.at, forecast_coverage=evidence)
                self.assertEqual(len(preview['races']), 1)
                self.assertEqual(evidence['finish_probability_consistency'],
                                 dict(checked=1, consistent=passed, held=1 - passed))
                self.assertNotIn(fixture.RACE, str(evidence['finish_probability_consistency']))

    def test_preview_coverage_exposes_stage_and_cutoff_without_changing_packet(self):
        from race_ai.gorical import preservation

        as_of = fixture.CUTOFF + timedelta(minutes=10)
        extra_ids = [fixture.RACE[:8] + f'22{number:02d}' for number in (1, 2, 3)]
        missing, awaiting, later = extra_ids
        extra_originals = {
            race: dict(cutoff_at=(as_of + timedelta(minutes=minutes)).isoformat(),
                       observed_at=self.original['observed_at'])
            for race, minutes in ((missing, 14), (awaiting, 15), (later, 45))
        }
        frozen = {freeze._slot(fixture.DAY, fixture.RACE), freeze._slot(fixture.DAY, awaiting)}
        with (self._pinned_reader() as (_, reader),
              patch.object(preservation, 'frozen_slots', return_value=frozen)):
            reader.return_value.index['originals'].update(extra_originals)
            plain = publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                                                     self.witness.private, at=as_of)
        report = {}
        with (self._pinned_reader() as (_, reader),
              patch.object(preservation, 'frozen_slots', return_value=frozen)):
            reader.return_value.index['originals'].update(extra_originals)
            packet = publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                                                      self.witness.private, at=as_of, forecast_coverage=report)
        self.assertEqual(packet, plain)
        self.assertEqual(report['state'], 'MEASURED')
        self.assertEqual(report['counts'], dict(official_inputs=4, ready_for_preview_projection=1,
                                                without_frozen_forecast=2, frozen_without_verified_origin=1,
                                                verified_origin_held_at_projection=0,
                                                t15_due_without_frozen_forecast=1,
                                                t15_due_frozen_without_verified_origin=1))
        self.assertEqual(report['next_missing_origin_t15'], (as_of + timedelta(minutes=30)).isoformat())
        for race in extra_ids:
            self.assertNotIn(race, str(report))

    def test_coverage_records_display_hold_and_inconsistent_inventory(self):
        from race_ai.gorical import preservation

        slot = freeze._slot(fixture.DAY, fixture.RACE)
        store = Mock(repo='.', head=fixture.COMMIT, day=fixture.DAY)
        _, _, origin = self.records[0]
        at = clock(origin['latest_server_evidence_at'])
        originals = {fixture.RACE: self.original}
        with patch.object(preservation, 'frozen_slots', return_value={slot}):
            report = preservation.summarize_preview_gaps(store, originals, {slot}, set(), at=at)
        self.assertEqual(report['counts']['verified_origin_held_at_projection'], 1)
        self.assertEqual(report['counts']['frozen_without_verified_origin'], 0)
        self.assertIsNone(report['next_missing_origin_t15'])
        with patch.object(preservation, 'frozen_slots', return_value=set()):
            report = preservation.summarize_preview_gaps(store, originals, {slot}, set(), at=at)
        self.assertEqual(report['state'], 'HELD_P1_ARCHIVE_CARDINALITY')
        self.assertIsNone(report['counts'])

    def test_preview_coverage_holds_an_archived_origin_observed_after_the_preview(self):
        from race_ai.gorical import preservation

        slot = freeze._slot(fixture.DAY, fixture.RACE)
        _, _, origin = self.records[0]
        as_of = clock(origin['latest_server_evidence_at']) - timedelta(seconds=1)
        coverage = {}
        with (self._pinned_reader(),
              patch.object(preservation, 'frozen_slots', return_value={slot})):
            packet = publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                                                      self.witness.private, at=as_of, forecast_coverage=coverage)
        self.assertEqual(packet['races'], [])
        self.assertEqual(packet['holds'], {'origin_after_observation': 1})
        self.assertEqual(coverage['counts']['without_frozen_forecast'], 0)
        self.assertEqual(coverage['counts']['frozen_without_verified_origin'], 1)
        self.assertEqual(coverage['counts']['ready_for_preview_projection'], 0)

    def test_current_selection_projects_the_same_picks_and_keeps_confidence_immutable(self):
        from scripts import keirin_gorical_pages_preview as pages

        def current_version(payload):
            payload.update(schema=freeze.SCHEMA, ticket_selection=freeze.make_selection(payload['forecast']))

        self.records = [self.reseal(current_version)]
        _, raw, _ = self.records[0]
        selection = freeze.codec.decrypt_evidence(raw, self.witness.private)['ticket_selection']
        self.at = fixture.CUTOFF - timedelta(minutes=10)
        packet = self.build()
        row, = packet['races']
        self.assertEqual(row['trifecta'], selection['tickets'])
        self.assertEqual(row['ticket_selection']['confidence'], selection['confidence'])
        html, _ = pages._render_race(row, {}, self.at)
        self.assertIn(f'三連単 {len(selection["tickets"])}点', html)
        self.assertIn('class="gp-main-ticket">本命', html)
        self.assertIn('未校正の推定確率', html)
        legacy_picks = self.build()
        legacy_picks['races'][0]['trifecta'] = []
        with self.assertRaisesRegex(ValueError, 'SHORTLIST'):
            publication.checked_packet(legacy_picks)
        previous = publication.project_display_snapshot(packet, publication_at=self.at)
        self.at = fixture.CUTOFF + timedelta(minutes=10)
        result = self.build()
        result['archive_commit'] = 'f' * 40
        view = publication.project_display_snapshot(result, publication_at=self.at, previous=previous,
                                                    is_archive_ancestor=lambda old, new: True)
        self.assertEqual(view['races'][0]['ticket_selection'], previous['races'][0]['ticket_selection'])
        result['races'][0]['ticket_selection']['confidence']['trials'] += 1
        with self.assertRaisesRegex(ValueError, 'DISPLAY_SELECTION_CHANGED'):
            publication.project_display_snapshot(result, publication_at=self.at, previous=previous,
                                                 is_archive_ancestor=lambda old, new: True)

    def test_private_starter_witness_uses_the_same_verified_snapshot_and_never_enters_the_packet(self):
        witnesses = {}
        with self._pinned_reader() as (_, read):
            snapshot = read.return_value.read.return_value['snapshot']
            snapshot['cutoff_source'] = {'captured_at': fixture.START.isoformat()}
            for rider in snapshot['riders']:
                rider['athlete_id'] = f"{rider['car']:06d}"
            packet = publication.build_preview_packet(
                '.', fixture.DAY, fixture.COMMIT, self.witness.private, at=self.at, starter_witnesses=witnesses)
            read.return_value.read.assert_called_once()
        self.assertEqual(witnesses, {fixture.RACE: (
            fixture.START, digest([(i, f'{i:06d}') for i in range(1, 8)]))})
        self.assertEqual(packet, self.build())
        self.assertNotIn('athlete_id', str(packet))

    def test_ignores_future_readback_and_waits_for_future_result_revision(self):
        self.at = fixture.START + timedelta(minutes=3)
        self.assertEqual(self.build()['races'], [])
        self.at = fixture.START + timedelta(minutes=4)
        row, = self.build()['races']
        self.assertEqual((row['result_status'], row['result_top3']), ('PENDING', None))

    def test_duplicate_ignored_but_distinct_verified_cipher_conflicts(self):
        self.records += self.records
        packet = self.build()
        self.assertEqual(len(packet['races']), 1)
        self.assertEqual(packet['holds']['duplicate_original'], 1)
        other = self.reseal(lambda payload: None)
        self.records += [other, other]
        packet = self.build()
        self.assertEqual(packet['races'], [])
        self.assertEqual(packet['holds']['conflicting_originals'], 1)
        self.assertEqual(packet['holds']['duplicate_original'], 2)
        self.records.reverse()
        self.assertEqual(packet, self.build())

    def test_independent_proof_after_margin_is_held_even_after_cutoff(self):
        row, raw, proof = self.records[0]
        proof = dict(proof, latest_server_evidence_at=(fixture.CUTOFF - timedelta(minutes=14)).isoformat())
        del proof['evidence_sha256']
        self.records = [(row, raw, dict(proof, evidence_sha256=digest(proof)))]
        packet = self.build()
        self.assertEqual(packet['races'], [])
        self.assertEqual(packet['holds']['origin_or_cipher_held'], 1)

    def test_rejects_changed_official_metadata_and_holds_bad_result(self):
        self.original['extra'] = 'substitute'
        self.assertEqual(self.build()['races'], [])
        self.original.pop('extra')
        self.result = dict(self.result, result_revision_evidence_sha256='a' * 64)
        row, = self.build()['races']
        self.assertEqual((row['result_status'], row['result_top3']), ('HELD', None))

    def test_owner_witness_binds_exact_current_verified_or_authenticated_held_row(self):
        expected = self.indexed_result['evidence_sha256']
        for status in ('VERIFIED', 'HELD'):
            if status == 'HELD':
                self.result['result_rows'][-1].update(status='DISQUALIFIED', rank=None)
            with self.subTest(status=status), self._pinned_reader():
                witness = {}
                packet = publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                    self.witness.private, at=self.at, owner_result_sha256=expected, owner_result_witness=witness)
                self.assertEqual(witness, {'race_id': fixture.RACE, 'status': status})
                self.assertEqual(packet['races'][0]['result_status'], status)
                self.assertNotIn(expected, str(packet))

    def test_owner_witness_rejects_missing_future_stale_conflicting_and_unauthenticated_rows(self):
        expected = self.indexed_result['evidence_sha256']
        self.result['result_rows'][-1].update(status='DISQUALIFIED', rank=None)
        for failure in ('missing', 'future', 'stale', 'conflict', 'untrusted', 'clock', 'duplicate', 'unrendered'):
            self.result['official_result_authenticated'] = failure != 'untrusted'
            if failure == 'duplicate':
                original_records = self.records
                self.records = original_records * 2
            elif failure == 'unrendered':
                self.records = []
            with self.subTest(failure=failure), self._pinned_reader() as (_, store):
                results = store.return_value.index['results']
                if failure == 'future':
                    results[fixture.RACE] = [dict(self.indexed_result, observed_at=self.at.isoformat())]
                elif failure == 'stale':
                    results[fixture.RACE].append(dict(evidence_sha256='a' * 64,
                        observed_at=(self.at - timedelta(seconds=1)).isoformat()))
                elif failure == 'conflict':
                    results[fixture.RACE[:-2] + '02'] = [self.indexed_result]
                elif failure == 'clock':
                    results[fixture.RACE] = [dict(self.indexed_result,
                        observed_at=(self.at - timedelta(seconds=1)).isoformat())]
                witness = {}
                with self.assertRaisesRegex(ValueError, 'OWNER_RESULT_'):
                    publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                        self.witness.private, at=self.at,
                        owner_result_sha256='f' * 64 if failure == 'missing' else expected,
                        owner_result_witness=witness)
                self.assertEqual(witness, {})
            if failure == 'duplicate':
                self.records = original_records

    def test_official_result_from_a_substituted_field_is_held(self):
        self.result = deepcopy(self.result)
        self.result['riders'][-1]['car'] = 8
        self.result['result_rows'][-1]['car'] = 8
        row, = self.build()['races']
        self.assertEqual((row['result_status'], row['result_top3']), ('HELD', None))

    def test_markets_must_be_complete_and_rank_canonical_ties(self):
        def uniform(payload):
            for market in ('exacta', 'trifecta'):
                law = payload['forecast'][market]
                payload['forecast'][market] = {key: 1 / len(law) for key in reversed(law)}

        self.records = [self.reseal(uniform)]
        row, = self.build()['races']
        self.assertEqual(row['trifecta'], ['1-2-3', '1-2-4', '1-2-5', '1-2-6'])
        self.assertEqual(row['exacta'], ['1-2', '1-3'])
        self.records = [self.reseal(lambda payload: payload['forecast']['exacta'].pop('1-2'))]
        self.assertEqual(self.build()['races'], [])

    def test_packet_rejects_unknown_holds_and_semantic_mismatches(self):
        packet = self.build()
        for path, value in (
            (('holds',), {'private-path': 1}),
            (('races', 0, 'verified_at'), fixture.CUTOFF.isoformat()),
            (('races', 0, 'starter_cars'), [1, 1, 2]),
            (('races', 0, 'trifecta'), ['1-2-3'] * 4),
            (('races', 0, 'result_top3'), [1, 2, 9]),
        ):
            with self.subTest(path=path):
                invalid = deepcopy(packet)
                target = invalid
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValueError):
                    publication.checked_packet(invalid)

    def test_displays_only_reviewed_shortlists_on_a_separate_day_path(self):
        self.at = fixture.CUTOFF - timedelta(minutes=10)
        preview = self.build()
        snapshot = publication.project_display_snapshot(preview, publication_at=self.at)
        self.assertEqual(publication.display_snapshot_path(fixture.DAY), f'gorical-display/{fixture.DAY}.json')
        self.assertEqual(snapshot['schema'], 'RACE_AI_KEIRIN_GORICAL_DISPLAY_V1')
        self.assertEqual(set(snapshot), {'schema', 'day', 'observed_at', 'published_at', 'archive_commit', 'official_originals', 'races'})
        self.assertEqual(snapshot['races'][0]['first_display_at'], self.at.isoformat())
        self.assertEqual(publication.checked_display_snapshot(snapshot), snapshot)
        with self.assertRaises(ValueError):
            publication.checked_packet(snapshot)
        with self.assertRaises(ValueError):
            publication.display_snapshot_path('../' + fixture.DAY)
        for at in (fixture.CUTOFF, fixture.CUTOFF + timedelta(seconds=1)):
            with self.subTest(at=at):
                self.assertEqual(publication.project_display_snapshot(preview, publication_at=at)['races'], [])
        with self.assertRaises(ValueError):
            publication.project_display_snapshot(preview, publication_at=self.at - timedelta(seconds=1))
        for extra in ('odds', 'forecast_sha256', 'source_document'):
            altered = dict(snapshot, races=[dict(snapshot['races'][0], **{extra: 'forbidden'})])
            with self.assertRaises(ValueError):
                publication.checked_display_snapshot(altered)
        snapshot['races'][0]['trifecta'].reverse()
        self.assertNotEqual(preview['races'][0]['trifecta'], snapshot['races'][0]['trifecta'])

    def test_result_correction_after_retry_preserves_immutable_forecast_selections(self):
        self.at = fixture.CUTOFF - timedelta(minutes=10)
        preview = self.build()
        previous = publication.project_display_snapshot(preview, publication_at=self.at)
        retry_at = self.at + timedelta(minutes=1)
        newer = dict(deepcopy(preview), observed_at=retry_at.isoformat(), archive_commit='d' * 40)
        ancestry = Mock(return_value=True)
        retry = publication.project_display_snapshot(newer, publication_at=retry_at,
                                                     previous=previous, is_archive_ancestor=ancestry)
        self.assertEqual(retry, previous)
        ancestry.assert_called_once_with(previous['archive_commit'], newer['archive_commit'])
        appended = dict(deepcopy(newer), official_originals=2)
        appended['races'].append(dict(appended['races'][0], race_id=fixture.RACE[:-2] + '12'))
        extended = publication.project_display_snapshot(appended, publication_at=retry_at,
                                                        previous=previous, is_archive_ancestor=ancestry)
        self.assertEqual(extended['races'][0], previous['races'][0])
        self.assertEqual(extended['races'][1]['first_display_at'], retry_at.isoformat())
        self.at = fixture.CUTOFF + timedelta(minutes=10)
        newer = dict(self.build(), archive_commit='d' * 40)
        initial_result = publication.project_display_snapshot(newer, publication_at=self.at,
                                                               previous=previous, is_archive_ancestor=ancestry)
        self.at += timedelta(minutes=1)
        newer['observed_at'] = self.at.isoformat()
        newer['archive_commit'] = 'e' * 40
        newer['races'][0]['result_top3'] = [2, 1, 3]
        corrected = publication.project_display_snapshot(newer, publication_at=self.at,
                                                          previous=initial_result, is_archive_ancestor=ancestry)
        for field in ('trifecta', 'exacta', 'starter_cars', 'verified_at', 'cutoff_at', 'model_version', 'first_display_at'):
            self.assertEqual(corrected['races'][0][field], previous['races'][0][field])
        self.assertEqual(corrected['races'][0]['result_top3'], [2, 1, 3])
        self.assertEqual(initial_result['races'][0]['result_top3'], [1, 2, 3])
        added = dict(deepcopy(newer), official_originals=2)
        added['races'].append(dict(added['races'][0], race_id=fixture.RACE[:-2] + '12'))
        partial = publication.project_display_snapshot(added, publication_at=self.at,
                                                        previous=previous, is_archive_ancestor=ancestry)
        self.assertEqual(partial['races'], corrected['races'])
        for invalid, proves in ((newer, None), (newer, Mock(return_value=False)),
                                (dict(newer, observed_at=preview['observed_at']), ancestry),
                                (dict(newer, races=[]), ancestry)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                publication.project_display_snapshot(invalid, publication_at=self.at,
                                                     previous=previous, is_archive_ancestor=proves)
        newer['races'][0]['exacta'].reverse()
        with self.assertRaises(ValueError):
            publication.project_display_snapshot(newer, publication_at=self.at,
                                                 previous=previous, is_archive_ancestor=ancestry)

    def test_whole_day_snapshot_skips_undisplayed_closed_race_but_keeps_upcoming(self):
        preview = self.build()
        first = preview['races'][0]
        upcoming = dict(first, race_id=fixture.RACE[:-2] + '12',
                        cutoff_at=(self.at + timedelta(minutes=10)).isoformat(), result_status='PENDING', result_top3=None)
        preview = dict(preview, official_originals=2, races=[first, upcoming])
        snapshot = publication.project_display_snapshot(preview, publication_at=self.at)
        self.assertEqual([row['race_id'] for row in snapshot['races']], [upcoming['race_id']])
        self.assertEqual(snapshot['races'][0]['first_display_at'], self.at.isoformat())

    def test_result_change_requires_new_descendant_and_cannot_regress_to_pending(self):
        self.at = fixture.CUTOFF - timedelta(minutes=10)
        previous = publication.project_display_snapshot(self.build(), publication_at=self.at)
        self.at = fixture.CUTOFF + timedelta(minutes=10)
        result = self.build()
        with self.assertRaises(ValueError):
            publication.project_display_snapshot(result, publication_at=self.at, previous=previous)
        ancestry = Mock(return_value=True)
        result['archive_commit'] = 'd' * 40
        verified = publication.project_display_snapshot(result, publication_at=self.at, previous=previous,
                                                         is_archive_ancestor=ancestry)
        for status, top3 in (('VERIFIED', [2, 1, 3]), ('HELD', None)):
            next_at = self.at + timedelta(minutes=1)
            corrected = dict(deepcopy(result), observed_at=next_at.isoformat())
            corrected['races'][0].update(result_status=status, result_top3=top3)
            with self.subTest(status=status), self.assertRaises(ValueError):
                publication.project_display_snapshot(corrected, publication_at=next_at, previous=verified)
            corrected['archive_commit'] = 'e' * 40
            accepted = publication.project_display_snapshot(corrected, publication_at=next_at, previous=verified,
                                                              is_archive_ancestor=ancestry)
            pending_at = next_at + timedelta(minutes=1)
            pending = dict(deepcopy(corrected), observed_at=pending_at.isoformat(), archive_commit='f' * 40)
            pending['races'][0].update(result_status='PENDING', result_top3=None)
            with self.subTest(regression=status), self.assertRaises(ValueError):
                publication.project_display_snapshot(pending, publication_at=pending_at, previous=accepted,
                                                     is_archive_ancestor=ancestry)
