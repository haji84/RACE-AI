from datetime import datetime, timezone
from itertools import permutations
import json
from pathlib import Path
from unittest import TestCase

from race_ai.gorical.certified_history_future import (_checked_capture_payload, _dated_venue_history, _require_before,
                                                     _target_slice)
from research.chatgpt_dt_r1.policy import digest


class CertifiedHistoryFutureTest(TestCase):
    def test_dated_bank_is_known_at_target_clock_and_effective_only_on_earlier_kokura_days(self):
        repo = Path(__file__).resolve().parents[1]
        plan = json.loads((repo / 'docs/evidence/gorical-611/dated-venue-future-registration-20261207.json').read_bytes())
        self.assertEqual(plan.pop('registration_sha256'), digest(plan))
        card = dict(inputs_as_of=plan['input_at'], context={'venue': '81', 'lap_m': 400.})
        history = [dict(activity_day=day, context={'venue': venue})
                   for day, venue in (('2026-11-21', '81'), ('2026-11-24', '81'), ('2026-11-21', '45'))]
        merged, supported = _dated_venue_history(plan, card, history)
        self.assertEqual(supported, 1)
        self.assertEqual(merged[0]['context'], dict(venue='81', lap_m=400., straight_m=56.9, bank_angle_deg=34.03))
        self.assertEqual(merged[1:], history[1:])
        self.assertNotIn('lap_m', history[0]['context'])
        earlier_clock = '2026-12-07T05:42:20+09:00'
        when_unknown, supported = _dated_venue_history(dict(plan, input_at=earlier_clock),
                                                       dict(card, inputs_as_of=earlier_clock), history)
        self.assertEqual((when_unknown, supported), (history, 0))

    def test_target_slice_ignores_results_and_keeps_an_inclusive_fixed_cutoff_range(self):
        def original(number, hour):
            rid = f'2026120626{number:02}'
            return rid, dict(race_id=rid, cutoff_at=f'2026-12-06T{hour}:00+09:00',
                             observed_at='2026-12-06T09:00:00+09:00', evidence_sha256='a' * 64)

        rows = dict([original(1, '13:59'), original(2, '14:00'), original(3, '17:00'), original(4, '17:01')])
        selected = _target_slice(rows, '2026-12-06T14:00:00+09:00', '2026-12-06T17:00:00+09:00')
        self.assertEqual(selected, ['202612062602', '202612062603'])
        rows['202612068101'] = dict(rows['202612062602'], race_id='202612068101')
        self.assertEqual(_target_slice(rows, '2026-12-06T14:00:00+09:00', '2026-12-06T17:00:00+09:00',
                                       venue_code='81'), ['202612068101'])

    def test_deadline_is_strict_for_forecast_and_readback(self):
        deadline = datetime(2026, 12, 6, 4, 47, tzinfo=timezone.utc)
        _require_before('2026-12-06T13:46:59+09:00', deadline)
        with self.assertRaisesRegex(ValueError, 'DEADLINE'):
            _require_before('2026-12-06T13:47:00+09:00', deadline)

    def test_encrypted_payload_readback_requires_the_exact_frozen_probability_law(self):
        race = '202612062601'
        raw = {'-'.join(order): 0. for order in permutations('123', 3)}
        raw['1-2-3'] = 1.
        fixed = {ticket: (2000 * p + 1) / 2006 for ticket, p in raw.items()}
        case = dict(race_id=race, cutoff_at='2026-12-06T14:02:00+09:00',
                    roster={str(i):f'official:{i:06}' for i in range(1, 4)},
                    source_sha256='a' * 64, source_attestation_sha256='b' * 64,
                    training=[['c' * 64, 'd' * 64], ['e' * 64, 'f' * 64]], additional_races=1,
                    ability_changed=True, trifecta={'current_7d': raw, 'with_certified': raw.copy(),
                                                   'certified_half_count': fixed})
        payload = dict(schema='GORICAL_OLDER_CERTIFIED_HISTORY_CAPTURE_PRIVATE_V1', cases=[case])
        report = dict(frozen_cases_sha256=digest(payload), counts={'captured':1}, trials=1000,
                      input_at='2026-12-06T03:05:00+00:00')
        selected = {race: dict(cutoff_at=case['cutoff_at'], evidence_sha256=case['source_sha256'])}
        self.assertEqual(_checked_capture_payload(report, payload, selected), 1)
        case['trifecta']['certified_half_count']['1-2-3'] -= .01
        case['trifecta']['certified_half_count']['1-3-2'] += .01
        report['frozen_cases_sha256'] = digest(payload)
        with self.assertRaisesRegex(ValueError, 'LAW'):
            _checked_capture_payload(report, payload, selected)

        case['trifecta']['certified_half_count'] = {ticket: (2000 * value + 1) / 2006 for ticket, value in raw.items()}
        case['trifecta']['with_dated_venue'] = dict(raw)
        case['dated_venue'] = dict(history_races=0, training=list(case['training'][1]))
        report.update(variant='RETAINED_DATED_KOKURA_VENUE_V1', frozen_cases_sha256=digest(payload))
        report['counts'].update(with_dated_venue_history=0, dated_venue_distribution_changed=0)
        self.assertEqual(_checked_capture_payload(report, payload, selected), 1)

        case['trifecta']['with_dated_venue'].update({'1-2-3': 0., '1-3-2': 1.})
        report['frozen_cases_sha256'] = digest(payload)
        with self.assertRaisesRegex(ValueError, 'DATED_LAW'):
            _checked_capture_payload(report, payload, selected)

        case['dated_venue'].update(history_races=1, training=['9' * 64, 'f' * 64])
        report['counts'].update(with_dated_venue_history=1, dated_venue_distribution_changed=1)
        report['frozen_cases_sha256'] = digest(payload)
        self.assertEqual(_checked_capture_payload(report, payload, selected), 1)
        case['dated_venue']['training'][1] = 'a' * 64
        report['frozen_cases_sha256'] = digest(payload)
        with self.assertRaisesRegex(ValueError, 'DATED_LAW'):
            _checked_capture_payload(report, payload, selected)
