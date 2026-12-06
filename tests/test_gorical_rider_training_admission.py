from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest import TestCase

from race_ai.gorical.rider_training_admission import _audit_day, _select
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-11-26'
CUTOFF = datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc)
FIRST = '202611263101'
SECOND = '202611263102'
THIRD = '202611263103'
LATER = timedelta(minutes=30)
MARGIN = timedelta(minutes=15)


def cases():
    originals, results = {}, {}
    for race_id in (FIRST, SECOND, THIRD):
        originals[race_id] = dict(race_id=race_id, cutoff_at=CUTOFF.isoformat(),
                                  observed_at=(CUTOFF - MARGIN).isoformat(), evidence_sha256=digest(race_id))
        results[race_id] = [dict(race_id=race_id, observed_at=(CUTOFF + LATER).isoformat(),
                                 evidence_sha256=digest([race_id, 1]))]
    return {'originals': originals, 'results': results}


def scope(index, expected_slots, *, excluded=()):
    rows = [[rid, index['originals'][rid]['evidence_sha256'],
             [revision['evidence_sha256'] for revision in index['results'][rid]]] for rid in expected_slots]
    return dict(excluded_race_id_sha256=[digest(rid) for rid in excluded],
                selection_sha256=digest(rows), selected_count=len(expected_slots))


class VerifiedTestHistory:
    def _prefetch(self, inputs, at):
        if len(inputs) != 3 or at != CUTOFF + 3 * LATER:
            raise AssertionError('Audit should warm the exact pinned inputs once')

    def _latest(self, store, meta, revisions, at):
        selected = [revision for revision in revisions
                    if datetime.fromisoformat(revision['observed_at']) <= at]
        if not selected:
            return None
        revision = selected[-1]
        rid = meta['race_id']
        confirmed = CUTOFF - MARGIN + (timedelta(seconds=1) if rid == SECOND else timedelta())
        finishes = ([2, 1, 3, 4, 5, 6, 7] if len(revisions) > 1 and revision == revisions[-1]
                    else list(range(1, 8)))
        return dict(race_id=rid, cutoff_at=meta['cutoff_at'], venue_code=rid[8:10], day=DAY,
                    race_class='UNKNOWN', source_available_at_verified=True, pre_cutoff_authenticated=True,
                    source_admission_status='ADMITTED', result_admission_status='ADMITTED',
                    official_result_authenticated=True, available_at=(CUTOFF - LATER).isoformat(),
                    source_verified_at=confirmed.isoformat(), source_attestation_sha256=digest(['source', rid]),
                    source_original_evidence_sha256=meta['evidence_sha256'], result_at=revision['observed_at'],
                    result_revision_evidence_sha256=revision['evidence_sha256'],
                    riders=[dict(car=car, official_registration_id=str(50000 + car).zfill(6),
                                  competition_points=80.0) for car in range(1, 8)],
                    result_rows=[dict(car=car, rank=rank, status='FINISHED')
                                 for car, rank in enumerate(finishes, 1)])


class RiderTrainingAdmissionTest(TestCase):
    def test_exact_selected_cohort_binds_each_result_revision(self):
        index = cases()
        expected = scope(index, (FIRST, THIRD), excluded=(SECOND,))
        self.assertEqual(list(_select(index, expected)), [FIRST, THIRD])
        index['results'][FIRST][0]['evidence_sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            _select(index, expected)

    def test_counts_only_authenticated_t15_and_checks_result_revision_availability(self):
        index = cases()
        amendment = dict(race_id=THIRD, observed_at=(CUTOFF + 2 * LATER).isoformat(),
                         evidence_sha256=digest([THIRD, 2]))
        index['results'][THIRD].append(amendment)
        expected = scope(index, (FIRST, SECOND, THIRD))
        expected['reference_clock_candidates'] = 2
        public_starters = {
            rid: dict(source_at=(CUTOFF - (timedelta(minutes=1) if rid == THIRD else MARGIN)).isoformat(),
                      riders=[dict(number=car, registration=str(50000 + car).zfill(6)) for car in range(1, 8)])
            for rid in (FIRST, SECOND, THIRD)
        }
        store = SimpleNamespace(day=DAY, index=index)
        report = _audit_day(store, _select(index, expected), public_starters, expected, VerifiedTestHistory(),
                            CUTOFF + 3 * LATER)
        counts = report['counts']
        self.assertEqual(counts['selected'], 3)
        self.assertEqual(counts['reference_clock_admitted'], 1)
        self.assertEqual(counts['admitted_with_late_reference_clock'], 1)
        self.assertEqual(counts['source_after_t15'], 1)
        self.assertEqual(counts['verified_revision_races'], 1)
        self.assertEqual(counts['changed_finish_revision_races'], 1)
        leaked = json.dumps(report)
        self.assertTrue(all(rid not in leaked for rid in (FIRST, SECOND, THIRD)))
        self.assertNotIn('050001', leaked)

        public_starters[FIRST]['riders'][0]['registration'] = '012345'
        held = _audit_day(store, _select(index, expected), public_starters, expected, VerifiedTestHistory(),
                          CUTOFF + 3 * LATER)['counts']
        self.assertEqual(held['roster_binding_held'], 1)
        self.assertEqual(held['reference_clock_admitted'], 0)
