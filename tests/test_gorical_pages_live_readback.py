"""Verify first-release evidence across the deployment, Git tree and served bytes."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1.policy import clock, digest
from scripts import keirin_gorical_pages_readback as readback


DAY = '2026-12-06'
CODE = 'a' * 40
BASE = 'b' * 40
HEAD = 'c' * 40
TREE = 'd' * 40
BASE_TREE = 'e' * 40
RUN, JOB = 100, 101
PREVIEW, PREVIEW_JOB = 200, 201
SITE = 'https://haji84.github.io/RACE-AI/'
DEPLOYED_AT = '2026-12-05T23:24:00Z'
SERVED_AT = '2026-12-05T23:24:01Z'


def pages(*, verified='2026-12-05T23:20:00Z'):
    html = f'''<article class="gp-race" data-race-id="202612060101">
      <dl class="gp-clocks">
        <div><dt>投票締切</dt><dd><time datetime="2026-12-05T23:40:00Z">08:40</time></dd></div>
        <div><dt>独立読戻し</dt><dd><time datetime="{verified}">08:20</time></dd></div>
      </dl>
    </article>'''.encode()
    return {'gorical/': html, 'gorical/gorical.css': b'.gp-race { margin: 0; }',
            'style.css': b'body { margin: 0; }'}


class PagesEndpoint:
    def __init__(self):
        self.files = pages()
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        return self.files[path]


class Metadata:
    def __init__(self):
        self.run = dict(id=RUN, run_attempt=1, name='pages build and deployment',
                        path='dynamic/pages/pages-build-deployment', head_branch='gh-pages',
                        head_sha=HEAD, event='dynamic', status='completed', conclusion='success',
                        created_at='2026-12-05T23:19:00Z',
                        repository={'id': 1416489937}, head_repository={'id': 1416489937})
        self.job = dict(id=JOB, name='deploy', run_id=RUN, run_attempt=1, head_sha=HEAD,
                        status='completed', conclusion='success', started_at='2026-12-05T23:23:00Z',
                        completed_at=DEPLOYED_AT, steps=[
                            dict(name='Deploy to GitHub Pages', status='completed', conclusion='success',
                                 started_at='2026-12-05T23:23:10Z', completed_at=DEPLOYED_AT)])

    def json(self, route):
        expected = f'/actions/runs/{RUN}/attempts/1'
        return {expected: self.run,
                expected + '/jobs?per_page=100': dict(total_count=1, jobs=[self.job])}[route]


class GoricalPagesLiveReadbackTests(unittest.TestCase):
    def setUp(self):
        self.http = PagesEndpoint()
        self.client = Metadata()
        self.git_line = f'{HEAD} {BASE} {TREE}\n'.encode()

    def proof(self):
        file_sha = {key: sha256(self.http.files[path]).hexdigest() for key, path in (
            ('gorical/index.html', 'gorical/'), ('gorical/gorical.css', 'gorical/gorical.css'))}
        manifest = digest(file_sha | {'style.css': sha256(self.http.files['style.css']).hexdigest()})
        snapshot = '1' * 64
        rehearsal = dict(schema='GORICAL_PAGES_RELEASE_REHEARSAL_V1', pages_base=BASE,
                         base_tree=BASE_TREE, staged_tree=TREE, restored_tree=BASE_TREE,
                         release_paths=sorted(file_sha), file_sha256=file_sha, published=False,
                         owner_file_manifest_sha256=manifest, snapshot_sha256=snapshot,
                         rendered_races=1)
        return dict(release_rehearsal=dict(rehearsal, evidence_sha256=digest(rehearsal)),
                    display_view=dict(snapshot_sha256=snapshot, rendered_races=1),
                    owner_display=dict(file_manifest_sha256=manifest, private_readback=True))

    def read(self, *, proof=None, served_at=SERVED_AT):
        preview = deepcopy(proof or self.proof())
        with (patch.object(readback, '_load_preview_reference',
                           return_value=(clock('2026-12-05T22:00:00Z'), preview, PREVIEW_JOB)),
              patch.object(readback, 'NoteFeedGit') as git):
            git.return_value.run.side_effect = [CODE.encode() + b'\n', self.git_line]
            return readback.verify_live_release(Path.cwd(), DAY, str(PREVIEW), str(RUN),
                                                client=self.client, fetch_page=self.http,
                                                now=lambda: clock(served_at))

    def test_links_the_rehearsed_tree_and_native_deployment_to_the_three_public_files(self):
        result = self.read()
        self.assertEqual(result['deployment_job'], JOB)
        self.assertEqual(result['preview_job'], PREVIEW_JOB)
        self.assertEqual(result['pages_commit'], HEAD)
        self.assertEqual(result['t15_at'], '2026-12-05T23:25:00+00:00')
        self.assertEqual(result['first_official_cutoff_at'], '2026-12-05T23:40:00+00:00')
        self.assertTrue(result['published'])
        self.assertTrue(result['readback_before_t15'])
        self.assertCountEqual(self.http.calls, self.http.files)

    def test_keeps_t15_origin_separate_from_the_public_site_deadline(self):
        report = self.read(served_at='2026-12-05T23:32:00Z')
        self.assertFalse(report['readback_before_t15'])
        self.assertTrue(report['published'])
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_LIVE_CUTOFF'):
            self.read(served_at='2026-12-05T23:40:00Z')

    def test_requires_authentic_origin_time_and_exact_public_bytes(self):
        self.http.files = pages(verified='2026-12-05T23:25:01Z')
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_LIVE_ORIGIN_CLOCK'):
            self.read()
        proof = self.proof()
        self.http.files['gorical/gorical.css'] += b'wrong'
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_LIVE_PUBLIC_BYTES'):
            self.read(proof=proof)
        self.http.files = pages()
        proof = self.proof()
        self.http.files['style.css'] += b'wrong'
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_LIVE_PUBLIC_BYTES'):
            self.read(proof=proof)

    def test_requires_one_native_deployment_of_the_exact_scope(self):
        self.client.run['head_branch'] = 'main'
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_LIVE_DEPLOYMENT'):
            self.read()
        self.client.run['head_branch'] = 'gh-pages'
        self.git_line = f'{HEAD} {BASE} {BASE_TREE}\n'.encode()
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_LIVE_GIT_TREE'):
            self.read()
        self.assertEqual(self.http.calls, [])
