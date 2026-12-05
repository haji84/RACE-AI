"""Publish the approved GORICAL trifecta projection from protected Actions."""

import argparse
import json
import os
from pathlib import Path
import re
from subprocess import SubprocessError

from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical.publication import build_preview_packet
from race_ai.gorical.shadow_archive import prefetch_day_record_blobs
from race_ai.gorical.site_feed import _now, preview, publish, scheduled_recovery_scope
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE
from scripts.keirin_gorical_pages_preview import _notification_day, _read_pin
from scripts.keirin_gorical_shadow import _completed_source_binding, _trusted


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--archive-revision')
    mode.add_argument('--preview', action='store_true', help='Validate in memory and report only counts and revision IDs.')
    mode.add_argument('--recover-retained', '--scheduled-recovery', action='store_true',
                      help='Check earlier attested originals when nothing new was frozen.')
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    try:
        if not args.preview and os.getenv('GORICAL_SITE_PUBLIC_APPROVED') != 'true':
            raise ValueError('GORICAL_SITE_APPROVAL_REQUIRED')
        job, event = os.getenv('GITHUB_JOB'), os.getenv('GITHUB_EVENT_NAME')
        recovery_events = ('schedule', 'workflow_run') if args.recover_retained else ('workflow_dispatch',)
        if job != 'site-trifecta':
            raise ValueError('GORICAL_SITE_RUNTIME_REQUIRED')
        if args.archive_revision and event in ('repository_dispatch', 'schedule', 'workflow_run'):
            operation = 'attest'
        elif args.archive_revision is None and event in recovery_events:
            operation = 'recover'
        else:
            raise ValueError('GORICAL_SITE_RUNTIME_REQUIRED')
        run, code = _trusted(repo, operation, job='site-trifecta')
        key = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not key and not args.recover_retained:
            raise ValueError('GORICAL_SITE_ARCHIVE_KEY_REQUIRED')
        completed_source = None
        if event == 'workflow_run':
            today = _now().astimezone(RACE_TIMEZONE).date().isoformat()
            completed_source = _completed_source_binding(today, 'GORICAL_SITE_COMPLETED_SOURCE')
            if completed_source is None:
                raise ValueError('GORICAL_SITE_RECOVERY_SOURCE_REQUIRED')
        current = official.fetch_partial_head(repo, with_ancestry=True)
        at = _now()
        day = at.astimezone(RACE_TIMEZONE).date().isoformat()
        if completed_source is not None and completed_source['day'] != day:
            raise ValueError('GORICAL_SITE_RECOVERY_DAY')
        if operation == 'attest':
            pin = _read_pin(repo, args.archive_revision, current)
            origin_day = _notification_day(repo, pin, run, code, required_event=event)
            if origin_day != day:
                raise ValueError('GORICAL_SITE_ORIGIN_DAY')
        projection_options = {}
        if args.recover_retained or event == 'workflow_run':
            slots, current_site = scheduled_recovery_scope(repo, day, current, at=at)
            if not slots:
                print(json.dumps(current_site, sort_keys=True))
                return 0
            if not key:
                raise ValueError('GORICAL_SITE_ARCHIVE_KEY_REQUIRED')
            prefetch_day_record_blobs(repo, current, day, slots=slots)
            projection_options['slots'] = slots
        if args.preview:
            coverage = {}
            projection_options['forecast_coverage'] = coverage
        packet = build_preview_packet(repo, day, current, key, at=at, **projection_options)
        if args.preview:
            report = dict(state='GORICAL_SITE_VALIDATED_PRIVATE', day_jst=day, archive_commit=current,
                          code_sha=code, eligible_races=len(preview(packet, now=_now)['races']), published=False,
                          finish_probability_consistency=coverage['finish_probability_consistency'])
        else:
            report = publish(repo, packet)
    except (KeyError, TypeError, ValueError, OSError, OverflowError, SubprocessError) as error:
        reason = str(error)
        if not re.fullmatch(r'(?:GORICAL_(?:SITE|PAGES|PUBLIC_PREVIEW)_|KEIRIN_(?:PUBLIC|NOTE_FEED)_)[A-Z0-9_]{1,90}',
                            reason):
            reason = 'GORICAL_SITE_UNAVAILABLE'
        print(json.dumps(dict(state='GORICAL_SITE_HELD', reason=reason), sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report.get('read_back_before_cutoff', True) else 2


if __name__ == '__main__':
    raise SystemExit(main())
