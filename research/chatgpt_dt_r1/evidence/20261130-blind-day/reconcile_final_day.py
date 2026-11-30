"""Combine the established unique-order study and one corroborated dead heat."""
import json
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
import sys

root=Path(sys.argv[1])
normal_name, public_name, detail_name = sys.argv[2:5]

def read(name):
    raw=(root/(name+'.json')).read_bytes()
    return json.loads(raw),sha256(raw).hexdigest()

public,public_sha=read(public_name)
detail,detail_sha=read(detail_name)
normal,normal_sha=read(normal_name)
tie,tie_sha=read('kokura-tenth-dead-heat')
coverage,coverage_sha=read('full-registry-coverage')
if public['scored_races']!=34 or normal['scored_races']!=34:
    raise ValueError(f"day still incomplete: public unique {public['scored_races']}, protected unique {normal['scored_races']}")
assert coverage['registered_races']==coverage['combined_forecasts']==normal['registered_races']==public['registered_races']==35
assert normal['target_results_read_before_forecast']==coverage['target_results_read_before_forecast']==0
assert len({public['day_jst'],normal['day_jst'],coverage['day_jst'],tie['day_jst']})==1
assert normal['scored_by_source']=={'official_30':29,'public_two_source_5':5}
assert normal['adaptive_trifecta']['hits']==public['adaptive_hits']
assert normal['trifecta']['1']['hits']==public['public_first_trifecta_hits']
assert detail['public_score_sha256']==public_sha and detail['scored']==34
assert detail['forecast_pin']==public['publication_pin']==tie['freeze_public_pin']
assert detail['result_pin']==public['result_pin']
assert tie['forecast_sha256']==public['forecast_sha256']
assert tie['one_scored_race'] is True and tie['top_one_correct'] is True
assert {urlsplit(url).netloc for url in tie['source_urls']}=={'keirin.kdreams.jp','keirin.netkeiba.com'}
assert tie['race_id'] == '202611308110'
assert tie['finish_state'] == 'THIRD_PLACE_DEAD_HEAT' and len(tie['winning_trifectas']) == 2
observer, observer_sha = read('kokura-tenth-official-observer')
archive_readback = tie['official_result_archive_readback']
assert archive_readback['monetary_complete'] is True
assert archive_readback['observer_receipt_sha256'] == observer_sha
assert archive_readback['workflow_run_id'] == observer['workflow_run_id']
assert observer['publication_acks'] == 1 and observer['source_lease_finish_failed'] is False
assert all(not (row['venue']=='小倉' and row['race_number']==10) for row in detail['hit_races'])
assert len({tuple(row['order']) for row in tie['matching_forecast_tickets']})==2
assert min(row['ticket_rank'] for row in tie['matching_forecast_tickets'])==1
assert public['scored_adaptive_points']+tie['forecast_points']==coverage['adaptive_total_points']==177
venues=detail['by_venue']
venues['小倉']['scored']+=1
venues['小倉']['scored_points']+=tie['forecast_points']
venues['小倉']['trifecta_hits']+=1
venues['小倉']['trifecta_first_hits']+=1
assert all(row['scored']==row['forecast'] for row in venues.values())
hit_races=detail['hit_races']+[
    {'venue':'小倉','race_number':10,'forecast_points':tie['forecast_points'],'first_pick_correct':True,
     'winning_forecast_points':len(tie['matching_forecast_tickets'])}]
assert sum(row['trifecta_hits'] for row in venues.values())==len(hit_races)==public['adaptive_hits']+1
assert sum(row['trifecta_first_hits'] for row in venues.values())==public['public_first_trifecta_hits']+1
virtual_public=detail['hypothetical_public_trifecta']
virtual_stake=virtual_public['virtual_stake_yen']+100*tie['forecast_points']
virtual_payout=virtual_public['agreed_payout_yen']+sum(row['published_payout_yen_per_100'] for row in tie['matching_forecast_tickets'])
assert virtual_stake==17700
result=dict(schema='DT_R1_20261130_PUBLIC_TICKETS_35_RACES_VERIFIED_V1',
            day_jst=public['day_jst'], registered_races=35, forecast_races=35, verified_races=35,
            target_results_read_before_forecast=0, adaptive_total_points=177,
            public_automatic_unique_order_races=34, independently_checked_dead_heat_races=1,
            adaptive_trifecta=dict(hits=public['adaptive_hits']+1,scored=35,rate=(public['adaptive_hits']+1)/35),
            first_trifecta=dict(hits=public['public_first_trifecta_hits']+1,scored=35,rate=(public['public_first_trifecta_hits']+1)/35),
            declared_unique_order_fixed={'scored_races':34,'trifecta':normal['trifecta'],'exacta':normal['exacta']},
            by_venue=venues, hit_races=hit_races, publication_pin=public['publication_pin'],
            public_result_pin=public['result_pin'], official_result_archive=normal['official_result_archive'],
            protected_workflow_runs=normal['protected_workflow_runs'],
            hypothetical_public_trifecta=dict(yen_per_forecast_point=100,virtual_stake_yen=virtual_stake,
                                              agreed_payout_yen=virtual_payout,gross_return_rate=virtual_payout/virtual_stake),
            evidence_sha256=dict(unique_order=normal_sha,public_score=public_sha,public_detail=detail_sha,dead_heat=tie_sha,
                                 full_forecast_coverage=coverage_sha))
print(json.dumps(result,ensure_ascii=False,indent=2,sort_keys=True))
