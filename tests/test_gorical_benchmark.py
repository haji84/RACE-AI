import json
import unittest
from unittest.mock import patch

from race_ai.gorical import benchmark
from tests.test_gorical_model import card, completed


class GoricalBenchmarkTests(unittest.TestCase):
    def test_independent_shards_match_the_same_serial_seed_streams(self):
        candidate = card(9)
        candidate['race_id'] = 'sensitive-example-race-id'
        candidate['entrants'][0]['rider_id'] = 'sensitive-example-rider-id'
        cases = [
            ('2026-11-20', card(), None, None, []),
            ('2026-11-20', candidate, None, None, [completed()]),
        ]
        with (
            patch.object(benchmark, 'load_archives', return_value=(object(), {'dataset_sha256': 'a' * 64})),
            patch.object(benchmark, 'evaluation_cases', return_value=cases),
            patch.object(benchmark, 'SHARD_TRIALS', 64),
        ):
            serial = benchmark.run_benchmark(['test.db'], mode='serial')
            parallel = {key: benchmark.run_benchmark(['test.db'], mode=key)
                        for key in ('shard-0', 'shard-1')}

        self.assertEqual(serial['total_trials'], 128)
        self.assertEqual(serial['field_size'], 9)
        self.assertEqual(serial['dataset_sha256'], 'a' * 64)
        self.assertEqual(serial['selected_day_jst'], '2026-11-20')
        self.assertEqual(len({entry['seed'] for entry in serial['shards'].values()}), 2)
        self.assertEqual(serial['shards']['shard-0']['trial_ids'], [0, 64])
        self.assertEqual(serial['shards']['shard-1']['trial_ids'], [64, 128])
        self.assertNotEqual(serial['shards']['shard-0']['law_sha256'],
                            serial['shards']['shard-1']['law_sha256'])
        for key, separate in parallel.items():
            self.assertEqual(set(separate['shards']), {key})
            self.assertEqual(separate['total_trials'], 64)
            for name in ('input_sha256', 'dataset_sha256', 'model_version', 'numpy_version'):
                self.assertEqual(serial[name], separate[name])
            for name in ('law_sha256', 'seed', 'trials', 'trial_ids'):
                self.assertEqual(serial['shards'][key][name], separate['shards'][key][name])
            self.assertGreaterEqual(separate['total_elapsed_seconds'], separate['compute_elapsed_seconds'])
        public = json.dumps(serial)
        for private in ('sensitive-example-race-id', 'sensitive-example-rider-id', '1-2-3', 'test.db'):
            self.assertNotIn(private, public)

    def test_missing_nine_car_case_holds_without_exposing_archive_data(self):
        with (
            patch.object(benchmark, 'load_archives', return_value=(object(), {})),
            patch.object(benchmark, 'evaluation_cases', return_value=iter(())),
            self.assertRaisesRegex(ValueError, '^GORICAL_BENCHMARK_NO_NINE_CAR_CASE$'),
        ):
            benchmark.run_benchmark(['secret-path'], mode='serial')

    def test_mode_is_validated_before_reading_archive(self):
        with patch.object(benchmark, 'load_archives') as loader:
            with self.assertRaisesRegex(ValueError, '^GORICAL_BENCHMARK_MODE$'):
                benchmark.run_benchmark(['ignored'], mode='parallel-without-shard')
        loader.assert_not_called()


if __name__ == '__main__':
    unittest.main()
