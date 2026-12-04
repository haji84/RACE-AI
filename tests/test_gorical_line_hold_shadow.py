from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical_line_hold_shadow as shadow
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
from tests import test_gorical_freeze as fixture


class LineHoldShadowWitnessTests(unittest.TestCase):
    def test_automatic_notice_requires_the_first_attempt_of_the_exact_bot_and_current_day(self):
        now = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
        bot = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}
        binding = dict(run_id=123, run_attempt=1, head_sha='c' * 40, day='2026-12-04')
        valid = dict(action='keirin-gorical-line-hold-source-ready',
                     repository={'id': 1416489937, 'full_name': 'haji84/RACE-AI'},
                     sender=bot, client_payload=binding)
        with TemporaryDirectory() as folder:
            payload = Path(folder) / 'event.json'
            env = dict(GITHUB_EVENT_NAME='repository_dispatch', GITHUB_ACTOR=bot['login'],
                       GITHUB_ACTOR_ID=str(bot['id']), GITHUB_EVENT_PATH=str(payload))
            payload.write_text(json.dumps(valid))
            self.assertEqual(shadow.source_notice(env, now), binding)
            invalid = (
                dict(valid, repository={'id': 99, 'full_name': 'haji84/RACE-AI'}),
                dict(valid, sender=dict(bot, type='User')),
                dict(valid, action='keirin-official-sp-source-ready'),
                dict(valid, client_payload=dict(binding, run_attempt=2)),
                dict(valid, client_payload=dict(binding, run_attempt=True)),
                dict(valid, client_payload=dict(binding, head_sha='main')),
                dict(valid, client_payload=dict(binding, day='2026-12-03')),
                dict(valid, client_payload=dict(binding, unexpected=True)),
            )
            for case in invalid:
                with self.subTest(case=case):
                    payload.write_text(json.dumps(case))
                    with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_SOURCE_NOTICE'):
                        shadow.source_notice(env, now)
            payload.write_text(json.dumps(valid))
            with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_SOURCE_NOTICE'):
                shadow.source_notice(dict(env, GITHUB_ACTOR_ID='999'), now)
            self.assertIsNone(shadow.source_notice(dict(GITHUB_EVENT_NAME='workflow_dispatch'), now))

    def test_producer_artifact_binds_cipher_scope_and_native_job_clock(self):
        fixture.GoricalFreezeTests.setUpClass()
        pin = patch.object(shadow.codec.storage, 'PINNED_OWNER_SPKI_SHA256', fixture.GoricalFreezeTests.pin)
        pin.start()
        self.addCleanup(pin.stop)
        day = '2026-12-04'
        head = 'c' * 40
        sealed_at = datetime(2026, 12, 4, 5, tzinfo=timezone.utc)
        prepared = dict(schema=shadow.replay.PREPARED_SCHEMA, scope=shadow.replay.PROSPECTIVE_SCOPE,
                        day_jst=day, code_commit=head, producer_run_id='123', source_run_id='456',
                        index_commit='e' * 40, prepared_races=1, target_result_reads=0, provider_source_requests=0,
                        slots=[dict(slot_sha256='a' * 64, cutoff_at=(sealed_at + timedelta(hours=2)).isoformat())])
        with TemporaryDirectory() as root:
            key = Path(root) / OWNER_PUBLIC_KEY
            key.parent.mkdir(parents=True)
            key.write_bytes(fixture.GoricalFreezeTests.public)
            raw = shadow.seal_score_metrics(root, day, report_ref=digest(prepared), scope=shadow.CIPHER_SCOPE,
                                            observed_at=sealed_at.isoformat(), metrics=dict(report=prepared))
        report = dict(prepared, evidence_sha256=digest(prepared), metrics_cipher_sha256=sha256(raw).hexdigest())
        bundle = dict(commit=head, run_id=123, report=report, members={shadow.CIPHER: raw},
                      started_at=sealed_at - timedelta(minutes=1), completed_at=sealed_at + timedelta(minutes=1),
                      artifact_created_at=sealed_at)
        self.assertEqual(shadow._checked_producer(bundle, head, '123'), (day, prepared, raw, sealed_at))
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_PRODUCER_SEALED_CLOCK'):
            shadow._checked_producer(dict(bundle, completed_at=sealed_at - timedelta(seconds=1)), head, '123')
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_PRODUCER_SEALED_CLOCK'):
            shadow._checked_producer(dict(bundle, artifact_created_at=sealed_at - timedelta(seconds=1)), head, '123')
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_PRODUCER_CIPHER_BINDING'):
            shadow._checked_producer(dict(bundle, members={shadow.CIPHER: raw + b'\n'}), head, '123')

    def test_only_the_separately_read_back_slots_with_real_t15_margin_qualify(self):
        cutoff = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
        late = dict(slot_sha256='c' * 64, cutoff_at=(cutoff - timedelta(minutes=1)).isoformat())
        timely = dict(slot_sha256='d' * 64, cutoff_at=cutoff.isoformat())
        unread = dict(slot_sha256='e' * 64, cutoff_at=cutoff.isoformat())
        closed = cutoff - timedelta(minutes=15)
        prepared = dict(slots=[late, timely, unread], evidence_sha256='a' * 64, metrics_cipher_sha256='b' * 64)
        checked = dict(slots=[late, timely], producer_evidence_sha256='a' * 64, metrics_cipher_sha256='b' * 64)
        same = dict(run_id=123, commit='f' * 40)
        first = dict(same, job_id=1, artifact_id=11, runner_id=10, report=prepared,
                     completed_at=closed - timedelta(minutes=2))
        second = dict(same, job_id=2, artifact_id=22, runner_id=20, report=checked,
                      started_at=closed - timedelta(minutes=1), completed_at=closed)
        self.assertEqual(shadow._verified_slots(first, second), [timely])
        for change in (
            dict(runner_id=10), dict(job_id=1), dict(run_id=456),
            dict(report=dict(checked, producer_evidence_sha256='8' * 64)),
            dict(report=dict(checked, slots=[dict(timely, cutoff_at=(cutoff + timedelta(hours=1)).isoformat())])),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                shadow._verified_slots(first, dict(second, **change))
        equally_but_later = dict(second, completed_at=closed + timedelta(seconds=1))
        self.assertEqual(shadow._verified_slots(first, equally_but_later), [])
