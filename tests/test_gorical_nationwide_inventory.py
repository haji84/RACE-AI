import gzip
from hashlib import sha256
import json
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from race_ai.keirin_official_nationwide_records import INDEX_SCHEMA, ROOT
from race_ai.keirin_official_run_history import _canonical
from scripts.keirin_gorical_nationwide_inventory import (
    _compare_starters, ledger_inventory, labeled_inventory, official_inventory, official_starter_projections,
)


class NationwideInventoryTests(unittest.TestCase):
    def test_matches_same_race_car_and_name_to_recover_registration(self):
        def riders(ids):
            return [dict(car=car, name=f'合成　選手{car}', started=True, finish_rank=car,
                         registration=value, registration_reference=f'01234{car}')
                    for car, value in enumerate(ids, 1)]

        ids = ('012341', '012342', '012343')
        clean, conflict, withdrawn, unclocked, incomplete, missing = (
            f'2026112761{i:02}' for i in range(1, 7))
        official_rows = [dict(number=car, name=f'合成選手{car}', registration=value)
                         for car, value in enumerate(ids, 1)]
        card = dict(source_at='2026-11-26T15:00:00+00:00', riders=official_rows)
        cards = {race: card for race in (clean, conflict, withdrawn, incomplete, missing)}
        cards[unclocked] = dict(riders=official_rows)
        disputed = riders((ids[0], '055555', None))
        disputed[2].update(name='別の合成選手', registration_reference=ids[2])
        fewer = riders(ids)[:-1]
        held = riders((ids[0], None, ids[2]))
        held[1]['registration_reference'] = '055556'
        rows = [dict(race_date='20261127', race_id=race, result_state='resolved', riders=fields)
                for race, fields in ((clean, riders((ids[0], None, ids[2]))), (conflict, disputed),
                                     (withdrawn, fewer), (unclocked, riders(ids)), (incomplete, held))]
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'input.jsonl.gz'
            with gzip.open(path, 'wt', encoding='utf-8') as stream:
                for row in rows:
                    stream.write(json.dumps(row) + '\n')
            result = ledger_inventory(path, sha256(path.read_bytes()).hexdigest(), official_starters=cards)

        aligned = result['official_starter_alignment']
        self.assertEqual(aligned['counts'], {
            'projected_races': 6, 'races_linked_by_id': 5, 'projected_races_missing_in_ledger': 1,
            'matched_fields': 3, 'races_held_car_set': 1, 'races_held_missing_source_clock': 1,
            'matched_field_starts': 9, 'confirmed_recorded_registrations': 5,
            'recovered_by_official_projection': 1, 'recorded_registration_conflicts': 1,
            'reference_registration_conflicts': 1, 'nonmatching_names': 1,
            'strict_finish_with_full_confirmed_roster': 1,
        })
        self.assertEqual(aligned['by_venue']['61']['recovered_by_official_projection'], 1)
        self.assertFalse(aligned['independent_pre_cutoff_origin_verified'])
        self.assertFalse(aligned['independent_official_result_verified'])
        self.assertNotIn('012341', json.dumps(aligned))
        self.assertNotIn('202611276101', json.dumps(aligned))

    def test_embedded_result_requires_a_date_bound_two_source_podium(self):
        roster = dict(source_at='2026-11-26T15:00:00+00:00', riders=[
            dict(number=car, name=f'合成選手{car}', registration=f'01234{car}') for car in range(1, 4)])
        ranks = dict(state='two_source_podium_matched', source_sha256='a' * 64,
                     source_url='https://www.winticket.jp/keirin/tamano/raceresult/2026112661/2/1',
                     eligible_for_training=False, riders=[
                         dict(car=car, status='finished', name=f'合成選手{car}',
                              registration=f'01234{car}', finish_rank=car) for car in range(1, 4)])
        row = dict(race_id='202611276101', race_date='20261127', result_state='ended_cross_source',
                   published_podium=[1, 2, 3], winticket_result_observation=ranks)
        matched = _compare_starters(row, roster)
        self.assertEqual(matched['races_with_embedded_result'], 1)
        self.assertEqual(matched['confirmed_recorded_registrations'], 3)
        self.assertEqual(matched['strict_finish_with_full_confirmed_roster'], 1)
        for update in (dict(state='single_source_observation'),
                       dict(source_url=ranks['source_url'].replace('/2/1', '/1/1')),
                       dict(source_url=ranks['source_url'].replace('/2/1', '/2/2')),
                       dict(source_sha256='unverified')):
            with self.subTest(update=update):
                held = _compare_starters(dict(row, winticket_result_observation=ranks | update), roster)
                self.assertEqual(held['races_held_undated_or_uncorroborated_result'], 1)
                self.assertEqual(held['strict_finish_with_full_confirmed_roster'], 0)
        held = _compare_starters(dict(row, published_podium=[1, 3, 2]), roster)
        self.assertEqual(held['races_held_undated_or_uncorroborated_result'], 1)
        held_boolean = _compare_starters(dict(row, published_podium=[True, 2, 3]), roster)
        self.assertEqual(held_boolean['races_held_undated_or_uncorroborated_result'], 1)
        fourth = dict(car=4, status='crashed', name='合成選手4', registration='012344', finish_rank=4)
        crashed = ranks | {'riders': ranks['riders'] + [fourth]}
        four_roster = roster | {'riders': roster['riders'] + [dict(number=4, name='合成選手4', registration='012344')]}
        checked = _compare_starters(dict(row, winticket_result_observation=crashed), four_roster)
        self.assertEqual(checked['confirmed_recorded_registrations'], 4)
        self.assertEqual(checked['strict_finish_with_full_confirmed_roster'], 0)

    def test_a_conflicting_reference_holds_even_with_an_exact_recorded_registration(self):
        row = dict(race_id='202611276101', result_state='resolved', riders=[
            dict(car=1, name='合成選手', registration='012341', registration_reference='012342',
                 started=True, finish_rank=1)])
        roster = dict(source_at='2026-11-26T15:00:00+00:00', riders=[
            dict(number=1, name='合成選手', registration='012341')])
        counts = _compare_starters(row, roster)
        self.assertEqual(counts['reference_registration_conflicts'], 1)
        self.assertEqual(counts['confirmed_recorded_registrations'], 0)

    def test_retrospective_ledger_counts_starts_without_inventing_male_status_or_identity(self):
        first = dict(race_date='2023-12-06', race_id='202312066101', result_state='resolved',
                     riders=[dict(name='excluded', started=True, registration='012345'),
                             dict(started=True, registration='unverified'),
                             dict(started=False, registration='012345')])
        last = dict(race_date='2026-12-05', race_id='202612057401', result_state='cancelled', riders=[])
        outside = dict(race_date='2026-12-06', race_id='202612067401', result_state='resolved', riders=[])
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'input.jsonl.gz'
            with gzip.open(path, 'wt', encoding='utf-8') as stream:
                for row in (first, last, outside):
                    stream.write(json.dumps(row) + '\n')
            source_sha = sha256(path.read_bytes()).hexdigest()
            result = ledger_inventory(path, source_sha)
            with self.assertRaisesRegex(ValueError, 'LINEAGE'):
                ledger_inventory(path, 'a' * 64)
        self.assertEqual(result['counts']['races'], 2)
        self.assertEqual(result['counts']['starts'], 2)
        self.assertEqual(result['counts']['starts_with_six_digit_registration'], 1)
        self.assertFalse(result['men_only'])
        self.assertFalse(result['pre_cutoff_verified'])
        self.assertNotIn('012345', json.dumps(result))
        self.assertNotIn('excluded', json.dumps(result))

    def test_labeled_sectors_keep_l1_and_unknown_out_of_the_mens_denominator(self):
        def race(day, race_class, field, top3):
            return dict(day=day, venue_code='61', field_size=field, race_class=race_class, top3=top3,
                        meeting_grade='F2', race_type='FINAL')

        result = labeled_inventory([
            race('2023-12-06', 'A12', 7, [1, 2, 3]),
            race('2024-01-01', 'L1', 7, [1, 2, 3]),
            race('2024-01-02', 'UNKNOWN', 9, [1, 2, 3]),
            race('2026-12-05', 'S', 9, None),
            race('2026-12-06', 'S', 7, [1, 2, 3]),
        ])
        self.assertEqual(result['counts'], dict(races=4, known_men=2, known_l1=1, unknown_or_mixed=1,
                                                known_men_unique_podium=1))
        self.assertEqual(result['by_venue']['61']['field_sizes'], {'7': 1, '9': 1})
        self.assertFalse(result['pre_cutoff_verified'])

    def test_official_index_counts_distinct_revision_slots_and_respects_t15(self):
        day = '2026-12-05'
        first, second = '202612056101', '202612056102'
        common = dict(evidence_sha256='1' * 64, cipher_sha256='2' * 64, producer_run_id='123',
                      producer_commit='3' * 40)
        originals = {
            rid: dict(common, race_id=rid, kind='original', cutoff_at='2026-12-05T00:30:00+00:00',
                      observed_at=f'2026-12-05T00:15:{second_offset:02}+00:00', baseline_cipher_sha256='4' * 64)
            for rid, second_offset in ((first, 0), (second, 1))
        }
        revisions = [dict(common, race_id=first, kind='result', monetary_complete=True,
                          observed_at=f'2026-12-05T01:00:{seconds:02}+00:00')
                     for seconds in (0, 1)]
        index = dict(schema=INDEX_SCHEMA, day_jst=day, registry=None, originals=originals, results={first: revisions})
        path = f'{ROOT}/{day}/index.json'
        empty_day = '2026-12-04'
        empty_path = f'{ROOT}/{empty_day}/index.json'
        empty = dict(index, day_jst=empty_day, originals={}, results={})
        module = 'scripts.keirin_gorical_nationwide_inventory'
        with (patch(module + '.archive._remote', autospec=True, return_value=Path('.')),
              patch(module + '.official._check_archive_commit') as guard,
              patch(module + '._git', return_value=f'{path}\n{empty_path}\n'.encode()),
              patch('scripts.keirin_gorical_nationwide_inventory.archive.read_blob_bytes',
                    side_effect=[_canonical(value) for value in (index, empty)]) as reader):
            result = official_inventory(Path('.'), 'a' * 40)
        self.assertEqual(result['counts'], dict(official_originals_indexed=2, with_official_result_index=1,
                                                result_revision_rows=2, original_indexed_before_t15=1))
        self.assertFalse(result['originals_and_results_independently_replayed'])
        self.assertEqual(reader.call_args_list[0].args, (Path('.'), 'a' * 40, path))
        guard.assert_called_once_with(Path('.'), 'a' * 40)
        self.assertEqual(result['index_days']['observed_days'], 2)
        self.assertEqual(result['days']['observed_days'], 1)

    def test_official_index_rejects_a_commit_without_canonical_archive_ancestry(self):
        module = 'scripts.keirin_gorical_nationwide_inventory'
        with (patch(module + '.archive._remote', autospec=True, return_value=Path('.')),
              patch(module + '.official._check_archive_commit', side_effect=ValueError('ARCHIVE_ANCESTRY')),
              patch(module + '._git') as read_tree,
              self.assertRaisesRegex(ValueError, 'ARCHIVE_ANCESTRY')):
            official_inventory(Path('.'), 'a' * 40)
        read_tree.assert_not_called()

    def test_official_starter_projections_bind_requested_days_and_raw_bytes(self):
        day, race = '2026-11-27', '202611276101'
        packet = dict(schema='RACE_AI_KEIRIN_PUBLIC_STARTERS_V1', day=day,
                      published_at=day + 'T04:00:00+00:00',
                      races=[dict(race_id=race, source_at=day + 'T03:00:00+00:00', riders=[
                          dict(number=1, registration='012345', name='合成選手')])])
        raw = json.dumps(packet, ensure_ascii=False, indent=2).encode()
        revision, tip = 'a' * 40, 'b' * 40
        module = 'scripts.keirin_gorical_nationwide_inventory'
        with (patch(module + '.public.PublicForecastGit') as public_store,
              patch(module + '._git') as git,
              patch(module + '.archive.read_blob_bytes', return_value=raw) as reader):
            store = public_store.return_value
            store.remote, store.ref = 'origin', 'state/keirin-public-forecasts'
            store.head.return_value = tip
            cards, receipt = official_starter_projections(Path('.'), revision, [day, day])
            self.assertEqual(cards, {race: packet['races'][0]})
            self.assertEqual(receipt, dict(commit=revision, snapshots={day: {
                'bytes_sha256': sha256(raw).hexdigest(), 'projected_races': 1}}))
            self.assertEqual(git.call_args_list[1].args, (Path('.'), 'merge-base', '--is-ancestor', revision, tip))
            reader.assert_called_once()
            reader.reset_mock()
            git.side_effect = [b'', CalledProcessError(1, 'git merge-base')]
            with self.assertRaises(CalledProcessError):
                official_starter_projections(Path('.'), revision, [day])
            reader.assert_not_called()
