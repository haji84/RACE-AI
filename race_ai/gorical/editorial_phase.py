"""Read-only, preregistered final-home study using verified official race archives."""

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import timedelta
from hashlib import sha256
from statistics import mean
from unicodedata import normalize

from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore
from scripts.keirin_public_rider_projection import project_sp_starter_row

from .model import SimulationConfig, predict
from .official import T15, _source_bundle, official_history_record
from .replay import race_metrics, seed_for

SCHEMA = 'GORICAL_OFFICIAL_EDITORIAL_PHASE_AUDIT_V1'
DAY = '2026-11-21'
INDEX = 'b8c49981f8140afe32b83d74371755fc4fddfaf7'
PHASE = 'FINAL_HOME'
ARTICLE_SHA = '092a3652ae93a902792d14a2c591e586c547ce2597dd9ea29b8dfc179f24aa0e'
REGISTRATION_SHA = '8d59f6219ee5761a729f9a0c9d052e055f8a02799cdede832e147a893f666d56'


@dataclass(frozen=True)
class EditorialCase:
    race_id: str
    section_sha256: str
    original_sha256: str
    result_sha256: str
    leader_sha256: str
    winner_sha256: str


# Official Keirin Festival day 4. An editorial continuity inference is not a video timestamp.
CASES = (
    EditorialCase(
        race_id='202611218108',
        section_sha256='3ca70579b2ab93fb87264c1891dd95a4056288f2076d44eac2fa4f89d4b9274d',
        original_sha256='cbbace8fe5a7bbc54fbac4d10241e9b91dcc65835378c32a3d8bc6d63c7854e6',
        result_sha256='f652dd103b7d94eafdf3e03e8dce20c24a207362d581bcaa3d9343f8e03c069b',
        leader_sha256='346830052193d4d5ec912b6b9e2df8eba768251727f7f8be56ad6b7275755e9b',
        winner_sha256='da5188613983fe4b428d840fa4e2e7af21877b4640f372bfd4758d190ca50d9d',
    ),
    EditorialCase(
        race_id='202611218111',
        section_sha256='b024c03221a2dccc8acec895d17953324fc22f91d39cb17895b3ef3939586b5b',
        original_sha256='06bd809e12aab59d822a03c05754388a2fe6ea70fd10fe5d470940e0ebb6fb70',
        result_sha256='2ae04b9b415202fa0d927019c43166eb6c3f895c7726508f78c9423a28f57c8a',
        leader_sha256='3f54eb7a599b526d22aa5f4343615a4071369fdb472eed8c8cad74da4aeb26f7',
        winner_sha256='3f54eb7a599b526d22aa5f4343615a4071369fdb472eed8c8cad74da4aeb26f7',
    ),
)


def _editorial_leader(case, inputs, finish):
    args = inputs.comparison_args
    roster = project_sp_starter_row(args['payload']['baseline_arguments']['card_arguments'],
                                    args['original']['snapshot'])
    riders = roster['riders']
    identities = {rider['number']: 'official:' + rider['registration'] for rider in riders}
    expected = {rider['number']: rider['rider_id'] for rider in inputs.card['entrants']}
    if (roster['race_id'] != case.race_id or len(riders) != len(identities) or identities != expected
            or len(finish) != len(identities) or set(finish) != identities.keys()):
        raise ValueError('GORICAL_EDITORIAL_ROSTER_LINKAGE')
    by_name = {}
    for rider in riders:
        compact = ''.join(normalize('NFKC', rider['name']).split())
        name_hash = sha256(compact.encode()).hexdigest()
        if not compact or name_hash in by_name:
            raise ValueError('GORICAL_EDITORIAL_AMBIGUOUS_NAME')
        by_name[name_hash] = rider['number']
    if by_name.get(case.winner_sha256) != finish[0] or case.leader_sha256 not in by_name:
        raise ValueError('GORICAL_EDITORIAL_RESULT_LINKAGE')
    return by_name[case.leader_sha256]


def run_editorial_phase_audit(repo, day, index_commit, private_pem):
    """Forecast at T−15, then score only the full fixed pair and emit no individual rows."""
    if (day, index_commit) != (DAY, INDEX) or not private_pem:
        raise ValueError('GORICAL_EDITORIAL_REQUIRES_REGISTERED_PAIR_AND_OWNER_KEY')
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    client, cache = GitHubEvidenceClient(), {}
    venues = VenueStore.load()
    config = SimulationConfig()
    pinned = {case.race_id: store.index['originals'][case.race_id] for case in CASES
              if store.index['originals'].get(case.race_id, {}).get('evidence_sha256') == case.original_sha256}
    records.prefetch_original_sources(store, tuple(pinned))
    holds, forecasts = Counter(), []
    holds['pinned_original_held'] += len(CASES) - len(pinned)
    for case in CASES:
        original = pinned.get(case.race_id)
        if original is None:
            continue
        at = (clock(original['cutoff_at']) - T15).isoformat()
        try:
            inputs = _source_bundle(store, case.race_id, private_pem=private_pem, client=client,
                                    cache=cache, reader=reader, venues=venues, at=at)
        except (KeyError, TypeError, ValueError, OSError):
            holds['official_source_or_history_held'] += 1
            continue
        prediction = predict(inputs.card, inputs.history, seed=seed_for(case.race_id), config=config)
        forecasts.append((case, original, inputs, prediction))

    scores, uniform, bindings = [], [], []
    for case, original, inputs, prediction in forecasts:
        versions = store.index['results'].get(case.race_id, [])
        if [revision['evidence_sha256'] for revision in versions] != [case.result_sha256]:
            holds['pinned_result_held'] += 1
            continue
        try:
            scored_at = clock(versions[0]['observed_at']) + timedelta(microseconds=1)
            row = reader._latest(store, original, versions, scored_at)
            if (not row or row['race_id'] != case.race_id
                    or row['source_original_evidence_sha256'] != case.original_sha256
                    or row['result_revision_evidence_sha256'] != case.result_sha256):
                raise ValueError('GORICAL_EDITORIAL_UNBOUND_RESULT')
            truth = official_history_record(row, scored_at.isoformat())
            result_source = checked_sha(row['result_source_sha256'])
            if not truth:
                raise ValueError('GORICAL_EDITORIAL_NON_STRICT_FINISH')
        except (KeyError, TypeError, ValueError, OSError):
            holds['official_result_held'] += 1
            continue
        try:
            finish = truth['finish']
            leader = _editorial_leader(case, inputs, finish)
        except (KeyError, TypeError, ValueError):
            holds['editorial_identity_held'] += 1
            continue
        distribution = prediction['phases'][PHASE]['leader']
        baseline = dict.fromkeys(map(str, finish), 1 / len(finish))
        if distribution.keys() != baseline.keys():
            raise ValueError('GORICAL_EDITORIAL_UNBOUND_FORECAST')
        scores.append(race_metrics(distribution, [leader]))
        uniform.append(race_metrics(baseline, [leader]))
        bindings.append(dict(case=asdict(case), source=inputs.comparison_proof, result_source_sha256=result_source,
                             distribution_sha256=digest(distribution), observed_leader=leader))

    summary = None
    if len(scores) == len(CASES):
        summary = dict(
            model=dict(hit1=sum(score['hit1'] for score in scores), top4=sum(score['hit4'] for score in scores),
                       mean_log_loss=mean(score['log_loss'] for score in scores),
                       mean_brier=mean(score['brier'] for score in scores)),
            uniform=dict(mean_log_loss=mean(score['log_loss'] for score in uniform),
                         mean_brier=mean(score['brier'] for score in uniform)),
        )
    report = dict(
        schema=SCHEMA, scope='RETROSPECTIVE_WITH_VERIFIED_OFFICIAL_INPUTS',
        day=day, archive_commit=store.head, phase=PHASE, labels='OFFICIAL_EDITORIAL_LEAD_CONTINUITY',
        article_sha256=ARTICLE_SHA, prior_registration_sha256=REGISTRATION_SHA,
        pair_registration_sha256=digest([asdict(case) for case in CASES]),
        admitted_pair_sha256=digest(bindings) if summary is not None else None,
        trials=config.trials, simulation_config_sha256=digest(asdict(config)),
        model_versions=sorted({prediction['model_version'] for _, _, _, prediction in forecasts}),
        coverage=dict(registered=len(CASES), forecast=len(forecasts), scored=len(scores),
                      replayed_with_prior_history=sum(bool(inputs.history) for _, _, inputs, _ in forecasts)),
        holds={reason: count for reason, count in holds.items() if count},
        scores=summary, verified_video_timing=0, genuine_pre_cutoff_gorical_originals=0, model_updates=0,
    )
    return report | {'evidence_sha256': digest(report)}
