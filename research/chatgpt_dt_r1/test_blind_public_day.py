"""Synthetic packets for the full-day, results-free DT-R1 public projection."""
from copy import deepcopy
import unittest

from scripts import keirin_dt_r1_blind_day as blind

from research.chatgpt_dt_r1 import blind_public_day, public_shortlists
from research.chatgpt_dt_r1 import test_blind_day as fixtures


DAY = fixtures.DAY
PUBLISH = f'{DAY}T22:40:00+09:00'


def packets():
    rid, extra = fixtures.RACES[:2]
    normal = fixtures.forecast(rid)
    picks = dict(race_id=rid, forecast_status='READY', cutoff_at=normal['cutoff_at'],
        inputs_as_of=normal['prediction_at'], adaptive_trifecta_points=2,
        trifecta_top12=[ticket['cars'] for ticket in normal['trifectas']],
        exacta_top2=[ticket['cars'] for ticket in normal['exactas'][:2]])
    day = dict(schema=blind.SCHEMA, scope=blind.SCOPE, day_jst=DAY, model_id=public_shortlists.MODEL,
        model_sha256=public_shortlists.MODEL_SHA, selection_policy=public_shortlists.POLICY,
        forecasts_frozen_at=fixtures.NOW.isoformat(),
        races=[picks, dict(race_id=extra, forecast_status='SAVED_PRERACE_SOURCE_MISSING')])
    supplemental_forecast = dict(fixtures.forecast(extra), cohort='retrospective', prediction_at=None,
        cutoff_at=None, source_attestation_sha256='e'*64)
    selection = public_shortlists.select(supplemental_forecast, cutoff_at=fixtures.CUTOFF,
        source_at=f'{DAY}T11:00:00+09:00', selected_at=f'{DAY}T22:10:00+09:00')
    origin = dict(line_status='CONTESTED', source_sha256='b'*64, receipt_sha256='e'*64,
        readback_at=f'{DAY}T11:15:00+09:00', inputs_as_of=fixtures.AS_OF, calculated_at=f'{DAY}T22:00:00+09:00')
    supplement = dict(schema=blind.LINE_HOLD_SCHEMA, scope=blind.LINE_HOLD_SCOPE, day_jst=DAY,
        model_sha256=public_shortlists.MODEL_SHA, forecasts_frozen_at=f'{DAY}T22:20:00+09:00',
        forecasts={extra: supplemental_forecast}, selections={extra: selection}, source_evidence={extra: origin})
    return day, {rid: normal}, supplement


class BlindPublicDayTests(unittest.TestCase):
    def project(self, normal, forecasts, supplement):
        return blind_public_day.project(DAY, normal, forecasts, supplement, input_commit='c'*40,
                                        published_at=PUBLISH)

    def test_projects_entire_registry_with_only_public_fields_and_actual_clocks(self):
        normal, forecasts, supplement = packets()
        packet = self.project(normal, forecasts, supplement)
        self.assertEqual(packet, self.project(dict(normal, races=tuple(normal['races'])), forecasts, supplement))
        self.assertEqual(packet.keys(), public_shortlists.DAY_FIELDS)
        self.assertEqual([row['race_id'] for row in packet['races']], list(fixtures.RACES[:2]))
        self.assertTrue(all(row.keys() == public_shortlists.RACE_FIELDS for row in packet['races']))
        first, extra = packet['races']
        self.assertEqual(first['selected_at'], normal['forecasts_frozen_at'])
        self.assertEqual(first['source_at'], fixtures.AS_OF)
        self.assertEqual(extra, supplement['selections'][extra['race_id']])
        for secret in ('probability', 'receipt_sha256', 'trifecta_top12', 'source_evidence', 'exacta_top2'):
            self.assertNotIn(secret, str(packet))
        supplement['selections'][extra['race_id']]['tickets'].clear()
        self.assertEqual(len(extra['tickets']), 2)

    def test_missing_complement_or_duplicate_registry_fails_closed(self):
        normal, forecasts, supplement = packets()
        for mutated in (dict(supplement, selections={}), dict(supplement, source_evidence={}),
                        dict(supplement, forecasts={}, selections={}, source_evidence={})):
            with self.assertRaises(ValueError):
                self.project(normal, forecasts, mutated)
        with self.assertRaises(ValueError):
            self.project(dict(normal, races=normal['races'] + [normal['races'][0]]), forecasts, supplement)
        with self.assertRaises(ValueError):
            self.project(normal, {}, supplement)

    def test_overlap_fails_even_when_both_forecast_maps_have_valid_values(self):
        normal, forecasts, supplement = packets()
        normal_rid = next(iter(forecasts))
        for key in ('forecasts', 'selections', 'source_evidence'):
            supplement[key] = {normal_rid: next(iter(supplement[key].values()))}
        with self.assertRaises(ValueError):
            self.project(normal, forecasts, supplement)

    def test_changed_normal_point_count_or_ranked_prefix_fails_closed(self):
        normal, forecasts, supplement = packets()
        for change in (dict(adaptive_trifecta_points=3), dict(trifecta_top12=[[3, 2, 1]])):
            mutated = deepcopy(normal)
            mutated['races'][0].update(change)
            with self.assertRaises(ValueError):
                self.project(mutated, forecasts, supplement)

    def test_rejects_changed_supplement_shortlist_source_freeze_or_policy(self):
        normal, forecasts, supplement = packets()
        extra = next(iter(supplement['forecasts']))
        changed = deepcopy(supplement)
        changed['selections'][extra]['tickets'].reverse()
        wrong_source = deepcopy(supplement)
        wrong_source['source_evidence'][extra]['receipt_sha256'] = 'b'*64
        for mutated in (changed, wrong_source, dict(supplement, forecasts_frozen_at=f'{DAY}T22:05:00+09:00'),
                        dict(supplement, selection_policy='other')):
            with self.assertRaises(ValueError):
                self.project(normal, forecasts, mutated)


if __name__ == '__main__':
    unittest.main()
