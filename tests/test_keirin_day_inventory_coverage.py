"""Exercise the census comparison with the saved-registry and calendar fixtures."""

from hashlib import sha256
import importlib.util
import json
import unittest

from race_ai import keirin_official_nationwide_extension as extension
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_public_forecasts as public_forecasts
from tests.test_keirin_official_schedule import meeting, page, venue
from tests.test_keirin_official_sp_receipt import AT, DAY, html, list_data


MODULE = 'race_ai.keirin_day_inventory_coverage'
PREFIX = DAY.replace('-', '')


def payload(prior=()):
    raw = page([
        venue(98, [meeting('2030-01-14', '2030-01-16')]),
        venue(97, [meeting('2030-01-17', '2030-01-19', 'B' * 43)]),
        venue(96, []),
    ])
    calendar = dict(raw_bytes=raw, expected_sha256=sha256(raw).hexdigest(), observed_at=AT)
    raw_list = html(list_data())
    sources = [dict(venue_code=98, raw_bytes=raw_list, expected_sha256=sha256(raw_list).hexdigest(),
                    observed_at=AT, http_status=200)]
    registry = extension.register_day(calendar_receipt=calendar, list_sources=sources,
                                      event_day=DAY, now=AT, prior_race_ids=prior)
    states = [dict(race_id=race_id, state='WAITING_SOURCE_CAPTURE', condition_state='HISTORY_NOT_COLLECTED')
              for race_id in registry['registered_race_ids']]
    return dict(schema=records.DAY_SCHEMA, day_jst=DAY, observed_at=AT.isoformat(), prior_race_ids=prior,
                registry=registry, inventory=dict(calendar_receipt=calendar, list_sources=sources), states=states)


def reference(*slots):
    return dict(schema=public_forecasts.REFERENCE_SCHEMA, day=DAY, published_at='2030-01-14T16:59:00+00:00',
                races=[dict(race_id=PREFIX + slot, cutoff_at=DAY+'T14:00:00+09:00',
                            saved_at='2030-01-14T16:58:00+00:00', a=[[1, 2, 3]], b=[[2, 1, 3]])
                       for slot in slots])


class SavedDayInventoryCoverageTests(unittest.TestCase):
    def compare(self, official, public):
        self.assertIsNotNone(importlib.util.find_spec(MODULE), 'saved census comparison missing')
        return importlib.import_module(MODULE).compare_saved_inventory(official, public)

    def test_counts_exact_gaps_and_separates_calendar_evidence(self):
        official = payload(prior=(PREFIX+'9804',))
        report = self.compare(official, reference('9801', '9804', '9805', '9701', '9601', '9501'))
        self.assertEqual(report['state'], 'REFERENCE_GAP_DETECTED')
        self.assertEqual(report['official_registered_races'], 4)
        self.assertEqual(report['official_observed_races'], 3)
        self.assertEqual(report['official_only_registered_races'], 2)
        self.assertEqual(report['reference_races'], 6)
        self.assertEqual(report['reference_missing_from_registered_races'], 4)
        self.assertEqual(report['reference_missing_from_observed_races'], 5)
        self.assertEqual(report['reference_missing_venues'], [
            dict(venue_code='95', reference_missing_from_registered_races=1,
                 reference_missing_from_observed_races=1, official_calendar_state='NO_VENUE'),
            dict(venue_code='96', reference_missing_from_registered_races=1,
                 reference_missing_from_observed_races=1, official_calendar_state='NO_MATCHING_DATE'),
            dict(venue_code='97', reference_missing_from_registered_races=1,
                 reference_missing_from_observed_races=1, official_calendar_state='NO_MATCHING_DATE'),
            dict(venue_code='98', reference_missing_from_registered_races=1,
                 reference_missing_from_observed_races=2, official_calendar_state='MATCHING_DATE'),
        ])
        self.assertFalse(report['official_inventory_complete'])
        self.assertFalse(report['national_universe_verified'])
        rendered = json.dumps(report)
        self.assertNotIn(PREFIX, rendered)
        self.assertNotIn('INVENTED_PRIVATE_SOURCE_VALUE', rendered)
        self.assertNotIn('[1, 2, 3]', rendered)

    def test_reference_agreement_leaves_the_national_universe_unverified(self):
        report = self.compare(payload(), reference('9801', '9802', '9803'))
        self.assertEqual(report['state'], 'NO_REFERENCE_GAP_DETECTED')
        self.assertTrue(report['official_inventory_complete'])
        self.assertFalse(report['national_universe_verified'])
        self.assertEqual(report['official_only_registered_races'], 0)
        self.assertEqual(report['reference_missing_from_registered_races'], 0)
        self.assertEqual(report['reference_missing_from_observed_races'], 0)
        self.assertEqual(report['reference_missing_venues'], [])

    def test_a_prior_registered_race_still_counts_as_missing_from_the_current_list(self):
        report = self.compare(payload(prior=(PREFIX+'9804',)), reference('9801', '9802', '9803', '9804'))
        self.assertEqual(report['state'], 'REFERENCE_GAP_DETECTED')
        self.assertEqual(report['official_registered_races'], report['reference_races'])
        self.assertEqual(report['reference_missing_from_registered_races'], 0)
        self.assertEqual(report['reference_missing_from_observed_races'], 1)

    def test_reference_can_be_published_for_the_next_jst_day(self):
        public = reference('9801')
        public['published_at'] = '2030-01-14T23:59:00+09:00'
        public['races'][0]['saved_at'] = '2030-01-14T23:57:00+09:00'
        report = self.compare(payload(), public)
        self.assertEqual(report['state'], 'NO_REFERENCE_GAP_DETECTED')

    def test_absent_or_empty_reference_does_not_imply_agreement(self):
        for public in (None, reference()):
            with self.subTest(public=public):
                report = self.compare(payload(), public)
                self.assertEqual(report['state'], 'REFERENCE_UNAVAILABLE')
                self.assertEqual(report['official_registered_races'], 3)
                self.assertIsNone(report['reference_missing_from_registered_races'])
                self.assertIsNone(report['reference_missing_from_observed_races'])

    def test_refuses_other_day_publication_or_unreplayed_official_registry(self):
        off_day = reference()
        off_day.update(day='2030-01-16', published_at='2030-01-16T01:59:00+09:00')
        with self.assertRaisesRegex(ValueError, 'REFERENCE_DAY'):
            self.compare(payload(), off_day)
        misdated_cutoff = reference('9801')
        misdated_cutoff['races'][0]['cutoff_at'] = '2030-01-16T14:00:00+09:00'
        with self.assertRaisesRegex(ValueError, 'KEIRIN_PUBLIC_REFERENCE_RACE'):
            self.compare(payload(), misdated_cutoff)
        official = payload()
        official['registry']['races'].pop()
        with self.assertRaisesRegex(ValueError, 'REGISTRY_SOURCE_CHANGED'):
            self.compare(official, reference('9801'))
