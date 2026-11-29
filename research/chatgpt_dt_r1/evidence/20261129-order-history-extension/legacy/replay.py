"""Historic DT-R1 algorithm refit using 2024 labels only and date-ordered inputs."""
from collections import Counter
from datetime import datetime, timezone
import gc
from hashlib import file_digest
from itertools import groupby
import json
import os
from pathlib import Path
import time

import numpy as np
from research.chatgpt_dt_r1.abilities import DISC, augment_abilities
from research.chatgpt_dt_r1.agari import augment_agari
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.features import FeatureBuilder
from research.chatgpt_dt_r1.model import RankModel, fit_ranker
from research.chatgpt_dt_r1.pipeline import validate_prediction_inputs

ROOT = Path(__file__).parent
FREEZE_DATE = '2025-01-01'
STYLE = {'逃':'NIGE','両':'RYO','追':'OI','自在':'JIZAI','捲':'MAKURI','差':'SASHI'}
RIDERS_CLASS = {frozenset(['L1']):'L1',frozenset(['A3']):'A3'}
FORBIDDEN = {'result_rows','result_status','finish','top3','archived_weather','payouts','rank','placements','agari_seconds'}


def file_sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def lines(path):
    with path.open() as data:
        yield from (json.loads(line) for line in data)


def parts(year):
    """Read earlier results separately from its own card; close each day's forecast first."""
    card_path = ROOT / f'cards-{year}.jsonl'
    historical = iter(lines(ROOT / f'history-{year}.jsonl'))
    for day, values in groupby(lines(card_path), key=lambda r:r['date']):
        cards = [normalize_card(r) for r in values]
        yield day, cards, historical
    if next(historical,None) is not None:
        raise ValueError('EXTRA_HISTORY_ROWS')


def normalize_card(row):
    if set(row)&FORBIDDEN:
        raise ValueError('OUTCOME_IN_CARD')
    people = []
    key_counts = Counter(r['rider_id'] for r in row['riders'] if r['rider_id'])
    for r in row['riders']:
        if set(r)&FORBIDDEN:
            raise ValueError('OUTCOME_IN_RIDER_CARD')
        key=r['rider_id']
        people.append(dict(car=r['car'], identity_key=key, identity_status='UNRESOLVED_SOURCE_COMPOSITE',
                           identity_usable=bool(key and key_counts[key]==1),
                           identity_collision=bool(key and key_counts[key]>1), identity_collision_risk=True,
                           rider_class=r['rider_class'], age=r['age'], style=STYLE.get(r['style'],'UNKNOWN'),
                           gear_ratio=r['gear'], competition_points=r['score'],
                           win_rate=None,top2_rate=None,top3_rate=None,
                           published_line_role=None))
    classes = frozenset(r['rider_class'] for r in people)
    cls = RIDERS_CLASS.get(classes) or ('S' if classes and classes<= {'SS','S1','S2'}
            else 'A12' if classes and classes<= {'A1','A2'} else 'UNKNOWN')
    # Keep common card schema across both archives. Neither has authenticated
    # pre-race publication clocks, and the old lineup column is forecast marks.
    record=dict(race_id=row['race_id'],day=row['date'],venue_code=row['venue'],
                race_class=cls,race_type='',meeting_grade='',field_size=len(people),
                field_supported=3<=len(people)<=9,riders=people,line_groups=[],
                lines_known=False,line_status='MISSING',lines_applicable=cls!='L1',
                published_line_groups=[],cohort='retrospective',source_available_at_verified=False)
    return dict(record,input_sha256=input_digest(record))


def daily_truth(cards,hist):
    rows=[]
    for card in cards:
        r=next(hist)
        if r['race_id']!=card['race_id'] or r['date']!=card['day']:
            raise ValueError('CARD_HISTORY_MISMATCH')
        finish_rows=[]
        for car,p in r['placements'].items():
            rank=p if type(p) is int else None
            finish_rows.append(dict(car=int(car),rank=rank,absent=p=='欠',absence=p=='欠',
                                    cancelled=p in ('中','中止','不成立'),incident=p in ('落','失','棄','故'),
                                    half_lap_seconds=r['agari_seconds'].get(car)))
        observed=sorted((r['rank'],r['car']) for r in finish_rows if r['rank'] is not None)
        counts=Counter(r for r,c in observed)
        top=[c for rank,c in observed if rank<=3] if all(counts.get(rank)==1 for rank in (1,2,3)) else None
        complete=len(observed)==len(card['riders']) and [rank for rank,c in observed]==list(range(1,len(observed)+1))
        rows.append(dict(card, top3=top, finish=[c for rank,c in observed] if complete else None,
                         result_rows=finish_rows))
    return rows


def features(cards,builder):
    return augment_abilities(augment_agari([builder.transform(card) for card in cards]))


def summary_source():
    x=json.loads((ROOT/'source-manifest.json').read_bytes())
    for name, info in x['normalized_outputs'].items():
        if file_sha(ROOT/name)!=info['sha256']:
            raise ValueError('SOURCE_NORMALIZED_FILE_PIN_MISMATCH')
    # Only the feature history fields are available to the DT-R1 process until
    # it has frozen predictions. Payable orders, refunds and amounts stay away.
    for year in (2023,2024,2025):
        p=ROOT/f'history-{year}.jsonl'
        with p.open('xb') as out:
            for row in lines(ROOT/f'outcomes-{year}.jsonl'):
                hist={k:row[k] for k in ('race_id','date','placements','agari_seconds')}
                out.write(json.dumps(hist,ensure_ascii=False,separators=(',',':')).encode()+b'\n')


def main():
    started=time.monotonic()
    summary_source()
    print('HISTORY_SPLIT', flush=True)
    builder=FeatureBuilder()
    for day,cards,hist in parts(2023):
        builder.update_day(daily_truth(cards,hist))
    train=[]
    for day,cards,hist in parts(2024):
        rows=features(cards,builder)
        truth=daily_truth(cards,hist)
        for profile,outcome in zip(rows,truth,strict=True):
            if profile['history_evidence']['latest_history_day'] and profile['history_evidence']['latest_history_day']>=day:
                raise ValueError('HISTORY_TIME_LEAK')
            # Keep only fields consumed by fit or its provenance hash.
            profile=dict(profile,top3=outcome['top3'],finish=outcome['finish'])
            train.append(profile)
        builder.update_day(truth)
        if day.endswith('-01'):
            print('TRAIN_FEATURES',day,len(train),round(time.monotonic()-started,2),flush=True)
    mask=[not name.startswith(DISC) for name in train[0]['feature_names']]
    print('FIT_START',len(train),len(mask),flush=True)
    model=fit_ranker(train,before=FREEZE_DATE,ridge=.01,use_pairs=True,max_iter=160,feature_mask=mask)
    del train
    gc.collect()
    assert model.fit_meta['training_last_day']<FREEZE_DATE
    serialized=model.to_dict()
    model_path=ROOT/'dt-r1-2024-frozen.private.json'
    with model_path.open('xb') as out:
        out.write(json.dumps(serialized,separators=(',',':'),allow_nan=False).encode()+b'\n')
        out.flush()
        os.fsync(out.fileno())
    model=RankModel.from_dict(json.loads(model_path.read_bytes()))
    print('FIT_COMPLETE',model.fit_meta['training_races'],model.fit_meta['iterations'],
          model.fit_meta['optimizer_converged'],serialized['model_sha256'],flush=True)
    path=ROOT/'dt-r1-2025-predictions.private.jsonl'
    month=Counter()
    status=Counter()
    with path.open('xb') as out:
        for day,cards,hist in parts(2025):
            for row in features(cards,builder):
                if row['history_evidence']['latest_history_day'] and row['history_evidence']['latest_history_day']>=day:
                    raise ValueError('HISTORY_TIME_LEAK')
                validate_prediction_inputs(row,model_meta=model.fit_meta)
                if row['day']<=model.fit_meta['training_last_day']:
                    raise ValueError('MODEL_TRAIN_WINDOW_LEAK')
                key=dict(race_id=row['race_id'],date=day,input_sha256=row['input_sha256'],
                         feature_input_sha256=row['feature_input_sha256'],
                         history_through=row['history_evidence']['latest_history_day'])
                hold=row['feature_status']
                result=dict(key,status=hold,trifecta=[],exacta=[])
                if hold=='READY':
                    ranking=model.distribution(row)
                    for market,field,k in [('trifectas','trifecta',12),('exactas','exacta',2)]:
                        result[field]=['-'.join(map(str,pick['cars'])) for pick in ranking[market][:k]]
                month[day[:7]]+=1
                status[hold]+=1
                out.write(json.dumps(result,separators=(',',':'),allow_nan=False).encode()+b'\n')
            # All predictions for the day have been written before consuming
            # this day's results, which can only affect later days.
            out.flush()
            builder.update_day(daily_truth(cards,hist))
            if day.endswith('-01'):
                print('FORECAST',day,sum(month.values()),round(time.monotonic()-started,2),flush=True)
        out.flush()
        os.fsync(out.fileno())
    receipt=dict(start='2025-01-01',end='2025-12-31',code_commit=os.environ['RACE_AI_DT_SOURCE_COMMIT'],
                 normalization_manifest_sha256=file_sha(ROOT/'source-manifest.json'),
                 model_sha256=serialized['model_sha256'],model_file_sha256=file_sha(model_path),
                 fit_meta={k:model.fit_meta[k] for k in ('training_first_day','training_last_day','training_races',
                     'no_top3_label','optimizer_converged','iterations','ridge','use_pairs')},
                 model_recipe='DT-R1 conditional ordered ranker, earlier-day history, agari and five-ability transforms; discovery held',
                 pre_cutoff_source_availability_authenticated=False,
                 model_uses_pre_cutoff_odds=False, payouts_excluded_before_freeze=True,
                 races_by_month=dict(month),status=dict(status), predictions_sha256=file_sha(path),
                 frozen_at=datetime.now(timezone.utc).isoformat(), runtime_seconds=round(time.monotonic()-started,2))
    (ROOT/'dt-r1-2025-freeze.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2)+'\n')
    print('FORECAST_FROZEN',json.dumps(receipt,ensure_ascii=False,separators=(',',':')),flush=True)


if __name__ == '__main__':
    main()
