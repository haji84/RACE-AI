"""Bounded runner tests: no provider access, ephemeral keys, real source fixtures."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from hashlib import sha256
import importlib
from pathlib import Path
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock

from tests.test_keirin_official_nationwide_records import NationwideRecordTests
from tests.test_keirin_official_nationwide_extension import NationwideExtensionTests, line_fixture, parse_lines
from tests.test_keirin_official_schedule import meeting, page, venue
from tests.test_keirin_official_sp_receipt import AT, DAY, detail_data, html, list_data
from race_ai import keirin_official_nationwide_extension as extension
from race_ai import keirin_nationwide_auto_storage as storage


class FakeLease:
    def __init__(self):self.finished=[]
    def finish(self,**kwargs):self.finished.append(kwargs['state'])


class FakeStore:
    def __init__(self,repo,day):
        self.repo=repo;self.day=day;self.head='a'*40
        self.index={'registry':None,'originals':{},'results':{}}
        self.saved=[]
    def append(self,**kwargs):
        self.saved.append(deepcopy(kwargs))
        return {'evidence_sha256':'b'*64,'cipher_sha256':'c'*64}


def cutoff_fixture(venue_codes=(98, 99)):
    calendar_raw = page([venue(code, [meeting('2030-01-14', '2030-01-16', chr(code) * 43)])
                         for code in venue_codes])
    calendar = dict(raw_bytes=calendar_raw, expected_sha256=sha256(calendar_raw).hexdigest(),
                    observed_at=AT)
    listings, records = [], []
    for code in venue_codes:
        data = list_data()
        rows = data['SJ0301']['kaisaiDayList'][1]['raceProgramList']
        for number, label in enumerate(('A級特予選', 'A級特選', 'A級決勝'), 1):
            rows[number - 1]['strSyumokuName'] = label
        raw = html(data)
        listed = dict(venue_code=code, raw_bytes=raw, expected_sha256=sha256(raw).hexdigest(),
                      observed_at=AT, http_status=200)
        listings.append(listed)
        for number, cutoff in ((1, '12:47'), (2, '12:20'), (3, '11:50')):
            if (code, number) not in ((99, 1), (99, 2), (98, 3)):
                continue
            row = rows[number - 1]
            detail = detail_data()
            detail['SC0201']['C0201data'].update(selRaceNo=number, aftBetTime=cutoff,
                aftBetDate=DAY.replace('-', '') + cutoff.replace(':', ''))
            for index, rider in enumerate(detail['SJ0315']['sensyuTypeInfo']):
                rider['kyuhan'] = 'A1' if index % 2 else 'A2'
            detail_raw = html(detail)
            url = 'https://keirin.jp/sp/race'
            digest = sha256(detail_raw).hexdigest()
            source = dict(raw_bytes=detail_raw, expected_sha256=digest, observed_at=AT.isoformat(),
                          source_url=url, request_url=url, http_status=200,
                          receipt=dict(source_url=url, method='POST', http_status=200,
                            form_fields={'encp': row['strRaceLnkPrm'], 'disp': 'SJ0315'},
                            captured_at=AT.isoformat(), bytes_sha256=digest, kind='PROGRAM'))
            records.append(dict(race_id=DAY.replace('-', '') + f'{code:02d}{number:02d}',
                                class_label=row['strSyumokuName'], prediction_admitted=False,
                                list_source=listed, detail_source=source))
    registry = extension.register_day(calendar_receipt=calendar, list_sources=listings,
                                      event_day=DAY, now=AT)
    return dict(registry=registry, calendar_receipt=calendar, list_sources=listings), records


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):NationwideRecordTests.setUpClass.__func__(cls)
    def setUp(self):NationwideRecordTests.setUp(self)
    def api(self):return importlib.import_module('scripts.keirin_official_nationwide_continuation')

    def test_verified_sp_card_projection_exports_named_identity_only(self):
        from scripts import keirin_public_rider_projection as starters
        arguments = NationwideExtensionTests().baseline_arguments()
        now = arguments.pop('now')
        snapshot = extension.build_baseline_candidate(**arguments, now=now)['snapshot']
        card_args = arguments['card_arguments']
        projected = starters.project_sp_starter_row(card_args, snapshot)
        self.assertEqual(projected['race_id'], snapshot['race_id'])
        self.assertEqual(set(projected), {'race_id', 'source_at', 'riders'})
        self.assertEqual([(row['number'], row['registration']) for row in projected['riders']],
                         [(row['car'], row['athlete_id']) for row in snapshot['riders']])
        self.assertTrue(all(set(row) == {'number', 'registration', 'name'} and row['name']
                            for row in projected['riders']))
        with self.assertRaises(ValueError):
            starters.project_sp_starter_row(dict(card_args, detail_sha256='0'*64), snapshot)
        with self.assertRaises(ValueError):
            starters.project_sp_starter_row(card_args, dict(snapshot, riders=snapshot['riders'][1:]))

    def test_roster_readback_only_projects_independently_admitted_archived_cards(self):
        api = self.api()
        arguments = NationwideExtensionTests().baseline_arguments()
        now = arguments.pop('now')
        snapshot = extension.build_baseline_candidate(**arguments, now=now)['snapshot']
        card = arguments['card_arguments']
        day, race_id = card['expected_day'], snapshot['race_id']
        listed = dict(raw_bytes=card['list_raw'], expected_sha256=card['list_sha256'],
                      observed_at=card['list_observed_at'], venue_code=card['venue_code'], http_status=200)
        registry = extension.register_day(calendar_receipt=card['calendar_receipt'], list_sources=[listed],
                                          event_day=day, now=now)
        ids = registry['registered_race_ids']
        held_id = next(rid for rid in ids if rid != race_id)
        store = FakeStore('/synthetic', day)
        store.index.update(registry='registry', originals={race_id: race_id, held_id: held_id})
        def read(meta, _):
            if meta == 'registry':
                return dict(observed_at=now.isoformat(), states=[
                    dict(race_id=rid, state='WAITING_SOURCE_CAPTURE', condition_state='NO_CONDITIONED_ORIGINAL')
                    for rid in ids])
            return dict(race_id=meta, baseline_arguments=arguments)
        store.read = read
        def admit(_, payload, *args, **kwargs):
            if payload['race_id'] == held_id:
                raise ValueError('SYNTHETIC_UNVERIFIED_ORIGIN')
            return dict(snapshot=snapshot, condition_state='NO_CONDITIONED_ORIGINAL'), None
        with (patch.object(api.records, 'RecordStore', return_value=store),
              patch.object(api.records, 'replay_registry', return_value=registry),
              patch.object(api.records, 'admit_original', side_effect=admit),
              patch.object(api.records.pipeline, 'check_owner_private_key')):
            admitted = api.records.load_admitted_day('/synthetic', self.private, day, clock=lambda: now,
                                                       include_starters=True)
        self.assertEqual([row['race_id'] for row in admitted['starter_rows']], [race_id])
        self.assertEqual(admitted['starter_source_holds'], 0)
        self.assertEqual(next(row['state'] for row in admitted['states'] if row['race_id'] == held_id),
                         'ORIGIN_PROOF_PENDING')

    def test_source_free_starter_publication_appends_without_revising_an_existing_card(self):
        from race_ai import keirin_public_forecasts as forecasts
        from scripts import keirin_public_rider_projection as starters
        first, second, absent = [DAY.replace('-', '') + '98' + f'{number:02}' for number in (1, 2, 3)]
        prior_path = f'starters/{DAY}.json'
        forecast_path = f'forecasts/{DAY}.json'
        prior = dict(race_id=first, source_at=(AT-timedelta(minutes=1)).isoformat(), riders=[
            dict(number=1, registration='123456', name='保存した選手', region='架空')])
        rows = [
            dict(race_id=first, source_at=AT.isoformat(), riders=[
                dict(number=1, registration='123456', name='印字が異なる選手')]),
            dict(race_id=second, source_at=AT.isoformat(), riders=[
                dict(number=2, registration='654321', name='新しい選手')]),
        ]
        registry = dict(schema=forecasts.SCHEMA, day=DAY, published_at=AT.isoformat(), races=[
            dict(race_id=rid, cutoff_at=None, status='pending', saved_at=None, a=[], b=[])
            for rid in [first, second, absent]
        ])
        body = dict(schema=starters.STARTERS_SCHEMA, day=DAY,
                    published_at=(AT-timedelta(minutes=1)).isoformat(), races=[prior])
        store = Mock()
        store.head.return_value = 'a'*40
        files = {prior_path: forecasts.canonical(body), forecast_path: forecasts.canonical(registry)}
        store.read_previous.side_effect = lambda head, path: files.get(path)
        store.commit.return_value = 'b'*40
        store.run.return_value = prior_path.encode()+b'\n'
        def push(commit, parent):
            self.assertEqual((commit, parent), ('b'*40, 'a'*40))
            files.update(store.commit.call_args.args[0])
        store.push.side_effect = push

        report = starters.publish_starters('/synthetic', day=DAY, rows=rows, published_at=AT, store=store)
        self.assertEqual(report['published_races'], 2)
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['new_races'], 1)
        self.assertEqual(set(store.commit.call_args.args[0]), {prior_path})
        self.assertEqual(json.loads(files[prior_path])['races'], [prior, rows[1]])
        again = starters.publish_starters('/synthetic', day=DAY, rows=rows, published_at=AT, store=store)
        self.assertEqual(again['new_races'], 0)
        self.assertEqual(store.push.call_count, 1)

        bad = [dict(rows[1], race_id=DAY.replace('-', '')+'9901')]
        with self.assertRaises(ValueError):
            starters.publish_starters('/synthetic', day=DAY, rows=bad, published_at=AT, store=store)
        self.assertEqual(store.push.call_count, 1)

    def test_baseline_hold_counts_use_only_fixed_codes_from_known_parsers(self):
        api = self.api()
        code = 'OFFICIAL_EXTENSION_CONTESTED_OR_MULTILEVEL_LINE_UNSUPPORTED'
        self.assertEqual(api._baseline_hold_reason(extension.OfficialExtensionError(code)), code)
        for error in (ValueError(code), KeyError('private-input'),
                      extension.OfficialExtensionError('OFFICIAL_EXTENSION_PRIVATEINPUT123'),
                      extension.OfficialExtensionError(code + ': private-input')):
            self.assertEqual(api._baseline_hold_reason(error), 'BASELINE_VALIDATION_OR_OPERATION_HELD')

    def test_baseline_line_hold_report_distinguishes_layout_and_label_checks(self):
        api = self.api()
        for label, contiguous, expected in (
            ('四分戦', True, 'LINE_LAYOUT_GROUP_COUNT_UNSUPPORTED'),
            ('未知表示', False, 'LINE_LABEL_UNRECOGNIZED'),
            ('二分戦', False, 'LINE_LABEL_GROUP_COUNT_MISMATCH'),
        ):
            with self.subTest(expected=expected):
                data, script = line_fixture()
                line = data['SJ0314']['narabiyoso']
                line['lineKeitai'] = label
                if contiguous:
                    for i, row in enumerate(line['shaban'], 1):
                        row['ichi'] = str(i)
                with self.assertRaises(extension.OfficialExtensionError) as raised:
                    parse_lines(data, script)
                self.assertEqual(api._baseline_hold_reason(raised.exception), 'OFFICIAL_EXTENSION_' + expected)

    def test_verified_nearby_cutoff_precedes_far_future_races_despite_previous_attempts(self):
        inventory, _ = cutoff_fixture((98, 99))
        races = inventory['registry']['races']
        urgent = DAY.replace('-', '') + '9803'
        later = DAY.replace('-', '') + '9901'
        now = datetime.fromisoformat(DAY + 'T11:25:00+09:00')
        fresh = {urgent: now + timedelta(minutes=12), later: now + timedelta(hours=8)}
        ordered = self.api()._prioritize_capture_races(races, {urgent: 2}, {}, fresh, now)
        self.assertEqual(ordered[0]['race_id'], urgent)
        ordering_hint_only = self.api()._prioritize_capture_races(races, {urgent: 2}, fresh, {}, now)
        self.assertEqual(ordering_hint_only[-1]['race_id'], urgent)

    def test_cutoff_probe_uses_only_the_first_eligible_race_per_venue_and_stops_at_budget(self):
        api = self.api()
        inventory, records = cutoff_fixture((98, 99))
        store = FakeStore('/synthetic', DAY)
        store.index['originals'] = dict.fromkeys(DAY.replace('-', '') + suffix for suffix in ('9801', '9802'))
        verified_unindexed = DAY.replace('-', '') + '9901'
        session = Mock(halted=False)
        session.has_capture_capacity.side_effect = (True, False)
        next_card = next(row for row in records if row['race_id'].endswith('9902'))
        session.fetch.return_value = next_card['detail_source']
        with (patch.object(api.sources, 'require_list_scripts'),
              patch.object(api, '_baseline_already_exists', side_effect=lambda _, rid: rid == verified_unindexed)):
            cutoffs = api._probe_capture_cutoffs(session, inventory, store, 23, lambda: AT)
        self.assertEqual(cutoffs, {next_card['race_id']: datetime.fromisoformat(DAY+'T12:20:00+09:00')})
        session.fetch.assert_called_once_with('https://keirin.jp/sp/race',
            [('encp', next_card['detail_source']['receipt']['form_fields']['encp']), ('disp', 'SJ0315')],
            'https://keirin.jp/sp/racelist')
        self.assertEqual(session.has_capture_capacity.call_count, 2)

    def test_cutoff_probe_caps_distinct_venues_and_skips_later_races(self):
        api = self.api()
        prefix = DAY.replace('-', '')
        for venues in (2, 10):
            races = [dict(race_id=f'{prefix}{venue:02d}{number:02d}', venue_code=venue, race_no=number,
                          source_state='RACECARD_PUBLISHED') for venue in range(1, venues + 1)
                     for number in (1, 2)]
            session = Mock(halted=False)
            session.has_capture_capacity.return_value = True
            inventory = {'registry': {'races': races}}
            store = FakeStore('/synthetic', DAY)
            for delay, expected in ((timedelta(hours=1), min(8, venues)), (timedelta(minutes=7), 1)):
                with (self.subTest(venues=venues, delay=delay),
                      patch.object(api, '_label', return_value='A級特予選'),
                      patch.object(api, '_baseline_already_exists', return_value=False),
                      patch.object(api.sources, 'collect_capture_cutoff', return_value=AT+delay)):
                    cutoffs = api._probe_capture_cutoffs(session, inventory, store, 23, lambda: AT)
                self.assertEqual(list(cutoffs), [f'{prefix}{i:02d}01' for i in range(1, expected+1)])

    def test_missing_day_registry_reports_only_allowlisted_reasons(self):
        api = self.api()
        month_mismatch = page([venue(98, [meeting('2029-12-14', '2029-12-16')])],
                              year='2029', month='12')
        private_marker = 'PRIVATE_FORM_TOKEN_SHAPED_LIKE_CODE'
        for raw, error, reason in (
                (month_mismatch, None, 'KEIRIN_OFFICIAL_CALENDAR_REQUESTED_MONTH_NOT_DISPLAYED'),
                (b'<html></html>', None, 'KEIRIN_OFFICIAL_CALENDAR_DISPLAYED_MONTH_NOT_EXPLICIT'),
                (None, None, 'OFFICIAL_EXTENSION_PROVIDER_TRANSPORT_UNAVAILABLE'),
                (month_mismatch, private_marker, 'OFFICIAL_DAY_SOURCE_REASON_UNAVAILABLE')):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                store, lease = FakeStore('/synthetic', DAY), FakeLease()
                session = Mock(halted=False, provider_denied=False, count=1, safe_diagnostics=[])
                if raw is None:
                    session.request.side_effect = OSError(private_marker)
                else:
                    session.request.return_value = dict(status=200, url=extension.calendar.OFFICIAL_DOCUMENT,
                                                       raw=raw, observed_at=AT)
                with (patch.object(api, '_runtime', return_value=(Path('/synthetic'), root, DAY, self.public, 'a'*40)),
                      patch.object(api, '_begin_lease', return_value=lease),
                      patch.object(api.records, 'RecordStore', return_value=store),
                      patch.object(api.sources, 'OfficialSourceSession', return_value=session),
                      patch.object(extension, 'register_day', wraps=extension.register_day,
                                   side_effect=ValueError(error) if error else None)):
                    report = api.run_capture(repo='/synthetic', private_root=root,
                        owner_public_pem=root/'public.pem', owner_private_pem=self.private, day=DAY, clock=lambda: AT)
                self.assertEqual(report['state'], 'HOLD_OFFICIAL_DAY_SOURCE_UNAVAILABLE')
                self.assertEqual(report.get('day_source_hold_reason'), reason)
                self.assertEqual(report['registered_races'], 0)
                self.assertEqual(report['source_requests'], 1)
                self.assertNotIn(private_marker, json.dumps(report))
                self.assertNotIn('INVENTED_PRIVATE_TOKEN', json.dumps(report))
                session.request.assert_called_once_with(extension.calendar.OFFICIAL_DOCUMENT, None, None)
                session.close.assert_called_once_with()
                self.assertEqual(lease.finished, ['PARTIAL'])
                self.assertEqual(store.saved, [])

    def run_fixture(self,folder,*,condition_error=True,existing=False,capacity=(300,900),history_unavailable=False,
                    history_cutoff_margin=None,hold_line=False):
        from race_ai import keirin_official_nationwide_sources as sources
        args=NationwideExtensionTests().baseline_arguments();now=args.pop('now')
        candidate=extension.build_baseline_candidate(**args,now=now)
        candidate.update(arguments=args,card=extension.parse_extension_card(**args['card_arguments'],now=now))
        cal=args['card_arguments']['calendar_receipt'];listed=dict(
            raw_bytes=args['card_arguments']['list_raw'],expected_sha256=args['card_arguments']['list_sha256'],
            observed_at=args['card_arguments']['list_observed_at'],venue_code=98,http_status=200)
        registry=extension.register_day(calendar_receipt=cal,list_sources=[listed],event_day='2030-01-15',now=now)
        inventory=dict(registry=registry,calendar_receipt=cal,list_sources=[listed],source_bytes_by_sha={},
            state='DAY_SOURCES_CAPTURED',provider_denied=False,failure_code=None,source_receipts=[])
        lease=FakeLease();store=FakeStore('/synthetic','2030-01-15')
        class Session:
            halted=False;provider_denied=False;safe_diagnostics=[];count=0;sources={};receipts=[]
            request=None
            def has_capture_capacity(self, requests, *, seconds=0):
                return capacity[0] >= requests and capacity[1] > seconds
            def close(self):pass
        session=Session()
        captured_at = now
        def collect_baseline(**kwargs):
            nonlocal captured_at
            if hold_line:
                raise sources.LineHoldEvidence(dict(race_id=kwargs['race']['race_id'],
                    reason='OFFICIAL_EXTENSION_CONTESTED_OR_MULTILEVEL_LINE_UNSUPPORTED',
                    official_cutoff_at=candidate['snapshot']['published_cutoff_at'],
                    validated_at=now.isoformat(), detail_receipt={'private_control': 'marker-only-in-encrypted-registry'}))
            if history_cutoff_margin is not None:
                cutoff = datetime.fromisoformat(candidate['snapshot']['published_cutoff_at'])
                captured_at = cutoff - timedelta(seconds=history_cutoff_margin)
            return candidate
        def collect_history(**kwargs):
            session.halted=history_unavailable
            raise ValueError('PRIVATE_HISTORY_FAILURE')
        public=Path(folder)/'public.pem';public.write_bytes(self.public)
        root=Path(folder)/'private';root.mkdir(mode=0o700)
        env={'GITHUB_SHA':'a'*40,'GITHUB_RUN_ID':'123456789'}
        with (patch.dict('os.environ',env),
              patch.object(self.api(),'_runtime',return_value=(Path('/synthetic'),root,'2030-01-15',self.public,'a'*40)),
              patch.object(self.api(),'_begin_lease',return_value=lease),
              patch.object(self.api().records,'RecordStore',return_value=store),
              patch.object(self.api(),'_baseline_already_exists',return_value=existing),
              patch.object(sources,'OfficialSourceSession',return_value=session),
              patch.object(extension,'collect_day_inventory',return_value=inventory),
              patch.object(sources,'collect_capture_cutoff',return_value=None),
              patch.object(sources,'collect_candidate',side_effect=collect_baseline) as collect,
              patch.object(sources,'collect_conditions',side_effect=collect_history),
              patch.object(self.api().archive,'append_once',return_value={'state':'GIT_ORIGINAL_CREATE_ONCE_AND_RESTORED'})):
            out=self.api().run_capture(repo='/synthetic',private_root=root,owner_public_pem=public,
                owner_private_pem=self.private,day='2030-01-15',clock=lambda:captured_at,max_races=1)
        return out,store,collect,lease

    def test_line_hold_archive_preserves_starter_evidence_without_an_ab_forecast(self):
        with tempfile.TemporaryDirectory() as folder:
            report, store, collect, lease = self.run_fixture(folder, hold_line=True)
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['new_A_B_git_archived'], 0)
        self.assertEqual(report['new_unadmitted_line_cards_archived'], 1)
        self.assertEqual(report['baseline_hold_reasons'],
                         {'OFFICIAL_EXTENSION_CONTESTED_OR_MULTILEVEL_LINE_UNSUPPORTED': 1})
        self.assertEqual({row['kind'] for row in store.saved}, {'registry'})
        records = store.saved[-1]['payload']['unadmitted_line_evidence']
        record, = records.values()
        self.assertEqual(record['detail_receipt']['private_control'], 'marker-only-in-encrypted-registry')
        self.assertNotIn('marker-only-in-encrypted-registry', json.dumps(report))
        self.assertEqual(report['line_hold_registry_cipher_sha256'], 'c'*64)

    def test_line_evidence_archive_budget_prioritizes_previously_saved_cards(self):
        api = self.api()
        prior = {'7': {'opaque': b'previous'}}
        additions = {'1': {'opaque': b'latest-first'}, '2': {'opaque': b'latest-second'}}
        payload = dict(day_jst=DAY, safe_report={'day_jst': DAY})
        cap = len(api.history._canonical(api.records.wire(dict(payload,
            unadmitted_line_evidence=prior | {'1': additions['1']}))))
        with patch.object(api.history, 'MAX_PLAINTEXT_BYTES', cap):
            archived, n = api._fit_line_evidence(payload, prior, additions)
        self.assertEqual(archived, prior | {'1': additions['1']})
        self.assertEqual(n, 1)

    def test_condition_failure_still_archives_baseline_and_keeps_full_day_denominator(self):
        with tempfile.TemporaryDirectory() as folder:
            out,store,collect,lease=self.run_fixture(folder)
        self.assertEqual(out['registered_races'],3)
        self.assertEqual(out['new_A_B_git_archived'],1)
        self.assertEqual(out['new_conditioned_A_B_git_archived'],0)
        saved=[r['payload'] for r in store.saved if r['kind']=='original']
        self.assertEqual(len(saved),1);self.assertIsNone(saved[0]['conditioned'])
        self.assertGreater(len(saved[0]['baseline']['A']['ranked_tickets']),0)
        self.assertLessEqual(len(saved[0]['baseline']['A']['ranked_tickets']),12)
        day=[r['payload'] for r in store.saved if r['kind']=='registry'][-1]
        self.assertEqual(len(day['states']),3)
        self.assertNotIn('PRIVATE_HISTORY_FAILURE',str(out))
        self.assertEqual(len(lease.finished),1)

    def test_intentional_capacity_deferral_keeps_attempt_counters_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            out,store,collect,lease=self.run_fixture(folder,capacity=(5,900))
        collect.assert_not_called()
        self.assertGreater(out['statuses']['SOURCE_CAPTURE_BUDGET_PENDING'],0)
        self.assertNotIn('SOURCE_UNAVAILABLE',out['statuses'])
        self.assertEqual(store.saved[-1]['payload']['source_attempt_counts'],{})
        self.assertEqual(out['source_requests'],0)
        self.assertEqual(lease.finished,['PARTIAL'])

    def test_baseline_is_still_frozen_when_history_cannot_fit_its_full_budget(self):
        for capacity in ((40,900),(300,150)):
            with self.subTest(capacity=capacity), tempfile.TemporaryDirectory() as folder:
                out,store,collect,lease=self.run_fixture(folder,capacity=capacity)
                self.assertEqual(out['new_A_B_git_archived'],1)
                self.assertEqual(out['new_conditioned_A_B_git_archived'],0)
                saved=[r['payload'] for r in store.saved if r['kind']=='original'][0]
                self.assertEqual(saved['condition_state'],'HISTORY_NOT_COLLECTED')
                self.assertIsNone(saved['conditioned'])
                self.assertFalse(out['provider_denied'])
                self.assertNotIn('SOURCE_UNAVAILABLE',out['statuses'])
                self.assertEqual(lease.finished,['PARTIAL'])

    def test_near_cutoff_defers_history_while_the_baseline_can_still_be_frozen(self):
        with tempfile.TemporaryDirectory() as folder:
            out,store,_,lease=self.run_fixture(folder,history_cutoff_margin=340)
        self.assertEqual(out['new_A_B_git_archived'],1)
        saved=[r['payload'] for r in store.saved if r['kind']=='original'][0]
        self.assertEqual(saved['condition_state'],'HISTORY_NOT_COLLECTED')
        self.assertEqual(lease.finished,['PARTIAL'])

    def test_true_source_failure_keeps_its_stop_even_after_freezing_a_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            out,store,collect,lease=self.run_fixture(folder,history_unavailable=True)
        self.assertEqual(out['new_A_B_git_archived'],1)
        self.assertEqual(out['state'],'HOLD_OFFICIAL_SP_SOURCE_UNAVAILABLE')

    def test_existing_original_never_fetches_sources_or_regenerates_for_that_race(self):
        with tempfile.TemporaryDirectory() as folder:
            out,store,collect,lease=self.run_fixture(folder,existing=True)
        collect.assert_not_called()
        self.assertEqual(out['new_A_B_git_archived'],0)
        self.assertFalse(any(r['kind']=='original' for r in store.saved))

    def capture_batch_fixture(self, *, history_http_error=None, first_cutoff_seconds=3600,
                              first_collection_seconds=0, cutoff_probed=False, max_races=8):
        api = self.api()
        inventory, _ = cutoff_fixture((97, 98, 99))
        store = FakeStore('/synthetic', DAY)
        lease = FakeLease()
        session = Mock(halted=False, provider_denied=False, count=11, safe_diagnostics=[])
        session.has_capture_capacity.side_effect = lambda requests, *, seconds: session.count + requests <= 300
        calls = []
        generated = []
        now = AT
        probed_id = next(race['race_id'] for race in inventory['registry']['races']
                         if race['venue_code'] == 97 and race['race_no'] == 1)

        def probe_cutoff(*, session, inventory, race, clock):
            if cutoff_probed and race['race_id'] == probed_id:
                return AT + timedelta(seconds=first_cutoff_seconds)
            return None

        def collect_baseline(*, session, inventory, race, clock):
            nonlocal now
            self.assertFalse(session.halted)
            rid = race['race_id']
            calls.append(('baseline', rid))
            probed = probe_cutoff(session=session, inventory=inventory, race=race, clock=clock)
            if probed is not None and (probed - now).total_seconds() < api.sources.CAPTURE_START_MARGIN_SECONDS:
                raise api.sources.SourceError('OFFICIAL_CONTINUATION_CAPTURE_START_MARGIN_REQUIRED')
            session.count += 11 if generated else 18
            cutoff = probed or AT + timedelta(seconds=3600 if generated or cutoff_probed else first_cutoff_seconds)
            if not generated:
                now += timedelta(seconds=first_collection_seconds)
            generated.append(rid)
            return dict(snapshot=dict(race_id=rid, published_cutoff_at=cutoff.isoformat()))

        def collect_history(*, candidate, **kwargs):
            self.assertFalse(session.halted)
            calls.append(('history', candidate['snapshot']['race_id']))
            if history_http_error is not None:
                session.count += 1
                session.halted = True
                session.provider_denied = history_http_error == 403
                raise api.sources.SourceError('OFFICIAL_CONTINUATION_SOURCE_HTTP_UNAVAILABLE')
            session.count += 90
            raise api.sources.CaptureBudgetPending('CONDITION_CAPTURE_BUDGET')

        def collect_classes(**kwargs):
            self.assertFalse(session.halted)
            session.count += 6
            return {'safe_summary': []}

        def seal(*, candidate, condition_state, **kwargs):
            nonlocal now
            rid = candidate['snapshot']['race_id']
            calls.append(('archive', rid))
            self.assertLess(now, datetime.fromisoformat(candidate['snapshot']['published_cutoff_at']))
            now += timedelta(seconds=1)
            return {'race_id': rid}, condition_state

        runtime = (Path('/synthetic'), Path('/private'), DAY, self.public, 'a'*40)
        with (patch.dict('os.environ',{'GITHUB_RUN_ID':'123456789','GITHUB_SHA':'a'*40}),
              patch.object(api,'_runtime',return_value=runtime),
              patch.object(api,'_begin_lease',return_value=lease),
              patch.object(api,'_baseline_already_exists',return_value=False),
              patch.object(api,'_seal_and_archive',side_effect=seal),
              patch.object(api.records,'RecordStore',return_value=store),
              patch.object(api.capture_files,'_private_directory',return_value=Path('/private')),
              patch.object(api.sources,'OfficialSourceSession',return_value=session),
              patch.object(api.sources,'collect_capture_cutoff',side_effect=probe_cutoff),
              patch.object(api.sources,'collect_candidate',side_effect=collect_baseline),
              patch.object(api.sources,'collect_conditions',side_effect=collect_history) as history,
              patch.object(extension,'collect_day_inventory',return_value=inventory),
              patch('race_ai.keirin_official_class_evidence.collect_unknown_class_evidence',
                    side_effect=collect_classes) as classes):
            capture_options = {} if max_races is None else {'max_races': max_races}
            result = api.run_capture(repo='/synthetic',private_root='/private',owner_public_pem='/public',
                owner_private_pem=self.private,day=DAY,clock=lambda:now,**capture_options)
        return result, store, lease, calls, generated, history, classes

    def test_default_capture_processes_the_ninth_eligible_race_within_the_lease(self):
        report, store, lease, _, generated, _, _ = self.capture_batch_fixture(max_races=None)
        self.assertEqual(report['registered_races'], 9)
        self.assertEqual(report['new_A_B_git_archived'], 9)
        self.assertNotIn('SOURCE_CAPTURE_BUDGET_PENDING', report['statuses'])
        self.assertLessEqual(report['source_requests'], 300)
        self.assertEqual(store.saved[-1]['payload']['source_attempt_counts'], dict.fromkeys(generated, 1))
        self.assertEqual(lease.finished, ['PARTIAL'])

    def test_eight_baselines_and_class_samples_fit_with_two_full_history_attempts(self):
        result, store, lease, _, generated, history, classes = self.capture_batch_fixture()
        self.assertEqual(result['new_A_B_git_archived'],8)
        self.assertEqual(history.call_count,2)
        classes.assert_called_once()
        self.assertEqual(result['source_requests'],292)
        self.assertEqual(result['statuses']['SOURCE_CAPTURE_BUDGET_PENDING'],1)
        self.assertEqual(store.saved[-1]['payload']['source_attempt_counts'],dict.fromkeys(generated,1))
        self.assertEqual(lease.finished,['PARTIAL'])

    def test_fresh_infeasible_cutoff_is_recorded_without_using_a_capture_attempt(self):
        margin = self.api().sources.CAPTURE_START_MARGIN_SECONDS
        for remaining in (-1, margin - 1):
            with self.subTest(remaining=remaining):
                report, store, _, calls, generated, _, _ = self.capture_batch_fixture(
                    first_cutoff_seconds=remaining, cutoff_probed=True)
                race_id = DAY.replace('-', '') + '9701'
                self.assertNotIn(('baseline', race_id), calls)
                self.assertEqual(report['registered_races'], 9)
                self.assertEqual(report['new_A_B_git_archived'], 8)
                self.assertEqual(report['statuses']['CUTOFF_MARGIN_INSUFFICIENT'], 1)
                self.assertEqual(report['baseline_hold_reasons'],
                    {'OFFICIAL_CONTINUATION_CAPTURE_START_MARGIN_REQUIRED': 1})
                self.assertEqual(store.saved[-1]['payload']['source_attempt_counts'], dict.fromkeys(generated, 1))

        _, _, _, calls, _, _, _ = self.capture_batch_fixture(
            first_cutoff_seconds=margin, cutoff_probed=True)
        self.assertIn(('baseline', DAY.replace('-', '') + '9701'), calls)

    def test_history_stop_archives_every_validated_baseline_without_further_source_calls(self):
        for status in (502, 403):
            with self.subTest(status=status):
                result, store, lease, calls, generated, history, classes = self.capture_batch_fixture(
                    history_http_error=status)
                self.assertEqual(result['registered_races'], 9)
                self.assertEqual(result['new_A_B_git_archived'], 8)
                self.assertEqual(result['source_requests'], 107)
                self.assertEqual(result['provider_denied'], status == 403)
                self.assertEqual(calls, [('baseline', rid) for rid in generated]
                                 + [('history', generated[0])] + [('archive', rid) for rid in generated])
                history.assert_called_once()
                classes.assert_not_called()
                self.assertEqual(store.saved[-1]['payload']['source_attempt_counts'], dict.fromkeys(generated, 1))
                self.assertEqual(lease.finished, ['PROVIDER_STOPPED' if status == 403 else 'PARTIAL'])

    def test_near_cutoff_baseline_is_archived_before_the_reserve_is_spent_on_more_cards(self):
        result, _, _, calls, generated, history, _ = self.capture_batch_fixture(
            first_cutoff_seconds=415, first_collection_seconds=65)
        self.assertEqual(result['new_A_B_git_archived'], 1)
        self.assertEqual(result['statuses']['SOURCE_CAPTURE_BUDGET_PENDING'], 8)
        self.assertEqual(calls, [('baseline', generated[0]), ('archive', generated[0])])
        history.assert_not_called()

    def test_later_capture_uses_the_saved_queue_after_early_source_holds(self):
        from tests.test_keirin_official_sp_receipt import AT, DAY, calendar_receipt, html, list_data

        api=self.api()
        cal=calendar_receipt()
        raw=html(list_data())
        listed=dict(venue_code=98,raw_bytes=raw,expected_sha256=sha256(raw).hexdigest(),
                    observed_at=AT,http_status=200)
        registry=extension.register_day(calendar_receipt=cal,list_sources=[listed],event_day=DAY,now=AT)
        inventory=dict(registry=registry,calendar_receipt=cal,list_sources=[listed])
        ids=sorted(registry['registered_race_ids'])
        state=dict(race_id=ids[0],state='BASELINE_SOURCE_UNVERIFIED',condition_state='HISTORY_NOT_COLLECTED')
        previous=dict(schema=api.records.DAY_SCHEMA,day_jst=DAY,observed_at=AT.isoformat(),registry=registry,
            prior_race_ids=[],inventory=dict(calendar_receipt=cal,list_sources=[listed]),
            states=[state]+[dict(state,race_id=rid,state='SOURCE_CAPTURE_BUDGET_PENDING') for rid in ids[1:]])
        store=FakeStore('/synthetic',DAY)
        store.index['registry']={'evidence_sha256':'b'*64}
        attempted=[]
        def collect(*, session, inventory, race, clock):
            attempted.append(race['race_id'])
            raise ValueError('CARD_LAYOUT_NOT_AVAILABLE')
        session=Mock(halted=False,provider_denied=False,count=0,safe_diagnostics=[])
        runtime=(Path('/synthetic'),Path('/private'),DAY,self.public,'a'*40)
        with (patch.dict('os.environ',{'GITHUB_RUN_ID':'123456789','GITHUB_SHA':'a'*40}),
              patch.object(store,'read',side_effect=lambda meta,key:previous if not store.saved else store.saved[-1]['payload'],
                           create=True),
              patch.object(api,'_runtime',return_value=runtime),
              patch.object(api,'_begin_lease',return_value=FakeLease()),
              patch.object(api,'_baseline_already_exists',return_value=False),
              patch.object(api,'_label',return_value='S級一次予選1'),
              patch.object(api.records,'RecordStore',return_value=store),
              patch.object(api.capture_files,'_private_directory',return_value=Path('/private')),
              patch.object(api.sources,'OfficialSourceSession',return_value=session),
              patch.object(api.sources,'collect_capture_cutoff',return_value=None),
              patch.object(api.sources,'collect_candidate',side_effect=collect),
              patch.object(extension,'collect_day_inventory',return_value=inventory),
              patch('race_ai.keirin_official_class_evidence.collect_unknown_class_evidence',
                    return_value={'safe_summary':[]})):
            for _ in ids:
                result=api.run_capture(repo='/synthetic',private_root='/private',owner_public_pem='/public',
                    owner_private_pem=self.private,day=DAY,clock=lambda:AT,max_races=1)
        self.assertEqual(attempted,ids[1:]+ids[:1])
        latest=store.saved[-1]['payload']
        self.assertEqual(latest['source_attempt_counts'],dict.fromkeys(ids,1)|{ids[0]:2})
        self.assertEqual(result['new_A_B_git_archived'],0)

    def test_cutoff_priority_requires_an_untampered_current_official_card(self):
        from race_ai import keirin_official_class_evidence as evidence

        inventory, records = cutoff_fixture()
        record = next(row for row in records if row['race_id'] == '203001159901')
        day = dict(day_jst=DAY, observed_at=AT.isoformat(), registry=inventory['registry'],
                   inventory={k:inventory[k] for k in ('calendar_receipt','list_sources')},
                   unadmitted_class_evidence=dict(schema=evidence.SCHEMA, day_jst=DAY,
                       model_generation=0, records=[record],
                       safe_summary=[{'race_id':record['race_id'], 'official_cutoff_at':'untrusted'}]))
        expected = datetime.fromisoformat(f'{DAY}T12:47:00+09:00')
        self.assertEqual(evidence.replay_cutoff_hints(day, inventory, now=AT),
                         {record['race_id']:expected})
        opening_boundary = expected - timedelta(seconds=65)
        self.assertEqual(evidence.replay_cutoff_hints(day, inventory, now=opening_boundary),
                         {record['race_id']:expected})

        for changed in ('body', 'post', 'detail-clock', 'current-reference', 'current-label',
                        'too-close', 'expired'):
            with self.subTest(changed=changed):
                saved, current, now = deepcopy(day), deepcopy(inventory), AT
                raw = saved['unadmitted_class_evidence']['records'][0]['detail_source']
                if changed == 'body':
                    raw['raw_bytes'] = raw['raw_bytes'].replace(b'12:47', b'12:48')
                if changed == 'post':
                    raw['receipt']['form_fields']['encp'] = 'X' * 43
                if changed == 'detail-clock':
                    raw['observed_at'] = raw['receipt']['captured_at'] = (now + timedelta(seconds=1)).isoformat()
                if changed in ('current-reference', 'current-label'):
                    listing = current['list_sources'][1]
                    before, after = ((b'B' * 43, b'X' * 43) if changed == 'current-reference' else
                                     ('A級特予選'.encode(), 'A級予選'.encode()))
                    listing['raw_bytes'] = listing['raw_bytes'].replace(before, after)
                    listing['expected_sha256'] = sha256(listing['raw_bytes']).hexdigest()
                    current['registry'] = extension.register_day(calendar_receipt=current['calendar_receipt'],
                        list_sources=current['list_sources'],event_day=DAY,now=now)
                if changed == 'too-close':
                    now = opening_boundary + timedelta(seconds=1)
                if changed == 'expired':
                    now = expected
                self.assertEqual(evidence.replay_cutoff_hints(saved, current, now=now), {})

    def test_capture_uses_the_cutoff_only_within_equal_attempt_and_race_number(self):
        from race_ai import keirin_official_class_evidence as evidence

        api = self.api()
        inventory, records = cutoff_fixture()
        registry = inventory['registry']
        ids = registry['registered_race_ids']
        previous = dict(schema=api.records.DAY_SCHEMA, day_jst=DAY, observed_at=AT.isoformat(),
            registry=registry, prior_race_ids=[],
            inventory={k:inventory[k] for k in ('calendar_receipt','list_sources')},
            states=[dict(race_id=rid,state='SOURCE_CAPTURE_BUDGET_PENDING',
                         condition_state='HISTORY_NOT_COLLECTED') for rid in ids],
            source_attempt_counts={'203001159803':1},
            unadmitted_class_evidence=dict(schema=evidence.SCHEMA,day_jst=DAY,
                                           model_generation=0,records=records))
        store=FakeStore('/synthetic',DAY)
        store.index['registry']={'evidence_sha256':'b'*64}
        attempted=[]
        def collect(*, session, inventory, race, clock):
            attempted.append(race['race_id'])
            raise ValueError('CARD_LAYOUT_NOT_AVAILABLE')
        session=Mock(halted=False,provider_denied=False,count=0,safe_diagnostics=[])
        runtime=(Path('/synthetic'),Path('/private'),DAY,self.public,'a'*40)
        with (patch.dict('os.environ',{'GITHUB_RUN_ID':'123456789','GITHUB_SHA':'a'*40}),
              patch.object(store,'read',return_value=previous,create=True),
              patch.object(api,'_runtime',return_value=runtime),
              patch.object(api,'_begin_lease',return_value=FakeLease()),
              patch.object(api,'_baseline_already_exists',return_value=False),
              patch.object(api.records,'RecordStore',return_value=store),
              patch.object(api.capture_files,'_private_directory',return_value=Path('/private')),
              patch.object(api.sources,'OfficialSourceSession',return_value=session),
              patch.object(api.sources,'collect_capture_cutoff',return_value=None),
              patch.object(api.sources,'collect_candidate',side_effect=collect),
              patch.object(extension,'collect_day_inventory',return_value=inventory),
              patch.object(evidence,'collect_unknown_class_evidence',return_value={'safe_summary':[]})):
            result=api.run_capture(repo='/synthetic',private_root='/private',owner_public_pem='/public',
                owner_private_pem=self.private,day=DAY,clock=lambda:AT,max_races=6)
        self.assertEqual(attempted, ['203001159901','203001159801','203001159902','203001159802',
                                     '203001159903','203001159803'])
        self.assertEqual(result['new_A_B_git_archived'],0)
        self.assertEqual(store.saved[-1]['payload']['source_attempt_counts'],
                         dict.fromkeys(ids,1)|{'203001159803':2})
        self.assertEqual(result['baseline_hold_reasons'], {'BASELINE_VALIDATION_OR_OPERATION_HELD': 6})

    def test_new_original_binds_the_same_confidence_in_source_bundle_and_both_cipher_arms(self):
        from race_ai import keirin_nationwide_auto_settlement as decrypt
        with tempfile.TemporaryDirectory() as folder:
            _,store,_,_=self.run_fixture(folder)
            saved=next(r['payload'] for r in store.saved if r['kind']=='original')
            self.assertIn('confidence_assessment',set(saved))
            raw=(Path(folder)/'private'/saved['race_id']/(saved['race_id']+'.sealed.json')).read_bytes()
            _,baseline,_,assessment=decrypt.decrypt_original_with_assessment(raw_cipher=raw,
                expected_cipher_sha256=saved['baseline_cipher_sha256'],owner_private_pem=self.private)
        self.assertEqual(assessment,saved['confidence_assessment'])
        self.assertEqual(baseline,saved['baseline'])
        self.assertNotIn('confidence_assessment',baseline)

    def test_publish_loads_only_the_needed_archive_blobs_from_a_temporary_shallow_view(self):
        from race_ai import keirin_nationwide_forecast_view as view

        api = self.api()
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, private = folder / 'source', folder / 'private'
            source.mkdir(); private.mkdir(mode=0o700)
            def git(*args, cwd=source):
                return subprocess.check_output(['git', *map(str,args)], cwd=cwd,
                    stderr=subprocess.DEVNULL, text=True).strip()
            git('init', '-q')
            git('switch', '-q', '-c', api.archive.BRANCH)
            git('config', 'uploadpack.allowFilter', 'true')
            git('config', 'uploadpack.allowAnySHA1InWant', 'true')
            irrelevant = source / 'unneeded-ciphertext'
            irrelevant.write_bytes(b'invented unrelated bytes')
            blob = git('hash-object', irrelevant)
            git('add', irrelevant.name)
            git('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','initial')
            inventory, _ = cutoff_fixture()
            registry = inventory['registry']
            payload = dict(schema=api.records.DAY_SCHEMA,day_jst=DAY,observed_at=AT.isoformat(),
                producer_run_id='123456789',producer_commit='a'*40,prior_race_ids=[],registry=registry,
                inventory={key:inventory[key] for key in ('calendar_receipt','list_sources')},
                safe_report=dict(day_jst=DAY,registered_races=len(registry['registered_race_ids'])),
                states=[dict(race_id=rid,state='WAITING_SOURCE_CAPTURE',
                             condition_state='HISTORY_NOT_COLLECTED')
                        for rid in registry['registered_race_ids']])
            raw = api.history.seal_evidence(api.records.wire(payload),self.public,DAY,AT.isoformat())
            digest = api.history._checked_cipher(raw)['evidence_plaintext_sha256']
            path = source / api.records.ROOT / DAY
            path.mkdir(parents=True)
            (path / (digest+'.sealed.json')).write_bytes(raw)
            index = dict(api.records._empty(DAY),registry=dict(
                kind='registry',evidence_sha256=digest,cipher_sha256=sha256(raw).hexdigest(),
                observed_at=AT.isoformat(),producer_run_id='123456789',producer_commit='a'*40))
            (path / 'index.json').write_bytes(api.history._canonical(index))
            git('add', api.records.ROOT)
            git('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','registry')

            checked_out = folder / 'protected-checkout'
            runtime = (checked_out,private,DAY,self.public,'b'*40)
            command, remote, load = api.archive._cmd, api.archive._remote, api.records.load_admitted_day
            fetches, views = [], []
            def local_git(repo,*args,**kwargs):
                if args[:3] == ('remote','add','origin'):
                    self.assertEqual(args[3:],(f'https://github.com/{api.archive.REPO}.git',))
                    args = (*args[:3],source.as_uri())
                if args[0] == 'fetch':
                    fetches.append(args)
                return command(repo,*args,**kwargs)
            def local_archive(repo,*,synthetic_local):
                self.assertFalse(synthetic_local)
                return remote(repo,synthetic_local=True)
            def read_archive(repo,*args,**kwargs):
                self.assertEqual(Path(repo).parent,private)
                views.append(Path(repo))
                result = load(repo,*args,**kwargs)
                tracking = f'refs/remotes/origin/{api.archive.BRANCH}'
                self.assertEqual(git('rev-list','--count',tracking,cwd=repo),'1')
                self.assertIn('?'+blob,git('rev-list','--missing=print','--objects',tracking,cwd=repo))
                self.assertEqual(result['registry'],registry)
                return result
            with (patch.object(api,'_runtime',return_value=runtime),
                  patch.object(api.archive,'_cmd',side_effect=local_git),
                  patch.object(api.archive,'_remote',side_effect=local_archive),
                  patch.object(api.records,'load_admitted_day',side_effect=read_archive),
                  patch.object(view,'publish_day',return_value={
                      'state':'EXISTING_NATIONWIDE_DISPLAY_REUSED','provider_requests':0}) as publish):
                report=api.run_publish(repo=checked_out,private_root=private,owner_public_pem='/public',
                    owner_private_pem=self.private,day=DAY,clock=lambda:AT)
            branch = api.archive.BRANCH
            self.assertEqual(fetches,[('fetch','--no-tags','--depth=1','--filter=blob:none',
                '--no-recurse-submodules','origin',f'refs/heads/{branch}:refs/remotes/origin/{branch}')])
            self.assertEqual(len(views),1)
            self.assertFalse(views[0].exists())
            self.assertEqual(publish.call_args.args[0],checked_out)
            self.assertEqual(publish.call_args.args[1]['registry'],registry)
            self.assertTrue(publish.call_args.kwargs['public_view'])
            self.assertEqual(report['public_starters']['new_races'],0)
            self.assertEqual(report['source_requests'],0)

    def test_settlement_discovers_days_without_fetching_unrelated_ciphertexts(self):
        api = self.api()
        context = api.SettlementContext()
        with patch.object(api.records, 'discover_days', return_value=[DAY]) as discover:
            self.assertEqual(api._known_days('/synthetic', lambda: AT, context), [DAY])
        discover.assert_called_once_with('/synthetic', retry_archive_timeout=True, blobless_fetch=True)
        self.assertFalse(context.allow_archive_timeout_retry())

    def test_settlement_archive_timeout_reports_a_hold_before_any_provider_call(self):
        api = self.api()
        context = api.SettlementContext()
        timed_out = api.archive.GitCipherFetchTimeout('GIT_COMMAND_OR_REMOTE_UNAVAILABLE')
        with (patch.object(api.records, 'RecordStore', side_effect=timed_out) as store,
              patch.object(context, 'ensure') as open_provider):
            report = api.settle_tick(repo='/synthetic', owner_private_pem=self.private,
                private_root='/synthetic', clock=lambda: AT, context=context, days=[DAY],
                source_commit='a'*40)
        store.assert_called_once_with('/synthetic', DAY, retry_archive_timeout=True, blobless_fetch=True)
        open_provider.assert_not_called()
        self.assertEqual(report['source_requests'], 0)
        self.assertTrue(report['no_provider_tick'])
        self.assertEqual(report['safe_holds'],
                         [{'stage': 'RESULT_ARCHIVE_FETCH', 'code': 'ENCRYPTED_ARCHIVE_FETCH_TIMEOUT'}])
        self.assertFalse(context.allow_archive_timeout_retry())

    def test_pending_archive_failure_preserves_known_saved_recovery_without_source_access(self):
        from race_ai import keirin_nationwide_forecast_view as display
        api=self.api();context=api.SettlementContext()
        older=(date.fromisoformat(DAY)-timedelta(days=1)).isoformat()
        rid=older.replace('-','')+'9801'
        store=FakeStore('/synthetic',older)
        store.index.update(registry={'evidence_sha256':'a'*64},originals={rid:{'evidence_sha256':'b'*64}},
            results={rid:[dict(evidence_sha256='c'*64,monetary_complete=True)]})
        timed_out=api.archive.GitCipherFetchTimeout('GIT_COMMAND_OR_REMOTE_UNAVAILABLE')
        events=[];doc={'races':[]}
        def read_store(_,day,**_options):
            if day==DAY:raise timed_out
            self.assertEqual(day,older)
            return store
        def original(*_):
            events.append('original')
            return dict(state='KEIRIN_NOTE_ENCRYPTED_GIT_READBACK_VERIFIED',provider_requests=0,
                published_originals=1,published_day_status=1)
        def result(*_):
            events.append('result')
            return dict(published_races=1)
        with (patch.object(api.records,'RecordStore',side_effect=read_store) as load,
              patch.object(context,'ensure') as open_provider,
              patch.object(api.records,'load_admitted_day',return_value={'records':[{'race_id':rid}]}),
              patch.object(display,'publish_day',side_effect=original),
              patch.object(api.records,'replay_saved_result',return_value=doc),
              patch.object(api,'_publish_result',side_effect=result),
              patch.object(api,'_join_updates',return_value=doc)):
            report=api.settle_tick(repo='/synthetic',owner_private_pem=self.private,private_root='/private',
                clock=lambda:AT,context=context,days=[DAY,older],source_commit='a'*40)
        self.assertEqual(events,['original','result'])
        self.assertEqual([call.args[1] for call in load.call_args_list],[DAY,older])
        self.assertEqual((report['published_originals'],report['published_races']),(1,1))
        self.assertEqual(report['source_requests'],0)
        self.assertTrue(report['no_provider_tick'])
        open_provider.assert_not_called()

    def test_result_lease_hold_reports_only_recognized_fixed_codes(self):
        from race_ai.keirin_official_source_continuation import ContinuationError

        api = self.api()
        observed = [
            ('HOLD_OFFICIAL_CONTINUATION_PUSH_NOT_ACKNOWLEDGED',
             'HOLD_OFFICIAL_CONTINUATION_PUSH_NOT_ACKNOWLEDGED'),
            ('HOLD_OFFICIAL_CONTINUATION_UNREVIEWED_PRIVATE_VALUE',
             'CONTINUATION_OR_SAVED_ARCHIVE_UNAVAILABLE'),
        ]
        for raised, expected in observed:
            with self.subTest(expected=expected):
                context = api.SettlementContext()
                with (patch.object(api, '_pending_originals', return_value=([object()], 0)),
                      patch.object(context, 'ensure', side_effect=ContinuationError(raised)),
                      patch.object(api, '_recover_saved_originals'),
                      patch.object(api, '_recover_saved_results')):
                    report = api.settle_tick(repo='/synthetic', owner_private_pem=self.private,
                        private_root='/synthetic', clock=lambda: AT, context=context, days=[DAY],
                        source_commit='a'*40)
                self.assertEqual(report['state'], 'HOLD_OFFICIAL_SP_RESULT_GATE_OR_SOURCE_FAILED')
                self.assertEqual(report['safe_holds'], [{'stage': 'RESULT_SOURCE_LEASE', 'code': expected}])
                self.assertEqual(report['source_requests'], 0)
                self.assertTrue(report['no_provider_tick'])

    def test_unrecognized_original_admission_failure_does_not_expose_details(self):
        api = self.api()
        context = api.SettlementContext()
        with (patch.object(api, '_pending_originals', side_effect=KeyError('private-source-value')),
              patch.object(context, 'ensure') as open_provider,
              patch.object(api, '_recover_saved_originals'),
              patch.object(api, '_recover_saved_results')):
            report = api.settle_tick(repo='/synthetic', owner_private_pem=self.private,
                private_root='/synthetic', clock=lambda: AT, context=context, days=[DAY],
                source_commit='a'*40)
        self.assertEqual(report['safe_holds'], [{'stage': 'RESULT_ORIGINAL_ADMISSION',
                                                 'code': 'CONTINUATION_OR_SAVED_ARCHIVE_UNAVAILABLE'}])
        open_provider.assert_not_called()

    def test_capture_archive_timeout_reports_an_explicit_pre_source_hold(self):
        api = self.api()
        timeout = api.archive.GitCipherFetchTimeout('GIT_COMMAND_OR_REMOTE_UNAVAILABLE')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'private'
            report = root / 'safe' / 'summary.json'
            with (patch.object(api, '_runtime', return_value=('/synthetic', root, DAY, self.public, 'a'*40)),
                  patch.object(api.records, 'RecordStore', side_effect=timeout) as store,
                  patch.object(api, '_begin_lease') as open_provider,
                  patch('builtins.print')):
                code = api.main(['capture', '--repo', '/synthetic', '--private-root', str(root),
                                 '--owner-public-pem', '/public', '--report', str(report), '--day', DAY])
            saved = json.loads(report.read_bytes())
        self.assertEqual(code, 2)
        store.assert_called_once_with('/synthetic', DAY, retry_archive_timeout=True, blobless_fetch=True)
        open_provider.assert_not_called()
        self.assertEqual(saved['state'], 'HOLD_OFFICIAL_SP_CAPTURE_ARCHIVE_FETCH_TIMEOUT')
        self.assertEqual(saved['source_requests'], 0)
        self.assertEqual(saved['new_A_B_git_archived'], 0)

    def test_capture_never_claims_a_new_jst_day_for_an_older_snapshot(self):
        api = self.api()
        with patch('race_ai.keirin_official_source_continuation.begin') as begin:
            with self.assertRaisesRegex(ValueError, 'CAPTURE_ACTUAL_DAY_REQUIRED'):
                api._begin_lease('/synthetic', self.private, lambda: AT + timedelta(days=1),
                                 'a'*40, expected_day=DAY)
        begin.assert_not_called()

    def test_pending_current_day_rotates_and_newly_due_order_precedes_unit_retry(self):
        api=self.api();context=api.SettlementContext();context.client=object();context.tick=1
        store=FakeStore('/synthetic','2030-01-15')
        ids=['2030011598'+str(n).zfill(2) for n in range(1,5)]
        store.index['originals']={rid:dict(race_id=rid,cutoff_at='2030-01-15T12:00:00+09:00') for rid in ids}
        store.read=lambda meta,key:dict(race_id=meta['race_id'])
        clock=lambda:datetime.fromisoformat('2030-01-15T15:00:00+09:00')
        with patch.object(api.records,'RecordStore',return_value=store),\
                patch.object(api.records,'admit_original',side_effect=lambda store,payload,key,**kw:(payload,{})):
            first,_=api._pending_originals('/synthetic',self.private,clock,context,2,days=[store.day])
            context.tick+=1
            second,_=api._pending_originals('/synthetic',self.private,clock,context,2,days=[store.day])
        self.assertEqual([r['original']['race_id'] for r in first],ids[:2])
        self.assertEqual([r['original']['race_id'] for r in second],ids[2:])

    def test_pending_slot_filter_still_requires_a_saved_due_official_original(self):
        api = self.api()
        day = '2030-01-15'
        now = datetime.fromisoformat(day + 'T15:00:00+09:00')
        store = FakeStore('/synthetic', day)
        due, future, other = ('2030011598' + f'{n:02d}' for n in range(1, 4))
        store.index['originals'] = {rid: dict(race_id=rid, cutoff_at=day + time)
            for rid, time in ((due, 'T14:00:00+09:00'), (future, 'T16:00:00+09:00'), (other, 'T13:00:00+09:00'))}
        store.read = lambda meta, key: dict(race_id=meta['race_id'])
        slots = {api.model.digest(dict(day_jst=day, race_id=rid)) for rid in (due, future)}
        with (patch.object(api.records, 'RecordStore', return_value=store),
              patch.object(api.records, 'admit_original', side_effect=lambda _, payload, __, **kw: (payload, {}))):
            rows, held = api._pending_originals('/synthetic', self.private, lambda: now, api.SettlementContext(),
                                                8, days=[day], slot_hashes=slots)
        self.assertEqual((held, [row['original']['race_id'] for row in rows]), (0, [due]))

    def test_capture_settlement_uses_one_retained_day_only_when_today_is_idle(self):
        api = self.api()
        today, prior = '2030-01-17', '2030-01-15'
        completed = '2030-01-16'
        current = '203001179801'
        saved = '203001159801'
        settled = '203001169801'
        stores = {day: FakeStore('/synthetic', day) for day in (today, prior, completed)}
        for day, race_id in ((today, current), (prior, saved)):
            store = stores[day]
            store.index['originals'][race_id] = dict(race_id=race_id, cutoff_at=day + 'T12:00:00+09:00')
            store.read = lambda meta, _key: meta
        stores[completed].index['originals'][settled] = dict(
            race_id=settled, cutoff_at=completed + 'T12:00:00+09:00')
        stores[completed].index['results'][settled] = [dict(monetary_complete=True)]
        session = Mock(halted=False, capture_deadline=None)
        with (patch.object(api, '_runtime', return_value=('/synthetic', '/private', today, self.public, 'a'*40)),
              patch.object(api.records, 'discover_days_at',
                           return_value=['2030-01-18', today, completed, prior]) as discover,
              patch.object(api.archive, 'prefetch_pinned_blobs') as prefetch,
              patch.object(api.records, 'RecordStore', side_effect=lambda _, day, **__: stores[day]),
              patch.object(api.records, 'admit_original', side_effect=lambda _, payload, __, **___: (payload, {})),
              patch.object(api.SettlementContext, 'ensure', return_value=session),
              patch.object(api.extension, 'collect_day_inventory', return_value={'registry': None}) as inventory,
              patch.object(api, '_recover_saved_originals') as recover_originals,
              patch.object(api, '_recover_saved_results') as recover_results):
            options = dict(repo='/synthetic', private_root='/private', owner_public_pem='/public',
                           owner_private_pem=self.private, backlog_if_idle=True)
            api.run_settle(**options, clock=lambda: datetime.fromisoformat(today + 'T15:00:00+09:00'))
            discover.assert_not_called()
            self.assertIsNone(session.capture_deadline)
            report = api.run_settle(**options, clock=lambda: datetime.fromisoformat(today + 'T03:00:00+09:00'))
            discover.assert_called_once_with('/synthetic', 'a'*40)
            prefetch.assert_called_once()
            self.assertEqual(report['backlog_day_jst'], prior)
            self.assertEqual(session.capture_deadline,
                             datetime.fromisoformat(today + 'T03:07:00+09:00'))
            self.assertFalse(report['backlog_time_budget_exhausted'])
            self.assertFalse(report['source_lease_finish_failed'])
            recover_originals.assert_called_once()
            self.assertEqual([call.args[3] for call in recover_results.call_args_list], [[today], [today, prior]])
            api.run_settle(repo='/synthetic', private_root='/private', owner_public_pem='/public',
                           owner_private_pem=self.private, day=today,
                           clock=lambda: datetime.fromisoformat(today + 'T03:00:00+09:00'))
            self.assertEqual([call.kwargs['event_day'] for call in inventory.call_args_list],
                             [today, prior])

    def test_idle_backlog_reports_exhausted_budget_before_opening_a_source_lease(self):
        api = self.api()
        today, prior = '2030-01-17', '2030-01-15'
        now = datetime.fromisoformat(today + 'T03:00:00+09:00')
        store = FakeStore('/synthetic', today)
        prior_store = FakeStore('/synthetic', prior)

        def slow_selection(*_):
            nonlocal now
            now += timedelta(minutes=7)
            return prior

        with (patch.object(api, '_runtime', return_value=('/synthetic', '/private', today, self.public, 'a'*40)),
              patch.object(api.records, 'RecordStore', side_effect=lambda _, day, **__: (
                  store if day == today else prior_store)),
              patch.object(api, '_idle_backlog_day', side_effect=slow_selection),
              patch.object(api.SettlementContext, 'ensure') as open_provider):
            report = api.run_settle(repo='/synthetic', private_root='/private', owner_public_pem='/public',
                                    owner_private_pem=self.private, clock=lambda: now, backlog_if_idle=True)
        open_provider.assert_not_called()
        self.assertTrue(report['backlog_time_budget_exhausted'])
        self.assertEqual(report['source_requests'], 0)
        self.assertEqual(report['backlog_day_jst'], prior)
        self.assertIn('OFFICIAL_SP_RESULT_BACKLOG_TIME_BUDGET', {item['code'] for item in report['safe_holds']})

    def test_scoped_observer_holds_when_a_requested_hash_has_no_official_original(self):
        api = self.api()
        day, race_id = '2030-01-15', '203001159801'
        clock = lambda: datetime.fromisoformat(day + 'T15:00:00+09:00')
        store = FakeStore('/synthetic', day)
        store.index['originals'][race_id] = dict(race_id=race_id, cutoff_at=day + 'T12:00:00+09:00')
        store.read = Mock()
        context = api.SettlementContext()
        context.ensure = Mock()
        saved = api.model.digest(dict(day_jst=day, race_id=race_id))
        requested = {saved, 'b' * 64}
        with patch.object(api.records, 'RecordStore', return_value=store):
            report = api.settle_tick(repo='/synthetic', owner_private_pem=self.private, private_root='/private',
                                     clock=clock, context=context, days=[day], source_commit='a'*40,
                                     slot_hashes=requested)
        self.assertEqual(report['state'], 'HOLD_OFFICIAL_SP_OBSERVATION_SLOT_NOT_RETAINED')
        self.assertEqual(report['safe_holds'], [
            dict(stage='RESULT_ORIGINAL_ADMISSION', code='REQUESTED_OBSERVATION_SLOT_NOT_RETAINED')])
        self.assertEqual(report['source_requests'], 0)
        self.assertEqual(context.ensure.call_count, 0)
        self.assertEqual(store.read.call_count, 0)

    def test_scoped_finish_requires_verified_payouts_for_each_requested_slot(self):
        api = self.api()
        day = '2030-01-15'
        prior, fresh, other = (f'2030011598{number:02d}' for number in range(1, 4))
        clock = lambda: datetime.fromisoformat(day + 'T15:00:00+09:00')
        requested = {api.model.digest(dict(day_jst=day, race_id=rid)) for rid in (prior, fresh)}
        original = dict(race_id=fresh, day_jst=day)
        doc = {'races': []}

        cases = ((False, False, True), (True, False, True), (True, True, True), (True, False, False))
        for payout_verified, delivery_failed, fresh_readback in cases:
            with self.subTest(payout_verified=payout_verified, delivery_failed=delivery_failed,
                              fresh_readback=fresh_readback):
                store = FakeStore('/synthetic', day)
                store.index['originals'] = {
                    rid: dict(race_id=rid, cutoff_at=day + 'T12:00:00+09:00', evidence_sha256='a' * 64)
                    for rid in (prior, fresh, other)
                }
                previous = dict(monetary_complete=True, evidence_sha256='b' * 64)
                store.index['results'] = {prior: [previous]}
                store.read = Mock(return_value=original)
                store.last_append_commit = 'b' * 40 if fresh_readback else None

                def append(**kwargs):
                    self.assertEqual(kwargs['race_id'], fresh)
                    row = dict(evidence_sha256='c' * 64, monetary_complete=kwargs['monetary_complete'])
                    store.index['results'][fresh] = [row]
                    return row

                def replay_record(_, original_meta, result, private):
                    if original_meta['race_id'] == fresh and not fresh_readback:
                        raise ValueError('FIXTURE_ARCHIVED_CIPHERTEXT_MISSING')
                    return doc

                context = api.SettlementContext()
                context.ensure = Mock(return_value=Mock(halted=False))
                scored = dict(monetary_comparison_eligible=payout_verified, comparison=None)
                ack = {'published_races': 1}
                with (patch.dict('os.environ', {'GITHUB_RUN_ID': '123456789'}),
                      patch.object(api.records, 'RecordStore', return_value=store),
                      patch.object(store, 'append', side_effect=append),
                      patch.object(api.records, 'admit_original', return_value=(original, {})),
                      patch.object(api.extension, 'collect_day_inventory', return_value={'registry': {}}),
                      patch.object(api.sources, 'collect_final', return_value={}) as collect,
                      patch.object(api.records, 'archived_original', return_value=(b'base', None)),
                      patch.object(api.records, 'compare_result', return_value=scored),
                      patch.object(api.records, 'result_updates', return_value=doc),
                      patch.object(api.records, 'replay_saved_result', side_effect=replay_record) as replay,
                      patch.object(api, '_publish_result', return_value=ack,
                                   side_effect=[ValueError('FIXTURE_PUBLICATION_FAILED'), ack]
                                   if delivery_failed else None) as publish,
                      patch.object(api, '_join_updates', return_value=doc)):
                    report = api.settle_tick(repo='/synthetic', owner_private_pem=self.private,
                        private_root='/private', clock=clock, context=context, days=[day],
                        source_commit='a' * 40, slot_hashes=requested)
                    if delivery_failed:
                        retry = api.settle_tick(repo='/synthetic', owner_private_pem=self.private,
                            private_root='/private', clock=clock, context=context, days=[day],
                            source_commit='a' * 40, slot_hashes=requested)
                        self.assertTrue(retry['requested_slots_complete'])
                        self.assertEqual(retry['publication_acks'], 1)
                        self.assertTrue(retry['no_provider_tick'])
                collect.assert_called_once()
                context.ensure.assert_called_once()
                self.assertEqual(report.get('requested_slots_complete', False),
                                 payout_verified and not delivery_failed and fresh_readback)
                self.assertEqual(report['publication_acks'], int(not delivery_failed))
                self.assertEqual(publish.call_count, 2 if delivery_failed else 1)
                self.assertEqual(replay.call_count, 2 if delivery_failed or not fresh_readback else int(payout_verified))

    def test_scoped_final_result_hold_reports_only_known_parser_codes(self):
        api = self.api()
        day, race_id = '2030-01-15', '203001159801'
        clock = lambda: datetime.fromisoformat(day + 'T15:00:00+09:00')
        store = FakeStore('/synthetic', day)
        store.index['originals'][race_id] = dict(
            race_id=race_id, cutoff_at=day + 'T12:00:00+09:00', evidence_sha256='a'*64)
        original = dict(race_id=race_id, day_jst=day)
        store.read = Mock(return_value=original)
        slots = {api.model.digest(dict(day_jst=day, race_id=race_id))}
        generic = 'RESULT_STAGE_VALIDATION_OR_OPERATION_HELD'
        from tests import test_keirin_official_form_history as form_fixture

        reference = form_fixture.OfficialFormHistoryTests().final_reference()
        raw = form_fixture.final_result()
        parse_error = api.form.OfficialFormHistoryError
        with self.assertRaises(parse_error) as wrong_cutoff:
            api.form.parse_final_result(raw.replace(b'202611102027', b'202611102028'),
                expected_race_id='202611108101', observed_at=form_fixture.NOW, expected_reference=reference)
        with self.assertRaises(parse_error) as unfinished:
            api.form.parse_final_result(raw.replace(b'"tyakujyunDispFlg": true', b'"tyakujyunDispFlg": false'),
                expected_race_id='202611108101', observed_at=form_fixture.NOW, expected_reference=reference)
        with self.assertRaises(parse_error) as refund:
            api.form.parse_final_result(raw.replace(b'"flgKekkaRefund": false', b'"flgKekkaRefund": true'),
                expected_race_id='202611108101', observed_at=form_fixture.NOW, expected_reference=reference)
        cutoff_code = 'OFFICIAL_FORM_FINAL_RACE_OR_CUTOFF_MISMATCH'
        refund_code = 'OFFICIAL_FORM_REFUND_STATUS_UNVERIFIED'
        unknown_refund = parse_error(refund_code)
        unknown_refund.refund_detail = 'private-source-value'
        cases = (
            (slots, wrong_cutoff.exception, dict(code=cutoff_code)),
            (slots, unfinished.exception, dict(code='OFFICIAL_FORM_RESULT_NOT_FINAL_OR_UNAVAILABLE')),
            (slots, refund.exception, dict(code=refund_code, refund_detail='EXPLICIT_REFUND_FLAG')),
            (slots, unknown_refund, dict(code=refund_code)),
            (slots, parse_error('unexpected source response or token'), dict(code=generic)),
            (slots, ValueError(cutoff_code), dict(code=generic)),
            (None, wrong_cutoff.exception, dict(code=generic)),
            (None, refund.exception, dict(code=generic)),
            (slots, api.sources.SourceError('OFFICIAL_CONTINUATION_RESULT_NOT_PUBLISHED'),
             dict(code='OFFICIAL_RESULT_NOT_YET_PUBLISHED')),
        )
        for selection, error, expected in cases:
            with self.subTest(selection=bool(selection), error=type(error), expected=expected):
                context = api.SettlementContext()
                context.client = object()
                context.ensure = Mock(return_value=Mock(halted=False, provider_denied=False,
                    count=0, safe_diagnostics=[]))
                with (patch.object(api.records, 'RecordStore', return_value=store),
                      patch.object(api.records, 'admit_original', return_value=(original, {})),
                      patch.object(api.extension, 'collect_day_inventory', return_value={'registry': {}}),
                      patch.object(api.sources, 'collect_final', side_effect=error) as collect,
                      patch.object(api, '_publish_result') as publish):
                    report = api.settle_tick(repo='/synthetic', owner_private_pem=self.private,
                        private_root='/private', clock=clock, context=context, days=[day],
                        publish=False, source_commit='a'*40, slot_hashes=selection)
                collect.assert_called_once()
                publish.assert_not_called()
                self.assertEqual(report['settled_races'], 0)
                self.assertEqual(report['safe_holds'], [
                    dict(stage='OFFICIAL_FINAL_RESULT', race_id=race_id, **expected)])

    def test_late_live_readback_precedes_display_recovery_and_retries_failed_publication_without_notice(self):
        api=self.api();day='2030-01-15';rid='203001159801';older='203001159802'
        clock=lambda:datetime.fromisoformat('2030-01-17T15:00:00+09:00')
        store=FakeStore('/synthetic',day)
        for race in (rid,older):
            store.index['originals'][race]=dict(
                race_id=race,cutoff_at=day+'T12:00:00+09:00',evidence_sha256='a'*64)
        store.index['results'][older]=[dict(evidence_sha256='c'*64,monetary_complete=True)]
        payload=dict(race_id=rid);store.read=lambda receipt,key:payload
        original=dict(race_id=rid,day_jst=day)
        events=[];failed=False
        def append(**kwargs):
            events.append('encrypted_readback')
            store.last_append_commit = 'e' * 40
            store.head = 'f' * 40
            store.index['results'][rid]=[dict(evidence_sha256='b'*64,monetary_complete=True)]
            return store.index['results'][rid][-1]
        store.append=append
        context=api.SettlementContext();context.client=object()
        session=Mock(halted=False,provider_denied=False,count=0,safe_diagnostics=[])
        def ensure(**_):
            events.append('lease')
            return session
        context.ensure=Mock(side_effect=ensure)
        doc={'races':[]};scored=dict(official_result=dict(source_sha256='c'*64),monetary_comparison_eligible=True,comparison=None)
        def collect_final(**_):
            events.append('live_result')
            return {}
        def replay_result(_,meta,*__):
            events.append(('saved_result',meta['race_id']))
            return doc
        def publish(*args):
            nonlocal failed
            events.append('publish')
            if not failed:
                failed=True
                raise ValueError('PRIVATE_PUBLISH_FAILURE')
            return dict(published_races=1)
        notice = Mock(side_effect=lambda **_: events.append('result_notice'))
        with patch.dict('os.environ',{'GITHUB_RUN_ID':'123456789','GITHUB_SHA':'a'*40}),\
                patch.object(api.pipeline,'check_owner_private_key',return_value=self.public),\
                patch.object(api.records,'RecordStore',return_value=store),\
                patch.object(api.records,'admit_original',return_value=(original,{})),\
                patch.object(api.extension,'collect_day_inventory',return_value={'registry':{},'list_sources':[]}),\
                patch.object(api.sources,'collect_final',side_effect=collect_final) as collect,\
                patch.object(api.records,'archived_original',return_value=(b'base',None)),\
                patch.object(api.records,'compare_result',return_value=scored),\
                patch.object(api.records,'result_updates',return_value=doc),\
                patch.object(api.records,'replay_saved_result',side_effect=replay_result),\
                patch.object(api,'_recover_saved_originals',side_effect=lambda *_, **__:events.append('saved_originals')),\
                patch.object(api,'_join_updates',return_value=doc),\
                patch.object(api,'_publish_result',side_effect=publish):
            first=api.settle_tick(repo='/synthetic',owner_private_pem=self.private,private_root='/private',
                clock=clock,context=context,days=[day],on_result_ready=notice)
            self.assertEqual(events,['lease','live_result','encrypted_readback','result_notice','publish',
                                    'saved_originals',('saved_result',older),'publish'])
            events.clear()
            second=api.settle_tick(repo='/synthetic',owner_private_pem=self.private,private_root='/private',
                clock=clock,context=context,days=[day],on_result_ready=notice)
        self.assertEqual(events,['saved_originals',('saved_result',rid),'publish'])
        notice.assert_called_once_with(day=day, archive_commit='e' * 40, result_sha256='b' * 64)
        self.assertEqual(collect.call_count,1)
        self.assertEqual(context.ensure.call_count,1)
        self.assertEqual(first['settled_races'],1)
        self.assertEqual(first['published_races'],1)
        self.assertEqual(second['published_races'],1)
        self.assertTrue(second['no_provider_tick'])
        self.assertNotIn('PRIVATE_PUBLISH_FAILURE',str(first))

    def test_ordinary_tick_recovers_original_before_result_while_provider_is_stopped(self):
        from race_ai import keirin_nationwide_forecast_view as display
        api=self.api();day='2030-01-15';rid='203001159801'
        store=FakeStore('/synthetic',day)
        store.index.update(registry={'evidence_sha256':'a'*64},originals={rid:{'evidence_sha256':'b'*64}},
            results={rid:[dict(evidence_sha256='c'*64,monetary_complete=True)]})
        admitted={'records':[dict(race_id=rid,condition_state='NO_CONDITIONED_ORIGINAL')],
            'states':[dict(race_id=rid,state='A_B_AUTHENTICATED_PRE_CUTOFF',condition_state='NO_CONDITIONED_ORIGINAL')]}
        context=api.SettlementContext();events=[];doc={'races':[]}
        def original(*args):
            events.append('original')
            return dict(state='KEIRIN_NOTE_ENCRYPTED_GIT_READBACK_VERIFIED',provider_requests=0,
                published_originals=1,published_day_status=1)
        def result(*args):events.append('result');return dict(published_races=1)
        with patch.dict('os.environ',{'GITHUB_SHA':'a'*40,'RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED':'false'}),\
                patch.object(api.pipeline,'check_owner_private_key',return_value=self.public),\
                patch.object(api.records,'RecordStore',return_value=store),\
                patch.object(api.records,'load_admitted_day',return_value=admitted) as load,\
                patch.object(display,'publish_day',side_effect=original) as publish,\
                patch.object(api.records,'replay_saved_result',return_value=doc),\
                patch.object(api,'_publish_result',side_effect=result),\
                patch.object(api,'_pending_originals',return_value=([{}],0)),\
                patch.object(api,'_begin_lease',side_effect=ValueError('PERSISTENT_SOURCE_STOP')) as gate,\
                patch.object(api.sources,'OfficialSourceSession') as transport,\
                patch.object(api,'_join_updates',return_value=doc):
            first=api.settle_tick(repo='/synthetic',owner_private_pem=self.private,private_root='/private',
                clock=lambda:datetime.fromisoformat(day+'T15:00:00+09:00'),context=context,days=[day])
            api.settle_tick(repo='/synthetic',owner_private_pem=self.private,private_root='/private',
                clock=lambda:datetime.fromisoformat(day+'T15:01:00+09:00'),context=context,days=[day])
        self.assertEqual(events,['original','result'])
        self.assertEqual(first['published_originals'],1);self.assertEqual(first['published_races'],1)
        self.assertEqual(first['source_requests'],0);self.assertTrue(first['no_provider_tick'])
        self.assertEqual(load.call_count,1);self.assertEqual(publish.call_count,1)
        self.assertEqual(load.call_args.kwargs['index_commit'], store.head)
        self.assertEqual(gate.call_count,2);transport.assert_not_called()

    def test_window_end_retains_current_readback_and_defers_remaining_work(self):
        api = self.api()
        day = '2030-01-15'
        first, second = '203001159801', '203001159802'
        prior_day, older = '2030-01-14', '203001149801'
        clock = lambda: datetime.fromisoformat(day + 'T15:00:00+09:00')
        store = FakeStore('/synthetic', day)
        store.index['originals'] = {rid: dict(race_id=rid, day_jst=day,
            cutoff_at=day + 'T12:00:00+09:00', evidence_sha256='a'*64) for rid in (first, second)}
        store.read = lambda meta, _: meta
        older_store = FakeStore('/synthetic', prior_day)
        older_store.index['originals'][older] = dict(race_id=older, day_jst=prior_day,
            cutoff_at=prior_day + 'T12:00:00+09:00', evidence_sha256='a'*64)
        older_store.read = store.read
        context = api.SettlementContext()
        context.client = object()
        session = Mock(halted=False, provider_denied=False, count=0, safe_diagnostics=[])
        context.ensure = Mock(return_value=session)
        events = []
        window_open = True

        def collect(**kwargs):
            nonlocal window_open
            events.append(('live', kwargs['original']['race_id']))
            window_open = False
            return {}

        def append(**kwargs):
            events.append(('encrypted_readback', kwargs['race_id']))
            meta = dict(evidence_sha256='b'*64, monetary_complete=True)
            store.index['results'][kwargs['race_id']] = [meta]
            return meta

        def publish(*_):
            events.append(('publish', None))
            return dict(published_races=1)

        store.append = append
        scored = dict(official_result={}, monetary_comparison_eligible=True, comparison=None)
        with (patch.dict('os.environ', {'GITHUB_RUN_ID': '123456789', 'GITHUB_SHA': 'a'*40}),
              patch.object(api.records, 'RecordStore', side_effect=lambda _, day, **kw:
                           {store.day: store, older_store.day: older_store}[day]),
              patch.object(api.records, 'admit_original', side_effect=lambda _, meta, *a, **k: (meta, {})),
              patch.object(api.extension, 'collect_day_inventory', return_value={'registry': {}}),
              patch.object(api.sources, 'collect_final', side_effect=collect),
              patch.object(api.records, 'archived_original', return_value=(b'base', None)),
              patch.object(api.records, 'compare_result', return_value=scored),
              patch.object(api.records, 'result_updates', return_value={'races': []}),
              patch.object(api, '_join_updates', return_value={'races': []}),
              patch.object(api, '_recover_saved_originals') as recover_originals,
              patch.object(api, '_recover_saved_results') as recover_results,
              patch.object(api, '_publish_result', side_effect=publish)):
            out = api.settle_tick(repo='/synthetic', owner_private_pem=self.private, private_root='/private',
                clock=clock, context=context, days=[day, prior_day], within_window=lambda: window_open)
        self.assertEqual(events, [('live', first), ('encrypted_readback', first), ('publish', None)])
        self.assertEqual((out['settled_races'], out['publication_acks']), (1, 1))
        recover_originals.assert_not_called()
        recover_results.assert_not_called()

    def test_saved_result_replay_can_defer_publication_without_losing_its_retry(self):
        api = self.api()
        day, rid = '2030-01-14', '203001149801'
        store = FakeStore('/synthetic', day)
        store.index['originals'][rid] = dict(evidence_sha256='a'*64)
        store.index['results'][rid] = [dict(evidence_sha256='b'*64)]
        context = api.SettlementContext()
        documents = []
        report = dict(published_races=0, publication_acks=0, origin_held=0)
        doc = dict(races=[])
        with (patch.object(api.records, 'RecordStore', return_value=store),
              patch.object(api.records, 'replay_saved_result', return_value=doc) as replay,
              patch.object(api, '_publish_result', return_value=dict(published_races=1)) as publish):
            api._recover_saved_results('/synthetic', self.private, context, [day], 'a'*40,
                True, documents, report, within_window=lambda: replay.call_count == 0)
            self.assertEqual(documents, [doc])
            self.assertEqual(report['publication_acks'], 0)
            self.assertEqual(context.published_revisions, set())
            publish.assert_not_called()
            api._recover_saved_results('/synthetic', self.private, context, [day], 'a'*40,
                True, [], report, within_window=lambda: True)
        self.assertEqual((replay.call_count, publish.call_count, report['publication_acks']), (2, 1, 1))

    def test_original_recovery_retries_failed_or_pending_admission_before_caching(self):
        from race_ai import keirin_nationwide_forecast_view as display
        api=self.api();context=api.SettlementContext();store=FakeStore('/synthetic','2030-01-15')
        rid='203001159801';store.index.update(registry={'evidence_sha256':'a'*64},originals={rid:{'evidence_sha256':'b'*64}})
        pending={'records':[],'states':[dict(race_id=rid,state='ORIGIN_PROOF_PENDING',condition_state='NO_CONDITIONED_ORIGINAL')]}
        ready={'records':[dict(race_id=rid,condition_state='NO_CONDITIONED_ORIGINAL')],
            'states':[dict(race_id=rid,state='A_B_AUTHENTICATED_PRE_CUTOFF',condition_state='NO_CONDITIONED_ORIGINAL')]}
        ack=dict(state='KEIRIN_NOTE_ENCRYPTED_GIT_READBACK_VERIFIED',provider_requests=0,
            published_originals=0,published_day_status=1)
        with patch.object(api.records,'RecordStore',return_value=store),\
                patch.object(api.records,'load_admitted_day',side_effect=[pending,ready,ready]) as load,\
                patch.object(display,'publish_day',side_effect=[ack,ValueError('PRIVATE_PUBLISH_ERROR'),ack]) as publish:
            for number in range(1,5):
                context.tick=number;context.stores={}
                report=dict(published_originals=0,original_publication_acks=0,published_day_status=0,origin_held=0)
                api._recover_saved_originals('/synthetic',self.private,context,[store.day],'a'*40,True,report)
        self.assertEqual(load.call_count,3);self.assertEqual(publish.call_count,3)
        self.assertNotIn('PRIVATE_PUBLISH_ERROR',str(context.safe_holds))

    def test_tick_refreshes_real_mutable_origin_metadata_but_preserves_artifacts_and_denial(self):
        from race_ai.keirin_github_evidence_client import GitHubEvidenceClient,API
        from tests.test_keirin_github_origin_evidence import evidence_fixture
        from tests.test_keirin_github_evidence_client import Response
        from urllib.error import HTTPError
        producer,reader=evidence_fixture();ready=False;calls=[];denied=False
        payloads={API+'/actions/runs/123456':producer['run'],
            API+'/actions/runs/123456/jobs?per_page=100&filter=all':dict(total_count=2,jobs=[producer['job'],reader['job']])}
        archives={p['artifact']['archive_download_url']:p['archive_bytes'] for p in (producer,reader)}
        def request(req,**kwargs):
            calls.append(req.full_url)
            if denied:raise HTTPError(req.full_url,403,'PRIVATE_DENIAL_TOKEN',{},None)
            if req.full_url in archives:return Response(archives[req.full_url],url=req.full_url)
            if req.full_url.endswith('/artifacts?per_page=100'):
                body=dict(total_count=2 if ready else 1,artifacts=[producer['artifact'],reader['artifact']] if ready else [producer['artifact']])
            else:body=payloads[req.full_url]
            return Response(json.dumps(body).encode(),url=req.full_url)
        context=self.api().SettlementContext();context.client=GitHubEvidenceClient(token='',open_request=request)
        context.packet_cache['completed']=object();saved_packet=context.packet_cache['completed']
        immutable='/actions/artifacts/'+str(producer['artifact']['id'])+'/zip'
        context.client._read(immutable,archive=True)
        with self.assertRaises(ValueError):context.client.read_run_bundle('123456')
        ready=True
        self.api()._refresh_origin_metadata(context)
        bundle=context.client.read_run_bundle('123456')
        self.assertEqual(bundle['readback']['artifact']['id'],reader['artifact']['id'])
        self.assertEqual(calls.count(API+immutable),1)
        self.assertIs(context.packet_cache['completed'],saved_packet)
        denied=True;self.api()._refresh_origin_metadata(context)
        with self.assertRaisesRegex(ValueError,'HTTP_403'):context.client.read_run_bundle('123456')
        count=len(calls);self.api()._refresh_origin_metadata(context)
        with self.assertRaisesRegex(ValueError,'HTTP_403'):context.client.read_run_bundle('123456')
        self.assertEqual(len(calls),count)


if __name__=='__main__':unittest.main()
