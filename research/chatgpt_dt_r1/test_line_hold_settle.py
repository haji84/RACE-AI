"""The result branch must not be opened until the frozen supplement is authenticated."""

import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1.test_blind_day import AS_OF, CUTOFF, DAY, NOW, RACES, forecast
from research.chatgpt_dt_r1.public_shortlists import select
from scripts import keirin_dt_r1_line_hold_settle as settlement


class LineHoldSettlementTests(unittest.TestCase):
    def test_receipt_failure_never_opens_the_result_snapshot(self):
        load_results = Mock()
        with patch.object(settlement, 'restore', side_effect=ValueError('invalid artifact')):
            with self.assertRaisesRegex(ValueError, 'invalid artifact'):
                settlement.evaluate(object(), '1234', DAY, b'private-fixture', load_results=load_results, now=lambda: NOW)
        load_results.assert_not_called()

    def test_valid_frozen_packet_scores_without_regenerating_forecasts(self):
        race = RACES[-1]
        original = dict(forecast(race), cohort='retrospective', prediction_at=None, cutoff_at=None)
        selection = select(original, cutoff_at=CUTOFF, source_at=AS_OF, selected_at=NOW.isoformat())
        doc = dict(forecasts={race: original}, selections={race: selection})
        receipt = dict(registered_races=3, forecast_races=1, model_sha256=original['model_sha256'],
                       forecast_cipher_sha256='f'*64, forecasts_frozen_at=NOW.isoformat(), packet_sha256='a'*64)
        loader = Mock(return_value=('c'*40, dict(results=(None, None), rosters=(None, None))))
        with patch.object(settlement, 'restore', return_value=(doc, receipt)):
            report = settlement.evaluate(object(), '1234', DAY, b'private-fixture', load_results=loader, now=lambda: NOW)
        loader.assert_called_once_with()
        self.assertEqual((report['registered_races'], report['forecast_races'], report['common_scorable']), (3, 1, 0))
        self.assertEqual(report['forecast_cipher_sha256'], receipt['forecast_cipher_sha256'])
        self.assertEqual(report['new_forecasts'], 0)
        self.assertEqual(report['result_snapshot_commit'], 'c'*40)
        self.assertNotIn(race, str(report))

    def test_publication_validates_both_origins_before_opening_the_publisher(self):
        with (patch.object(settlement.blind, '_restore_private_projection') as restore_normal,
              patch.object(settlement, 'restore', side_effect=ValueError('bad supplement')),
              patch.object(settlement.records, 'fetch_partial_head') as fetch_registry,
              patch.object(settlement.public_dt_r1, 'publish') as publish,
              patch.object(settlement, '_published_results') as results):
            restore_normal.return_value = ({}, {}, {})
            with self.assertRaisesRegex(ValueError, 'bad supplement'):
                settlement._publish_day(None, None, object(), '1234', '1235', DAY, b'private-fixture', lambda: NOW)
        restore_normal.assert_called_once()
        fetch_registry.assert_not_called()
        publish.assert_not_called()
        results.assert_not_called()
