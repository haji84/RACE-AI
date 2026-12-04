"""Apply a retained research-only calibration decision to compatible frozen originals."""

from collections import Counter, defaultdict

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock

from .evolution import ordered_half_count_score_inputs, ordered_mc_calibration_study
from .freeze import _git_pin, _utc
from .model import MODEL_VERSION, SimulationConfig
from .replay import JST, _scores, _summarize
from .settlement import OfficialResultClockPending, T15, _official_finish, _official_lookups, _ordered_trial_score, _verified_payload


_LAWS = {
    'RESEARCH_ORDERED_MC_ADOPTED': 'half_count',
    'RESEARCH_ORDERED_MC_RETAINED': 'half_count',
    'RESEARCH_ORDERED_MC_ROLLED_BACK': 'current',
}


def _selection(selection, day, at):
    study = ordered_mc_calibration_study()
    try:
        law = selection['selected_law']
        decided = clock(selection['decision_at'])
        commit = _git_pin(selection['review_archive_commit'])
        last_day = checked_day(selection['study_last_day'])
        checked_sha(selection['review_evidence_sha256'])
        if (law not in ('half_count', 'current') or _LAWS.get(selection['state']) != law
                or selection['operational_model_changed'] is not False
                or selection['study_sha256'] != study['study_sha256'] or selection['study_last_day'] != study['last_day']
                or not last_day < day <= at.astimezone(JST).date()
                or decided.astimezone(JST).date() <= last_day or decided > at):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError('GORICAL_RETAINED_ORDERED_MC_SELECTION') from None
    return law, decided, commit


def run_retained_ordered_mc_replay(repo, day, pin, private_pem, verified_records, selection, *, at):
    """Read and score a research comparison without altering the original forecast."""
    day_iso = checked_day(day)
    at = _utc(at)
    pin = _git_pin(pin)
    if type(private_pem) is not bytes or not private_pem:
        raise ValueError('GORICAL_RETAINED_ORDERED_MC_OWNER_KEY_REQUIRED')
    law, decided, review_pin = _selection(selection, day_iso, at)
    holds, grouped = Counter(), defaultdict(list)
    for record in verified_records:
        try:
            row, raw, proof = record
            row, payload = _verified_payload(row, raw, proof, day, private_pem)
            race_id = payload['race_id']
            if clock(proof['latest_server_evidence_at']) > at:
                holds['origin_after_replay_clock'] += 1
                continue
        except (KeyError, OSError, TypeError, ValueError):
            holds['origin_or_cipher_held'] += 1
            continue
        grouped[race_id].append((row, proof, payload))

    compatible, ancestors = [], {}
    fixed = SimulationConfig().forecast_config()
    for race_id, inputs in sorted(grouped.items()):
        if len(inputs) != 1:
            holds['duplicate_verified_race'] += len(inputs)
            continue
        row, proof, payload = inputs[0]
        if decided >= clock(row['cutoff_at']) - T15:
            holds['review_not_known_by_t15'] += 1
            continue
        if decided > clock(payload['input_at']):
            holds['review_after_frozen_input'] += 1
            continue
        frozen = row['archive_commit']
        if frozen not in ancestors:
            try:
                status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                         review_pin, frozen, okay=True)
            except (OSError, ValueError):
                status = None
            ancestors[frozen] = status
        if ancestors[frozen] == 1:
            holds['review_not_in_frozen_archive'] += 1
            continue
        if ancestors[frozen] != 0:
            holds['review_frozen_archive_unavailable'] += 1
            continue
        forecast = payload['forecast']
        candidate = None
        if law == 'half_count':
            try:
                if forecast['model_version'] != MODEL_VERSION or forecast['config'] != fixed:
                    raise ValueError
                candidate = ordered_half_count_score_inputs(forecast)
            except (KeyError, TypeError, ValueError):
                holds['selected_law_held'] += 1
                continue
        compatible.append((row, proof, payload, candidate))

    current, selected = defaultdict(list), defaultdict(list)
    race_evidence = []
    if compatible:
        store = official.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)
        if store.day != day or store.head != pin:
            raise ValueError('GORICAL_RETAINED_ORDERED_MC_OFFICIAL_INDEX_BINDING')
        if any(clock(item['observed_at']) >= at for versions in store.index['results'].values() for item in versions):
            raise OfficialResultClockPending('GORICAL_FUTURE_RESULT_CLOCK_PENDING')
        lookup, _, _ = _official_lookups(store, private_pem, at)
        for row, proof, payload, candidate in compatible:
            reason, _, revision, admitted = _official_finish(payload, lookup, at)
            if admitted is None:
                holds[reason] += 1
                continue
            truth, _, _ = admitted
            forecast = payload['forecast']
            try:
                if set(forecast['marginals']) != {str(rider['number']) for rider in truth['entrants']}:
                    raise ValueError
                baseline = _scores(forecast, truth['finish'], truth['back_leader'])
            except (ArithmeticError, KeyError, TypeError, ValueError):
                holds['forecast_distribution_held'] += 1
                continue
            matched = baseline
            if candidate is not None:
                paired = _ordered_trial_score(payload, candidate, truth, baseline)
                if paired is None:
                    holds['selected_law_scoring_held'] += 1
                    continue
                matched = paired[0]
            for market in baseline:
                current[market].append(baseline[market])
                selected[market].append(matched[market])
            race_evidence.append(dict(origin_evidence_sha256=proof['evidence_sha256'],
                                      forecast_cipher_sha256=row['cipher_sha256'],
                                      official_original_sha256=payload['source_record_sha256'],
                                      official_result_revision_sha256=revision))
    return dict(eligible_originals=len(compatible), scored=len(race_evidence), holds=dict(sorted(holds.items())),
                selected_scores={market: _summarize(rows) for market, rows in sorted(selected.items())},
                current_scores={market: _summarize(rows) for market, rows in sorted(current.items())},
                race_evidence=race_evidence)
