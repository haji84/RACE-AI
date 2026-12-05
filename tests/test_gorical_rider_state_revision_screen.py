from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import rider_state_revision_screen as screen
from research.chatgpt_dt_r1.policy import digest
from tests.test_gorical_rider_state_audit import example


DAY = '2026-10-08'
PRIOR = '2026-10-07'
AT = datetime(2026, 10, 8, 4, tzinfo=timezone.utc)
PIN = 'c' * 40


def result_chain(*, count=2, race_number=1):
    _, source = example()
    raw, = source.comparison_args['history_args']['history_records']
    race = f'2026100701{race_number:02d}'
    original = dict(race_id=race, evidence_sha256='f' * 64)
    versions, rows = [], {}
    for pos in range(count):
        stamp = datetime(2026, 10, 7, 2, tzinfo=timezone.utc) + timedelta(minutes=pos)
        sha = f'{(race_number * 16 + pos):064x}'
        versions.append(dict(race_id=race, observed_at=stamp.isoformat(), evidence_sha256=sha))
        rows[sha] = dict(deepcopy(raw), race_id=race, result_at=stamp.isoformat(),
                         result_revision_evidence_sha256=sha, source_original_evidence_sha256='f' * 64)
    return original, versions, rows


def run_screen(chains, *, at=AT, prior=PRIOR):
    originals, results, rows = {}, {}, {}
    for original, versions, projections in chains:
        race = original['race_id']
        originals[race], results[race] = original, versions
        rows.update(projections)
    empty = dict(originals={}, results={})

    def open_day(day):
        data = dict(originals=originals, results=results) if day == prior else empty
        return SimpleNamespace(day=day, head=PIN, index=data)

    def restore(store, original, versions, at):
        selected = rows[versions[-1]['evidence_sha256']]
        if isinstance(selected, Exception):
            raise selected
        return selected

    reader = Mock(_store=Mock(side_effect=open_day), _latest=Mock(side_effect=restore))
    with patch.object(screen, 'RecordStore', return_value=open_day(DAY)), patch.object(
            screen, 'OfficialHistory', return_value=reader):
        public, details = screen.screen_rider_state_revisions('.', DAY, PIN, b'fixture', at=at)
    return public, details, reader


class RiderStateRevisionScreenTests(unittest.TestCase):
    def test_compares_model_facts_without_treating_arrival_time_as_a_change(self):
        equivalent = result_chain()
        changed = result_chain(race_number=2)
        raw_changed = changed[2][changed[1][-1]['evidence_sha256']]
        first, second, *_ = raw_changed['result_rows']
        first['rank'], second['rank'] = second['rank'], first['rank']
        excluded = result_chain(race_number=3)
        for row in excluded[2].values():
            row['result_rows'][0].update(status='DNF', rank=None)
        public, details, reader = run_screen((equivalent, changed, excluded))
        self.assertEqual(public['schema'], 'GORICAL_RIDER_STATE_REVISION_SCREEN_V1')
        self.assertEqual(public['state'], 'MATERIAL_REVISIONS_FOUND')
        self.assertEqual(public['counts'], dict(candidate_pairs=3, candidate_versions=6,
            verified_pairs=3, meaning_changed=1, equivalent=1, both_model_ineligible=1, held=0))
        self.assertEqual(reader._latest.call_count, 6)
        self.assertEqual(public['details_sha256'], digest(details))
        for _, versions, _ in (equivalent, changed, excluded):
            self.assertNotIn(versions[-1]['evidence_sha256'], str(public))
        material, = [row for row in details['records'] if row['classification'] == 'meaning_changed']
        self.assertEqual(material['forecast_revision_sha256'], changed[1][-1]['evidence_sha256'])
        self.assertEqual(material['previous_result_available_at'], changed[1][0]['observed_at'])

    def test_no_material_revisions_requires_complete_coverage(self):
        good = result_chain()
        public, _, _ = run_screen((good,))
        self.assertEqual(public['state'], 'NO_MATERIAL_REVISIONS')
        bad = result_chain(race_number=2)
        bad[2][bad[1][-1]['evidence_sha256']] = ValueError('PRIVATE_FIXTURE_FAILURE')
        public, details, _ = run_screen((good, bad))
        self.assertEqual(public['state'], 'HELD_REVISION_COVERAGE')
        self.assertEqual(public['counts']['held'], 1)
        self.assertEqual(public['counts']['verified_pairs'], 1)
        self.assertNotIn('PRIVATE_FIXTURE_FAILURE', str(details))

    def test_rejects_mismatched_origin_and_revisions_with_the_same_clock(self):
        wrong_origin = result_chain()
        wrong_origin[2][wrong_origin[1][-1]['evidence_sha256']]['source_original_evidence_sha256'] = 'e' * 64
        same_clock = result_chain(race_number=2)
        same_clock[1][1]['observed_at'] = same_clock[1][0]['observed_at']
        public, _, _ = run_screen((wrong_origin, same_clock))
        self.assertEqual(public['counts']['held'], 2)
        self.assertEqual(public['counts']['verified_pairs'], 0)

    def test_counts_a_revision_that_enters_model_history_as_material(self):
        chain = result_chain()
        first = chain[2][chain[1][0]['evidence_sha256']]
        first['result_rows'][0].update(status='DNF', rank=None)
        public, _, _ = run_screen((chain,))
        self.assertEqual(public['counts']['meaning_changed'], 1)

    def test_reports_the_screen_boundary_for_revisions_arriving_on_the_forecast_day(self):
        chain = result_chain()
        observed = (AT - timedelta(minutes=1)).isoformat()
        latest = chain[1][-1]
        latest['observed_at'] = observed
        chain[2][latest['evidence_sha256']]['result_at'] = observed
        public, _, _ = run_screen((chain,))
        self.assertEqual(public['revision_cutoff_at'], AT.isoformat())
        self.assertEqual(public['state'], 'NO_MATERIAL_REVISIONS')
        self.assertEqual(public['counts']['verified_pairs'], 1)

    def test_excludes_revisions_at_screen_clock_or_after_the_target_day(self):
        equal = result_chain()
        equal[1][-1]['observed_at'] = AT.isoformat()
        public, _, reader = run_screen((equal,))
        self.assertEqual(public['state'], 'NO_ELIGIBLE_REVISION_PAIRS')
        reader._latest.assert_not_called()
        late = result_chain()
        late[1][-1]['observed_at'] = '2026-10-08T15:00:00+00:00'
        public, _, reader = run_screen((late,), at=datetime(2026, 10, 9, tzinfo=timezone.utc))
        self.assertEqual(public['counts']['candidate_pairs'], 0)
        self.assertEqual(public['revision_cutoff_at'], '2026-10-09T00:00:00+09:00')
        reader._latest.assert_not_called()

    def test_revisions_outside_the_screen_clock_do_not_change_historical_coverage(self):
        chain = result_chain(count=4)
        chain[1][2]['observed_at'] = (AT + timedelta(hours=2)).isoformat()
        chain[1][3]['observed_at'] = (AT + timedelta(hours=1)).isoformat()
        public, _, reader = run_screen((chain,))
        self.assertEqual(public['state'], 'NO_MATERIAL_REVISIONS')
        self.assertEqual(public['counts']['verified_pairs'], 1)
        self.assertEqual(reader._latest.call_count, 2)

    def test_scans_seven_preceding_days_and_holds_over_budget_without_reading_versions(self):
        chains = [result_chain(race_number=i) for i in range(1, 14)]
        public, _, reader = run_screen(chains)
        self.assertEqual(public['state'], 'HELD_REVISION_COVERAGE')
        self.assertEqual(public['counts']['held'], 13)
        self.assertEqual(public['counts']['candidate_versions'], 26)
        self.assertEqual([call.args[0] for call in reader._store.call_args_list],
                         [f'2026-10-{i:02d}' for i in range(1, 8)])
        reader._latest.assert_not_called()

    def test_reads_every_version_at_the_complete_coverage_limit(self):
        chains = [result_chain(race_number=i) for i in range(1, 13)]
        public, details, reader = run_screen(chains)
        self.assertEqual(public['state'], 'NO_MATERIAL_REVISIONS')
        self.assertEqual(public['counts']['verified_pairs'], 12)
        self.assertEqual(public['counts']['candidate_versions'], 24)
        self.assertEqual(reader._latest.call_count, 24)
        self.assertEqual(len(details['records']), 12)
