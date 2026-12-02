"""Publish result-unread racecard projections with their actual calculation clocks."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

from race_ai import keirin_nationwide_auto_generator as ab
from race_ai import keirin_offer_points as offers
from race_ai import keirin_public_forecasts as public
from race_ai import keirin_result_unread_racecard as racecard
from research.chatgpt_dt_r1 import gorione, public_shortlists
from research.chatgpt_dt_r1.policy import checked_cars, clock
from scripts.keirin_capture_public_two_sources import private_dir
from scripts.keirin_note_collect_inputs import _read
from scripts.keirin_publish_result_unread import _source


SCHEMA = 'RACE_AI_KEIRIN_RACECARD_FORECASTS_V1'
MODELS = {'dt-r1': public_shortlists.MODEL_SHA, 'gorione': gorione.MODEL_SHA}
ARMS = ('a', 'b', 'dt-r1', 'gorione')
LANE = 'racecard-forecasts'
ROW_FIELDS = {'race_id', 'cutoff_at', 'observed_at', 'generated_at', 'starter_cars', 'models'}


def checked(packet):
    public.need(type(packet) is dict and set(packet) == {'schema', 'day', 'published_at', 'races', 'model_sha256'}
                and packet['schema'] == SCHEMA and packet['model_sha256'] == MODELS, 'RACECARD_FORECAST_SCHEMA')
    day = public.official._day(packet['day'])
    races = packet['races']
    published = clock(packet['published_at'])
    public.need(type(races) is list and 0 < len(races) <= public.official.MAX_RACES, 'RACECARD_FORECAST_COUNT')
    for row in races:
        public.need(type(row) is dict and set(row) in (ROW_FIELDS, ROW_FIELDS | {'ab_revision', 'published_at'}) and
                    type(row['models']) is dict and
                    tuple(sorted(row['models'])) == tuple(sorted(ARMS)), 'RACECARD_FORECAST_ROW')
        cutoff, observed, generated = (clock(row[k]) for k in ('cutoff_at', 'observed_at', 'generated_at'))
        cars = checked_cars(row['starter_cars'])
        public.need(cutoff.astimezone(public.official.JST).date().isoformat() == day and
                    observed <= generated <= published and list(cars) == sorted(cars) and len(cars) >= 3,
                    'RACECARD_FORECAST_CLOCK_OR_FIELD')
        if 'ab_revision' in row:
            public.need(type(row['ab_revision']) is str and re.fullmatch(r'[0-9a-f]{64}', row['ab_revision'])
                        and generated <= clock(row['published_at']) <= published, 'RACECARD_FORECAST_REVISION')
        for arm, selected in row['models'].items():
            public.need(type(selected) is dict and set(selected) == {'trifecta', 'exacta'} and
                        (arm in ('a', 'b') or bool(selected['trifecta'])), 'RACECARD_FORECAST_MODEL')
            for market, length, cap in (('trifecta', 3, offers.UPSET_CAP), ('exacta', 2, 2)):
                picks = selected[market]
                public.need(type(picks) is list and len(picks) <= cap, 'RACECARD_FORECAST_POINTS')
                orders = [checked_cars(ticket, length) for ticket in picks]
                public.need(len(set(orders)) == len(orders) and all(set(x) <= set(cars) for x in orders)
                            and (len(orders) <= offers.STANDARD_CAP or offers.valid_upset_shape(orders)),
                            'RACECARD_FORECAST_TICKETS')
    ids = [row['race_id'] for row in races]
    public.official._ids(ids, day)
    public.need(len(set(ids)) == len(ids), 'RACECARD_FORECAST_DUPLICATES')
    return packet


def _project(row, registry, roster, *, root, replay, candidate, now):
    from research.chatgpt_dt_r1.public_card_replay import _kdreams_card, starter_name_sha256

    rid, receipt = row['race_id'], row['kdreams_receipt']
    raw, url = _source(root, receipt, generated_at=now)
    card, riders = _kdreams_card(rid, raw, receipt, cutoff_hint=None, allow_late_entry=True)
    cars = [r['car'] for r in riders]
    if roster is not None:
        official = {r['number']:r.get('name') for r in roster['observed_riders']}
        public.need(cars == sorted(official) and len(official) == len(roster['observed_riders']) and
                    all(official[r['car']] is None or
                        starter_name_sha256(official[r['car']]) == starter_name_sha256(r['name']) for r in riders),
                    'RACECARD_JOINT_ROSTER')
    clocks = [card['published_cutoff_at'], registry['cutoff_at'], (roster or {}).get('published_cutoff_at')]
    cutoff = min((value for value in clocks if value is not None), key=clock)
    card['published_cutoff_at'] = cutoff
    if clock(receipt['captured_at']) >= clock(cutoff):
        # Do not import changing form statistics from a card observed after closing.
        card['riders'] = [{k:v for k,v in rider.items() if k in {'car', 'points', 'rider_class', 'style'}}
                          for rider in card['riders']]
    baseline, alternate = replay.replay_entry(card, candidate, calculated_at=now.isoformat())
    trained = {}
    for arm, f in zip(('dt-r1', 'gorione'), (baseline, alternate)):
        pick = gorione._market_choices(f, None, legacy=False)
        trained[arm] = dict(trifecta=pick['tickets'], exacta=pick['exacta_top2'])
    snapshot = racecard.snapshot_from_cards(race_id=rid, kdreams_raw=raw, kdreams_url=url)
    predictions = ab.generate_evidence_analysis(snapshot)
    for arm in ('a', 'b'):
        prediction = predictions[arm.upper()]
        trained[arm] = dict(trifecta=prediction['ranked_tickets'][:offers.STANDARD_CAP],
                            exacta=prediction['ranked_2ren_tan'][:2])
    return dict(race_id=rid, cutoff_at=cutoff, observed_at=receipt['captured_at'], generated_at=now.isoformat(),
                starter_cars=cars, models=trained)


def prepare(repo, registry_raw, roster_raw, capture_root, weight_path, *, race_ids=None, now=None):
    from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay

    now = now or (lambda:datetime.now(timezone.utc))
    root = private_dir(capture_root)
    registry = public.checked(public._json(registry_raw))
    day = registry['day']
    registered = {row['race_id']:row for row in registry['races']}
    rosters = {}
    if roster_raw is not None:
        roster = public._json(roster_raw)
        public.need(roster['date'] == day and roster['forecast_asset_sha256'] == sha256(registry_raw).hexdigest(),
                    'RACECARD_FORECAST_ROSTER_PIN')
        rosters = {row['race_id']:row for row in roster['races']}
        public.need(len(rosters) == len(roster['races']) and rosters.keys() <= registered.keys(), 'RACECARD_FORECAST_ROSTER')
    cards = public._json(_read(root/'cards-observed.json', public.MAX_BYTES))
    public.need(type(cards) is list and len(cards) <= len(registered), 'RACECARD_FORECAST_CARD_COUNT')
    ids = [row['race_id'] for row in cards]
    public.need(len(set(ids)) == len(ids) and set(ids) <= registered.keys(), 'RACECARD_FORECAST_REGISTRY')
    replay = PublicCardReplay(repo)
    candidate = gorione.load_model_bytes(weight_path.read_bytes())
    rows, holds = [], Counter()
    for card in sorted(cards, key=lambda row:row['race_id']):
        rid = card['race_id']
        if race_ids is not None and rid not in race_ids:
            continue
        try:
            rows.append(_project(card, registered[rid], rosters.get(rid), root=root, replay=replay,
                                 candidate=candidate, now=now()))
        except (KeyError, OSError, TypeError, ValueError) as error:
            reason = str(error)
            holds[reason if reason.isascii() and reason.replace('_','').isalnum() else type(error).__name__] += 1
    if rows:
        revision = sha256(b'keirin-racecard-ab-v1\0')
        for module in (ab, racecard, offers):
            revision.update(sha256(Path(module.__file__).read_bytes()).digest())
        published_at = now().isoformat()
        for row in rows:
            row.update(ab_revision=revision.hexdigest(), published_at=published_at)
        body = checked(dict(schema=SCHEMA, day=day, published_at=published_at, model_sha256=MODELS, races=rows))
    else:
        body = dict(schema=SCHEMA, day=day, published_at=now().isoformat(), model_sha256=MODELS, races=[])
    return body, dict(registered=len(registered), projected=len(rows), holds=dict(holds), closing_replays=sum(
        clock(row['generated_at']) >= clock(row['cutoff_at']) for row in rows), arm_counts={
            arm:sum(bool(row['models'][arm]['trifecta']) for row in rows) for arm in ARMS})


def prepare_contests(capture_root, targets, *, now):
    """Use fresh, result-unread entry receipts to fill saved B gaps by condition."""
    from race_ai.keirin_public_forecast_updates import CONTEST_WRITE_MARGIN

    root = private_dir(capture_root)
    observed = public._json(_read(root/'cards-observed.json', public.MAX_BYTES))
    proposals, holds, evidence = [], Counter(), []
    for entry in observed:
        rid, receipt = entry['race_id'], entry['kdreams_receipt']
        target = targets.get(rid)
        if target is None:
            continue
        cutoff = clock(target['cutoff_at'])
        try:
            public.need(cutoff - now() >= CONTEST_WRITE_MARGIN, 'RACECARD_CONTEST_CUTOFF')
            raw, url = _source(root, receipt, generated_at=now())
            facts = racecard.kdreams_starter_facts(race_id=rid, raw=raw, url=url)
            public.need(clock(facts['published_cutoff_at']) == cutoff, 'RACECARD_CONTEST_FROZEN_CUTOFF')
            public.need([rider['car'] for rider in facts['riders']] == target['starter_cars'],
                        'RACECARD_CONTEST_FROZEN_ROSTER')
            public.need(racecard.LINE_CONTEST in facts['line_warnings'], 'RACECARD_CONTEST_NOT_PUBLISHED')
            cases = racecard.contested_hypotheses_from_card(race_id=rid, kdreams_raw=raw, kdreams_url=url)
            generated = now()
            public.need(cutoff - generated >= CONTEST_WRITE_MARGIN, 'RACECARD_CONTEST_CUTOFF')
            hypotheses = [dict(cars=case['cars'], tickets=case['tickets']['3t'][:offers.STANDARD_CAP],
                               exacta=case['tickets']['2t'][:2]) for case in cases]
        except (KeyError, OSError, TypeError, ValueError) as error:
            reason = str(error)
            holds[reason if reason.isascii() and reason.replace('_','').isalnum() else type(error).__name__] += 1
            continue
        proposals.append(dict(race_id=rid, cutoff_at=target['cutoff_at'], starter_cars=target['starter_cars'],
                              a=None, b=dict(kind='contested_lineup', registered_at=generated.isoformat(),
                                             hypotheses=hypotheses)))
        evidence.append(dict(race_id=rid, cutoff_at=target['cutoff_at'], source_sha256=receipt['bytes_sha256'],
                             observed_at=receipt['captured_at'], cases=len(hypotheses)))
    return proposals, dict(holds), evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--capture-dir', type=Path, required=True)
    parser.add_argument('--registry', type=Path, required=True)
    parser.add_argument('--roster', type=Path)
    parser.add_argument('--gorione-model', type=Path, required=True)
    parser.add_argument('--publish', action='store_true')
    args = parser.parse_args()
    packet, report = prepare(args.repo, args.registry.read_bytes(), args.roster.read_bytes() if args.roster else None,
                             args.capture_dir, args.gorione_model)
    if args.publish:
        report['publication'] = public._append_candidates(args.repo, packet, LANE, checked, 'PUBLIC_RACECARD_FORECASTS', None)
    print(json.dumps(report, sort_keys=True))


if __name__ == '__main__':
    main()
