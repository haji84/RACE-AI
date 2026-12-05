import gzip
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from race_ai.keirin_official_nationwide_records import INDEX_SCHEMA, ROOT
from race_ai.keirin_official_run_history import _canonical
from scripts.keirin_gorical_nationwide_inventory import ledger_inventory, labeled_inventory, official_inventory


class NationwideInventoryTests(unittest.TestCase):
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
