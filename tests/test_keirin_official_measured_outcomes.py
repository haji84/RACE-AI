from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from race_ai import keirin_measurement_publication as publication
from scripts import keirin_official_measured_outcomes as cli


TODAY, YESTERDAY = '2026-12-05', '2026-12-04'
NIGHT = datetime.fromisoformat('2026-12-04T16:38:20+00:00')
DAYLIGHT = datetime.fromisoformat('2026-12-04T23:00:00+00:00')
HOLD = 'HOLD_OFFICIAL_MEASUREMENT_RUNTIME_OR_EVIDENCE_UNAVAILABLE'


class OfficialMeasuredOutcomesTests(unittest.TestCase):
    def run_measurement(self, *, day=TODAY, clock=NIGHT, event='schedule', protected='true',
                        raw_index=None, report=None, runtime_error=None):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            def archive_tree(reader, **options):
                if raw_index is not None:
                    blob = subprocess.check_output(['git', 'hash-object', '-w', '--stdin'], cwd=reader,
                                                   input=raw_index).decode().strip()
                    index = f'{cli.records.ROOT}/{day}/index.json'
                    cli.archive._cmd(reader, 'update-index', '--add', '--cacheinfo', f'100644,{blob},{index}')
                return cli.archive._cmd(reader, 'write-tree')[1]

            args = ['--repo', str(root), '--private-root', str(root), '--owner-public-pem', 'fixture',
                    '--day', day, '--publish']
            body = StringIO()

            def publish_report(_, measured, **options):
                publication._need(measured['state'] == 'OFFICIAL_SP_RESULT_ARCHIVE_MEASURED', 'OFFICIAL_REPORT')
                return {'state': 'PUBLIC_MEASUREMENT_PUBLISHED'}

            with (patch.dict(cli.os.environ, GITHUB_EVENT_NAME=event, GITHUB_RUN_ID='47376326403',
                             GITHUB_REF_PROTECTED=protected, RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED='true',
                             GITHUB_ACTIONS='true', GITHUB_REF='refs/heads/main',
                             GITHUB_REPOSITORY=cli.archive.REPO, GITHUB_REPOSITORY_ID=cli.archive.REPO_ID),
                  patch.object(cli.continuation, 'now_utc', return_value=clock),
                  patch.object(cli.continuation, '_runtime', side_effect=runtime_error,
                               return_value=(root, root, day, b'fixture', 'a' * 40)),
                  patch.object(cli.records, 'fetch_partial_head', side_effect=archive_tree),
                  patch.object(cli.records, '_check_archive_commit'),
                  patch.object(cli, 'measure_day', wraps=cli.measure_day, **({'return_value': report} if report else {})),
                  patch.object(cli.public, 'PublicForecastGit'),
                  patch.object(publication, 'publish_day', side_effect=publish_report) as publish,
                  redirect_stdout(body)):
                status = cli.main(args)
                called = publish.call_count
        return status, json.loads(body.getvalue()), called

    def test_proven_absent_current_calendar_is_a_scheduled_night_noop(self):
        status, report, publishes = self.run_measurement()
        self.assertEqual(status, 0)
        self.assertEqual(report['state'], 'HOLD_OFFICIAL_CALENDAR_UNAVAILABLE')
        self.assertEqual(report['day_jst'], TODAY)
        self.assertEqual(report['scoring_action_run_id'], '47376326403')
        self.assertEqual(publishes, 0)
        self.assertNotIn('publication', report)

    def test_present_empty_malformed_and_ineligible_absence_are_not_noops(self):
        for lane in (dict(day=YESTERDAY), dict(day='2026-12-35', runtime_error=ValueError('INVALID_DAY')),
                     dict(event='workflow_dispatch'), dict(clock=DAYLIGHT), dict(protected='false'),
                     dict(raw_index=cli.history._canonical(cli.records._empty(TODAY))), dict(raw_index=b'{broken'),
                     dict(runtime_error=ValueError('OWNER_KEY_PAIR_REQUIRED'))):
            with self.subTest(lane=lane):
                status, report, _ = self.run_measurement(**lane)
                self.assertEqual((status, report['state']), (2, HOLD))

    def test_previous_day_measured_report_is_still_published(self):
        report = dict(schema=cli.SCHEMA, day_jst=YESTERDAY, state='OFFICIAL_SP_RESULT_ARCHIVE_MEASURED')
        status, result, publishes = self.run_measurement(day=YESTERDAY, report=report,
            raw_index=cli.history._canonical(cli.records._empty(YESTERDAY)))
        self.assertEqual((status, result['state'], publishes), (0, report['state'], 1))
        self.assertEqual(result['publication'], {'state': 'PUBLIC_MEASUREMENT_PUBLISHED'})
