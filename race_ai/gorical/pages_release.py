"""Rehearse the dedicated Pages change in a disposable Git object directory."""

from hashlib import sha256
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from race_ai.keirin_note_feed import NoteFeedGit


_REF = 'refs/heads/gh-pages'
_PATHS = ('gorical/gorical.css', 'gorical/index.html')


def rehearse_first_release(repo, staged, pages_base):
    if not re.fullmatch('[a-f0-9]{40}', pages_base):
        raise ValueError('GORICAL_PAGES_RELEASE_BASE')
    store = NoteFeedGit(repo)
    observed_tip = f'{pages_base}\t{_REF}\n'.encode()
    if store.run(['ls-remote', store.remote, _REF]) != observed_tip:
        raise ValueError('GORICAL_PAGES_RELEASE_BASE_CHANGED')
    store.run(['fetch', '--no-tags', '--depth=1', '--filter=blob:none', store.remote, pages_base])
    if store.run(['--no-replace-objects', 'ls-tree', pages_base, '--', 'gorical']):
        raise ValueError('GORICAL_PAGES_RELEASE_NAMESPACE_OCCUPIED')

    shared = store.run(['hash-object', '--stdin'], body=(staged / 'style.css').read_bytes()).decode().strip()
    entry = store.run(['--no-replace-objects', 'ls-tree', pages_base, '--', 'style.css'])
    if entry != f'100644 blob {shared}\tstyle.css\n'.encode():
        raise ValueError('GORICAL_PAGES_RELEASE_SHARED_STYLESHEET')
    base_tree = store.run(['--no-replace-objects', 'rev-parse', pages_base + '^{tree}']).decode().strip()
    common = store.run(['rev-parse', '--path-format=absolute', '--git-path', 'objects']).decode().strip()
    release = {path: (staged / path).read_bytes() for path in _PATHS}
    with TemporaryDirectory(prefix='gorical-release-tree-', dir=staged.parent) as directory:
        root = Path(directory)
        objects = root / 'objects'
        (objects / 'info').mkdir(parents=True)
        (objects / 'info' / 'alternates').write_text(common + '\n', encoding='utf-8')
        env = dict(os.environ, GIT_INDEX_FILE=str(root / 'index'), GIT_OBJECT_DIRECTORY=str(objects),
                   GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1')
        store.run(['read-tree', base_tree], env=env)
        for path, body in release.items():
            blob = store.run(['hash-object', '-w', '--stdin'], body=body, env=env).decode().strip()
            store.run(['update-index', '--add', '--cacheinfo', f'100644,{blob},{path}'], env=env)
        staged_tree = store.run(['write-tree', '--missing-ok'], env=env).decode().strip()
        changed = store.run(['diff-tree', '-r', '--name-status', '--no-renames', base_tree, staged_tree], env=env)
        if changed != ''.join(f'A\t{path}\n' for path in _PATHS).encode():
            raise ValueError('GORICAL_PAGES_RELEASE_DIFF')
        if any(store.run(['show', f'{staged_tree}:{path}'], env=env) != body for path, body in release.items()):
            raise ValueError('GORICAL_PAGES_RELEASE_READBACK')
        store.run(['update-index', '--force-remove', '--', *_PATHS], env=env)
        restored_tree = store.run(['write-tree', '--missing-ok'], env=env).decode().strip()
        if restored_tree != base_tree:
            raise ValueError('GORICAL_PAGES_RELEASE_ROLLBACK')

    if store.run(['ls-remote', store.remote, _REF]) != observed_tip:
        raise ValueError('GORICAL_PAGES_RELEASE_BASE_CHANGED')
    return dict(schema='GORICAL_PAGES_RELEASE_REHEARSAL_V1', pages_base=pages_base, base_tree=base_tree,
                staged_tree=staged_tree, restored_tree=restored_tree, shared_stylesheet_blob=shared,
                release_paths=list(_PATHS), file_sha256={path: sha256(body).hexdigest() for path, body in release.items()},
                published=False)
