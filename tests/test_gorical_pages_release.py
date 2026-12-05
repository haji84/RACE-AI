"""Rehearse the release against a real Git tree with an isolated object store."""

from hashlib import sha256
from pathlib import Path
from subprocess import check_output
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from race_ai.gorical import pages_release
from race_ai.keirin_note_feed import NoteFeedGit


def git(repo, *args):
    return check_output(['git', '-C', str(repo), *args], text=True).strip()


class GoricalPagesReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'pages-base'
        self.staged = self.root / 'staged'
        self.source.mkdir()
        self.staged.mkdir()
        git(self.source, 'init', '-q', '-b', 'gh-pages')
        (self.source / 'style.css').write_text('body { color: black; }\n')
        (self.source / 'index.html').write_text('<h1>Other pages</h1>\n')
        self.base = self.commit('Pages fixtures')
        git(self.source, 'remote', 'add', 'origin', '.')
        (self.staged / 'style.css').write_bytes((self.source / 'style.css').read_bytes())
        (self.staged / 'gorical').mkdir()
        (self.staged / 'gorical/index.html').write_text('<h1>GORICAL</h1>\n')
        (self.staged / 'gorical/gorical.css').write_text('body { margin: 0; }\n')
        remote = patch.object(NoteFeedGit, '_remote', return_value='origin')
        remote.start()
        self.addCleanup(remote.stop)

    def commit(self, message):
        git(self.source, 'add', '.')
        git(self.source, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '-qm', message)
        return git(self.source, 'rev-parse', 'HEAD')

    def test_only_the_two_gorical_files_are_staged_and_rollback_recovers_the_base_tree(self):
        receipt = pages_release.rehearse_first_release(self.source, self.staged, self.base)
        self.assertEqual(receipt['pages_base'], self.base)
        self.assertEqual(receipt['release_paths'], ['gorical/gorical.css', 'gorical/index.html'])
        self.assertEqual(receipt['base_tree'], receipt['restored_tree'])
        self.assertNotEqual(receipt['staged_tree'], receipt['base_tree'])
        self.assertEqual(receipt['file_sha256']['gorical/index.html'],
                         sha256((self.staged / 'gorical/index.html').read_bytes()).hexdigest())
        self.assertEqual(git(self.source, 'rev-parse', 'refs/heads/gh-pages'), self.base)
        self.assertEqual(git(self.source, 'status', '--porcelain'), '')

    def test_shared_stylesheet_must_match_exactly(self):
        (self.staged / 'style.css').write_text('mismatch')
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_RELEASE_SHARED_STYLESHEET'):
            pages_release.rehearse_first_release(self.source, self.staged, self.base)

    def test_stale_base_and_occupied_namespace_are_held(self):
        (self.source / 'gorical').mkdir()
        (self.source / 'gorical/index.html').write_text('existing')
        occupied = self.commit('Existing GORICAL directory')
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_RELEASE_BASE_CHANGED'):
            pages_release.rehearse_first_release(self.source, self.staged, self.base)
        with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_RELEASE_NAMESPACE_OCCUPIED'):
            pages_release.rehearse_first_release(self.source, self.staged, occupied)
