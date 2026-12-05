"""Publish the approved GORICAL trifecta projection from protected Actions."""

import argparse
import json
import os
from pathlib import Path
import re
from subprocess import SubprocessError

from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical.publication import build_preview_packet
from race_ai.gorical.site_feed import _now, preview, publish
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE
from scripts.keirin_gorical_pages_preview import _notification_day, _read_pin
from scripts.keirin_gorical_shadow import _trusted


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--archive-revision')
    parser.add_argument('--preview', action='store_true', help='Validate in memory and report only counts and revision IDs.')
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    try:
        if not args.preview and os.getenv('GORICAL_SITE_PUBLIC_APPROVED') != 'true':
            raise ValueError('GORICAL_SITE_APPROVAL_REQUIRED')
        job, event = os.getenv('GITHUB_JOB'), os.getenv('GITHUB_EVENT_NAME')
        if job == 'site-trifecta' and event in ('repository_dispatch', 'schedule') and args.archive_revision and not args.preview:
            operation = 'attest'
        elif job == 'site-trifecta' and event == 'workflow_dispatch' and args.archive_revision is None:
            operation = 'recover'
        else:
            raise ValueError('GORICAL_SITE_RUNTIME_REQUIRED')
        run, code = _trusted(repo, operation, job='site-trifecta')
        key = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not key:
            raise ValueError('GORICAL_SITE_ARCHIVE_KEY_REQUIRED')
        current = official.fetch_partial_head(repo, with_ancestry=True)
        at = _now()
        day = at.astimezone(RACE_TIMEZONE).date().isoformat()
        if operation == 'attest':
            pin = _read_pin(repo, args.archive_revision, current)
            origin_day = _notification_day(repo, pin, run, code, required_event=event)
            if origin_day != day:
                raise ValueError('GORICAL_SITE_ORIGIN_DAY')
        packet = build_preview_packet(repo, day, current, key, at=at)
        if args.preview:
            report = dict(state='GORICAL_SITE_VALIDATED_PRIVATE', day_jst=day, archive_commit=current,
                          code_sha=code, eligible_races=len(preview(packet, now=_now)['races']), published=False)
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
