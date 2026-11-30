"""Retain DT-R1 forecasts before results using the already-verified Site capture."""

from argparse import ArgumentParser
from collections import Counter
from datetime import datetime, timezone
import json
from hashlib import sha256
from pathlib import Path
import re

from race_ai import keirin_dt_r1_note_archive as archive
from race_ai import keirin_public_forecasts as public
from race_ai.keirin_dossier_race_context import MAX_RACES
from race_ai.keirin_note_view import MAX_VIEW, canonical
from race_ai.keirin_result_unread_racecard import kdreams_starter_facts, netkeirin_line_crosscheck
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, card_from_kdreams
from scripts.keirin_capture_public_two_sources import private_dir
from scripts.keirin_note_collect_inputs import _read
from scripts.keirin_publish_result_unread import _source
from scripts.keirin_publish_secondary_context import _archived_sources, _manifest, _saved_cards


OWNER_PUBLIC_KEY = 'docs/evidence/2026-11-18/keirin_owner_existing_rsa_public_spki3072.pem'


def _verified_note_context(note, entry, source_note_commit):
    public.need(type(source_note_commit) is str and re.fullmatch('[a-f0-9]{40}',source_note_commit) and
                entry['kind'] == 'research' and len(entry['days']) == 1 and note['dates'] == entry['days'] and
                note['scope'] == 'OWNER_MATCHED_SOURCE_RESEARCH_REFRESH' and
                note['source_profile'] == 'owner-imported-kdreams-netkeirin-20261120' and
                note['formal_model_admission'] is False and note['actual_four_model_forecast_saved'] is False and
                sha256(canonical(note)).hexdigest() == entry['source_content_sha256'], 'DT_R1_NOTE_ADMISSION')


def audit_saved_netkeirin(root, note, entry, *, source_note_commit):
    """Audit already verified private Note inputs with no fetch, forecast, or state write."""
    root = private_dir(root)
    _verified_note_context(note, entry, source_note_commit)
    day, = entry['days']
    path, manifest_raw, races, observations = _manifest(note, day, entry)
    public.need(type(observations) is list and len(observations) <= 3 * MAX_RACES and
                all(type(item) is dict and type(item.get('url')) is str for item in observations),
                'DT_R1_NETKEIRIN_OBSERVATIONS')
    receipts = {item['url']: item for item in observations}
    public.need(len(receipts) == len(observations), 'DT_R1_NETKEIRIN_DUPLICATE_RECEIPTS')
    imported, saved = public.when(note['imported_at']), public.when(entry['created_at'])
    public.need(imported <= saved and type(entry['cipher_sha256']) is str and
                re.fullmatch(r'[a-f0-9]{64}', entry['cipher_sha256']), 'DT_R1_NETKEIRIN_NOTE_BINDING')
    expected = {path: (len(manifest_raw), sha256(manifest_raw).hexdigest())}
    counts = Counter(dict(eligible_manifest_races=len(races), unpaired_races=0, source_held_races=0,
        line_held_races=0, verified_pairs=0, girls_excluded_races=0, kdreams_contested_races=0,
        netkeirin_eligible_missing_kdreams_races=0, matching_existing_line_races=0))
    for race in races:
        kd_receipt, net_receipt = (receipts.get(race[key]) for key in ('kdreams_url', 'netkeirin_url'))
        if kd_receipt is None or net_receipt is None:
            counts['unpaired_races'] += 1
            continue
        try:
            kd_raw, kd_url = _source(root, kd_receipt, generated_at=imported)
            net_raw, net_url = _source(root, net_receipt, generated_at=imported)
            snapshot = kdreams_starter_facts(race_id=race['race_id'], raw=kd_raw, url=kd_url)
            cutoff = public.when(snapshot['published_cutoff_at'])
            public.need(race['cutoff_hint'] is not None and cutoff == public.when(race['cutoff_hint']),
                        'DT_R1_NETKEIRIN_CUTOFF')
            for item in (kd_receipt, net_receipt):
                at = public.when(item['captured_at'])
                public.need(type(item['status']) is int and at < cutoff and
                            at.astimezone(public.official.JST).date().isoformat() == day, 'DT_R1_NETKEIRIN_CLOCK')
        except (OSError, ValueError, KeyError, TypeError):
            counts['source_held_races'] += 1
            continue
        for body, item in ((kd_raw, kd_receipt), (net_raw, net_receipt)):
            digest = item['bytes_sha256']
            expected[f'raw/{digest}.html'] = (len(body), digest)
        try:
            state = netkeirin_line_crosscheck(snapshot, raw=net_raw, url=net_url)
        except (ValueError, KeyError, TypeError):
            counts['line_held_races'] += 1
            continue
        counts[state] += 1
        if state in ('netkeirin_eligible_missing_kdreams_races', 'matching_existing_line_races'):
            counts['verified_pairs'] += 1
    _archived_sources(note, expected)
    return dict(schema='DT_R1_NOTE_NETKEIRIN_LINE_AUDIT_V1', state='DT_R1_NETKEIRIN_LINE_AUDITED',
                day_jst=day, source_note_commit=source_note_commit, source_note_cipher_sha256=entry['cipher_sha256'],
                source_note_trust='CALLER_VERIFIED',
                provider_requests=0, result_reads=0, state_writes=0, **counts)


def freeze_note_forecasts(repo, root, note, entry, *, source_note_commit, clock=None, store=None):
    """Use a Site capture already written and read back by the trusted Note cycle.

    The caller supplies the verified archive pointer while the capture is still
    private to that runner. No provider fetch, previous outcome, or final
    result is needed by this forecast path.
    """
    _verified_note_context(note, entry, source_note_commit)
    day, = entry['days']
    clock = clock or (lambda:datetime.now(timezone.utc))
    began = clock()
    public.need(began.utcoffset() is not None and public.when(entry['created_at']) <= began, 'DT_R1_NOTE_CLOCK')
    cards = _saved_cards(private_dir(root),note,entry,day)
    store = store or public.PublicForecastGit(repo)
    saved = archive.saved_ids(store,day=day) if cards else set()
    unseen = [row for row in cards if row[0] not in saved]
    status = dict(state='DT_R1_NOTE_NO_VERIFIED_CARDS',provider_requests=0,eligible_card_races=len(cards),
                  new_forecasts=0,already_retained=len(cards)-len(unseen),held_cards=0)
    if not unseen:
        if cards:
            status['state'] = 'DT_R1_NOTE_ARCHIVE_UNCHANGED'
        return status

    replay = PublicCardReplay(repo)
    records = {}
    for race_id, raw, receipt, cutoff in unseen:
        try:
            card = card_from_kdreams(race_id,raw,receipt,cutoff_hint=cutoff)
            forecast = replay.predict(card,calculated_at=began.isoformat())
        except (ValueError, KeyError, TypeError, OSError):
            status['held_cards'] += 1
            continue
        records[race_id] = dict(forecast,source_note_commit=source_note_commit,
                                source_note_cipher_sha256=entry['cipher_sha256'])
    if records:
        ended = clock()
        public.need(ended.utcoffset() is not None and began <= ended, 'DT_R1_NOTE_FREEZE_CLOCK')
        saved_now = archive.retain(store,day=day,records=records,
            owner_public_pem=(Path(repo)/OWNER_PUBLIC_KEY).read_bytes(),frozen_at=ended)
        saved_now['already_retained'] += status['already_retained']
        status.update(saved_now)
        if saved_now['new_forecasts'] > 0:
            status['forecasts_frozen_at'] = ended.isoformat()
    return status


def main():
    parser = ArgumentParser(description='Audit paired lineup sources from an already verified private Note')
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--verified-note', type=Path, required=True)
    parser.add_argument('--verified-entry', type=Path, required=True)
    parser.add_argument('--source-note-commit', required=True)
    args = parser.parse_args()
    try:
        note = public._json(_read(args.verified_note, 2 * MAX_VIEW))
        entry = public._json(_read(args.verified_entry, public.MAX_BYTES))
        report = audit_saved_netkeirin(args.private_root, note, entry, source_note_commit=args.source_note_commit)
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps(dict(state='HOLD_DT_R1_NETKEIRIN_LINE_EVIDENCE')))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
