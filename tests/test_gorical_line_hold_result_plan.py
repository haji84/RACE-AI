from copy import deepcopy
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical import line_hold_archive, line_hold_replay
from research.chatgpt_dt_r1.policy import clock
from research.chatgpt_dt_r1.test_line_hold_public_score import DAY, fixtures, roster_for
from scripts import keirin_gorical_line_hold_result_plan as plan
from scripts import keirin_gorical_line_hold_prospective_outcomes as cli


REPO = Path('.')
BEFORE, AFTER, ARCHIVE, HEAD = ('a' * 40, 'b' * 40, 'c' * 40, 'd' * 40)
AT = clock(f'{DAY}T14:00:00+09:00')
PUBLISH = (DAY, 10, BEFORE, AFTER, AT)


class LineHoldAutomaticResultPlanTests(TestCase):
    def test_publisher_dispatch_binds_the_first_native_run_and_waits_for_its_completion(self):
        repo = {'id': plan.site.github.REPO_ID, 'full_name': plan.site.github.REPO}
        actor = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}
        payload = dict(action='keirin-gorical-line-hold-results-ready', sender=actor,
                       repository=repo, client_payload={'run_id': 10, 'run_attempt': 1, 'head_sha': HEAD})
        run = dict(id=10, path=plan.site.SITE_WORKFLOW, head_branch='main', head_sha=HEAD,
                   repository=repo, head_repository=repo, event='repository_dispatch', actor=actor,
                   run_attempt=1, status='completed', conclusion='success')
        env = {'GITHUB_ACTOR': actor['login'], 'GITHUB_ACTOR_ID': str(actor['id'])}
        with (patch.dict(os.environ, env), patch.object(plan, 'sleep') as wait,
              patch.object(plan.site.github, 'metadata', side_effect=[dict(run, status='in_progress'), run]) as lookup):
            self.assertEqual(plan._dispatched_publication(payload), dict(action='completed', workflow_run=run))
            self.assertEqual(lookup.call_count, 2)
            self.assertTrue(all(call.args[1].endswith('/actions/runs/10/attempts/1') for call in lookup.call_args_list))
            wait.assert_called_once_with(5)

        with (patch.dict(os.environ, env), patch.object(plan.site.github, 'metadata') as lookup):
            for bad in (dict(payload, sender=dict(actor, id=16)),
                        dict(payload, client_payload=dict(payload['client_payload'], run_attempt=2))):
                with self.assertRaisesRegex(ValueError, 'NOTICE'):
                    plan._dispatched_publication(bad)
            lookup.assert_not_called()
            lookup.return_value = dict(run, head_sha=AFTER)
            with self.assertRaisesRegex(ValueError, 'PUBLISHER'):
                plan._dispatched_publication(payload)

    def invoke(self, *, before=None, after=None, publication=PUBLISH, receipts=None, count=3):
        _, selections, published = fixtures(count)
        roster = roster_for(selections)
        builds = {
            BEFORE: dict(results=(None, before or None), rosters=(None, roster)),
            AFTER: dict(results=(None, published if after is None else after), rosters=(None, roster)),
        }
        receipts = {} if receipts is None else receipts
        listing = '\n'.join(sorted(receipts))
        with (patch.object(plan.site, '_verify_publication', return_value=publication) as verify,
              patch.object(plan.site, '_site_revisions', return_value=(BEFORE, AFTER)) as revisions,
              patch.object(plan, '_published_results_at', side_effect=lambda _repo, _day, pin: (pin, builds[pin])),
              patch.object(plan.official, 'fetch_partial_head', return_value=ARCHIVE) as fetch,
              patch.object(plan.archive, '_cmd', return_value=(0, listing)),
              patch.object(plan.archive, 'read_blob_bytes', side_effect=lambda _r, _pin, path, **_: receipts[path])):
            output = plan.build_plan(REPO, Mock(), {}, HEAD, now=AT)
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(verify.call_args.kwargs, {'allow_bot_dispatch': True})
        return output, revisions, fetch

    @staticmethod
    def receipt(race, run):
        slot = line_hold_replay.forecast_slot(DAY, race)
        path = f'{line_hold_archive.PREFIX}/{DAY}/{slot}.origin.json'
        value = dict(schema=line_hold_archive.SCHEMA, day_jst=DAY, run_id=run, slot_sha256=slot,
                     cutoff_at=clock(f'{DAY}T13:00:00+09:00').isoformat(), evidence_sha256='e' * 64)
        return path, json.dumps(value).encode()

    def test_only_new_confirmed_orders_for_retained_slots_plan_one_run(self):
        _, _, published = fixtures(3)
        rids = [row['race_id'] for row in published['races']]
        refs = dict(self.receipt(rid, '101') for rid in rids[:2])
        planned, _, _ = self.invoke(receipts=refs)
        self.assertEqual(planned['origin_runs'], ['101'])
        self.assertEqual(planned['archive_commit'], ARCHIVE)
        self.assertEqual(planned['result_commit'], AFTER)
        self.assertEqual(planned['site_run_id'], '10')

        corrected = deepcopy(published)
        corrected['races'][0]['comparison'].update(winning_2t=[1, 2], winning_3t=[1, 2, 3])
        fixed, _, _ = self.invoke(before=published, after=corrected, receipts=refs)
        self.assertEqual(fixed['origin_runs'], ['101'])

    def test_timestamp_refresh_and_unpublished_runs_do_not_plan_scoring(self):
        _, _, published = fixtures(3)
        old = deepcopy(published)
        earlier = f'{DAY}T13:35:00+09:00'
        old['checked_at'] = earlier
        for row in old['races']:
            row['comparison']['observed_at'] = earlier
            for source in row['comparison']['sources']:
                source['checked_at'] = earlier
        refs = dict(self.receipt(row['race_id'], '111') for row in published['races'])
        result, _, _ = self.invoke(before=old, receipts=refs)
        self.assertIsNone(result)
        result, revisions, fetch = self.invoke(publication=None, receipts=refs)
        self.assertIsNone(result)
        revisions.assert_not_called()
        fetch.assert_not_called()

    def test_canonical_withdrawal_of_a_previous_match_reopens_its_retained_origin(self):
        _, _, published = fixtures(3)
        race = published['races'][0]['race_id']
        refs = dict([self.receipt(race, '101')])
        held = deepcopy(published)
        held['races'][0] = dict(race_id=race, state='held', reason='provider disagreement')
        planned, _, _ = self.invoke(before=published, after=held, receipts=refs)
        self.assertEqual(planned['origin_runs'], ['101'])
        missing = dict(published, races=published['races'][1:])
        planned, _, _ = self.invoke(before=published, after=missing, receipts=refs)
        self.assertEqual(planned['origin_runs'], ['101'])

    def reconcile(self, snapshots, receipts, *, pin=AFTER, now=AT):
        listing = '\n'.join(sorted(receipts))
        with (patch.object(plan, '_published_results_at', return_value=(pin, snapshots)) as public,
              patch.object(plan.archive, '_cmd', return_value=(0, listing)),
              patch.object(plan.archive, 'read_blob_bytes', side_effect=lambda _r, _pin, path, **_: receipts[path])):
            value = plan.reconciliation_candidates(REPO, ARCHIVE, pin, DAY, now=now)
        public.assert_called_once_with(REPO, DAY, pin)
        return value

    def test_reconciliation_tracks_late_match_and_withdrawal_without_timestamp_churn(self):
        _, selections, published = fixtures(3)
        roster = roster_for(selections)
        slots = [row['race_id'] for row in published['races']]
        receipts = dict(self.receipt(race, run) for race, run in zip(slots, ('101', '101', '202'), strict=True))
        empty = self.reconcile(dict(results=(None, None), rosters=(None, None)), receipts)
        self.assertEqual(set(empty), {'101', '202'})
        self.assertTrue(all(not revision.matched and revision.cutoff_passed for revision in empty.values()))
        before_cutoff = self.reconcile(dict(results=(None, None), rosters=(None, None)), receipts,
                                       now=clock(f'{DAY}T12:59:00+09:00'))
        self.assertTrue(all(not revision.cutoff_passed for revision in before_cutoff.values()))
        self.assertEqual(before_cutoff['101'].state_sha256, empty['101'].state_sha256)
        matched = self.reconcile(dict(results=('a' * 64, published), rosters=('b' * 64, roster)), receipts)
        self.assertTrue(all(revision.matched for revision in matched.values()))
        self.assertNotEqual(matched, empty)

        refreshed = deepcopy(published)
        refreshed['checked_at'] = f'{DAY}T13:55:00+09:00'
        for row in refreshed['races']:
            row['comparison']['observed_at'] = refreshed['checked_at']
            for source in row['comparison']['sources']:
                source['checked_at'] = refreshed['checked_at']
        roster['generated_at'] = f'{DAY}T13:02:00+09:00'
        times_only = self.reconcile(dict(results=('c' * 64, refreshed), rosters=('d' * 64, roster)), receipts, pin=BEFORE)
        self.assertEqual(times_only, matched)
        withdrawn = deepcopy(refreshed)
        withdrawn['races'] = [dict(race_id=slots[0], state='held', reason='disagreement'), refreshed['races'][2]]
        revised = self.reconcile(dict(results=(None, withdrawn), rosters=(None, roster)), receipts)
        self.assertNotEqual(revised['101'][0], matched['101'][0])
        self.assertFalse(revised['101'][1])
        self.assertEqual(revised['202'], matched['202'])

    def test_reconciliation_accounts_for_corrections_and_fails_closed_on_unreadable_retention(self):
        _, selections, published = fixtures(1)
        roster = roster_for(selections)
        race = published['races'][0]['race_id']
        path, raw = self.receipt(race, '101')
        receipts = {path: raw}
        snapshots = dict(results=(None, published), rosters=(None, roster))
        before = self.reconcile(snapshots, receipts)
        published['races'][0]['comparison'].update(winning_2t=[1, 2], winning_3t=[1, 2, 3])
        corrected = self.reconcile(snapshots, receipts)
        self.assertNotEqual(corrected, before)
        self.assertTrue(corrected['101'][1])
        roster['races'][0]['published_cutoff_at'] = f'{DAY}T13:02:00+09:00'
        cutoff = self.reconcile(snapshots, receipts)
        self.assertNotEqual(cutoff, corrected)
        roster['races'][0]['observed_riders'].append(dict(number=4))
        self.assertNotEqual(self.reconcile(snapshots, receipts), cutoff)
        for corruption in (b'bad json', None):
            with self.subTest(corruption=corruption), self.assertRaises((TypeError, ValueError)):
                self.reconcile(snapshots, {path: corruption})

    def test_bad_result_evidence_or_malformed_slot_cannot_wake_score(self):
        _, _, published = fixtures(3)
        first, second, _ = published['races']
        first['comparison']['sources'][0]['checked_at'] = f'{DAY}T13:00:00+09:00'
        refs = dict([self.receipt(first['race_id'], '100'), self.receipt(second['race_id'], '../101')])
        result, _, _ = self.invoke(after=published, receipts=refs)
        self.assertIsNone(result)

    def test_publication_handles_more_than_four_retained_origin_runs(self):
        _, _, published = fixtures(6)
        refs = dict(self.receipt(row['race_id'], str(101 + index))
                    for index, row in enumerate(published['races']))
        planned, _, _ = self.invoke(after=published, receipts=refs, count=6)
        self.assertEqual(planned['origin_runs'], ['101', '102', '103', '104', '105', '106'])
        self.assertEqual(plan.checked_plan(planned, checkout=HEAD, site_run_id='10'), planned)

    def test_automatic_consumer_checks_plan_before_reading_key_and_runs_exact_pins_once(self):
        _, _, published = fixtures(3)
        refs = dict(self.receipt(row['race_id'], run) for row, run in zip(
            published['races'], ('110', '101', '110'), strict=True))
        planned, _, _ = self.invoke(receipts=refs)
        event = dict(workflow_run=dict(id=10, created_at=f'{DAY}T13:00:00+09:00',
                                       updated_at=f'{DAY}T14:01:00+09:00'))
        secret = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
        with TemporaryDirectory() as root:
            root = Path(root)
            path = root / 'plan.json'
            args = ['prog', '--repo', '.', '--plan', str(path), '--output-directory', str(root)]
            with (patch('sys.argv', args), patch.object(plan, 'auto_runtime', return_value=(REPO, HEAD, event)),
                  patch.dict(os.environ, {secret: 'fixture-only'}), patch.object(cli, '_score') as score,
                  redirect_stdout(StringIO())):
                path.write_text(json.dumps(dict(planned, origin_runs=['555'])))
                self.assertEqual(cli.main(), 1)
                self.assertEqual(os.environ[secret], 'fixture-only')
                score.assert_not_called()
                path.write_text(json.dumps(planned))
                score.side_effect = lambda args, key: {'result_commit': args.result_commit}
                self.assertEqual(cli.main(), 0)
                self.assertNotIn(secret, os.environ)
            self.assertEqual([call.args[0].origin_run_id for call in score.call_args_list], ['101', '110'])
            self.assertTrue(all(call.args[0].day == DAY and call.args[0].archive_commit == ARCHIVE
                                and call.args[0].result_commit == AFTER and call.args[1] == b'fixture-only'
                                for call in score.call_args_list))
            self.assertEqual(sorted(file.parent.name for file in root.glob('*/summary.json')), ['101', '110'])

    def test_manual_main_guard_uses_original_recovery_path(self):
        secret = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
        args = ['prog', '--repo', '.', '--day', DAY, '--archive-commit', ARCHIVE, '--origin-run-id', '101',
                '--result-commit', AFTER, '--sealed-metrics', 'fixture.sealed.json']
        with (patch('sys.argv', args), patch.object(cli, '_require_line_hold_runtime') as manual,
              patch.object(plan, 'auto_runtime') as automatic, patch.dict(os.environ, {secret: 'fixture-only'}),
              patch.object(cli, '_score', return_value={'safe': 0}) as score, redirect_stdout(StringIO())):
            self.assertEqual(cli.main(), 0)
        manual.assert_called_once_with(REPO, plan.JOB)
        automatic.assert_not_called()
        self.assertEqual(score.call_args.args[0].result_commit, AFTER)
