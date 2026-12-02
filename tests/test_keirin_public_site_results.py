from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from race_ai import keirin_secondary_result_consensus as consensus
from scripts import keirin_capture_public_two_sources as capture
from scripts import keirin_public_site_results as publisher

DATE = '2026-11-23'
NOW = datetime(2026, 11, 23, 1, 40, tzinfo=timezone.utc)
IDS = ['202611236201', '202611236202', '202611236203']


def race(index, cutoff='2026-11-23T09:00:00+09:00'):
    return {'date':DATE,'race_id':IDS[index],'venue':'広島','race_no':index+1,
            'source_url':f'https://keirin.kdreams.jp/hiroshima/racedetail/622026112202000{index+1}/',
            'published_cutoff_at':cutoff,'observed_riders':[{'number':n} for n in range(1,8)]}


def roster(races):
    return {'schema':'KEIRIN_PUBLIC_RESULT_ROSTER_V1','date':DATE,'generated_at':'2026-11-23T00:29:47Z',
            'forecast_asset_sha256':'a'*64,'races':races}


def snapshot(entries):
    return {'schema':'KEIRIN_PUBLISHED_RESULTS_V1','date':DATE,'checked_at':'2026-11-23T01:04:00Z','races':entries}


class PublicResultDiagnosticsTests(unittest.TestCase):
    def test_rollup_distinguishes_payout_disagreement_from_provider_checks(self):
        rows = [
            {'race_id': IDS[0], 'attempted': True},
            {'race_id': IDS[0], 'provider': 'Kdreams', 'finishers': {'name': 'private-body'}},
            {'race_id': IDS[0], 'code': 'PAYOUT_SOURCES_DISAGREE'},
            {'race_id': IDS[1], 'attempted': True},
            {'race_id': IDS[1], 'code': 'RACE_TITLE_NOT_CONFIRMED'},
            {'race_id': IDS[2], 'attempted': True},
            {'race_id': IDS[2], 'code': 'PRIVATE_EXCEPTION_TEXT_9678'},
        ]
        self.assertEqual(publisher.result_check_counts(rows), {
            'checked_races': 3,
            'check_failures': {'PAYOUT_SOURCES_DISAGREE': 1, 'RACE_TITLE_NOT_CONFIRMED': 1,
                               'OTHER_RESULT_CHECK': 1},
        })


class PublicDailyRosterTests(unittest.TestCase):
    def forecasts(self, *, published='2026-11-23T00:33:00+00:00', cutoff='2026-11-23T09:00:00+09:00'):
        return json.dumps(dict(schema='RACE_AI_KEIRIN_PUBLIC_FORECASTS_V1', day=DATE,
            published_at=published, races=[dict(race_id=rid, status='pending', cutoff_at=cutoff,
                saved_at=None, a=[], b=[]) for rid in IDS[:2]])).encode()

    def source(self, number):
        row = race(number)
        return dict(race_id=row['race_id'], source_url=row['source_url'],
                    cutoff_at=row['published_cutoff_at'], riders=row['observed_riders'])

    def test_registers_the_daily_forecast_universe_from_confirmed_cards(self):
        with patch.object(publisher, 'discover_missing_links') as fallback:
            manifest = publisher.build_public_roster(self.forecasts(), [self.source(0), self.source(1)], [])
        fallback.assert_not_called()
        self.assertEqual(manifest['races'], [race(0), race(1)])
        self.assertEqual(manifest['generated_at'], '2026-11-23T00:33:00+00:00')

    def test_fallback_uses_an_official_starter_list_and_an_observed_provider_link(self):
        official = [dict(race_id=IDS[1], riders=race(1)['observed_riders'])]
        with patch.object(publisher, 'discover_missing_links', return_value={IDS[1]:race(1)['source_url']}) as fallback:
            manifest = publisher.build_public_roster(self.forecasts(), [self.source(0)], official)
        fallback.assert_called_once()
        self.assertEqual(fallback.call_args.args[:2], (DATE, {IDS[1]}))
        self.assertEqual(manifest['races'], [race(0), race(1)])

    def test_archived_link_for_verified_official_starters_avoids_a_fresh_lookup(self):
        official = [dict(race_id=IDS[1], riders=race(1)['observed_riders'])]
        with patch.object(publisher, 'discover_missing_links') as fallback:
            manifest = publisher.build_public_roster(self.forecasts(), [self.source(0)], official,
                                                     archived_links={IDS[1]:race(1)['source_url']})
        fallback.assert_not_called()
        self.assertEqual(manifest['races'], [race(0), race(1)])

    def test_incomplete_starters_cannot_create_a_roster_or_trigger_provider_lookup(self):
        with patch.object(publisher, 'discover_missing_links') as fallback:
            with self.assertRaisesRegex(ValueError, 'PUBLIC_ROSTER_INPUT_INCOMPLETE'):
                publisher.build_public_roster(self.forecasts(), [self.source(0)], [])
        fallback.assert_not_called()

    def test_partial_roster_keeps_ready_races_and_retries_missing_inputs(self):
        official = [dict(race_id=IDS[1], riders=race(1)['observed_riders'])]
        with patch.object(publisher, 'discover_missing_links', return_value={}):
            partial = publisher.build_public_roster(self.forecasts(), [self.source(0)], official, allow_partial=True)
        self.assertEqual(partial['races'], [race(0)])
        restored = publisher.build_public_roster(self.forecasts(cutoff=None), [], official, previous=partial,
            display_cutoffs={IDS[1]:race(1)['published_cutoff_at']},
            archived_links={IDS[1]:race(1)['source_url']}, allow_partial=True)
        self.assertEqual(restored['races'], [race(0), race(1)])
        self.assertEqual(restored['generated_at'], partial['generated_at'])

    def test_refresh_writes_a_partial_roster_until_all_registered_races_are_ready(self):
        starters = dict(schema='RACE_AI_KEIRIN_PUBLIC_STARTERS_V1', day=DATE, published_at=NOW.isoformat(),
            races=[dict(race_id=rid, source_at='2026-11-23T00:10:00Z', riders=[
                dict(number=n, registration=f'{n:06}', name=f'選手 {n}') for n in range(1,8)]) for rid in IDS[:2]])
        store = Mock()
        store.head.return_value = 'a'*40

        def read(_, path):
            if path == f'forecasts/{DATE}.json':
                return self.forecasts()
            if path == f'starters/{DATE}.json':
                return json.dumps(starters)
            return None

        store.read_previous.side_effect = read
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as log, \
                patch.object(publisher, 'discover_missing_links', side_effect=[
                    {IDS[0]:race(0)['source_url']}, {IDS[1]:race(1)['source_url']}]):
            state = Path(folder)
            file = state / 'rosters' / f'{DATE}.json'
            self.assertFalse(publisher.refresh_public_rosters(state, store, None, now=NOW))
            self.assertEqual(json.loads(file.read_text())['races'], [race(0)])
            self.assertTrue(publisher.refresh_public_rosters(state, store, None, now=NOW))
            self.assertEqual(json.loads(file.read_text())['races'], [race(0), race(1)])
        events = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual([(event['roster_state'], event['race_count'], event['missing_count']) for event in events],
                         [('partial', 1, 1), ('registered', 2, 0)])

    def test_refresh_fills_missing_result_roster_from_one_scoped_reference_meeting_read(self):
        from research.chatgpt_dt_r1 import public_shortlists as dt

        url = 'https://keirin.kdreams.jp/hiroshima/racecard/62202611220200/'
        riders = [dict(number=n, registration=f'{n:06}', name=f'選手{n}',
                       region='広島', style='追', cohort=100) for n in range(1, 8)]
        reference = dict(schema='RACE_AI_KEIRIN_PUBLIC_REFERENCE_STARTERS_V1', day=DATE,
                         published_at=NOW.isoformat(), races=[dict(race_id=rid, source_url=url,
                         source_at=NOW.isoformat(), source_sha256='a'*64, riders=riders) for rid in IDS[:2]])
        meeting = '<ul class="racecard_list">' + ''.join(
            f'<li><p class="race"><a href="{race(i)["source_url"]}">詳細</a></p>'
            '<div class="header"><dl><dt>締切</dt><dd>09:00</dd></dl></div></li>' for i in range(2)) + '</ul>'
        store = Mock()
        store.head.return_value = 'a'*40
        partial_dt = dt.project_day(DATE, model_sha256=dt.MODEL_SHA, input_commit='b'*40,
            published_at='2026-11-23T10:03:00+09:00', races=[
                dict(race_id=IDS[0], cutoff_at='2026-11-23T09:00:00+09:00',
                     selected_at='2026-11-23T08:30:00+09:00', source_at='2026-11-23T08:00:00+09:00',
                     starter_cars=list(range(1,8)), tickets=[[1,2,3]], reason='COVERAGE_REACHED')])
        store.read_previous.side_effect = lambda _, path: {
            f'forecasts/{DATE}.json': self.forecasts(cutoff=None),
            f'reference-starters/{DATE}.json': json.dumps(reference),
            f'dt-r1/{DATE}.json': json.dumps(partial_dt),
        }.get(path)
        fetch = Mock(return_value=meeting.encode())
        with (TemporaryDirectory() as folder, redirect_stdout(io.StringIO()),
              patch('race_ai.keirin_public_meeting_roster.parse_meeting', return_value=reference['races'])):
            state = Path(folder)
            self.assertTrue(publisher.refresh_public_rosters(state, store, fetch, now=NOW))
            self.assertEqual(json.loads((state / 'rosters' / f'{DATE}.json').read_text())['races'], [race(0), race(1)])
            self.assertTrue(publisher.refresh_public_rosters(state, store, fetch, now=NOW))
        fetch.assert_called_once_with(url)

    def test_daily_racecards_fill_missing_result_roster_even_after_cutoff(self):
        from race_ai.keirin_public_live_odds import SCHEMA as ODDS_SCHEMA
        from scripts.keirin_publish_racecard_forecasts import ARMS, MODELS, SCHEMA

        card = dict(race_id=IDS[1], cutoff_at=race(1)['published_cutoff_at'],
                    observed_at='2026-11-23T00:34:00Z', generated_at='2026-11-23T00:36:00Z',
                    starter_cars=list(range(1, 8)),
                    models={arm: dict(trifecta=[[1, 2, 3]], exacta=[[1, 2]]) for arm in ARMS})
        packet = dict(schema=SCHEMA, day=DATE, published_at='2026-11-23T00:37:00Z',
                      races=[card], model_sha256=MODELS)
        odds = None
        store = Mock()
        store.head.return_value = 'a' * 40
        store.read_previous.side_effect = lambda _, path: {
            f'forecasts/{DATE}.json': self.forecasts(cutoff=None),
            f'racecard-forecasts/{DATE}.json': json.dumps(packet),
            f'live-odds/{DATE}.json': json.dumps(odds) if odds else None,
        }.get(path)
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()), \
                patch.object(publisher, 'discover_missing_links',
                             return_value={IDS[1]: race(1)['source_url']}) as discover:
            state = Path(folder)
            target = state / 'rosters' / f'{DATE}.json'
            target.parent.mkdir()
            target.write_text(json.dumps(roster([race(0)])))
            for held in (dict(packet, published_at=(NOW + timedelta(minutes=1)).isoformat()),
                         dict(packet, races=[dict(card, race_id=IDS[2])])):
                packet_before_hold = packet.copy()
                packet.update(held)
                self.assertFalse(publisher.refresh_public_rosters(state, store, None, now=NOW))
                self.assertEqual(json.loads(target.read_bytes())['races'], [race(0)])
                packet.update(packet_before_hold)
            discover.assert_not_called()
            self.assertTrue(publisher.refresh_public_rosters(state, store, None, now=NOW))
            self.assertEqual(json.loads(target.read_bytes())['races'], [race(0), race(1)])
            discover.assert_called_once_with(DATE, {IDS[1]}, None)

            target.write_text(json.dumps(roster([race(0)])))
            discover.reset_mock()
            odds = dict(schema=ODDS_SCHEMA, day=DATE, published_at=packet['published_at'],
                        races=[dict(race_id=IDS[1], cutoff_at=card['cutoff_at'], starter_cars=card['starter_cars'],
                                    markets={'3t': dict(source_url=race(1)['source_url'], source_at=None,
                                                         observed_at=card['observed_at'], state='unconfirmed',
                                                         checked_tickets=[], quotes={})})])
            self.assertTrue(publisher.refresh_public_rosters(state, store, None, now=NOW))
            self.assertEqual(json.loads(target.read_bytes())['races'], [race(0), race(1)])
            discover.assert_not_called()

    def test_dt_r1_pre_race_cards_fill_roster_gaps_with_the_same_result_link_checks(self):
        from research.chatgpt_dt_r1 import public_shortlists as dt
        rows = [dict(race_id=rid, cutoff_at='2026-11-23T09:00:00+09:00',
                     selected_at='2026-11-23T10:00:00+09:00', source_at='2026-11-23T08:00:00+09:00',
                     starter_cars=list(range(1,8)), tickets=[[1,2,3]], reason='COVERAGE_REACHED')
                for rid in IDS[:2]]
        supplemental = dt.project_day(DATE, model_sha256=dt.MODEL_SHA, input_commit='b'*40,
                                      published_at='2026-11-23T10:03:00+09:00', races=rows)
        with patch.object(publisher, 'discover_missing_links', return_value={IDS[1]:race(1)['source_url']}) as lookup:
            result = publisher.build_public_roster(self.forecasts(cutoff=None), [self.source(0)], [],
                                                   dt_shortlists=supplemental)
        self.assertEqual(result['races'], [race(0),race(1)])
        self.assertEqual(lookup.call_args.args[:2], (DATE,{IDS[1]}))
        official_starters = [{'number': n} for n in range(1,7)]
        official = [dict(race_id=IDS[1], riders=official_starters)]
        with patch.object(publisher, 'discover_missing_links', return_value={IDS[1]:race(1)['source_url']}):
            later = '2026-11-23T09:02:00+09:00'
            result = publisher.build_public_roster(self.forecasts(cutoff=None), [self.source(0)], official,
                                                   display_cutoffs={IDS[1]:later}, dt_shortlists=supplemental)
            self.assertEqual(result['races'][1], dict(race(1, later), observed_riders=official_starters))
            result = publisher.build_public_roster(self.forecasts(cutoff=None), [self.source(0)], official,
                                                   dt_shortlists=supplemental)
            self.assertEqual(result['races'][1], dict(race(1), observed_riders=official_starters))
        with self.assertRaisesRegex(ValueError,'PUBLIC_ROSTER_INPUT_INCOMPLETE'):
            publisher.build_public_roster(self.forecasts(cutoff='2026-11-23T08:00:00+09:00'),
                                         [self.source(0)], [], dt_shortlists=supplemental)
        earlier = '2026-11-23T08:00:00+09:00'
        result = publisher.build_public_roster(self.forecasts(cutoff=earlier), [self.source(0)], [],
                                               dt_shortlists=supplemental, allow_partial=True)
        self.assertEqual(result['races'], [race(0, earlier)])
        with self.assertRaisesRegex(ValueError, 'PUBLIC_ROSTER_DT_R1_PARTITION'):
            publisher.build_public_roster(self.forecasts(cutoff=earlier), [self.source(0)], [], allow_partial=True,
                                          dt_shortlists=dict(supplemental, races=supplemental['races'][:1]))

    def test_representation_refresh_leaves_the_time_bound_to_existing_results(self):
        previous = roster([race(0), race(1)])
        later = '2026-11-23T09:02:00+09:00'
        updated = publisher.build_public_roster(self.forecasts(cutoff=later), [], [], previous=previous)
        self.assertEqual(updated['generated_at'], previous['generated_at'])
        self.assertEqual(updated['races'], [race(0, later), race(1, later)])
        self.assertEqual(publisher.build_public_roster(self.forecasts(cutoff=later), [], [], previous=updated), updated)

    def test_cutoff_revision_cannot_invalidate_the_earlier_of_two_result_receipts(self):
        matched = {'race_id':IDS[0], 'state':'matched', 'comparison':{
            'observed_at':'2026-11-23T00:12:00Z',
            'sources':[{'checked_at':'2026-11-23T00:10:00Z'}, {'checked_at':'2026-11-23T00:12:00Z'}]}}
        with self.assertRaisesRegex(ValueError, 'PUBLIC_ROSTER_SETTLED_CLOCK_CONFLICT'):
            publisher.build_public_roster(self.forecasts(cutoff='2026-11-23T09:11:00+09:00'), [], [],
                                         previous=roster([race(0), race(1)]), results=snapshot([matched]))

    def test_legacy_roster_uses_the_display_clock_and_retains_prior_clocks_for_unlisted_rows(self):
        original = roster([race(0, '2026-11-23T09:02:00+09:00'), race(1, '2026-11-23T09:04:00+09:00')])
        updated = publisher.build_public_roster(self.forecasts(cutoff=None), [self.source(0), self.source(1)], [],
                                               display_cutoffs={IDS[0]:race(0)['published_cutoff_at']}, previous=original)
        self.assertEqual(updated['generated_at'], original['generated_at'])
        self.assertEqual(updated['races'], [race(0), original['races'][1]])

    def test_published_reference_clock_precedes_research_and_unregistered_layers_are_held(self):
        raw = self.forecasts(cutoff=None)
        head = 'a'*40
        packet = dict(day=DATE, published_at='2026-11-23T00:33:00+00:00')
        picks = dict(a=[[1, 2, 3]], b=[[2, 1, 3]])
        ref = dict(packet, schema='RACE_AI_KEIRIN_PUBLIC_REFERENCE_FORECASTS_V1', races=[dict(
            race_id=IDS[0], cutoff_at='2026-11-23T09:35:00+09:00', saved_at='2026-11-23T00:29:00+00:00', **picks)])
        research = dict(packet, schema='RACE_AI_KEIRIN_PUBLIC_RESULT_UNREAD_AB_V1', races=[dict(
            race_id=rid, cutoff_at='2026-11-23T09:37:00+09:00', generated_at='2026-11-23T00:29:00+00:00',
            starter_cars=list(range(1, 8)), **picks) for rid in IDS[:2]])
        store = Mock()
        store.read_previous.side_effect = [json.dumps(ref), json.dumps(research), None]
        self.assertEqual(publisher.published_display_cutoffs(store, head, json.loads(raw)),
                         {IDS[0]:'2026-11-23T09:35:00+09:00', IDS[1]:'2026-11-23T09:37:00+09:00'})
        research['races'][1]['race_id'] = IDS[2]
        store.read_previous.side_effect = [json.dumps(ref), json.dumps(research), None]
        self.assertEqual(publisher.published_display_cutoffs(store, head, json.loads(raw)),
                         {IDS[0]:'2026-11-23T09:35:00+09:00'})

    def test_roster_lookup_denial_stops_both_paths_on_following_runs(self):
        rejection = capture.SourceCaptureError('PROVIDER_DENIED_OR_RATE_LIMITED_STOP', http_status=403)
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()), \
             patch('sys.argv', ['publisher', '--state-directory', folder, '--refresh-rosters']), \
             patch('race_ai.keirin_public_forecasts.PublicForecastGit'), \
             patch.object(publisher, 'refresh_public_rosters', side_effect=rejection) as refresh, \
             patch.object(publisher, 'collect') as collect:
            self.assertEqual(publisher.main(), 75)
            self.assertEqual(publisher.main(), 0)
            with patch('sys.argv', ['publisher', '--state-directory', folder, '--refresh-rosters',
                                    '--fail-if-provider-paused']):
                self.assertEqual(publisher.main(), 75)
            self.assertEqual(json.loads((Path(folder) / 'results/provider-pause.json').read_text()),
                             dict(status=403, retry_at=None))
        refresh.assert_called_once()
        collect.assert_not_called()


class PublicThirdPlaceDeadHeatTests(unittest.TestCase):
    def result_page(self, provider, *, second_payout="1,050円", finish=None, title=None, notice=""):
        finish = finish or [(7, 1), (3, 2), (1, 3), (5, 3), (2, 5), (6, 6), (4, 7)]
        title = title or "広島競輪 2026年11月23日 1R レース詳細"
        if provider == "Kdreams":
            rewards = f'''<table class="refund_table">
                <tr><th>2枠連</th><th>2車連</th><th>3連勝</th><th>ワイド</th></tr>
                <tr><td>単</td><td></td><td>単</td><td>7-3 560円(1)</td><td>単</td>
                    <td><div>7-3-1<br>1,610円(9)</div><div>7-3-5<br>{second_payout}(3)</div>{notice}</td></tr>
                </table>'''
            rows = "".join(f"<tr><td></td><td>{place}</td><td>{car}</td><td>選手 {car}</td></tr>"
                           for car, place in finish)
            return (f"<title>{title}</title><div>払戻・結果</div>{rewards}"
                    '<table class="result_table"><tr><th>予想</th><th>着順</th><th>車番</th>'
                    f"<th>選手名</th></tr>{rows}</table>").encode()

        rewards = f'''<table class="Payout_Detail_Table">
            <tr><th>2車単</th><td class="Result">7&gt;3</td><td class="Payout">560円</td></tr>
            <tr><th rowspan="2">3連単</th><td class="Result">7&gt;3&gt;5</td><td class="Payout">{second_payout}</td></tr>
            <tr><td class="Result">7&gt;3&gt;1</td><td class="Payout">1,610円</td></tr>{notice}</table>'''
        rows = "".join(
            f'<tr><td>{place}着</td><td>1</td><td>{car}</td><td>'
            f'<a href="/db/profile/?id={14000 + car}"><dl><dt class="PlayerName">選手{car}</dt></dl></a></td></tr>'
            for car, place in finish)
        return (f"<title>{title}</title><div>払戻・結果</div>{rewards}"
                '<table id="All_Result_Table"><tr><th>着</th><th>枠番</th><th>車番</th>'
                f"<th>選手名</th></tr>{rows}</table>").encode()

    def publish(self, state, pages, *, observed=NOW):
        with (patch('sys.argv', ['publisher', '--state-directory', str(state)]),
              patch.object(publisher, 'datetime', wraps=datetime) as clock,
              patch.object(capture, 'fetch_once', side_effect=pages) as fetch,
              redirect_stdout(io.StringIO())):
            clock.now.return_value = observed
            status = publisher.main()
        return status, [call.args[0] for call in fetch.call_args_list]

    def initialize(self, root, racers=None):
        (root / "rosters").mkdir()
        (root / "results").mkdir()
        (root / "rosters" / f"{DATE}.json").write_text(json.dumps(roster(racers or [race(0)])))
        held = {"race_id": IDS[0], "state": "held", "reason": "source_disagreement"}
        (root / "results" / f"{DATE}.json").write_text(json.dumps(snapshot([held])))
        return root / "results" / "dead-heats" / f"{DATE}.json"

    def test_dual_finish_and_payments_publish_once_from_existing_held_row(self):
        kd, net = (self.result_page(provider) for provider in ("Kdreams", "netkeirin"))
        with TemporaryDirectory() as folder:
            root = Path(folder)
            missing = "2026-11-23T12:00:00+09:00"
            path = self.initialize(root, [race(0), race(1, missing), race(2, missing)])
            result_path = root / "results" / f"{DATE}.json"
            matched = {"race_id": IDS[2], "state": "matched", "comparison": {"race_id": IDS[2]}}
            previous = json.loads(result_path.read_bytes())
            previous["races"].append(matched)
            result_path.write_text(json.dumps(previous))
            status, urls = self.publish(root, [kd, net])
            self.assertEqual(status, 0)
            self.assertEqual(urls, [race(0)["source_url"] + "?pageType=result",
                                    f"https://keirin.netkeiba.com/race/result/?race_id={IDS[0]}"])
            expected = {"race_id": IDS[0], "state": "held", "reason": "special_result"}
            self.assertEqual(json.loads(result_path.read_bytes())["races"], [expected, matched])
            sidecar = json.loads(path.read_bytes())
            self.assertEqual(set(sidecar), {"schema", "date", "checked_at", "races"})
            self.assertEqual(sidecar["schema"], "KEIRIN_PUBLISHED_DEAD_HEATS_V1")
            self.assertEqual(sidecar["date"], DATE)
            row, = sidecar["races"]
            self.assertEqual(row, {
                "race_id": IDS[0], "observed_at": NOW.isoformat(),
                "published_cutoff_at": race(0)["published_cutoff_at"],
                "starter_cars": list(range(1, 8)), "winning_2t": [7, 3], "payout_2t_100yen": 560,
                "winning_trifectas": [{"cars": [7, 3, 1], "payout_100yen": 1610},
                                      {"cars": [7, 3, 5], "payout_100yen": 1050}],
                "sources": [{"source_id": provider, "url": url, "checked_at": NOW.isoformat(),
                             "source_sha256": publisher.sha256(data).hexdigest()}
                            for provider, url, data in zip(("kdreams", "netkeirin"), urls, (kd, net))],
            })
            saved = path.read_bytes()
            self.assertEqual(self.publish(root, []), (0, []))
            self.assertEqual(path.read_bytes(), saved)

    def test_invalid_market_field_refund_or_identity_never_produces_a_sidecar(self):
        kd = self.result_page("Kdreams")
        finish = [(7, 1), (3, 2), (1, 3), (5, 3), (2, 5), (6, 6)]
        cases = [
            self.result_page("netkeirin", second_payout="1,060円"),
            self.result_page("netkeirin").replace("560円".encode(), "570円".encode()),
            self.result_page("netkeirin").replace(b"7&gt;3&gt;5", b"7&gt;3&gt;1"),
            self.result_page("netkeirin", finish=finish),
            self.result_page("netkeirin", finish=finish + [(4, 6)]),
            self.result_page("netkeirin", title="広島競輪 2026年11月22日 1R 結果"),
            self.result_page("netkeirin", notice="<tr><td>返還</td></tr>"),
            self.result_page("netkeirin", notice="<tr><td>レース中止</td></tr>"),
        ]
        for index, net in enumerate(cases):
            with self.subTest(case=index), TemporaryDirectory() as folder:
                root = Path(folder)
                path = self.initialize(root)
                status, urls = self.publish(root, [kd, net])
                self.assertEqual(status, 0)
                self.assertEqual(len(urls), 2)
                self.assertFalse(path.exists())
                result = json.loads((root / "results" / f"{DATE}.json").read_bytes())
                self.assertEqual(result["races"][0]["state"], "held")

    def test_cutoff_at_poll_and_older_unverified_special_holds_use_no_provider(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = self.initialize(root, [race(0, NOW.isoformat())])
            self.assertEqual(self.publish(root, []), (0, []))
            self.assertFalse(path.exists())
            row = {"race_id": IDS[0], "state": "held", "reason": "special_result"}
            (root / "results" / f"{DATE}.json").write_text(json.dumps(snapshot([row])))
            (root / "rosters" / f"{DATE}.json").write_text(json.dumps(roster([race(0)])))
            self.assertEqual(self.publish(root, []), (0, []))
            self.assertFalse(path.exists())

    def test_post_cutoff_clock_required_for_each_captured_page(self):
        cutoff = datetime.fromisoformat(race(0)["published_cutoff_at"])
        kd, net = (self.result_page(provider) for provider in ("Kdreams", "netkeirin"))
        for times, expected_requests in [([cutoff, NOW, NOW], 1), ([NOW, NOW, cutoff, NOW], 2)]:
            with self.subTest(times=times), patch.object(publisher, 'datetime', wraps=datetime) as clock:
                clock.now.side_effect = times
                fetch = Mock(side_effect=[kd, net])
                dead_heats = {}
                publisher.collect(roster([race(0)]), fetch, consensus, now=NOW, dead_heats=dead_heats)
                self.assertEqual(dead_heats, {})
                self.assertEqual(fetch.call_count, expected_requests)

    def test_retained_sidecar_is_bound_to_the_same_day_and_roster_cutoff(self):
        kd, net = (self.result_page(provider) for provider in ("Kdreams", "netkeirin"))
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = self.initialize(root)
            self.assertEqual(self.publish(root, [kd, net])[0], 0)
            previous = json.loads((root / "results" / f"{DATE}.json").read_bytes())
            original = path.read_bytes()
            self.assertEqual(list(publisher._read_dead_heats(path, roster([race(0)]), previous, NOW, consensus)),
                             [IDS[0]])
            stale = roster([race(0, "2026-11-23T09:30:00+09:00")])
            self.assertEqual(publisher._read_dead_heats(path, stale, previous, NOW, consensus), {})
            (root / "rosters" / f"{DATE}.json").write_text(json.dumps(stale))
            self.assertEqual(self.publish(root, []), (0, []))
            self.assertEqual(path.read_bytes(), original)
            path.write_text(json.dumps(dict(json.loads(original), date="2026-11-22")))
            self.assertEqual(publisher._read_dead_heats(path, roster([race(0)]), previous, NOW, consensus), {})

    def test_provider_refusal_after_first_tied_page_preserves_stop_policy(self):
        kd = self.result_page("Kdreams")
        denied = capture.SourceCaptureError("PROVIDER_DENIED_OR_RATE_LIMITED_STOP", http_status=403)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = self.initialize(root)
            status, urls = self.publish(root, [kd, denied])
            self.assertEqual(status, 75)
            self.assertEqual(len(urls), 2)
            self.assertEqual(json.loads((root / "results" / "provider-pause.json").read_bytes()),
                             {"status": 403, "retry_at": None})
            self.assertFalse(path.exists())


class PublicResultRefreshTests(unittest.TestCase):
    def test_result_title_accepts_padded_dates_and_requires_the_same_race(self):
        registered = dict(race(0), date='2026-04-01')
        for day in ('2026年4月1日', '2026年04月01日', '2026年04月1日', '2026年4月01日'):
            with self.subTest(day=day):
                html = f'<title>広島競輪 {day} 1R 結果</title>'.encode()
                self.assertIsNotNone(publisher._result_page(html, registered).title)

        for mismatched in ('広島競輪 2026年04月02日 1R', '広島競輪 2026年05月01日 1R',
                           '広島競輪 12026年4月1日 1R', '立川競輪 2026年04月01日 1R',
                           '広島競輪 2026年04月01日 11R'):
            with self.subTest(mismatched=mismatched):
                html = f'<title>{mismatched} 結果</title>'.encode()
                with self.assertRaisesRegex(ValueError, 'RACE_TITLE_NOT_CONFIRMED'):
                    publisher._result_page(html, registered)

    def test_publish_rider_finishes_from_the_existing_pair_of_result_pages(self):
        order = [1, 2, 4, 5, 3, 7, 6]
        kd = '''<title>広島競輪 2026年11月23日 1R 結果</title><div>払戻</div>
            <table class="refund_table"><tr><th>2枠連</th><th>2車連</th><th>3連勝</th><th>ワイド</th></tr>
            <tr><td>単</td><td></td><td>単</td><td>1-2 780円</td><td>単</td><td>1-2-4 2,110円</td></tr></table>
            <table class="result_table"><tr><th>予想</th><th>着順</th><th>車番</th><th>選手名</th></tr>'''
        net = '''<title>広島競輪 2026年11月23日 1R 結果</title><div>払戻</div>
            <table class="Payout_Detail_Table"><tr><th>2車単</th><td class="Result">1&gt;2</td><td class="Payout">780円</td></tr>
            <tr><th>3連単</th><td class="Result">1&gt;2&gt;4</td><td class="Payout">2,110円</td></tr></table>
            <table id="All_Result_Table"><tr><th>着</th><th>枠番</th><th>車番</th><th>選手名</th></tr>'''
        for place, number in enumerate(order, 1):
            kd += f'<tr><td></td><td>{place}</td><td class="num">{number}</td><td class="rider">選手 {number}</td></tr>'
            profile = f'https://keirin.netkeiba.com/db/profile/?id={14000 + number}'
            net += (f'<tr><td>{place}着</td><td>1</td><td>{number}</td><td><a href="{profile}">'
                    f'<dl><dt class="PlayerName">選手{number}</dt><dd>広島 23歳</dd></dl></a></td></tr>')
        kd = (kd + '</table>').encode()
        net = (net + '</table>').encode()
        with TemporaryDirectory() as directory:
            state = Path(directory)
            (state / 'rosters').mkdir()
            (state / 'rosters' / f'{DATE}.json').write_text(json.dumps(roster([race(0)])))
            with (patch('sys.argv', ['publisher', '--state-directory', directory]),
                  patch.object(publisher, 'datetime', wraps=datetime) as clock,
                  patch.object(capture, 'fetch_once', side_effect=[kd, net]) as fetch,
                  redirect_stdout(io.StringIO())):
                clock.now.return_value = NOW
                self.assertEqual(publisher.main(), 0)
                self.assertEqual(publisher.main(), 0)
            self.assertEqual(fetch.call_count, 2)
            results = json.loads((state / 'results' / f'{DATE}.json').read_text())
            self.assertEqual(results['races'][0]['state'], 'matched')
            sidecar = json.loads((state / 'results' / 'rider-finishes' / f'{DATE}.json').read_text())
            self.assertEqual(sidecar['schema'], 'RACE_AI_KEIRIN_PUBLIC_REFERENCE_FINISHES_V1')
            self.assertEqual(sidecar['day'], DATE)
            row, = sidecar['races']
            self.assertEqual(row['race_id'], IDS[0])
            self.assertEqual(row['riders'][2],
                             dict(number=3, name='選手3', registration='014003', place=5))
            self.assertEqual([source['source_id'] for source in row['sources']], ['kdreams', 'netkeirin'])

            # Disagreeing lower ranks do not change the saved payout.
            result_path = state / 'results' / f'{DATE}.json'
            saved_payout = result_path.read_bytes()
            sidecar_path = state / 'results' / 'rider-finishes' / f'{DATE}.json'
            sidecar_path.unlink()
            wrong_rank = net.replace(b'>5\xe7\x9d\x80<', b'>4\xe7\x9d\x80<', 1)
            with (patch('sys.argv', ['publisher', '--state-directory', directory]),
                  patch.object(publisher, 'datetime', wraps=datetime) as clock,
                  patch.object(capture, 'fetch_once', side_effect=[kd, wrong_rank]) as fetch,
                  redirect_stdout(io.StringIO())):
                clock.now.return_value = NOW
                self.assertEqual(publisher.main(), 0)
            self.assertEqual(fetch.call_count, 2)
            self.assertFalse(sidecar_path.exists())
            self.assertEqual(result_path.read_bytes(), saved_payout)
            attempts = state / 'results' / 'rider-finish-repair.json'
            self.assertEqual(json.loads(attempts.read_bytes()), {DATE:{IDS[0]:1}})

            # The next scheduled run can recover the completed field.
            with (patch('sys.argv', ['publisher', '--state-directory', directory]),
                  patch.object(publisher, 'datetime', wraps=datetime) as clock,
                  patch.object(capture, 'fetch_once', side_effect=[kd, net]) as fetch,
                  redirect_stdout(io.StringIO())):
                clock.now.return_value = NOW
                self.assertEqual(publisher.main(), 0)
                self.assertEqual(publisher.main(), 0)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(json.loads(attempts.read_bytes()), {DATE:{IDS[0]:2}})
            self.assertEqual(json.loads(sidecar_path.read_bytes()), sidecar)
            self.assertEqual(result_path.read_bytes(), saved_payout)

    def test_new_cutoff_does_not_remove_a_match_or_special_result(self):
        match = {'race_id': IDS[0], 'state': 'matched', 'comparison': {'race_id': IDS[0]}}
        special = {'race_id': IDS[1], 'state': 'held', 'reason': 'special_result'}
        later = '2026-11-23T12:00:00+09:00'
        with patch.object(publisher, 'observe', side_effect=ValueError('PAYOUT_NOT_PUBLISHED')):
            data, _ = publisher.collect(roster([race(0, later), race(1, later), race(2)]),
                                        None, consensus, previous=snapshot([match, special]), now=NOW)
        rows = {row['race_id']: row for row in data['races']}
        self.assertEqual(rows.get(IDS[0]), match)
        self.assertEqual(rows.get(IDS[1]), special)
        self.assertEqual(rows[IDS[2]]['reason'], 'result_unpublished')

    def test_missing_page_is_pending_while_http_outage_stops_the_batch(self):
        cases = [(404, 'result_unpublished', 2), (503, 'source_unavailable', 1)]
        for status, reason, calls in cases:
            with self.subTest(status=status), patch.object(capture, 'build_opener') as opener:
                request = opener.return_value.open
                request.side_effect = HTTPError('https://keirin.kdreams.jp/', status, 'fixture', {}, None)
                data, evidence = publisher.collect(roster([race(0), race(1)]), capture.fetch_once,
                                                   consensus, now=NOW)
                self.assertEqual([row['reason'] for row in data['races']], [reason, reason])
                self.assertEqual(request.call_count, calls)
                failure = next(row for row in evidence if 'code' in row)
                self.assertEqual(failure['code'],
                                 'RESULT_HTTP_NOT_FOUND' if status == 404 else 'PUBLIC_PROVIDER_HTTP_ERROR_STOP')
                self.assertEqual(failure['http_status'], status)

    def test_truncated_response_stops_the_batch_and_keeps_the_prior_match(self):
        match = {'race_id': IDS[0], 'state': 'matched', 'comparison': {'race_id': IDS[0]}}
        with patch.object(capture, 'build_opener') as opener:
            request = opener.return_value.open
            response = request.return_value
            response.status = 200
            response.headers = {'Content-Type': 'text/html'}
            response.geturl.side_effect = lambda: request.call_args.args[0].full_url
            response.read.side_effect = IncompleteRead(b'<html>', expected=40)
            data, evidence = publisher.collect(roster([race(0),race(1),race(2)]), capture.fetch_once,
                                               consensus, previous=snapshot([match]), now=NOW)
        self.assertIn(match, data['races'])
        self.assertEqual([row['reason'] for row in data['races'][1:]], ['source_unavailable'] * 2)
        request.assert_called_once()
        self.assertEqual(evidence[-1]['code'], 'PUBLIC_PROVIDER_UNAVAILABLE_STOP')

    def test_only_race_payout_cells_can_produce_a_new_permanent_special_hold(self):
        page = '''<html><head><title>広島競輪 2026年11月23日 1R 結果</title></head>
        <body><div>払戻</div>{notice}<table class="refund_table">
        <tr><th>2枠連</th><th>2車連</th><th>3連勝</th><th>ワイド</th></tr>
        <tr><td>単</td><td></td><td>単</td><td>1-2 780円</td><td>単</td><td>1-2-4 2,110円</td></tr>
        {additional}</table></body></html>'''
        cases = [('', '<tr><td>払戻の補足欄</td></tr>', 'source_disagreement'),
                 ('<footer>返還についてのヘルプ</footer>', '', 'source_disagreement'),
                 ('', '<tfoot><tr><td><a>返還についてのヘルプ</a></td></tr></tfoot>', 'source_disagreement'),
                 ('<section><h3>別の日程</h3><p>レース中止</p></section>', '', 'source_disagreement'),
                 ('', '<tr><td>同着</td></tr>', 'special_result')]
        for notice, additional, expected in cases:
            with self.subTest(notice=notice, additional=additional):
                html = page.format(notice=notice, additional=additional).encode('utf-8')
                data, _ = publisher.collect(roster([race(0)]), lambda _url: html, consensus, now=NOW)
                self.assertEqual(data['races'][0]['state'], 'held')
                self.assertEqual(data['races'][0]['reason'], expected)

    def test_rate_limit_persists_between_polls_until_retry_after(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            (state / 'rosters').mkdir()
            (state / 'rosters' / f'{DATE}.json').write_text(json.dumps(roster([race(0)])))
            with (patch('sys.argv', ['publisher', '--state-directory', directory]),
                  patch.object(publisher, 'datetime', wraps=datetime) as clock,
                  patch.object(capture, 'build_opener') as opener,
                  redirect_stdout(io.StringIO())):
                request = opener.return_value.open
                request.side_effect = HTTPError('https://keirin.kdreams.jp/', 429, 'fixture',
                                                {'Retry-After': '10800'}, None)
                clock.now.return_value = NOW
                self.assertEqual(publisher.main(), 75)
                clock.now.return_value = NOW + timedelta(minutes=15)
                publisher.main()
                request.assert_called_once()
                clock.now.return_value = NOW + timedelta(hours=3)
                request.side_effect = HTTPError('https://keirin.kdreams.jp/', 404, 'fixture', {}, None)
                self.assertEqual(publisher.main(), 0)
                self.assertEqual(request.call_count, 2)

    def test_budget_preserves_earlier_rows_and_resumes_with_the_next_race(self):
        match = {'race_id': IDS[2], 'state': 'matched', 'comparison': {'race_id': IDS[2]}}
        published = roster([race(0), race(1), race(2)])
        calls = []

        def missing(url):
            calls.append(url)
            raise ValueError('PAYOUT_NOT_PUBLISHED')

        with patch.object(publisher, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = NOW
            first, _ = publisher.collect(published, missing, consensus, previous=snapshot([match]),
                                         now=NOW, can_poll=lambda: not calls)
            self.assertEqual({row['race_id'] for row in first['races']}, {IDS[0], IDS[2]})
            later, _ = publisher.collect(published, missing, consensus, previous=first, now=NOW,
                                         resume_after=IDS[0], can_poll=lambda: len(calls) == 1)
        self.assertEqual([url.split('/')[-2][-1] for url in calls], ['1', '2'])
        self.assertEqual({row['race_id'] for row in later['races']}, set(IDS))
        self.assertIn(match, later['races'])

    @unittest.skipUnless(shutil.which('git') and shutil.which('bash'), 'The public publisher runs with Git and Bash')
    def test_watch_reads_back_the_first_poll_before_checking_again(self):
        repo = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state_ref = 'state/keirin-public-results'
            remote = root / 'remote.git'
            checkout = root / 'checkout'
            runner_temp = root / 'runner-temp'
            runner_temp.mkdir()

            def git(*args, cwd=root):
                return subprocess.run(['git', *args], cwd=cwd, check=True, text=True, capture_output=True).stdout

            git('init', '--bare', str(remote))
            git('init', '-b', state_ref, str(checkout))
            (checkout / 'rosters').mkdir()
            cutoff = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
            (checkout / 'rosters' / f'{DATE}.json').write_text(json.dumps(roster([race(0, cutoff)])))
            git('add', 'rosters', cwd=checkout)
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '-m', 'Fixture roster', cwd=checkout)
            git('remote', 'add', 'origin', str(remote), cwd=checkout)
            git('push', 'origin', state_ref, cwd=checkout)

            summary = runner_temp / 'summary'
            env = {**os.environ, 'RUNNER_TEMP': str(runner_temp), 'GITHUB_STEP_SUMMARY': str(summary),
                   'PYTHONPATH': str(repo)}
            # Advance the real Bash clock in the fixture so both polls run immediately.
            command = 'sleep() { SECONDS=$((SECONDS + $1)); }; source "$1" 16'
            result = subprocess.run(['bash', '-c', command, 'test-watch',
                                     str(repo / 'scripts/keirin_publish_public_site_results.sh')],
                                    cwd=checkout, env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            polls = [json.loads(line) for line in summary.read_text().splitlines()]
            self.assertEqual([poll['updated'] for poll in polls], [True, False])
            self.assertEqual([poll['checked_races'] for poll in polls], [0, 0])
            self.assertEqual([poll['check_failures'] for poll in polls], [{}, {}])
            stored = git('--git-dir', str(remote), 'show', f'{state_ref}:results/{DATE}.json')
            self.assertEqual(json.loads(stored)['races'], [])

    def test_watch_reports_completion_only_after_all_published_races_are_resolved(self):
        special = {'race_id': IDS[0], 'state': 'held', 'reason': 'special_result'}
        with TemporaryDirectory() as directory:
            state = Path(directory)
            (state / 'rosters').mkdir()
            (state / 'results').mkdir()
            manifest = state / 'rosters' / f'{DATE}.json'
            (state / 'results' / f'{DATE}.json').write_text(json.dumps(snapshot([special])))
            with (patch('sys.argv', ['publisher', '--state-directory', directory, '--stop-when-complete']),
                  patch.object(publisher, 'datetime', wraps=datetime) as clock,
                  redirect_stdout(io.StringIO())):
                clock.now.return_value = NOW
                manifest.write_text(json.dumps(roster([race(0), race(1, '2026-11-23T12:00:00+09:00')])))
                self.assertEqual(publisher.main(), 0)
                manifest.write_text(json.dumps(roster([race(0)])))
                self.assertEqual(publisher.main(), 10)

    def test_publisher_reports_source_failure_after_saving_existing_and_pending_rows(self):
        special = {'race_id': IDS[0], 'state': 'held', 'reason': 'special_result'}
        with TemporaryDirectory() as directory:
            state = Path(directory)
            (state / 'rosters').mkdir()
            (state / 'results').mkdir()
            (state / 'rosters' / f'{DATE}.json').write_text(json.dumps(roster([race(0), race(1)])))
            result = state / 'results' / f'{DATE}.json'
            result.write_text(json.dumps(snapshot([special])))
            with (patch('sys.argv', ['publisher', '--state-directory', directory]),
                  patch.object(publisher, 'datetime', wraps=datetime) as clock,
                  patch.object(publisher, 'observe', side_effect=ValueError('PROVIDER_DENIED_OR_RATE_LIMITED_STOP')),
                  redirect_stdout(io.StringIO())):
                clock.now.return_value = NOW
                status = publisher.main()
            self.assertEqual(json.loads(result.read_text())['races'], [
                special, {'race_id': IDS[1], 'state': 'pending', 'reason': 'source_unavailable'},
            ])
            self.assertEqual(status, 75)

    def test_refresh_fetches_only_due_unsettled_races_and_keeps_the_saved_match(self):
        saved={'race_id':IDS[0],'state':'matched','comparison':{'race_id':IDS[0]}}
        prior=snapshot([saved,{'race_id':IDS[1],'state':'pending','reason':'result_unpublished'}])
        values={'2t':([1,2],780),'3t':([1,2,4],2110)}
        first={'source_id':'kdreams','url':'https://example.invalid','checked_at':'2026-11-23T01:39:00Z'}
        second={'source_id':'netkeirin','url':'https://example.invalid','checked_at':'2026-11-23T01:39:00Z'}
        with patch.object(publisher,'observe',side_effect=[(values,first),(values,second)]) as observe:
            data,_=publisher.collect(roster([race(0),race(1),race(2,'2026-11-23T12:00:00+09:00')]),
                                     None,consensus,previous=prior,now=NOW)
        self.assertEqual([call.args[0]['race_id'] for call in observe.call_args_list],[IDS[1],IDS[1]])
        self.assertEqual(data['races'][0],saved)
        self.assertEqual(data['races'][1]['comparison']['payouts_100yen'],{'2t':780,'3t':2110})
        self.assertEqual(prior['races'][1]['state'],'pending')

    def test_unchanged_finished_day_does_not_bump_the_snapshot(self):
        previous=snapshot([{'race_id':IDS[0],'state':'held','reason':'special_result'}])
        with patch.object(publisher,'observe') as observe:
            data,_=publisher.collect(roster([race(0)]),None,consensus,previous=previous,now=NOW)
        observe.assert_not_called()
        self.assertEqual(data,previous)

    def test_provider_rejection_stops_the_batch_and_keeps_prior_matches(self):
        saved={'race_id':IDS[0],'state':'matched','comparison':{'race_id':IDS[0]}}
        previous=snapshot([saved])
        with patch.object(publisher,'observe',side_effect=ValueError('PROVIDER_DENIED_OR_RATE_LIMITED_STOP')) as observe:
            data,evidence=publisher.collect(roster([race(0),race(1),race(2)]),None,consensus,previous=previous,now=NOW)
        self.assertEqual(observe.call_count,1)
        self.assertEqual(data['races'][0],saved)
        self.assertTrue(all(r['reason']=='source_unavailable' for r in data['races'][1:]))
        self.assertEqual(evidence[-1]['code'],'PROVIDER_DENIED_OR_RATE_LIMITED_STOP')

    def test_malformed_roster_url_fails_before_fetch(self):
        wrong=race(0)
        wrong['source_url']='https://keirin.kdreams.jp/hiroshima/racedetail/6220261122020002/'
        with patch.object(publisher,'observe') as observe:
            with self.assertRaisesRegex(ValueError,'KDREAMS_URL_OTHER_RACE'):
                publisher.collect(roster([wrong]),None,consensus,now=NOW)
        observe.assert_not_called()
