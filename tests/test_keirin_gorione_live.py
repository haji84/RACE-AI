"""Verify the distinct public GORIONE projection and clock boundary."""
from datetime import datetime
from itertools import permutations
from pathlib import Path
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1 import gorione
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.public_shortlists import MODEL_SHA as DT_SHA
from scripts import keirin_gorione_live as live
from scripts import keirin_publish_dt_r1_shortlists as publisher
from race_ai import keirin_official_run_history as codec


class GorioneProjectionTest(unittest.TestCase):
    def example(self):
        cars = [1, 2, 3, 4]
        def law(n, p):
            return [{'cars': list(ticket), 'probability': p}
                    for ticket in permutations(cars, n)]
        return dict(day='2026-12-01', race_id='202612012706', model_id='chatgpt-dt-r1',
                    model_sha256=gorione.MODEL_SHA, input_sha256='1' * 64,
                    source_attestation_sha256='2' * 64, feature_input_sha256='3' * 64,
                    status='READY', cohort='prospective', prediction_at='2026-12-01T11:00:00+09:00',
                    inputs_as_of='2026-12-01T10:59:00+09:00', cutoff_at='2026-12-01T11:20:00+09:00',
                    trifectas=law(3, 1 / 24), exactas=law(2, 1 / 12))

    def pair(self):
        f = self.example()
        b = dict(f, model_sha256=DT_SHA, prediction_at=f['inputs_as_of'])
        return f, b

    def test_separate_projection_has_no_private_distribution(self):
        f, b = self.pair()
        row = gorione.select_pair(f, b, '2026-12-01T11:02:00+09:00', '2026-12-01T11:01:00+09:00')
        self.assertEqual(len(row['tickets']), 5)
        self.assertEqual(row['exacta_top2'], [[1, 2], [1, 3]])
        self.assertEqual(row['dt_r1']['model_sha256'], DT_SHA)
        self.assertEqual(row['dt_r1']['selected_at'], '2026-12-01T11:01:00+09:00')
        self.assertEqual(row['dt_r1']['exacta_top2'], [[1, 2], [1, 3]])
        self.assertNotIn('probability', repr(row))
        packet = gorione.project_day('2026-12-01', 'a' * 40, '2026-12-01T11:10:00+09:00', [row])
        self.assertEqual(packet['model_id'], 'gorione')
        self.assertNotEqual(packet['model_sha256'], DT_SHA)

    def test_rejects_wrong_pin_and_too_late_selection(self):
        with self.assertRaises(ValueError):
            gorione.select(dict(self.example(), model_sha256=DT_SHA), '2026-12-01T11:02:00+09:00')
        with self.assertRaises(ValueError):
            gorione.select(self.example(), '2026-12-01T11:05:01+09:00')

    def test_public_validation_rejects_surprise_private_fields(self):
        f, b = self.pair()
        row = gorione.select_pair(f, b, '2026-12-01T11:02:00+09:00', '2026-12-01T11:01:00+09:00')
        with self.assertRaises(ValueError):
            gorione.project_day('2026-12-01', 'a' * 40, '2026-12-01T11:10:00+09:00',
                                [dict(row, feature_input_sha256='3' * 64)])

    def test_pair_requires_same_feature_digest(self):
        candidate = self.example()
        baseline = dict(candidate, model_sha256=DT_SHA, prediction_at=candidate['inputs_as_of'])
        rid = candidate['race_id']
        self.assertIn(rid, gorione.checked_arms({rid: baseline}, {rid: candidate})['gorione'])
        with self.assertRaisesRegex(ValueError, 'GORIONE_COMMON_FEATURES'):
            gorione.checked_arms({rid: baseline}, {rid: dict(candidate, feature_input_sha256='4' * 64)})

    def test_shortlist_caps_follow_only_timely_anchor_odds(self):
        f, b = self.pair()
        # Uniform seven-rider law keeps the probability mass below the coverage target at twelve picks.
        cars = list(range(1, 8))
        f = dict(f, trifectas=[dict(cars=list(x), probability=1/210) for x in permutations(cars, 3)],
                 exactas=[dict(cars=list(x), probability=1/42) for x in permutations(cars, 2)])
        b = dict(f, model_sha256=DT_SHA, prediction_at=f['inputs_as_of'])
        selected = '2026-12-01T11:02:00+09:00'
        separate = public_shortlists.select(b, cutoff_at=b['cutoff_at'], source_at=b['inputs_as_of'], selected_at=selected)
        self.assertEqual(len(separate['tickets']), 12)
        offered = public_shortlists.standalone_points(separate, b['day'])
        self.assertEqual((len(offered['tickets']), offered['reason']), (8, 'STANDARD_CAP'))
        for multiple, observed, cap in [(None, selected, 8), (10, selected, 2), (20, selected, 4),
                                        (99.9, selected, 8), (100, selected, 8),
                                        (100, '2026-12-01T11:03:00+09:00', 8)]:
            with self.subTest(multiple=multiple, observed=observed):
                book = None if multiple is None else dict(published_at=observed, races=[dict(
                    race_id=f['race_id'], source_at='2026-12-01T11:00:00+09:00', observed_at=observed,
                    starter_cars=cars, quotes={'1-2-3': multiple})])
                row = gorione.market_pair(f, b, selected, book)
                self.assertEqual(len(row['tickets']), cap)
                self.assertEqual(len(row['dt_r1']['tickets']), cap)
                self.assertEqual(row['odds'] is not None, multiple is not None and observed == selected)
                gorione.project_day(f['day'], 'a' * 40, selected, [row], policy=gorione.ODDS_POLICY)
        book['published_at'] = book['races'][0]['observed_at'] = selected
        book['races'][0]['starter_cars'] = [1, 2, 3, 4, 5, 6, 8]
        self.assertIsNone(gorione.market_pair(f, b, selected, book)['odds'])

    def test_three_competing_winners_allow_wide_slates_without_a_price_threshold(self):
        f, _ = self.pair()
        cars = list(range(1, 8))
        orders = list(permutations(cars, 3))
        for count in (8, 9, 10, 11, 12):
            with self.subTest(count=count):
                leading = {order for winner in (1, 2, 3) for order in
                           [ticket for ticket in orders if ticket[0] == winner][:count // 3 + (winner <= count % 3)]}
                mass = {order: .015 if order in leading else (1 - .015 * count) / (210 - count)
                        for order in orders}
                candidate = dict(f, trifectas=[dict(cars=list(order), probability=p) for order, p in mass.items()],
                    exactas=[dict(cars=list(pair), probability=sum(mass[pair + (car,)] for car in cars if car not in pair))
                             for pair in permutations(cars, 2)])
                baseline = dict(candidate, model_sha256=DT_SHA, prediction_at=f['inputs_as_of'])
                selected = '2026-12-01T11:02:00+09:00'
                row = gorione.market_pair(candidate, baseline, selected, None)
                separate = public_shortlists.select(baseline, cutoff_at=f['cutoff_at'], source_at=f['inputs_as_of'],
                                                    selected_at=selected)
                offered = public_shortlists.standalone_points(separate, f['day'], forecast=baseline)
                for selection in (row, row['dt_r1'], offered):
                    self.assertEqual(len(selection['tickets']), count)
                    self.assertEqual(selection['reason'] == 'UPSET_SPREAD', count > 8)
                gorione.project_day(f['day'], 'a' * 40, selected, [row], policy=gorione.ODDS_POLICY)
                if count > 8:
                    book = dict(published_at=selected, races=[dict(race_id=f['race_id'], starter_cars=cars,
                        source_at=selected, observed_at=selected, quotes={'1-2-3': 10})])
                    self.assertEqual(gorione.market_pair(candidate, baseline, selected, book)['tickets'], row['tickets'])
                    packet = public_shortlists.project_day(f['day'], model_sha256=DT_SHA, input_commit='a'*40,
                                                           published_at=selected, races=[separate])
                    self.assertEqual(publisher._display(packet, datetime.fromisoformat(selected), {
                        f['race_id']: baseline})['races'], [offered])
                    self.assertEqual(len(publisher._display(packet, datetime.fromisoformat(f['cutoff_at']), {
                        f['race_id']: baseline})['races'][0]['tickets']), 8)
                    with self.assertRaisesRegex(ValueError, 'DT_R1_UPSET_REQUIRES_ORIGINAL'):
                        publisher.publish(None, dict(packet, races=[offered]))

    def test_compares_actual_selected_tickets_separately_from_the_fixed_ranks(self):
        f, b = self.pair()
        offer = gorione.market_pair(f, b, '2026-12-01T11:02:00+09:00', None)
        offer['tickets'] = [[2, 1, 3]]
        outcome = dict(race_id=offer['race_id'], result_status='VERIFIED_NORMAL', top3=[1, 2, 3])
        scored = live._score_offered([offer], [outcome])
        self.assertEqual(scored['gorione']['trifecta'], dict(scored=1, hits=0, quoted=0))
        self.assertEqual(scored['frozen_dt_r1']['trifecta'], dict(scored=1, hits=1, quoted=0))

    def test_publication_appends_only_to_separate_lane_while_open(self):
        forecast, control = self.pair()
        forecasts = {forecast['race_id']: forecast}
        baseline = {control['race_id']: control}
        with patch.object(live.public, '_append_candidates', return_value={'state': 'GORIONE_PUBLIC_UPDATED'}) as append:
            ok = live.publish_rows(None, '2026-12-01', 'a' * 40, forecasts, '2026-12-01T11:02:00+09:00',
                                   lambda: datetime.fromisoformat('2026-12-01T11:10:00+09:00'), baseline=baseline,
                                   baseline_frozen_at='2026-12-01T11:01:00+09:00')
            self.assertEqual(ok['state'], 'GORIONE_PUBLIC_UPDATED')
            published = append.call_args.args
            self.assertEqual(published[2], 'gorione')
            self.assertEqual(published[1]['races'][0]['starter_cars'], [1, 2, 3, 4])
            with self.assertRaisesRegex(ValueError, 'GORIONE_PUBLICATION_CUTOFF'):
                live.publish_rows(None, '2026-12-01', 'a' * 40, forecasts, '2026-12-01T11:02:00+09:00',
                                  lambda: datetime.fromisoformat('2026-12-01T11:20:00+09:00'), baseline=baseline,
                                   baseline_frozen_at='2026-12-01T11:01:00+09:00')
            self.assertEqual(append.call_count, 1)

    def test_retains_both_originals_as_ciphertext_on_existing_branch(self):
        repo = Path(__file__).resolve().parents[1]
        key = (repo / 'docs/evidence/2026-11-18/keirin_owner_existing_rsa_public_spki3072.pem').read_bytes()
        day = '2026-12-01'
        packet = {'day_jst': day, 'safe_report': {'day_jst': day}, 'arms': {'frozen_dt_r1': {}, 'gorione': {}}}
        written = {}

        def push(repo, head, files, message):
            written.update(files)
            return 0, 'b' * 40

        with patch.object(live.records, 'fetch_partial_head', side_effect=('a' * 40, 'b' * 40)), \
             patch.object(live.archive, 'read_blob_bytes', side_effect=lambda _, __, path, **___: written.get(path)), \
             patch.object(live.archive, '_push_archive_files', side_effect=push) as append:
            head = live.retain(repo, day, packet, key=key, private=b'', observed_at=day + 'T10:00:00+09:00')
        self.assertEqual(head, 'b' * 40)
        self.assertEqual(append.call_count, 1)
        path, raw = next(iter(written.items()))
        self.assertEqual(path, f'{live.ARCHIVE_ROOT}/{day}/original.sealed.json')
        self.assertEqual(codec._checked_cipher(raw)['day_jst'], day)
        self.assertNotIn(b'frozen_dt_r1', raw)


if __name__ == '__main__':
    unittest.main()
