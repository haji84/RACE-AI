"""Prospective support discovery must retain causal, registry-bound evidence."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from race_ai.gorical import certified_history_support as support
from race_ai.gorical.certified_history_future import _DATED_REGISTRATION, _DATED_TARGET_ARCHIVE
from research.chatgpt_dt_r1.policy import clock, digest


REPO = Path(__file__).resolve().parents[1]
PLAN = json.loads((REPO / _DATED_REGISTRATION).read_bytes())


def _riders(*ids):
    return [dict(number=index, rider_id=f'official:{registration:06d}')
            for index, registration in enumerate(ids, 1)]


def _row(day, registrations, available_at='2026-12-01T01:00:00+09:00'):
    return dict(race_id=day.replace('-', '') + '8101', activity_day=day,
                available_at=available_at, entrants=_riders(*registrations), context={'venue': '81'})


class VenueSupportTests(unittest.TestCase):
    def test_roster_history_distinguishes_dated_overlap_and_never_uses_later_result(self):
        card = dict(race_id='202612078101', entrants=_riders(10, 20, 30),
                    inputs_as_of=PLAN['input_at'], context={'venue': '81', 'lap_m': 400})
        coverage = support._card_support(PLAN, card, [
            _row('2026-11-21', [99, 20, 77]),
            _row('2026-11-28', [51, 52, 10]),
            _row('2026-11-22', [11, 12, 13]),
            _row('2026-11-23', [30, 52, 60], available_at=PLAN['input_at']),
        ])
        self.assertEqual(coverage, (2, 1))
        same_roster_without_dated_history = dict(card, entrants=_riders(10, 21, 31))
        self.assertEqual(support._card_support(PLAN, same_roster_without_dated_history,
                                              [_row('2026-11-28', [51, 52, 10])]), (1, 0))

    def test_arbitrary_archive_is_rejected_before_reading_target_or_training(self):
        with patch.object(support, '_read_scope') as target, patch.object(support, '_qualified_history') as history:
            with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_SUPPORT_SCOPE'):
                support.run_screen(REPO, '0' * 40, b'key')
            target.assert_not_called()
            history.assert_not_called()

    def test_t15_screen_checks_both_input_and_deadline_before_reading_history(self):
        for now in ('2026-12-07T05:44:59+09:00', '2026-12-07T15:35:00+09:00'):
            with self.subTest(now=now):
                with (patch.object(support, '_now', return_value=clock(now)),
                      patch.object(support, '_read_scope', return_value=(
                          PLAN, PLAN['registration_sha256'], object(), {}, clock('2026-12-07T15:35:00+09:00'))),
                      patch.object(support, '_qualified_history') as history):
                    with self.assertRaises(ValueError):
                        support.run_screen(REPO, _DATED_TARGET_ARCHIVE, b'key')
                    history.assert_not_called()

    def test_screen_uses_only_authenticated_cards_and_publishes_aggregate_counts(self):
        races = {'202612078101': {'evidence_sha256': '1' * 64},
                 '202612078102': {'evidence_sha256': '2' * 64}}
        # The target store intentionally has no result interface.
        store = object()
        card = dict(race_id='202612078101', entrants=_riders(10, 20, 30),
                    inputs_as_of=PLAN['input_at'], context={'venue': '81', 'lap_m': 400})
        historical = [_row('2026-11-28', [50, 10, 70])]
        with (patch.object(support, '_now', return_value=clock('2026-12-07T06:25:00+09:00')),
              patch.object(support, '_read_scope', return_value=(
                  PLAN, PLAN['registration_sha256'], store, races, clock('2026-12-07T15:35:00+09:00'))),
              patch.object(support, '_qualified_history', return_value=(historical, {'result_held_races': 36})),
              patch.object(support.records, 'prefetch_original_sources') as prefetch,
              patch.object(support, 'GitHubEvidenceClient'),
              patch.object(support, '_read_official_target') as original,
              patch.object(support, 'official_race', return_value=card)):
            original.side_effect = [
                (races['202612078101'], None, None, {'race_class': 'S'}),
                ValueError('source held'),
            ]
            report = support.run_screen(REPO, _DATED_TARGET_ARCHIVE, b'key')
        prefetch.assert_called_once_with(store, races)
        self.assertEqual([call.kwargs['at'] for call in original.call_args_list], [PLAN['input_at']] * 2)
        self.assertEqual(report['counts'], dict(historical_candidates=37, historical_admitted=1,
                             target_registered=2, target_authenticated=1, target_held=1,
                             targets_with_same_venue_history=1, targets_with_dated_venue_history=0,
                             targets_with_undated_history_only=1))
        self.assertEqual((report['future_outcomes_read'], report['model_fit_attempts']), (0, 0))
        self.assertEqual(report.pop('evidence_sha256'), digest(report))
        self.assertNotIn('202612078101', json.dumps(report))
        self.assertNotIn('official:000010', json.dumps(report))
