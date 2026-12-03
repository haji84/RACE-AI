from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical.freeze import _slot
from race_ai.gorical.preservation import summarize_preservation
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-12-03'
PIN = 'a' * 40
EVALUATION = 'b' * 64
AT = datetime.fromisoformat('2026-12-03T10:00:00+09:00')
RID = [f'2026120328{i:02d}' for i in range(1, 12)]


def meta(race_id, *, cutoff='10:15', observed='09:00'):
    return dict(race_id=race_id, cutoff_at=f'{DAY}T{cutoff}:00+09:00', observed_at=f'{DAY}T{observed}:00+09:00')


class PreservationCoverageTests(TestCase):
    def setUp(self):
        self.store = Mock(day=DAY, repo='fixture', head=PIN,
            index=dict(registry={'observed_at': f'{DAY}T08:00:00+09:00'}, originals={}))

    def run_summary(self, registry, evidence=(), archived=()):
        with (patch('race_ai.gorical.preservation.official.replay_registry', return_value=registry) as replay,
              patch('race_ai.gorical.preservation.frozen_slots', return_value=set(archived)) as slots):
            report = summarize_preservation(self.store, b'fixture-key', dict(evidence), at=AT,
                                            evaluation_sha256=EVALUATION)
        self.assertEqual(report['evidence_sha256'], digest({k: v for k, v in report.items() if k != 'evidence_sha256'}))
        self.assertEqual(report['scoring_evaluation_sha256'], EVALUATION)
        self.assertNotIn('20261203', json.dumps(report))
        return report, replay, slots

    def test_due_rate_covers_only_exact_as_of_source_and_deduplicated_p1(self):
        self.store.index['originals'] = dict(zip(RID, [meta(race_id) for race_id in RID]))
        self.store.index['originals'][RID[1]] = meta(RID[1], cutoff='10:00')
        self.store.index['originals'][RID[2]] = meta(RID[2], cutoff='10:16')
        self.store.index['originals'][RID[6]] = meta(RID[6], observed='10:01')
        self.store.index['originals'].pop(RID[7])
        self.store.index['originals'][RID[8]] = meta(RID[8], cutoff='10:16')
        self.store.index['originals'][RID[9]] = meta(RID[9], cutoff='10:16')
        slots = [_slot(DAY, race_id) for race_id in RID]

        def proof(index, *, at='10:00', source=None):
            original = self.store.index['originals'][RID[index]]
            return (RID[index], original['cutoff_at'], source or digest(original), f'{DAY}T{at}:00+09:00')

        evidence = {slots[0]: proof(0), slots[2]: proof(2), slots[3]: proof(3, source='0' * 64),
                    slots[4]: None, slots[8]: proof(8, at='10:01')}
        report, replay, _ = self.run_summary(dict(registered_race_ids=RID[:-1], day_inventory_complete=False),
                                            evidence, {slots[i] for i in (0, 2, 3, 4, 8)})
        replay.assert_called_once()
        counts = report['counts']
        self.assertEqual(report['state'], 'T15_COVERAGE_MEASURED')
        self.assertFalse(report['registry_complete'])
        self.assertEqual(counts['registered_races'], 10)
        self.assertEqual(counts['unknown_cutoff_races'], 2)
        self.assertEqual(counts['registered_without_official_original'], 1)
        self.assertEqual(counts['official_original_after_as_of'], 1)
        self.assertEqual(counts['official_originals_outside_registry'], 1)
        self.assertEqual(counts['official_cutoff_due'], 1)
        self.assertEqual(counts['t15_due_races'], 5)
        self.assertEqual(counts['t15_due_preserved'], 1)
        self.assertEqual(counts['t15_due_missing'], 2)
        self.assertEqual(counts['t15_due_unverified_or_mismatched'], 2)
        self.assertEqual(counts['t15_due_conflicting'], 1)
        self.assertEqual(counts['before_t15_races'], 3)
        self.assertEqual(counts['before_t15_preserved'], 1)
        self.assertEqual(counts['before_t15_pending'], 2)
        self.assertEqual(report['preservation_rate_among_t15_due'], .2)

    def test_missing_schedule_and_unelapsed_deadline_are_not_empty_success(self):
        marker = self.store.index['registry']
        self.store.index['registry'] = None
        result, replay, slots = self.run_summary(None)
        self.assertEqual(result['state'], 'HELD_OFFICIAL_REGISTRY_MISSING')
        self.assertIsNone(result['preservation_rate_among_t15_due'])
        replay.assert_not_called()
        slots.assert_not_called()
        self.store.index['registry'] = marker
        self.store.index['originals'] = {RID[0]: meta(RID[0], cutoff='10:16')}
        result, _, _ = self.run_summary(dict(registered_race_ids=[RID[0]], day_inventory_complete=True))
        self.assertEqual(result['state'], 'HELD_NO_T15_DUE_RACES')
        self.assertIsNone(result['preservation_rate_among_t15_due'])

        self.store.index['registry'] = {'observed_at': f'{DAY}T10:01:00+09:00'}
        result, replay, slots = self.run_summary(None)
        self.assertEqual(result['state'], 'HELD_OFFICIAL_REGISTRY_AFTER_AS_OF')
        replay.assert_not_called()
        slots.assert_not_called()

    def test_daily_cli_prints_only_preservation_counts_and_encrypts_full_diagnostics(self):
        from scripts import keirin_gorical_score as cli

        repo, code = Path(__file__).resolve().parents[1], 'c' * 40
        env = dict(cli.GENUINE_RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_SHA=code,
                   GITHUB_WORKSPACE=str(repo), RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        report = dict(counts={'verified_originals': 1, 'result_revisions_in_index': 1}, evaluation_sha256=EVALUATION)
        diagnostics = dict(state='T15_COVERAGE_MEASURED', scoring_evaluation_sha256=EVALUATION,
                           counts={'t15_due_preserved': 1}, preservation_rate_among_t15_due=.234567)

        def fake_settlement(*args, preservation_coverage, publication_binding, **kwargs):
            preservation_coverage.update(diagnostics)
            publication_binding['input_binding_sha256'] = 'e' * 64
            return report

        with (patch.dict(os.environ, env, clear=True), patch.object(cli, '_verify_event', return_value=None),
              patch.object(cli, '_read_days', return_value=(DAY,)), patch.object(cli, '_cmd', return_value=(0, code)),
              patch.object(cli.official, 'fetch_partial_head', return_value=PIN),
              patch.object(cli, 'verify_day_records', return_value=()),
              patch.object(cli, 'run_settlement', side_effect=fake_settlement),
              patch.object(cli, 'append_score_revision', return_value={'written': True}) as append,
              patch('race_ai.gorical.score_privacy.seal_score_metrics', return_value=b'fixture') as seal,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(cli.main(), 0)
        rows = json.loads(output.getvalue())
        self.assertEqual(rows['preservation_coverage'], dict(
            state='T15_COVERAGE_MEASURED', counts={'t15_due_preserved': 1},
            scoring_evaluation_sha256=rows['report']['evaluation_sha256']))
        self.assertEqual(seal.call_args.kwargs['metrics']['preservation_coverage'], diagnostics)
        append.assert_called_once_with(repo, DAY, rows['report'], official_index_commit=PIN, code_commit=code,
                                       encrypted_metrics=b'fixture')
