"""Check the .nup path (tools/nup.py and the extract tools) on made-up packages. No game files or keys needed.

Writes small .nup files laid out as the format's SPEC.md (version 1) describes, with the fake ExeFS of
tests/make_fake_game.py, and checks that:
- one .nup with the base game, its update and a DLC gives the update's ExeFS, the base RomFS with the update's laid over
  it, and the DLC, through tools/extract.py, extract_romfs.py and extract_dlc.py, with no prod.keys;
- a base-only .nup with the update as a second .nup gives the same result, and a base-only .nup alone is refused;
- a damaged, cut or foreign .nup, an unsafe name and a file whose bytes do not match its SHA-256 are refused;
- tools/setup_build.py asks for prod.keys and the fonts step only when something needs them.

    python tests/test_nup.py
"""

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'tests'))
import nup  # noqa: E402
import make_fake_game  # noqa: E402

APP = 0x01008F6008C5E000
NONE = 0xFFFFFFFF
BASE, UPDATE, ADDON = 0, 1, 2


def write_nup(path, packages, *, compress=False):
    """packages: [(title_id, version, kind, flags, {'exefs': tree, 'romfs': tree})]; a tree is {name: bytes or tree}."""
    strings, interned = bytearray(), {}

    def name_ref(name):
        if name not in interned:
            interned[name] = (len(strings), len(name.encode('utf-8')))
            strings.extend(name.encode('utf-8'))
        return interned[name]

    dirs, files = [], []   # dirs: [name, [node]], a node ('d', dir index) or ('f', file index); files: [(name, bytes)]

    def add_dir(name, tree):
        index = len(dirs)
        dirs.append([name, []])
        for child in sorted(tree, key=lambda n: n.encode('utf-8')):
            value = tree[child]
            if isinstance(value, dict):
                dirs[index][1].append(('d', add_dir(child, value)))
            else:
                files.append((child, value))
                dirs[index][1].append(('f', len(files) - 1))
        return index

    records = []
    for title_id, version, kind, flags, trees in packages:
        root = add_dir('', {})
        sub = {part: add_dir(part, trees[part]) for part in ('exefs', 'romfs') if part in trees}
        dirs[root][1] = [('d', sub[part]) for part in sorted(sub)]
        records.append((title_id, root, sub.get('exefs', NONE), sub.get('romfs', NONE), version, kind, flags))

    dir_rows, children = bytearray(), []
    for name, nodes in dirs:
        offset, length = name_ref(name) if name else (0, 0)
        dir_rows += struct.pack('<IIIIQ', offset, length, len(children), len(nodes), 0)
        children += [i if t == 'd' else len(dirs) + i for t, i in nodes]
    refs = [name_ref(name) for name, _ in files]

    package_rows = bytearray()
    for title_id, root, exefs, romfs, version, kind, flags in records:
        package_rows += struct.pack('<QIIIIBBHI', title_id, root, exefs, romfs, version, kind, flags, 0, 0) + bytes(32)
    children_bytes = struct.pack(f'<{len(children)}I', *children) if children else b''
    names_at = 0x30 + len(package_rows) + len(dir_rows) + 0x50 * len(files) + len(children_bytes)
    blob_offset = (0x80 + names_at + len(strings) + 15) & ~15

    file_rows, blobs, position = bytearray(), [], blob_offset
    for (name, data), (offset, length) in zip(files, refs):
        body, codec = data, 0
        if compress and data:
            from compression import zstd
            packed = zstd.compress(data)
            if len(packed) < len(data):
                body, codec = packed, 1
        extent = position if data else 0
        file_rows += struct.pack('<IIQQQ', offset, length, len(data), extent, len(body) if data else 0)
        file_rows += hashlib.sha256(data).digest() + bytes([codec, 0]) + bytes(14)
        if data:
            blobs.append((position, body))
            position = (position + len(body) + 15) & ~15
    toc = b'TOC\x01' + struct.pack('<IQQQQQ', len(records), len(dirs), len(files), names_at, len(strings), 0)
    toc += package_rows + dir_rows + file_rows + children_bytes + strings
    assert len(toc) == names_at + len(strings)
    end = max([p + len(b) for p, b in blobs], default=blob_offset)
    out = bytearray(end)
    out[:4] = b'NUP\x01'
    struct.pack_into('<HHQQ', out, 4, 0x80, 1, 0x80, len(toc))
    out[0x18:0x38] = hashlib.sha256(toc).digest()
    struct.pack_into('<QQII', out, 0x38, blob_offset, end, len(records), 0)
    out[0x80:0x80 + len(toc)] = toc
    for p, b in blobs:
        out[p:p + len(b)] = b
    Path(path).write_bytes(out)


def must_fail(text, fn, *args):
    try:
        fn(*args)
    except nup.NupError as e:
        assert text in str(e), f'expected "{text}" in: {e}'
    else:
        raise AssertionError(f'accepted, expected an error with "{text}"')


def open_game(*paths):
    with nup.Game(*paths) as game:
        return game.version


def run(*args):
    return subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True, cwd=ROOT)


def main():
    packer, make_fake_game.pfs0 = make_fake_game.pfs0, dict   # the fake ExeFS as files, not packed
    try:
        exefs = make_fake_game.exefs()
    finally:
        make_fake_game.pfs0 = packer
    old_exefs = dict(exefs, main=exefs['main'][:-1] + b'\x01')
    base_romfs = {'a.bin': b'base a', 'b.bin': b'base b', 'world': {'old.dat': b'old'}}
    update_romfs = {'b.bin': b'update b', 'c.bin': b'update c' * 500, 'world': {'new.dat': b''}}
    dlc_romfs = {'dlc.bin': b'owned'}
    base = (APP, 0, BASE, 0, {'exefs': old_exefs, 'romfs': base_romfs})
    update = (APP, 0x40000, UPDATE, 0, {'exefs': exefs, 'romfs': update_romfs})
    dlc = (APP + 0x1001, 0, ADDON, 0, {'romfs': dlc_romfs})
    want_romfs = {'a.bin': b'base a', 'b.bin': b'update b', 'c.bin': b'update c' * 500, 'world/new.dat': b'',
                  'world/old.dat': b'old'}

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        full, only_base, only_update = tmp / 'full.nup', tmp / 'base.nup', tmp / 'update.nup'
        write_nup(full, [base, update, dlc], compress=True)
        write_nup(only_base, [base])
        write_nup(only_update, [(APP, 0x40000, UPDATE, 1, update[4])])

        for name, game_args, update_line in (('one', [full], '""'), ('two', [only_base, only_update],
                                                                         f"'{only_update.as_posix()}'")):
            out = tmp / name
            config = tmp / f'{name}.toml'
            config.write_text(f"[game]\nbase = '{game_args[0].as_posix()}'\nupdate = {update_line}\ndlc = []\n\n"
                              "[keys]\nprod = \"\"\n", encoding='utf-8')
            r = run(ROOT / 'tools' / 'extract.py', '--config', config, '--out', out)
            assert r.returncode == 0, r.stdout + r.stderr
            for expected in ('Game: Pokemon Violet (01008F6008C5E000), base title version 0, update title version 262144',
                             'ExeFS of title version 262144', 'SDK version: 17.5.3-Release'):
                assert expected in r.stdout, f'missing in report: {expected}\n{r.stdout}'
            assert (out / 'extracted' / 'update' / 'exefs' / 'main').read_bytes() == exefs['main']
            r = run(ROOT / 'tools' / 'extract_romfs.py', '--config', config, '--out', out / 'romfs')
            assert r.returncode == 0, r.stdout + r.stderr
            index = json.loads((out / 'romfs' / 'index.json').read_text(encoding='utf-8'))
            image = (out / 'romfs' / 'romfs.bin').read_bytes()
            got = {f['path']: image[f['offset']:f['offset'] + f['size']] for f in index['files']}
            assert got == want_romfs, got
            assert index['romfs_size'] == len(image) and index['status'] == 'pass'
            assert index['romfs_sha256'] == hashlib.sha256(image).hexdigest()
            r = run(ROOT / 'tools' / 'romfs_index.py', '--romfs', out / 'romfs', '--out', out / 'index')
            assert r.returncode == 0, r.stdout + r.stderr
            r = run(ROOT / 'tools' / 'extract_romfs.py', '--config', config, '--out', out / 'romfs', '--index-only')
            assert r.returncode == 0 and '5 files' in r.stdout, r.stdout + r.stderr
        print('test_nup: one .nup and base + update .nup give the update ExeFS and the layered RomFS, no keys')

        import extract_dlc
        for name, game_args, dlc_files in (('one', [full], []), ('dlc-file', [only_base, only_update], [full])):
            extract_dlc.OUT = tmp / name / 'dlc'
            extract_dlc.load_config = lambda _, g=game_args, d=dlc_files: (
                g[0], g[1] if len(g) > 1 else None, d, None)
            extract_dlc.main()
            assert (extract_dlc.OUT / '1' / 'dlc.bin').read_bytes() == b'owned'
        print('test_nup: DLC from the game .nup and from a DLC .nup')

        config = tmp / 'base-only.toml'
        config.write_text(f"[game]\nbase = '{only_base.as_posix()}'\nupdate = \"\"\ndlc = []\n[keys]\nprod = \"\"\n",
                          encoding='utf-8')
        r = run(ROOT / 'tools' / 'extract.py', '--config', config, '--out', tmp / 'base-only')
        assert r.returncode and 'holds only the base game' in r.stderr, r.stdout + r.stderr
        config.write_text(f"[game]\nbase = '{only_base.as_posix()}'\nupdate = '{tmp.as_posix()}/u.nsp'\ndlc = []\n"
                          f"[keys]\nprod = \"\"\n", encoding='utf-8')
        r = run(ROOT / 'tools' / 'extract.py', '--config', config, '--out', tmp / 'base-only')
        assert r.returncode and 'prod' in r.stderr, r.stdout + r.stderr   # an NSP update needs keys
        must_fail('holds no base game', open_game, only_update)
        must_fail('holds a base game', open_game, only_base, full)
        print('test_nup: a base-only .nup alone, an update .nup as the game and two base games are refused')

        data = bytearray(full.read_bytes())
        cut = tmp / 'cut.nup'
        cut.write_bytes(data[:-1])
        must_fail('size differs', open_game, cut)
        damaged = tmp / 'damaged.nup'
        bad = bytearray(data)
        bad[0x80 + 0x40] ^= 1
        damaged.write_bytes(bad)
        must_fail('SHA-256', open_game, damaged)
        not_nup = tmp / 'not.nup'
        not_nup.write_bytes(b'PFS0' + bytes(0x100))
        must_fail('not a .nup', open_game, not_nup)
        foreign = tmp / 'foreign.nup'
        write_nup(foreign, [(0x0100000000010000, 0, BASE, 0, {'exefs': exefs, 'romfs': base_romfs})])
        must_fail('no Pokemon Scarlet or Violet', open_game, foreign)
        unsafe = tmp / 'unsafe.nup'
        write_nup(unsafe, [base, (APP, 0x40000, UPDATE, 0, {'exefs': exefs, 'romfs': {'..': {'x': b'x'}}})])
        with nup.Game(unsafe) as game:
            must_fail('unsafe', game.romfs_files)
        flipped = tmp / 'flipped.nup'
        raw = bytearray(only_base.read_bytes())
        raw[raw.find(b'base a')] ^= 1
        flipped.write_bytes(raw)
        with nup.Game(flipped) as game:
            must_fail('SHA-256', game.pack_romfs, tmp / 'f' / 'romfs.bin', tmp / 'f' / 'index.json')
        print('test_nup: cut, damaged, foreign and unsafe .nup files and a file with a wrong hash are refused')

    import setup_build
    from argparse import Namespace
    p = Path
    assert not setup_build.needs_keys(Namespace(base=p('g.nup'), update=None, dlc=[], firmware=None))
    assert not setup_build.needs_keys(Namespace(base=p('g.nup'), update=p('u.nup'), dlc=[p('d.nup')], firmware=None))
    assert setup_build.needs_keys(Namespace(base=p('g.nup'), update=None, dlc=[p('d.nsp')], firmware=None))
    assert setup_build.needs_keys(Namespace(base=p('g.nup'), update=None, dlc=[], firmware=p('fw')))
    assert setup_build.needs_keys(Namespace(base=p('g.xci'), update=p('u.nsp'), dlc=[], firmware=None))
    assert not setup_build.fonts_source(Namespace(base=p('g.nup'), firmware=None))
    assert setup_build.fonts_source(Namespace(base=p('g.nup'), firmware=p('fw')))
    assert setup_build.fonts_source(Namespace(base=p('g.xci'), firmware=None))
    state = {'done': [], 'hashes': {}}
    assert 'fonts' not in setup_build.plan(state, fonts=False) and 'fonts' in setup_build.plan(state)
    print('test_nup: setup_build asks for prod.keys and the fonts step only when something needs them')
    print('test_nup: OK')


if __name__ == '__main__':
    main()
