from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import keirin_gorical_score as score
from tests.test_gorical_score_workflow import BOT, BOT_ID, notice


NOW = datetime(2026, 12, 2, 4, tzinfo=timezone.utc)


class GoricalScoreEntrypointTests(unittest.TestCase):
    def test_hold_for_latest_official_revision_is_retained_even_when_score_is_empty(self):
        check = score._has_official_revision
        self.assertTrue(check(dict(verified_originals=1, result_revisions_in_index=2, scored=0)))
        self.assertTrue(check(dict(verified_originals=1, result_revisions_in_index=1, scored=1)))
        self.assertFalse(check(dict(verified_originals=1, result_revisions_in_index=0, scored=0)))
        self.assertFalse(check(dict(verified_originals=0, result_revisions_in_index=0, scored=0)))

    def run_entrypoint(self, payload, **changes):
        with TemporaryDirectory() as temp:
            event_path = Path(temp) / 'event.json'
            event_path.write_text(json.dumps(payload))
            env = dict(score.GENUINE_RUNTIME, GITHUB_EVENT_NAME='repository_dispatch',
                       GITHUB_ACTOR=BOT, GITHUB_ACTOR_ID=str(BOT_ID), GITHUB_EVENT_PATH=str(event_path),
                       GITHUB_SHA='b' * 40, GITHUB_WORKSPACE=temp, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-private')
            env.update(changes)
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(score, 'datetime', SimpleNamespace(now=lambda _: NOW)),
                patch.object(score, '_cmd', return_value=(0, env['GITHUB_SHA'])) as checkout,
                patch.object(score.official, 'fetch_partial_head', return_value='a' * 40) as fetch,
                patch.object(score, 'verify_day_records', return_value=iter(())),
                patch.object(score, 'run_settlement',
                             return_value=dict(counts=dict(verified_originals=0, result_revisions_in_index=0,
                                                           records_read=0, verified_unmatched_skipped=0),
                                               comparison=dict(eligible_matches=0), coverage={},
                                               evaluation_sha256='c' * 64)) as settle,
                patch.object(score, 'append_score_revision') as append,
                redirect_stdout(StringIO()) as out,
                redirect_stderr(StringIO()) as err,
            ):
                result = score.main()
                intact = os.environ.get('RACE_AI_KEIRIN_PRIVATE_RSA_PEM') == 'fixture-private'
            return SimpleNamespace(result=result, checkout=checkout, fetch=fetch, settle=settle, intact=intact,
                                   append=append, output=out.getvalue(), error=err.getvalue())

    def test_notification_payload_cannot_override_scan_day_key_code_or_index(self):
        forged = dict(day='2000-01-01', sha='f' * 40, index='f' * 40, private_pem='fake-private')
        run = self.run_entrypoint(notice(client_payload=forged))
        self.assertEqual(run.result, 0)
        today = NOW.astimezone(score.JST).date()
        self.assertEqual([call.args[1:4] for call in run.settle.call_args_list],
                         [((today - timedelta(days=1)).isoformat(), 'a' * 40, b'fixture-private'),
                          (today.isoformat(), 'a' * 40, b'fixture-private')])
        for value in forged.values():
            self.assertNotIn(value, run.output)

    def test_untrusted_notifications_and_non_manual_day_hold_before_checkout_key_and_fetch(self):
        for payload, changes in ((notice(action='other'), {}),
                                  (notice(), {'GITHUB_ACTOR_ID': '0'}),
                                  (notice(), {'GITHUB_REF': 'refs/heads/topic'}),
                                  (notice(repository={'id': 5}), {}),
                                  (notice(), {'GORICAL_SCORE_DAY': '2000-01-01'})):
            with self.subTest(payload=payload, changes=changes):
                run = self.run_entrypoint(payload, **changes)
                self.assertEqual(run.result, 2)
                self.assertTrue(run.intact)
                run.checkout.assert_not_called()
                run.fetch.assert_not_called()
                run.settle.assert_not_called()

    def test_existing_manual_day_and_workflow_run_are_kept(self):
        manual = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-01-01')
        self.assertEqual(manual.result, 0)
        self.assertEqual(manual.settle.call_args.args[1], '2026-01-01')
        self.assertEqual(manual.settle.call_count, 1)
        upstream = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_run')
        self.assertEqual(upstream.result, 0)
        self.assertEqual(upstream.settle.call_count, 2)

    def test_manual_period_reads_one_archive_without_appending_daily_scores(self):
        run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch',
            GITHUB_JOB='comparison-period', GORICAL_COMPARISON_FROM='2026-12-01', GORICAL_COMPARISON_TO='2026-12-02')
        self.assertEqual(run.result, 0, run.error)
        self.assertEqual([call.args[1:3] for call in run.settle.call_args_list],
                         [('2026-12-01', 'a' * 40), ('2026-12-02', 'a' * 40)])
        self.assertEqual([call.kwargs['now']() for call in run.settle.call_args_list], [NOW, NOW])
        run.append.assert_not_called()
        report = json.loads(run.output)['report']
        self.assertEqual(report['schema'], 'GORICAL_MATCHED_OFFICIAL_PERIOD_V1')
        self.assertEqual(report['eligible_matches'], 0)
        self.assertEqual([row['day_jst'] for row in report['days']], ['2026-12-01', '2026-12-02'])

    def test_incomplete_future_or_nonmanual_period_holds_before_checkout_or_key(self):
        first, last = '2026-12-01', '2026-12-02'
        variants = [
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM=first),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM=last, GORICAL_COMPARISON_TO=first),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO='2026-12-03'),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM='2026-11-01', GORICAL_COMPARISON_TO=last),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY=last,
                 GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO=last),
            dict(GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO=last),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='official-score',
                 GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO=last),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY=last),
        ]
        for environment in variants:
            with self.subTest(environment=environment):
                run = self.run_entrypoint(notice(), **dict({'GITHUB_JOB': 'comparison-period'}, **environment))
                self.assertEqual(run.result, 2)
                self.assertTrue(run.intact)
                run.checkout.assert_not_called()
                run.fetch.assert_not_called()
                run.settle.assert_not_called()
