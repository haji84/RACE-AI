"""Public chat revisions use only invented racecards and a local Git remote."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import json
import subprocess
from tempfile import TemporaryDirectory
import unittest

from race_ai import keirin_public_forecasts as official

DAY = '2026-11-26'
RACE = '202611267505'
CUTOFF = DAY+'T17:35:00+09:00'
AT = DAY+'T18:20:00+09:00'
LATER = DAY+'T18:21:00+09:00'
CARS = [1, 2, 3, 4, 5]


def manual(tickets, at=AT):
    return dict(kind='chat', registered_at=at, tickets=tickets)


def contested(hypotheses, at=AT):
    return dict(kind='contested_lineup', registered_at=at, hypotheses=hypotheses)


def packet(a=None, b=None, *, at=AT):
    return dict(schema='RACE_AI_KEIRIN_PUBLIC_FORECAST_UPDATES_V1', day=DAY, published_at=at,
                races=[dict(race_id=RACE, cutoff_at=CUTOFF, starter_cars=CARS, a=a, b=b)])


class PublicForecastUpdatesTests(unittest.TestCase):
    def test_chat_arguments_support_japanese_separators_and_use_the_verified_roster(self):
        from scripts.keirin_chat_forecast import _body, _roster, tickets

        state = {'forecasts':{'races':[dict(race_id=RACE,cutoff_at=CUTOFF)]},'research':None,'updates':None}
        schedule = {RACE:dict(official_cutoff_at=CUTOFF,starters=[{'car':car} for car in CARS])}
        cutoff, cars = _roster(RACE, state, schedule)
        row = dict(race_id=RACE, cutoff_at=cutoff, starter_cars=cars,
                   a=manual(tickets('１－２－３、 ５ → ４ → １')), b=None)
        self.assertEqual(_body(DAY,[row],AT)['races'][0]['a']['tickets'], [[1,2,3],[5,4,1]])
        with self.assertRaisesRegex(ValueError, 'UPDATE_CHAT_TICKETS'):
            _body(DAY,[dict(row, a=manual(tickets('6-4-1')))],AT)

    def test_validates_actual_five_car_roster_and_keeps_contest_conditions_explicit(self):
        from race_ai import keirin_public_forecast_updates as edits

        body = packet(manual([[1,2,3]]), contested([dict(cars=[2],tickets=[[2,1,3]]),
                                                   dict(cars=[4],tickets=[])]))
        self.assertEqual(edits.checked(body), body)
        for change in (
            lambda row: row.__setitem__('starter_cars', [1,2,3,4,4]),
            lambda row: row['a'].__setitem__('tickets', [[1,2,6]]),
            lambda row: row['a'].__setitem__('registered_at', LATER),
            lambda row: row['a'].__setitem__('raw_input', 'held'),
            lambda row: row['b']['hypotheses'][1].__setitem__('cars', [2]),
            lambda row: row['b']['hypotheses'][0].__setitem__('tickets', []),
            lambda row: row.__setitem__('a', row['b']),
        ):
            invalid = deepcopy(body)
            change(invalid['races'][0])
            with self.assertRaises(ValueError):
                edits.checked(invalid)

    def test_contest_exacta_is_optional_and_validated_per_case(self):
        from race_ai import keirin_public_forecast_updates as edits

        body = packet(b=contested([dict(cars=[2], tickets=[[2,1,3]], exacta=[[2,1]]),
                                   dict(cars=[4], tickets=[[4,1,2]])]))
        self.assertEqual(edits.checked(body), body)
        for pairs in ([[2,6]], [[2,2]], [[2,1],[2,1]], [[2,1],[2,3],[2,4]]):
            invalid = deepcopy(body)
            invalid['races'][0]['b']['hypotheses'][0]['exacta'] = pairs
            with self.assertRaises(ValueError):
                edits.checked(invalid)

    def test_chat_edit_is_versioned_and_preserves_baseline_and_other_arm(self):
        from race_ai import keirin_public_forecast_updates as edits

        class LocalStore(official.PublicForecastGit):
            def _remote(self):
                return 'origin'

        with TemporaryDirectory() as folder:
            repo, remote = Path(folder)/'repo', Path(folder)/'remote.git'
            for args, cwd in [(['init','--bare',str(remote)],None), (['init',str(repo)],None),
                              (['remote','add','origin',str(remote)],repo)]:
                subprocess.check_output(['git',*args], cwd=cwd, stderr=subprocess.DEVNULL)
            store = LocalStore(repo)
            path = f'forecasts/{DAY}.json'
            original = official.publish(repo, dict(schema=official.SCHEMA,day=DAY,published_at=AT,
                races=[dict(race_id=RACE,cutoff_at=CUTOFF,status='saved',saved_at=DAY+'T16:50:00+09:00',
                            a=[[1,2,3]],b=[[3,2,1]])]),store=store)['commit']
            first = edits.publish(repo, packet(manual([[2,3,4]]), manual([[5,4,3]])),
                                  store=store, expected_head=original)
            draft = packet(manual([[1,3,5]],LATER), at=LATER)
            with self.assertRaisesRegex(ValueError, 'UPDATE_HEAD_CHANGED'):
                edits.publish(repo, draft, store=store, expected_head=original)
            second = edits.publish(repo, draft, store=store, expected_head=first['commit'])
            same = edits.publish(repo, draft, store=store)
            self.assertEqual(same['commit'], second['commit'])
            first_row = json.loads(store.read_previous(first['commit'], f'updates/{DAY}.json'))['races'][0]
            latest = json.loads(store.read_previous(second['commit'], f'updates/{DAY}.json'))['races'][0]
            self.assertEqual(first_row['a']['tickets'], [[2,3,4]])
            self.assertEqual(latest['a']['tickets'], [[1,3,5]])
            self.assertEqual(latest['b'], first_row['b'])
            self.assertEqual(store.read_previous(original,path), store.read_previous(second['commit'],path))

    def test_automatic_contest_is_saved_once_without_rewriting_the_daily_racecard_or_a(self):
        from race_ai import keirin_public_forecast_updates as edits
        from scripts import keirin_publish_racecard_forecasts as cards

        at = DAY+'T16:55:00+09:00'
        cutoff = datetime.fromisoformat(CUTOFF)
        now = lambda: datetime.fromisoformat(at)
        class LocalStore(official.PublicForecastGit):
            def _remote(self):
                return 'origin'

        with TemporaryDirectory() as folder:
            repo, remote = Path(folder)/'repo', Path(folder)/'remote.git'
            for args, cwd in [(['init','--bare',str(remote)],None), (['init',str(repo)],None),
                              (['remote','add','origin',str(remote)],repo)]:
                subprocess.check_output(['git',*args], cwd=cwd, stderr=subprocess.DEVNULL)
            store = LocalStore(repo)
            original = dict(schema=official.SCHEMA, day=DAY, published_at=at, races=[
                dict(race_id=RACE, cutoff_at=None, status='pending', saved_at=None, a=[], b=[])])
            official.publish(repo, original, store=store)
            racecard = dict(schema=cards.SCHEMA, day=DAY, published_at=at, model_sha256=cards.MODELS, races=[
                dict(race_id=RACE, cutoff_at=CUTOFF, observed_at=at, generated_at=at, starter_cars=CARS,
                     models={arm: dict(trifecta=[[1,2,3]], exacta=[[1,2]]) if arm != 'b' else dict(trifecta=[],exacta=[])
                             for arm in cards.ARMS})])
            raw_racecard_commit = official._append_candidates(repo, racecard, cards.LANE, cards.checked, 'CARDS', store)['commit']
            earlier_a = manual([[1,2,3]], at)
            edits.publish(repo, packet(a=earlier_a, at=at), store=store)
            b = contested([dict(cars=[2],tickets=[[2,1,3]],exacta=[[2,1]]),
                           dict(cars=[3],tickets=[[3,1,2]],exacta=[])], at)
            proposed = packet(b=b, at=at)
            rejected = edits.publish(repo, proposed, store=store, racecard_check=cards.checked, clock=lambda: cutoff)
            self.assertEqual(rejected['changed_races'], 0)
            before = store.head()
            changed_clock = iter((now(), now(), cutoff))
            with self.assertRaisesRegex(ValueError, 'UPDATE_RACECARD_CUTOFF'):
                edits.publish(repo, proposed, store=store, racecard_check=cards.checked, clock=lambda: next(changed_clock))
            self.assertEqual(store.head(), before)
            report = edits.publish(repo, proposed, store=store, racecard_check=cards.checked, clock=now)
            self.assertEqual(report['changed_races'], 1)
            self.assertTrue(report['read_back_before_cutoff'])
            path = f'{cards.LANE}/{DAY}.json'
            self.assertEqual(store.read_previous(raw_racecard_commit, path), store.read_previous(report['commit'], path))
            saved = json.loads(store.read_previous(report['commit'], f'updates/{DAY}.json'))['races'][0]
            self.assertEqual(saved['a'], earlier_a)
            self.assertEqual(saved['b'], b)
            repeated = edits.publish(repo, proposed, store=store, racecard_check=cards.checked, clock=now)
            self.assertEqual(repeated['changed_races'], 0)
            self.assertEqual(repeated['commit'], report['commit'])
