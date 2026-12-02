"""Measure source availability in retained official pre-race captures."""

from collections import Counter
import re
from unicodedata import normalize

from research.chatgpt_dt_r1.policy import check_race_day, clock

from .official import T15


_ALIASES = {
    'weather': ('weather', 'weathercode', 'weathercondition', 'tenko', 'tenki', '天候', '天気', '気象'),
    'temperature': ('temperature', 'airtemperature', 'temp', 'kion', '気温'),
    'humidity': ('humidity', 'relativehumidity', 'shitsudo', '湿度'),
    'rain': ('rain', 'rainfall', 'precipitation', 'kousuiryo', 'kosuiryo', '降水量', '雨量'),
    'wind_speed': ('windspeed', 'fusoku', 'fuusoku', '風速'),
    'wind_direction': ('winddirection', 'windfrom', 'fuko', 'fuukou', '風向', '風向き'),
    'observation_time': ('observedat', 'observedtime', 'observationtime', 'measurementat', '観測時刻', '観測日時'),
}
_FIELD = {name: field for field, aliases in _ALIASES.items() for name in aliases}
_UNIT_KEY = {
    'temperaturec': 'temperature', 'airtemperaturec': 'temperature', 'tempc': 'temperature',
    'humiditypct': 'humidity', 'humiditypercent': 'humidity', 'relativehumiditypercent': 'humidity',
    'rainmm': 'rain', 'rainfallmm': 'rain', 'precipitationmm': 'rain',
    'windspeedms': 'wind_speed', 'windspeedmps': 'wind_speed', 'windmps': 'wind_speed',
    'winddirectiondeg': 'wind_direction', 'windfromdeg': 'wind_direction',
}
_NUMERIC = r'[+-]?[0-9]+(?:\.[0-9]+)?'
_UNIT_TEXT = {field: re.compile(rf'{_NUMERIC}\s*(?:{unit})', re.IGNORECASE) for field, unit in {
    'temperature': r'°\s*C', 'humidity': r'%', 'rain': r'mm',
    'wind_speed': r'm/s', 'wind_direction': r'°|deg',
}.items()}
_LABEL = re.compile(r'^(' + '|'.join(sorted((key for key in _FIELD if not key.isascii()), key=len, reverse=True))
                    + r')(?=\s|:|\(|$)')
_NON_CONTENT = {'script', 'style', 'template', 'noscript'}


def _field_key(name):
    key = re.sub(r'[\s_/-]+', '', normalize('NFKC', name).casefold())
    for prefix in ('str', 'txt', 'num'):
        if key.startswith(prefix) and key[len(prefix):] in _FIELD:
            return key[len(prefix):]
    return key


def _observed_by(value, captured_at):
    try:
        return clock(value) <= captured_at
    except ValueError:
        return False


def _source_shape(document, embedded, captured_at):
    fields, labels, timed = set(), set(), set()
    pending = [embedded]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        if not isinstance(item, dict):
            continue
        unit_values = set()
        known_timestamp = False
        for name, value in item.items():
            key = _field_key(name)
            field = _UNIT_KEY.get(key) or _FIELD.get(key)
            if field == 'observation_time':
                known_timestamp |= _observed_by(value, captured_at)
            elif field is not None:
                fields.add(field)
                value_text = normalize('NFKC', value).strip() if type(value) is str else ''
                if ((key in _UNIT_KEY and (type(value) in (int, float) or re.fullmatch(_NUMERIC, value_text)))
                        or (field in _UNIT_TEXT and _UNIT_TEXT[field].fullmatch(value_text))):
                    unit_values.add(field)
            if isinstance(value, (dict, list)):
                pending.append(value)
        if known_timestamp:
            timed.update(unit_values)

    non_content = set()
    for node in document.nodes:
        if node.tag in _NON_CONTENT or node.parent in non_content:
            non_content.add(node)
            continue
        for part in node.parts:
            if isinstance(part, str):
                label = _LABEL.match(normalize('NFKC', part).strip())
                if label:
                    labels.add(_FIELD[label[1]])
    # A shape is a lead for checking source and field semantics. It contributes
    # no weather observation, even if one object contains units and a clock.
    return dict(races_with_structured_fields=fields, races_with_static_labels=labels,
                races_with_unit_and_observation_candidates=timed)


def _captures(receipt, payload, snapshot, verified_at):
    from race_ai.keirin_official_form_history import _aware

    args = payload['baseline_arguments']['card_arguments']
    source = snapshot['cutoff_source']
    detail_at = _aware(args['detail_observed_at'])
    list_at = _aware(args['list_observed_at'])
    if (source['bytes_sha256'] != args['detail_sha256'] or
            not list_at <= detail_at == clock(source['captured_at']) <= clock(snapshot['as_of']) <= verified_at):
        raise ValueError('GORICAL_WEATHER_CAPTURE_BINDING')
    captures = {}
    for kind, at in (('detail', detail_at), ('list', list_at)):
        source_sha = args[kind + '_sha256']
        document = receipt._body(args[kind + '_raw'], source_sha)
        captures[kind] = (source_sha, document, receipt._embedded(document), at)
    return captures


def _range(values):
    return [min(values), max(values)] if values else None


def _distance_report(distances, holds):
    beyond_two_laps = [round(distance - 2 * circumference, 3) for distance, _, circumference in distances
                       if circumference is not None]
    return dict(verified_races=len(distances), holds=dict(holds),
                scheduled_lap_counts=dict(Counter(laps for _, laps, _ in distances)),
                scheduled_races_over_two_laps=sum(laps > 2 for _, laps, _ in distances),
                distance_m_range=_range([distance for distance, _, _ in distances]),
                races_with_timely_nominal_geometry=len(beyond_two_laps),
                distance_beyond_two_laps_m_range=_range(beyond_two_laps))


def run_weather_audit(repo, day, index_commit, private_pem, *, count=96, include_race_distance=False):
    """Re-admit originals at one Git pin and emit allowlisted counts only."""
    from race_ai import keirin_official_nationwide_records as records
    from race_ai import keirin_official_sp_receipt as receipt
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient

    if not private_pem or not index_commit or type(count) is not int or not 1 <= count <= 96:
        raise ValueError('GORICAL_WEATHER_OWNER_KEY_AND_PINNED_BOUNDED_SAMPLE_REQUIRED')
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    ids = sorted(store.index['originals'])
    client, cache = GitHubEvidenceClient(), {}
    coverage = Counter(saved_originals=len(ids), attempted=min(len(ids), count), audited_races=0,
                       source_proof_or_read_held=0, source_verified_after_t15=0, capture_binding_held=0)
    counts = {kind: {metric: Counter() for metric in ('races_with_structured_fields', 'races_with_static_labels',
        'races_with_unit_and_observation_candidates')} for kind in ('detail', 'list')}
    source_pages = {kind: set() for kind in counts}
    venues = set()
    if include_race_distance:
        from research.chatgpt_dt_r1.venues import VenueStore
        from .race_distance import RaceDistanceHold, scheduled_race_distance

        venue_geometry = VenueStore.load()
        distances, distance_holds = [], Counter()
    records.prefetch_original_sources(store, ids[:count])
    for rid in ids[:count]:
        meta = store.index['originals'][rid]
        try:
            payload = store.read(meta, private_pem)
            admitted, _ = records.admit_original(store, payload, private_pem, origin_client=client, packet_cache=cache)
        except (KeyError, TypeError, ValueError, OSError):
            coverage['source_proof_or_read_held'] += 1
            continue
        try:
            snapshot = admitted['snapshot']
            proof = admitted['origin_receipts']['baseline_origin']
            cutoff, verified_at = clock(meta['cutoff_at']), clock(proof['latest_server_evidence_at'])
            check_race_day(day, meta['cutoff_at'])
            if (not rid == meta['race_id'] == payload['race_id'] == admitted['race_id'] == snapshot['race_id']
                    == proof['race_id'] or snapshot != payload['snapshot'] or
                    proof['state'] != 'GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED' or
                    not cutoff == clock(snapshot['published_cutoff_at']) == clock(proof['official_cutoff_at'])):
                raise ValueError('GORICAL_WEATHER_RACE_BINDING')
            if verified_at > cutoff - T15:
                coverage['source_verified_after_t15'] += 1
                continue
            captures = _captures(receipt, payload, snapshot, verified_at)
            shapes = {kind: _source_shape(document, embedded, at)
                      for kind, (_, document, embedded, at) in captures.items()}
        except (KeyError, TypeError, ValueError, OSError):
            coverage['capture_binding_held'] += 1
            continue
        coverage['audited_races'] += 1
        venues.add(rid[8:10])
        for kind, (source_sha, _, _, _) in captures.items():
            source_pages[kind].add(source_sha)
            for metric, fields in shapes[kind].items():
                counts[kind][metric].update(fields)
        if include_race_distance:
            _, detail, _, _ = captures['detail']
            try:
                distance_m, laps = scheduled_race_distance(detail, rid)
            except RaceDistanceHold as error:
                distance_holds[error.stage] += 1
            else:
                geometry = venue_geometry.features(rid[8:10], day, (cutoff - T15).isoformat())
                distances.append((distance_m, laps, geometry['venue_circumference_m']))
    report = dict(schema='GORICAL_OFFICIAL_WEATHER_SOURCE_AUDIT_V1', scope='SOURCE_AVAILABILITY_AUDIT',
                  day=day, archive_commit=store.head, coverage=dict(coverage, audited_venues=len(venues)),
                  admitted_weather_inputs=0, **{kind: dict(totals, unique_source_pages=len(source_pages[kind]))
                                                for kind, totals in counts.items()})
    if include_race_distance:
        report['programmed_distance'] = _distance_report(distances, distance_holds)
    return report
