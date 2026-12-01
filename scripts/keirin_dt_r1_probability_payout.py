"""Reconcile fixed-one DT-R1 tickets with their already authenticated payouts."""

from collections import Counter, defaultdict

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
EXACTA_FIELDS = {'present', 'valid_ordered_pair', 'matches_first_second', 'labelled_exacta'}


def _bind(store, row):
    rid = row['race_id']
    original = store.index['originals'].get(rid)
    revisions = store.index['results'].get(rid, ())
    require(original is not None and revisions and row['day'] == store.day and
            clock(original['cutoff_at']) == clock(row['cutoff_at']) and
            revisions[-1]['cipher_sha256'] == row['result_cipher_sha256'],
            'FIXED_ONE_PAYOUT_ORIGINAL_OR_RESULT')
    return original


def _read_result(store, original, row, private, now, *, include_exacta):
    rid = row['race_id']
    options = {'include_exacta_payment': True} if include_exacta else {}
    result = settle._result_row(store, rid, private, original, now,
        include_probability_evidence=True, include_trifecta_payment=True, **options)
    require(result['result_status'] == 'VERIFIED_NORMAL' and result['race_id'] == rid and
            result['day'] == row['day'], 'FIXED_ONE_PAYOUT_REPLAY')
    evidence = result['probability_evidence']
    require(evidence['cipher_sha256'] == row['result_cipher_sha256'] and
            all(clock(evidence[field]) == clock(row[field]) for field in ('official_result_observed_at', 'result_at')),
            'FIXED_ONE_PAYOUT_REPLAY')
    return result


def _trifecta_score(store, row, result):
    ticket, = row['selected_tickets']
    chosen = checked_cars(ticket['cars'], 3)
    winning = checked_cars(result['top3'], 3)
    require(type(row['hit']) is int and row['hit'] == int(chosen == winning), 'FIXED_ONE_PAYOUT_HIT')
    paid = result.get('trifecta_payouts_100yen')
    require((paid is not None) == store.index['results'][row['race_id']][-1]['monetary_complete'],
            'FIXED_ONE_PAYOUT_UNIT')
    return None if paid is None else _score([chosen], paid)


def _exacta_rows(packet, trifectas):
    from scripts.keirin_dt_r1_probability_rollup import SHARED_FIELDS

    rows = packet['markets']['exacta']['observations']
    keyed = {row['race_id']: row for row in rows}
    require(len(keyed) == len(rows) == len(trifectas) and all(
        tri['race_id'] in keyed and all(keyed[tri['race_id']][field] == tri[field]
            for field in ('day', *SHARED_FIELDS)) for tri in trifectas), 'FIXED_ONE_EXACTA_PAYOUT_BINDING')
    return keyed


def _exacta_score(row, result, totals, field_structure, holds_by_state):
    from race_ai.keirin_official_exacta_evidence import FIELD_NAME, STATES

    ticket, = row['selected_tickets']
    chosen = checked_cars(ticket['cars'], 2)
    winning = checked_cars(result['top3'], 3)[:2]
    hit = int(chosen == winning)
    require(type(row['hit']) is int and row['hit'] == hit, 'FIXED_ONE_EXACTA_PAYOUT_HIT')
    evidence = result['exacta_evidence']
    state = evidence['state']
    require(state in STATES, 'FIXED_ONE_EXACTA_PAYOUT_STATE')
    totals.update(pairs=1, forecast_hits=hit)
    for field, counts in evidence['fields'].items():
        require(FIELD_NAME.fullmatch(field) is not None and counts.keys() == EXACTA_FIELDS and
                all(type(n) is int and n in (0, 1) for n in counts.values()), 'FIXED_ONE_EXACTA_PAYOUT_STRUCTURE')
        field_structure[field].update(counts)
    if state != 'VERIFIED_EXACTA_PAYMENT':
        require('payouts_100yen' not in evidence, 'FIXED_ONE_EXACTA_PAYOUT_HOLD')
        holds_by_state[state] += 1
        return None
    paid = evidence['payouts_100yen']
    require(set(paid) == {winning} and type(paid[winning]) is int and 100 <= paid[winning] <= 10**9,
            'FIXED_ONE_EXACTA_PAYOUT_UNIT')
    return _score([chosen], paid)


def _add_score(totals, score):
    totals.update(priced=1, hits=int(score['first_hit']), stake=score['stake_yen'],
                  payout=score['payout_yen'], profit=score['virtual_profit_yen'])


def measure(packets, *, repo, owner_private_pem, now, include_exacta=False):
    """Price the same sealed probability-audit cohort, without producing forecasts."""
    require(packets.keys() == RESULTS.keys(), 'FIXED_ONE_PAYOUT_DAYS')
    measured_at = now()
    records.fetch_partial_head(repo, with_ancestry=True)
    totals, exacta_totals = Counter(), Counter()
    field_structure, holds_by_state = defaultdict(Counter), Counter()
    for day, commit in sorted(RESULTS.items()):
        packet = packets[day]
        rows = packet['markets']['trifecta']['observations']
        require(packet['safe_report']['result_archive_commit'] == commit and
                len(rows) == packet['safe_report']['scored_races'] and
                len(rows) == len({row['race_id'] for row in rows}), 'FIXED_ONE_PAYOUT_COHORT')
        exactas = _exacta_rows(packet, rows) if include_exacta else {}
        store = records.RecordStore(repo, day, index_commit=commit, reuse_owner_key=True)
        originals = {row['race_id']: _bind(store, row) for row in rows}
        records.prefetch_original_sources(store, originals)
        settle._prefetch_result_ciphers(store, originals)
        for row in rows:
            rid = row['race_id']
            totals['pairs'] += 1
            result = _read_result(store, originals[rid], row, owner_private_pem, measured_at,
                                  include_exacta=include_exacta)
            if include_exacta:
                exacta_score = _exacta_score(exactas[rid], result, exacta_totals, field_structure, holds_by_state)
                if exacta_score is not None:
                    _add_score(exacta_totals, exacta_score)
            score = _trifecta_score(store, row, result)
            if score is None:
                totals['missing_unit'] += 1
                continue
            _add_score(totals, score)
    report = dict(schema='DT_R1_FIXED_ONE_OFFICIAL_TRIFECTA_PAYOUT_V1',
        state='OFFICIAL_TRIFECTA_PAYOUT_MEASURED' if totals['priced'] else 'HOLD_OFFICIAL_TRIFECTA_PAYOUT_UNIT',
        market='trifecta', points_per_race=1, unit_yen=100, official_result_archive_commits=dict(RESULTS),
        forecast_result_pairs=totals['pairs'], monetary_scorable_races=totals['priced'],
        missing_official_payout_unit=totals['missing_unit'], hits=totals['hits'],
        stake_yen=totals['stake'], payout_yen=totals['payout'], virtual_profit_yen=totals['profit'],
        return_rate=totals['payout'] / totals['stake'] if totals['stake'] else None)
    if include_exacta:
        missing = sum(holds_by_state.values())
        require(exacta_totals['pairs'] == totals['pairs'] == exacta_totals['priced'] + missing,
                'FIXED_ONE_EXACTA_PAYOUT_DENOMINATOR')
        stake = exacta_totals['stake']
        state = ('HOLD_OFFICIAL_EXACTA_PAYOUT_EVIDENCE' if not stake else
                 'OFFICIAL_EXACTA_PAYOUT_PARTIAL' if missing else 'OFFICIAL_EXACTA_PAYOUT_MEASURED')
        report['official_exacta_payout'] = dict(schema='DT_R1_FIXED_ONE_OFFICIAL_EXACTA_PAYOUT_V1',
            state=state,
            market='exacta', points_per_race=1, unit_yen=100, official_result_archive_commits=dict(RESULTS),
            forecast_result_pairs=exacta_totals['pairs'], forecast_hits=exacta_totals['forecast_hits'],
            monetary_scorable_races=exacta_totals['priced'], unverified_official_payout=missing,
            missing_official_payout_unit=holds_by_state['HOLD_EXACTA_UNIT_UNVERIFIED'],
            hits=exacta_totals['hits'], holds_by_state=dict(holds_by_state), field_structure=dict(field_structure),
            stake_yen=stake, payout_yen=exacta_totals['payout'], virtual_profit_yen=exacta_totals['profit'],
            return_rate=exacta_totals['payout'] / stake if stake else None,
            virtual_roi=exacta_totals['profit'] / stake if stake else None)
    return report
