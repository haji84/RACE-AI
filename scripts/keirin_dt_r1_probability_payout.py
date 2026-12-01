"""Reconcile fixed-one DT-R1 tickets with their already authenticated payouts."""

from collections import Counter

from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_form_fall_blind_pdca import _score
from research.chatgpt_dt_r1.policy import checked_cars, clock, require
from scripts import keirin_dt_r1_future_settle as settle


RESULTS = {
    '2026-11-28': '9cc627f937f13999a91ce40c8ea11ac880c10c69',
    '2026-11-29': 'b5bbd1b8070fa2dd4606cd819dde81a9c9b3fa52',
    '2026-11-30': 'defebc0330d3b25a9e613b2ee8c0ff6510201697',
    '2026-12-01': '6bd3df49ad48a04a6a0cd0360931f4b3c51c6fa2',
}


def _bind(store, row):
    rid = row['race_id']
    original = store.index['originals'].get(rid)
    revisions = store.index['results'].get(rid, ())
    require(original is not None and revisions and row['day'] == store.day and
            clock(original['cutoff_at']) == clock(row['cutoff_at']) and
            revisions[-1]['cipher_sha256'] == row['result_cipher_sha256'],
            'FIXED_ONE_PAYOUT_ORIGINAL_OR_RESULT')
    return original


def _read_trifecta_score(store, original, row, private, now):
    rid = row['race_id']
    result = settle._result_row(store, rid, private, original, now,
        include_probability_evidence=True, include_trifecta_payment=True)
    require(result['result_status'] == 'VERIFIED_NORMAL' and result['race_id'] == rid and
            result['day'] == row['day'], 'FIXED_ONE_PAYOUT_REPLAY')
    evidence = result['probability_evidence']
    require(evidence['cipher_sha256'] == row['result_cipher_sha256'] and
            all(clock(evidence[field]) == clock(row[field]) for field in ('official_result_observed_at', 'result_at')),
            'FIXED_ONE_PAYOUT_REPLAY')
    ticket, = row['selected_tickets']
    chosen = checked_cars(ticket['cars'], 3)
    winning = checked_cars(result['top3'], 3)
    require(type(row['hit']) is int and row['hit'] == int(chosen == winning), 'FIXED_ONE_PAYOUT_HIT')
    paid = result.get('trifecta_payouts_100yen')
    require((paid is not None) == store.index['results'][rid][-1]['monetary_complete'],
            'FIXED_ONE_PAYOUT_UNIT')
    return None if paid is None else _score([chosen], paid)


def measure(packets, *, repo, owner_private_pem, now):
    """Price the same sealed probability-audit cohort, without producing forecasts."""
    require(packets.keys() == RESULTS.keys(), 'FIXED_ONE_PAYOUT_DAYS')
    measured_at = now()
    records.fetch_partial_head(repo, with_ancestry=True)
    totals = Counter()
    for day, commit in sorted(RESULTS.items()):
        packet = packets[day]
        rows = packet['markets']['trifecta']['observations']
        require(packet['safe_report']['result_archive_commit'] == commit and
                len(rows) == packet['safe_report']['scored_races'] and
                len(rows) == len({row['race_id'] for row in rows}), 'FIXED_ONE_PAYOUT_COHORT')
        store = records.RecordStore(repo, day, index_commit=commit, reuse_owner_key=True)
        originals = {row['race_id']: _bind(store, row) for row in rows}
        records.prefetch_original_sources(store, originals)
        settle._prefetch_result_ciphers(store, originals)
        for row in rows:
            totals['pairs'] += 1
            score = _read_trifecta_score(store, originals[row['race_id']], row, owner_private_pem, measured_at)
            if score is None:
                totals['missing_unit'] += 1
                continue
            totals.update(priced=1, hits=int(score['first_hit']), stake=score['stake_yen'],
                          payout=score['payout_yen'], profit=score['virtual_profit_yen'])
    return dict(schema='DT_R1_FIXED_ONE_OFFICIAL_TRIFECTA_PAYOUT_V1',
        state='OFFICIAL_TRIFECTA_PAYOUT_MEASURED' if totals['priced'] else 'HOLD_OFFICIAL_TRIFECTA_PAYOUT_UNIT',
        market='trifecta', points_per_race=1, unit_yen=100, official_result_archive_commits=dict(RESULTS),
        forecast_result_pairs=totals['pairs'], monetary_scorable_races=totals['priced'],
        missing_official_payout_unit=totals['missing_unit'], hits=totals['hits'],
        stake_yen=totals['stake'], payout_yen=totals['payout'], virtual_profit_yen=totals['profit'],
        return_rate=totals['payout'] / totals['stake'] if totals['stake'] else None)
