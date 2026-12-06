"""Admit verified starter-only cards for a separate DT-R1 result-blind study."""

from datetime import timedelta

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_line_hold_evidence as line_hold
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_public_two_source_normalizer import _style

from . import official_inputs
from .abilities import augment_abilities
from .admission import _lines, _riders
from .agari import augment_agari
from .context import augment_features
from .data import _number, input_digest
from .pipeline import forecast_row
from .policy import check_race_day, checked_sha, clock, digest


SCHEMA = 'DT_R1_OFFICIAL_LINE_HOLD_INPUT_V1'
READER_STATE = 'SECOND_RUNNER_LINE_HOLD_REGISTRY_SHA_CONFIRMED'
RACE_CLASS = {'CHALLENGE': 'A3', 'A1_A2': 'A12', 'S': 'S'}
MARGIN = timedelta(minutes=15)


def _need(ok, code):
    if not ok:
        raise ValueError('DT_R1_LINE_HOLD_' + code)


def restore_cards(current, producer_run, private, *, client, now, fresh_source_commit=None,
                  include_contest_layout=False):
    """Use the protected producer and independent ciphertext readback to pin one registry."""
    pair = client.read_run_bundle(producer_run, policy=records.POLICY,
                                  **({'attempt': 1} if fresh_source_commit is not None else {}))
    producer = origin._bundle(pair['producer'], role='producer', policy=records.POLICY)
    reader = origin._bundle(pair['readback'], role='readback', policy=records.POLICY)
    _need(str(producer['run_id']) == str(reader['run_id']) == producer_run and
          producer['commit'] == reader['commit'] and producer['job_id'] != reader['job_id'] and
          producer['completed_at'] <= reader['started_at'] <= reader['completed_at'] <= now and
          (not producer['runner_id'] or not reader['runner_id'] or producer['runner_id'] != reader['runner_id']),
          'INDEPENDENT_READER_LINEAGE')
    if fresh_source_commit is not None:
        _need(producer['commit'] == fresh_source_commit, 'NOTIFIED_SOURCE_COMMIT')
    p, r = producer['report'], reader['report']
    count, fresh = p['unadmitted_line_cards_archived'], p['new_unadmitted_line_cards_archived']
    pin, cipher = p['line_hold_registry_archive_commit'], p['line_hold_registry_cipher_sha256']
    _need(p['day_jst'] == r['day_jst'] == current.day and type(count) is type(fresh) is int and
          1 <= fresh <= min(8, count) and count <= records.MAX_RACES and archive.COMMIT.fullmatch(pin) and
          r.get('line_hold_registry') == dict(state=READER_STATE, producer_run_id=producer_run,
                    archive_commit=pin, cipher_sha256=checked_sha(cipher), total=count), 'READBACK_BINDING')
    status, _ = archive._cmd(current.repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, current.head,
                             okay=True)
    _need(status == 0, 'ARCHIVE_ANCESTRY')
    store = records.RecordStore(current.repo, current.day, index_commit=pin, reuse_owner_key=True)
    meta = store.index['registry']
    _need(type(meta) is dict and meta['cipher_sha256'] == cipher and meta['producer_run_id'] == producer_run and
          meta['producer_commit'] == producer['commit'] and
          producer['started_at'] <= clock(meta['observed_at']) <= producer['completed_at'], 'REGISTRY_LINEAGE')
    payload = store.read(meta, private)
    registry = records.replay_registry(payload)
    source_cards = payload['unadmitted_line_evidence']
    _need(clock(payload['observed_at']) == clock(meta['observed_at']) and type(source_cards) is dict and
          len(source_cards) == count and set(source_cards) <= set(registry['registered_race_ids']) and
          len(registry['registered_race_ids']) == p['registered_races'], 'REGISTRY_PARTITION')
    proof = dict(store_sha=pin, readback_at=reader['completed_at'].isoformat(), capture_run_id=producer_run,
                 producer_zip_sha256=producer['archive_sha256'], readback_zip_sha256=reader['archive_sha256'],
                 registry_cipher_sha256=cipher)
    verified, held = {}, 0
    projection = {'include_contest_layout': True} if include_contest_layout else {}
    for rid, source in sorted(source_cards.items()):
        # A normally admitted card continues through its existing first-original path.
        if rid in current.index['originals']:
            continue
        try:
            card = line_hold.verify(source, now=clock(meta['observed_at']), **projection)
            if fresh_source_commit is not None and clock(source['validated_at']) < producer['started_at']:
                continue
            _need(card['race_id'] == rid and reader['completed_at'] <= clock(card['official_cutoff_at']) - MARGIN,
                  'CARD_WITNESS_CLOCK')
        except (ValueError, KeyError, TypeError, OSError):
            held += 1
            continue
        receipt = digest(dict(proof, race_id=rid, source_sha256=card['source_sha256'], line_status=card['line_status']))
        verified[rid] = (card, dict(proof, receipt_sha256=receipt))
    return verified, held


def _target(card, proof, *, prediction_at):
    race_id = card['race_id']
    day = f'{race_id[:4]}-{race_id[4:6]}-{race_id[6:8]}'
    cutoff, observed = card['official_cutoff_at'], card['source_observed_at']
    check_race_day(day, cutoff)
    _need(card['competition'] in RACE_CLASS and card['lines_known'] is False and card['lines_applicable'] is True
          and card['line_status'] in ('MISSING', 'CONTESTED') and card['line_groups'] == [] and
          card['published_line_groups'] == [], 'SOURCE_SCOPE')
    _need(clock(observed) <= clock(proof['readback_at']) <= clock(prediction_at) <= clock(cutoff) - MARGIN,
          'SOURCE_OR_PREDICTION_CLOCK')
    raw_riders = card['riders']
    starter = dict(race_id=race_id, source_at=observed,
                  riders=[dict(number=row['car'], registration=row['registration_id']) for row in raw_riders])
    snapshot = dict(cutoff_source=dict(captured_at=observed), line_groups=[], line_status=card['line_status'],
                    riders=[dict(car=row['car'], athlete_id=row['registration_id'], style=_style(row['style_raw']),
                        competition_points=_number(row['score_raw'], 0, 150, positive=True),
                        b_count=_number(row['statistics_raw']['backCnt'], 0, 200)) for row in raw_riders])
    riders = _riders(snapshot, starter, race_id)
    race_class = RACE_CLASS[card['competition']]
    target = dict(race_id=race_id, day=day, venue_code=race_id[8:10], race_class=race_class,
        race_type=card['round_stage_raw'], meeting_grade=None, field_size=len(riders), field_supported=True,
        riders=riders, cutoff_at=cutoff, published_cutoff_at=cutoff, cohort='prospective',
        available_at=observed, source_available_at=observed, source_sha256=checked_sha(card['source_sha256']),
        source_sha256s=[card['source_sha256']], context_as_of=prediction_at, source_projection_schema=SCHEMA,
        source_attestation_sha256=checked_sha(proof['receipt_sha256']), source_verified_at=proof['readback_at'],
        identity_scope=official_inputs.IDENTITY_NAMESPACE, pre_cutoff_authenticated=True,
        source_available_at_verified=True, source_admission_status='ADMITTED',
        finish=None, top3=None, result_rows=[], result_status='PENDING', result_at=None,
        official_result_authenticated=False, result_admission_status='NOT_REQUESTED', production_promoted=False)
    target.update(_lines(snapshot, [row['car'] for row in riders], race_class))
    target['input_sha256'] = input_digest(target)
    return target


def forecast_target(target, prediction_at, model, venues, *, history=None):
    """In the authenticated adapter, reuse official seven-day history and frozen feature semantics."""
    arguments = history._arguments_for_target(target, prediction_at) if history is not None else {}
    row = official_inputs._prepare_verified_target(target, prediction_at=prediction_at, **arguments)
    _need(all(clock(venue.retrieved_at) <= clock(prediction_at) for venue in venues.records), 'FUTURE_CONTEXT')
    row = augment_abilities(augment_agari(augment_features([row], venue_store=venues, as_of=prediction_at,
        allow_current_geometry_assumption=False)))[0]
    _need(tuple(row['feature_names']) == model.feature_names and not row['result_rows'], 'FEATURE_SCHEMA')
    return forecast_row(model, row, prediction_at=prediction_at if target['cohort'] == 'prospective' else None)
