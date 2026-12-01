from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from subprocess import DEVNULL, check_output
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_dt_r1_note_archive as note_archive, keirin_note_feed as feed
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import API
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, card_from_kdreams
from scripts import keirin_dt_r1_note_settle as settle
from scripts import keirin_publish_dt_r1_shortlists as publisher
from scripts.keirin_dt_r1_note_forecast import freeze_note_forecasts
from scripts.keirin_note_feed_cycle import _emit_dt_r1_forecast_marker
from tests.test_keirin_dt_r1_note_archive import LocalStore
from tests.test_keirin_dt_r1_note_forecast import capture
from tests.test_keirin_dt_r1_public_card_replay import KDREAMS_CUTOFF, KDREAMS_REPLAYED, KDREAMS_URL, RACE_ID, receipt, source_page


DAY = '2030-01-15'
RUN_ID = '543'
JOB_ID = '544'
BEGUN = '2030-01-15T06:59:00Z'
FINISHED = '2030-01-15T12:02:00Z'
LOGGED = '2030-01-15T12:01:05.1234567Z'
FROZEN = '2030-01-15T12:00:20+00:00'
NOW = datetime.fromisoformat('2030-01-15T12:05:00+00:00')
REPO = Path(__file__).resolve().parents[1]
REPOSITORY = {'id':1416489937,'full_name':'haji84/RACE-AI'}


def claimed_receipt():
    return dict(schema='DT_R1_NOTE_FORECAST_RECEIPT_V1',day_jst=DAY,producer_run_id=RUN_ID,
        producer_run_attempt=1,producer_code_commit='a'*40,archive_commit='c'*40,source_note_commit='d'*40,
        source_note_cipher_sha256='e'*64,forecasts_frozen_at=FROZEN,observed_races=5,eligible_card_races=3,
        new_forecasts=1,already_retained=1,held_cards=1,provider_source_requests=0,target_result_reads_before_freeze=0)


def log_line(value, *, stamp=LOGGED):
    return f'{stamp} DT_R1_NOTE_FORECAST_RECEIPT {json.dumps(value)}\n'.encode()


def github(*, value=None, run_updates=None, job_updates=None, raw_log=None):
    base = '/actions/runs/'+RUN_ID
    run = dict(id=int(RUN_ID),url=API+base,head_branch='main',event='schedule',status='completed',conclusion='success',
               path='.github/workflows/keirin-pr71-owner-autonomous.yml',head_sha='a'*40,run_attempt=1,
               repository=REPOSITORY,head_repository=REPOSITORY)
    run.update(run_updates or {})
    job = dict(id=int(JOB_ID),run_id=int(RUN_ID),run_attempt=1,name='github-hosted-pr71-cycle',
               status='completed',conclusion='success',head_sha=run['head_sha'],url=API+'/actions/jobs/'+JOB_ID,
               started_at=BEGUN,completed_at=FINISHED)
    job.update(job_updates or {})
    client = Mock()
    client.json.side_effect = {base:run,base+'/jobs?per_page=100&filter=all':dict(total_count=1,jobs=[job])}.__getitem__
    client.job_log.return_value = raw_log if raw_log is not None else log_line(value or claimed_receipt())
    return client


class NoteSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw=source_page()
        cls.original=dict(PublicCardReplay(REPO).predict(card_from_kdreams(RACE_ID,raw,receipt(raw)),
            calculated_at=KDREAMS_REPLAYED),source_note_commit='d'*40,source_note_cipher_sha256='e'*64)

    def test_only_completed_canonical_run_may_supply_the_receipt(self):
        for run,job in (({'head_branch':'other'},None),({'event':'pull_request'},None),
                        ({'conclusion':'cancelled'},None),(None,{'run_attempt':2}),(None,{'conclusion':'failure'})):
            client=github(run_updates=run,job_updates=job)
            with self.subTest(run=run,job=job),self.assertRaises(ValueError):
                settle.inspect_producer(client,RUN_ID,DAY,now=NOW)
            client.job_log.assert_not_called()
        client=github()
        proof=settle.inspect_producer(client,RUN_ID,DAY,now=NOW)
        self.assertEqual(proof.receipt,claimed_receipt())
        client.job_log.assert_called_once_with(JOB_ID)

    def test_exact_successful_attempt_remains_readable_after_no_addition_rerun(self):
        client=github()
        base='/actions/runs/'+RUN_ID
        first=client.json(base)
        jobs=client.json(base+'/jobs?per_page=100&filter=all')['jobs']
        latest_job=dict(jobs[0],id=545,run_attempt=2,url=API+'/actions/jobs/545')
        client.json.side_effect={base:dict(first,run_attempt=2),base+'/attempts/1':first,
                                 base+'/jobs?per_page=100&filter=all':dict(total_count=2,jobs=jobs+[latest_job])}.__getitem__
        client.job_log.side_effect={JOB_ID:log_line(claimed_receipt()),'545':b'rerun kept earlier originals'}.__getitem__
        with self.assertRaisesRegex(ValueError,'PRODUCER_LOG_RECEIPT_MISSING_OR_AMBIGUOUS'):
            settle.inspect_producer(client,RUN_ID,DAY,now=NOW)
        client.job_log.reset_mock()
        proof=settle.inspect_producer(client,RUN_ID+'@1',DAY,now=NOW)
        self.assertEqual(proof.receipt['producer_run_attempt'],1)
        client.job_log.assert_called_once_with(JOB_ID)

    def test_duplicate_unsafe_or_postjob_receipt_is_rejected(self):
        records=[log_line(claimed_receipt())*2,b'no marker',
                 log_line(dict(claimed_receipt(),new_forecasts=3)),
                 log_line(dict(claimed_receipt(),tickets='not public')),
                 log_line(claimed_receipt(),stamp='2030-01-15T12:03:00Z')]
        for data in records:
            with self.subTest(data=data[:45]),self.assertRaises(ValueError):
                settle.inspect_producer(github(raw_log=data),RUN_ID,DAY,now=NOW)

    def test_protected_readback_does_not_open_any_result_when_one_origin_fails(self):
        load_results=Mock()
        with patch.object(settle,'read_originals',side_effect=ValueError('wrong source')):
            with self.assertRaises(ValueError):
                settle.evaluate(None,github(),RUN_ID,DAY,None,None,now=lambda:NOW,load_results=load_results)
        load_results.assert_not_called()

    def test_readback_only_and_score_stage_are_separate(self):
        events=[]
        def restored(*args,**kwargs):
            events.append('origins')
            return {RACE_ID:self.original},dict(origin_cipher_set_sha256='f'*64)
        def result_loader():
            events.append('results')
            return '7'*40,{'results':(None,None),'rosters':(None,None)}
        with patch.object(settle,'read_originals',side_effect=restored):
            response=settle.evaluate(None,github(),RUN_ID,DAY,None,None,now=lambda:NOW)
            self.assertEqual(events,['origins'])
            self.assertEqual(response['state'],'DT_R1_NOTE_ORIGINALS_READBACK_VERIFIED')
            self.assertFalse(response['result_snapshot_read'])
            self.assertEqual(response['line_status_counts'], {self.original['evidence']['line_status']: 1})
            self.assertEqual(response['lines_known_races'], int(self.original['evidence']['lines_known']))
            self.assertEqual(response['selected_ticket_count_histogram'],
                             {str(len(self.original['selection']['tickets'])): 1})
            response=settle.evaluate(None,github(),RUN_ID,DAY,None,None,now=lambda:NOW,load_results=result_loader)
        self.assertEqual(events,['origins','origins','results'])
        self.assertEqual(response['readback_forecasts'],1)
        self.assertEqual(response['site_observed_races'],5)
        self.assertNotIn('registered_races',response)
        self.assertTrue(response['result_snapshot_read'])
        self.assertEqual(response['metrics']['common_scorable'],0)

    def test_quote_audit_cannot_enter_the_result_or_publication_stage(self):
        score_loader = Mock()
        with patch.object(settle, 'inspect_producer') as producer:
            for opts in ({'load_results': score_loader}, {'publish_public': True}):
                with self.subTest(opts=opts), self.assertRaisesRegex(ValueError, 'PUBLIC_MODE_CONFLICT'):
                    settle.evaluate(None, github(), RUN_ID, DAY, None, None, now=lambda: NOW,
                                    audit_original_odds=True, **opts)
        producer.assert_not_called()
        score_loader.assert_not_called()

    def test_quote_scope_rejects_another_day_or_producer_before_loading_origins(self):
        with patch.object(settle, 'inspect_producer') as producer:
            with self.assertRaisesRegex(ValueError, 'QUOTE_AUDIT_SCOPE'):
                settle.evaluate(None, github(), RUN_ID, DAY, None, None, now=lambda: NOW,
                                audit_original_odds=True)
        producer.assert_not_called()

    def test_quote_audit_verifies_the_archive_chain_after_all_originals_are_read(self):
        from scripts import keirin_dt_r1_note_quote_audit as quote_audit

        originals = {RACE_ID: self.original}
        response = dict(timed_quote_races=1)
        events = []

        def read(*_):
            events.append('read')
            return originals, {'origin_cipher_set_sha256': 'f' * 64}

        def ancestry(repo, first, last):
            events.append((first, last))

        def audit(repo, proof, rows, private, *, now):
            self.assertEqual(proof.receipt['producer_run_id'], RUN_ID)
            self.assertIs(rows, originals)
            self.assertEqual(now(), NOW)
            events.append('audit')
            return response

        with (patch.object(settle, 'read_originals', side_effect=read),
              patch.object(settle, '_ancestor', side_effect=ancestry),
              patch.object(settle, '_pin', return_value='7' * 40),
              patch.multiple(quote_audit, DAY=DAY, RUN_ID=RUN_ID),
              patch.object(quote_audit, 'audit', side_effect=audit)):
            report = settle.evaluate(None, github(), RUN_ID, DAY, None, None, now=lambda: NOW,
                                     audit_original_odds=True)
        self.assertEqual(events, ['read', ('c' * 40, quote_audit.QUOTE_ARCHIVE_COMMIT),
                                  (quote_audit.QUOTE_ARCHIVE_COMMIT, '7' * 40), 'audit'])
        self.assertEqual(report['forecast_time_odds'], response)
        self.assertFalse(report['result_snapshot_read'])
        self.assertEqual(report['state_writes'], 0)


class NotePublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = source_page()
        cls.original = dict(PublicCardReplay(REPO).predict(card_from_kdreams(RACE_ID, raw, receipt(raw)),
            calculated_at=KDREAMS_REPLAYED), source_note_commit='d'*40, source_note_cipher_sha256='e'*64)
        # Use a diffuse, coherent synthetic distribution to exercise the public cap.
        forecast = cls.original['forecast']
        for market in ('trifectas', 'exactas'):
            forecast[market] = [dict(item, probability=1/len(forecast[market])) for item in forecast[market]]
        row = cls.original['selection']
        cls.original['selection'] = publisher.shortlists.select(forecast, cutoff_at=row['cutoff_at'],
            selected_at=row['selected_at'], source_at=row['source_at'])

    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        root = Path(folder)
        self.repo = root/'writer'
        remote = root/'remote.git'
        check_output(['git', 'init', '--bare', str(remote)], stderr=DEVNULL)
        check_output(['git', 'init', str(self.repo)], stderr=DEVNULL)
        check_output(['git', 'remote', 'add', 'origin', str(remote)], cwd=self.repo)
        self.store = LocalStore(self.repo)
        stamp = NOW.isoformat()
        row = self.original['selection']
        self.registry = dict(schema=publisher.public.SCHEMA, day=DAY, published_at=stamp, races=[
            dict(race_id=RACE_ID, cutoff_at=row['cutoff_at'], status='pending', saved_at=None, a=[], b=[])])
        self.roster = dict(schema='KEIRIN_PUBLIC_RESULT_ROSTER_V1', date=DAY, generated_at=stamp,
            forecast_asset_sha256=None, races=[dict(race_id=RACE_ID, date=DAY, venue='Fixture',
                race_no=int(RACE_ID[-2:]), published_cutoff_at=row['cutoff_at'], source_url=KDREAMS_URL,
                observed_riders=[dict(number=car) for car in row['starter_cars']])])
        self.official = dict(event_day=DAY, day_inventory_complete=True, registered_race_ids=[RACE_ID])
        self.result_loader = self.enterContext(patch.object(settle, '_published_results', side_effect=AssertionError))
        self.official_loader = Mock(side_effect=lambda: self.official)

    def seed(self, *, registry=True, roster=True, slate=None, wrong_sha=False):
        self.origin = self.store.commit({f'references/{DAY}.json':b'seed'}, None)
        self.store.push(self.origin, None)
        docs = {}
        if registry:
            docs[f'forecasts/{DAY}.json'] = self.registry
        if slate:
            docs[f'dt-r1/{DAY}.json'] = slate
        self.head = (self.store.commit({key: publisher.public.canonical(value) for key,value in docs.items()},
                                      self.origin) if docs else self.origin)
        if docs:
            self.store.push(self.head, self.origin)
        if roster:
            raw = self.store.read_previous(self.head, f'forecasts/{DAY}.json')
            self.roster['forecast_asset_sha256'] = sha256(raw).hexdigest() if not wrong_sha else '0'*64
        self.write_roster(include=roster)

    def write_roster(self, *, include=True):
        path = f'rosters/{DAY}.json' if include else 'README'
        raw = publisher.public.canonical(self.roster) if include else b'empty fixture roster branch'
        commit = self.store.commit({path: raw}, None)
        check_output(['git', 'push', '--force', 'origin',
                      commit+':refs/heads/state/keirin-public-results'], cwd=self.repo, stderr=DEVNULL)

    def publish(self, **counts):
        origin = dict(claimed_receipt(), archive_commit=self.origin, observed_races=1,
                      eligible_card_races=1, already_retained=0, held_cards=0)
        origin.update(counts)
        with patch.object(settle, 'read_originals',
                          return_value=({RACE_ID: self.original}, dict(origin_cipher_set_sha256='f'*64))):
            return settle.evaluate(self.repo, github(value=origin), RUN_ID, DAY, None, None,
                now=lambda: NOW, publish_public=True, public_store=self.store, load_official=self.official_loader)

    def test_publish_only_capped_shortlist_and_confirm_immutable_readback(self):
        self.seed()
        with patch.object(settle.git, 'read_blob_bytes', wraps=settle.git.read_blob_bytes) as read_blob:
            result = self.publish()
        self.assertEqual([call.args[2] for call in read_blob.call_args_list], [f'rosters/{DAY}.json'])
        self.assertEqual(result['state'], 'DT_R1_PUBLIC_PUBLISHED')
        self.assertEqual(result['published_races'], 1)
        self.assertEqual(result['selected_ticket_count_histogram'], {'12': 1})
        self.assertEqual(result['state_writes'], 1)
        self.assertFalse(result['result_snapshot_read'])
        head = self.store.head()
        path = f'dt-r1/{DAY}.json'
        raw = self.store.read_previous(head, path)
        slate = publisher.shortlists.checked(json.loads(raw))
        self.assertEqual(slate['input_commit'], self.origin)
        expected = publisher.shortlists.standalone_points(self.original['selection'], DAY)
        self.assertEqual(slate['races'], [expected])
        self.assertEqual(len(self.original['selection']['tickets']), 12)
        self.assertEqual(len(expected['tickets']), 8)
        self.assertEqual(self.publish()['state_writes'], 0)
        self.assertEqual(self.store.head(), head)
        self.assertEqual(self.store.read_previous(head, path), raw)
        self.result_loader.assert_not_called()

    def test_reject_partial_site_or_public_days_without_accessing_results(self):
        self.seed(roster=False)
        with self.assertRaisesRegex(ValueError, 'PUBLIC_ROSTER_REQUIRED'):
            self.publish()
        self.official_loader.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'PUBLIC_SITE_COVERAGE'):
            self.publish(observed_races=2, eligible_card_races=2, held_cards=1)
        self.assertEqual(self.store.head(), self.head)
        self.result_loader.assert_not_called()

    def test_reject_disagreeing_roster_and_incomplete_authenticated_registry(self):
        self.seed()
        self.official['day_inventory_complete'] = False
        with self.assertRaisesRegex(ValueError, 'PUBLIC_OFFICIAL_INVENTORY'):
            self.publish()
        self.official['day_inventory_complete'] = True
        self.roster['races'][0]['observed_riders'].pop()
        self.write_roster()
        with self.assertRaisesRegex(ValueError, 'PUBLIC_STARTER_MISMATCH'):
            self.publish()
        self.assertEqual(self.store.head(), self.head)
        self.result_loader.assert_not_called()

    def test_protected_census_only_reads_the_saved_registry(self):
        meta = dict(kind='registry')
        store = Mock(index={'registry': meta})
        with (patch.object(settle.official_records, 'RecordStore', return_value=store),
              patch.object(settle.official_records, 'replay_registry', return_value=self.official) as replay):
            self.assertEqual(settle._official_inventory(self.repo, b'fixture key', DAY), self.official)
        store.read.assert_called_once_with(meta, b'fixture key')
        replay.assert_called_once_with(store.read.return_value)

    def test_pending_ab_without_cutoff_uses_authenticated_roster_cutoff(self):
        self.registry['races'][0]['cutoff_at'] = None
        self.roster['races'][0]['published_cutoff_at'] = '2030-01-15T20:16:00+09:00'
        self.seed()
        self.assertEqual(self.publish()['state'], 'DT_R1_PUBLIC_PUBLISHED')
        self.result_loader.assert_not_called()

    def test_reject_roster_cutoff_earlier_than_the_frozen_note_cutoff(self):
        self.registry['races'][0]['cutoff_at'] = None
        self.roster['races'][0]['published_cutoff_at'] = '2030-01-15T20:00:00+09:00'
        self.seed()
        with self.assertRaisesRegex(ValueError, 'PUBLIC_OFFICIAL_CUTOFF'):
            self.publish()
        self.assertEqual(self.store.head(), self.head)
        self.result_loader.assert_not_called()

    def test_reject_note_cutoff_later_than_official_even_when_roster_allows_it(self):
        self.registry['races'][0]['cutoff_at'] = '2030-01-15T20:14:00+09:00'
        self.roster['races'][0]['published_cutoff_at'] = '2030-01-15T20:16:00+09:00'
        self.seed()
        with self.assertRaisesRegex(ValueError, 'PUBLIC_OFFICIAL_CUTOFF'):
            self.publish()
        self.assertEqual(self.store.head(), self.head)
        self.result_loader.assert_not_called()

    def test_accept_distinct_roster_and_official_cutoffs_when_note_is_earlier(self):
        self.registry['races'][0]['cutoff_at'] = '2030-01-15T20:17:00+09:00'
        self.roster['races'][0]['published_cutoff_at'] = '2030-01-15T20:16:00+09:00'
        self.seed()
        self.assertEqual(self.publish()['state'], 'DT_R1_PUBLIC_PUBLISHED')
        self.result_loader.assert_not_called()

    def test_reject_roster_bound_to_a_different_forecast_asset(self):
        self.seed(wrong_sha=True)
        with self.assertRaisesRegex(ValueError, 'PUBLIC_ROSTER_FORECAST_SHA_MISMATCH'):
            self.publish()
        self.official_loader.assert_not_called()
        self.assertEqual(self.store.head(), self.head)
        self.result_loader.assert_not_called()

    def test_reject_disagreeing_public_race_ids_before_reading_protected_rosters(self):
        other_id = RACE_ID[:-2] + ('02' if RACE_ID.endswith('01') else '01')
        self.registry['races'][0]['race_id'] = other_id
        self.seed()
        with self.assertRaisesRegex(ValueError, 'PUBLIC_REGISTRY_PARTITION'):
            self.publish()
        self.official_loader.assert_not_called()
        self.assertEqual(self.store.head(), self.head)
        self.result_loader.assert_not_called()

    def test_preserve_existing_differing_dt_r1_day(self):
        selection = self.original['selection']
        row = dict(selection, tickets=[[3, 2, 1]], reason='COVERAGE_REACHED')
        slate = publisher.shortlists.project_day(DAY, model_sha256=publisher.shortlists.MODEL_SHA,
            input_commit='8'*40, published_at=NOW.isoformat(), races=[row])
        self.seed(slate=slate)
        with self.assertRaisesRegex(ValueError, 'DT_R1_DAY_ALREADY_PUBLISHED'):
            self.publish()
        self.assertEqual(self.store.head(), self.head)
        self.assertEqual(json.loads(self.store.read_previous(self.head, f'dt-r1/{DAY}.json')), slate)
        self.result_loader.assert_not_called()

    def test_cli_rejects_publication_and_scoring_in_same_run(self):
        argv = ['note_settle', '--repo', '.', '--private-root', '.', '--day', DAY,
                '--producer-run', RUN_ID, '--owner-public-pem', 'not-opened.pem', '--score-public', '--publish-public']
        with (patch('sys.argv', argv), patch.object(settle, 'run') as entrypoint,
              redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
            settle.main()
        entrypoint.assert_not_called()
        self.result_loader.assert_not_called()

    def test_reject_public_branch_move_between_validation_and_writer(self):
        self.seed()
        def moved():
            current = self.store.commit({f'references/{DAY}.json': b'concurrent'}, self.head)
            self.store.push(current, self.head)
            return self.official
        self.official_loader.side_effect = moved
        with self.assertRaisesRegex(ValueError, 'DT_R1_PUBLIC_HEAD_CHANGED'):
            self.publish()
        self.assertIsNone(self.store.read_previous(self.store.head(), f'dt-r1/{DAY}.json'))
        self.result_loader.assert_not_called()


class SavedNoteRoundTripTests(unittest.TestCase):
    def test_exact_git_origin_and_source_note_are_read_before_result_stage(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            database,remote,source=(root/'reader',root/'remote.git',root/'source')
            source.mkdir(mode=0o700)
            check_output(['git','init','--bare',str(remote)],stderr=DEVNULL)
            check_output(['git','init',str(database)],stderr=DEVNULL)
            check_output(['git','remote','add','origin',str(remote)],cwd=database)
            store=LocalStore(database)
            seed=f'references/{DAY}.json'
            base=store.commit({seed:b'untouched'},None)
            store.push(base,None)
            recipient=feed.create_recipient(root/'owner-note')['public']
            note,_=capture(source)
            published_time=datetime.fromisoformat(DAY+'T16:06:00+09:00')
            created=feed.seal_snapshot(note,recipient,kind='research',clock=lambda:published_time)
            key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
            pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
            pin=sha256(key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
            private=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
            model_key=root/'owner.pub'
            model_key.write_bytes(pub)
            with (patch.object(feed.NoteFeedGit,'_remote',return_value='origin'),
                  patch.object(codec.storage,'PINNED_OWNER_SPKI_SHA256',pin),
                  patch('scripts.keirin_dt_r1_note_forecast.OWNER_PUBLIC_KEY',str(model_key))):
                note_store=feed.NoteFeedGit(database)
                published=feed.publish_snapshot(note_store,recipient,created,expected_parent=None)
                note_commit=published['source_commit']
                clocks=iter((datetime.fromisoformat(KDREAMS_REPLAYED),datetime.fromisoformat(FROZEN)))
                frozen=freeze_note_forecasts(REPO,source,note,created['entry'],source_note_commit=note_commit,
                                             clock=lambda:next(clocks),store=store)
                self.assertEqual(frozen['new_forecasts'],1)
                receipt_text=StringIO()
                with redirect_stdout(receipt_text):
                    _emit_dt_r1_forecast_marker(day=DAY,source_commit='a'*40,source_note_commit=note_commit,
                        source_note_cipher_sha256=created['entry']['cipher_sha256'],observed_races=1,
                        forecast=frozen,run_id=RUN_ID,run_attempt='1')
                producer_log=(LOGGED+' '+receipt_text.getvalue()).encode()
                advanced=store.commit({seed:b'new unrelated projection'},store.head())
                store.push(advanced,store.head())
                positive=settle.evaluate(database,github(raw_log=producer_log),RUN_ID,DAY,private,recipient,now=lambda:NOW)
                self.assertEqual(positive['readback_forecasts'],1)
                self.assertEqual(positive['archive_commit'],frozen['archive_commit'])
                self.assertEqual(len(positive['origin_cipher_set_sha256']),64)
                self.assertNotIn('probability',str(positive))
                observed=DAY+'T20:55:00+09:00'
                kdreams_url=receipt(source_page())['url']
                result=dict(schema='KEIRIN_PUBLISHED_RESULTS_V1',date=DAY,checked_at=observed,races=[
                    dict(race_id=RACE_ID,state='matched',comparison=dict(race_id=RACE_ID,
                        authority='cross_source_reference',comparison_scope='POST_CUTOFF_REFERENCE',
                        observed_at=observed,winning_3t=[1,2,3],winning_2t=[1,2],payouts_100yen={'2t':200,'3t':600},
                        sources=[dict(source_id='kdreams',checked_at=observed,url=kdreams_url+'?pageType=result'),
                                 dict(source_id='netkeirin',checked_at=observed,
                                      url='https://keirin.netkeiba.com/race/result/?race_id='+RACE_ID)]))])
                roster=dict(schema='KEIRIN_PUBLIC_RESULT_ROSTER_V1',date=DAY,generated_at=published_time.isoformat(),
                    forecast_asset_sha256='5'*64,races=[dict(race_id=RACE_ID,date=DAY,venue='架空会場',race_no=3,
                        published_cutoff_at=KDREAMS_CUTOFF,source_url=kdreams_url,
                        observed_riders=[dict(number=car) for car in range(1,6)])])
                result_loader=Mock(return_value=('7'*40,{'results':('8'*64,result),'rosters':('9'*64,roster)}))
                scored=settle.evaluate(database,github(raw_log=producer_log),RUN_ID,DAY,private,recipient,
                                       now=lambda:NOW,load_results=result_loader)
                self.assertEqual(scored['state'],'DT_R1_NOTE_ORIGINALS_SCORED')
                self.assertEqual(scored['metrics']['common_scorable'],1)
                self.assertEqual(scored['metrics_scope'],'THIS_PRODUCER_FORECASTS')
                self.assertFalse(scored['metrics']['official_result_authenticated'])
                result_loader.assert_called_once()
                origin_path=note_archive._path(DAY,RACE_ID)
                bad=store.commit({origin_path:b'changed ciphertext'},store.head())
                store.push(bad,store.head())
                result_loader=Mock()
                with self.assertRaisesRegex(ValueError,'ARCHIVE_ORIGINAL_CHANGED'):
                    settle.evaluate(database,github(raw_log=producer_log),RUN_ID,DAY,private,recipient,
                                    now=lambda:NOW,load_results=result_loader)
                result_loader.assert_not_called()
