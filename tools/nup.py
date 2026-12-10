"""Read Pokemon Scarlet or Violet from .nup packages: the unencrypted Switch container of https://github.com/a55uka/nup.

A .nup holds the plain ExeFS and RomFS trees of the base game, its updates and its DLC, so no prod.keys are needed. The
layout follows the format's SPEC.md (version 1): a 0x80-byte superblock, a table of contents (packages, folders, files,
the child slots and a names pool) whose SHA-256 the superblock carries, then the file data, raw or zstd. This reader
checks the superblock and the TOC hash, keeps every offset inside the file, refuses unsafe names and cyclic trees, and
checks each file's size and SHA-256 while it reads it. Nothing is executed or trusted as a path.

A game can come from one .nup (the base game with its update, and maybe DLC) or from two: the base game's .nup and a
second .nup with the update (RecompLauncher's update row). Game reads them together: the program is the newest title's
ExeFS, the RomFS is the base game's tree with each update's tree laid over it in version order (a path in a newer title
replaces the same path in an older one, as SPEC.md's integration notes describe), and DLC are the add-on titles of
every package.

Ported from PokiNative's tools/nup.py (privacymatters42069-del/PokiNative, PRs #87 and #88), with the superblock and
TOC checks, the package kinds and the update layering added.

    python tools/nup.py GAME.nup [UPDATE.nup]    prints the titles it finds, nothing from the game
"""

import argparse
import hashlib
import json
import os
import shutil
import struct
import sys
import tempfile
from pathlib import Path

MAGIC = b'NUP\x01'
TOC_MAGIC = b'TOC\x01'
SUPERBLOCK = 0x80
TOC_HEAD = 0x30
PACKAGE_SIZE = 0x40
DIR_SIZE = 0x18
FILE_SIZE = 0x50
NONE = 0xFFFFFFFF
MAX_PACKAGES = 4096
MAX_ENTRIES = 1 << 22
MAX_TOC_BYTES = 512 << 20
CHUNK_SIZE = 1 << 20
KIND_BASE, KIND_UPDATE, KIND_ADDON = 0, 1, 2
KIND_NAMES = {0: 'base', 1: 'update', 2: 'addon', 3: 'addon_update', 4: 'system'}
GAMES = {0x01008F6008C5E000: 'Pokemon Violet', 0x0100A3D008C5C000: 'Pokemon Scarlet'}


class NupError(ValueError):
    """A malformed or unsupported .nup package, or one without what KarPur needs."""


def program_id(title_id):
    """The application a title belongs to: an update may carry the application's ID or the ID with 0x800."""
    return title_id & ~0x800 if title_id & 0xFFF == 0x800 else title_id


def _safe_name(raw):
    try:
        name = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise NupError('the .nup contains a name that is not UTF-8') from None
    if not name or name in ('.', '..') or any(c in name for c in ('/', '\\', ':', '\0')):
        raise NupError('the .nup contains an unsafe file or folder name')
    return name


class Package:
    """One .nup file, its tables read and checked; file data is read only on request."""

    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_file():
            raise NupError(f'.nup package not found: {self.path}')
        self.file = self.path.open('rb')
        try:
            self.length = os.fstat(self.file.fileno()).st_size
            self._read_tables()
        except Exception:
            self.file.close()
            raise

    def close(self):
        self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def _read(self, offset, size):
        if offset < 0 or size < 0 or offset > self.length or size > self.length - offset:
            raise NupError('the .nup has a truncated or out-of-bounds table')
        self.file.seek(offset)
        data = self.file.read(size)
        if len(data) != size:
            raise NupError('the .nup ended while reading its tables')
        return data

    def _read_tables(self):
        if self.length < SUPERBLOCK:
            raise NupError('the selected file is not a .nup package (too short)')
        head = self._read(0, SUPERBLOCK)
        if head[:4] != MAGIC:
            raise NupError('the selected file is not a .nup package (version 1)')
        header_size, _ = struct.unpack_from('<HH', head, 4)
        toc_offset, toc_size = struct.unpack_from('<QQ', head, 8)
        toc_hash = head[0x18:0x38]
        blob_offset, file_size = struct.unpack_from('<QQ', head, 0x38)
        package_count, flags = struct.unpack_from('<II', head, 0x48)
        if file_size != self.length:
            raise NupError('the .nup is incomplete or damaged: its size differs from the size in its header')
        if header_size < SUPERBLOCK or toc_offset != header_size or blob_offset % 16 or \
                toc_size < TOC_HEAD or toc_size > MAX_TOC_BYTES or blob_offset < toc_offset + toc_size or \
                blob_offset > self.length:
            raise NupError('the .nup has an invalid header')
        if flags:
            raise NupError('the .nup uses header flags this reader does not know')
        toc = self._read(toc_offset, toc_size)
        if hashlib.sha256(toc).digest() != toc_hash:
            raise NupError('the .nup table of contents does not match its SHA-256 hash (damaged file)')
        if toc[:4] != TOC_MAGIC:
            raise NupError('the .nup table of contents is invalid')
        count, dir_count, file_count, strings_offset, strings_size = struct.unpack_from('<IQQQQ', toc, 4)
        if count != package_count or not 0 < count <= MAX_PACKAGES or not 0 < dir_count <= MAX_ENTRIES or \
                file_count > MAX_ENTRIES:
            raise NupError('the .nup table of contents has unreasonable entry counts')
        dirs_at = TOC_HEAD + PACKAGE_SIZE * count
        files_at = dirs_at + DIR_SIZE * dir_count
        children_at = files_at + FILE_SIZE * file_count
        if children_at > toc_size or strings_offset > toc_size or strings_size > toc_size - strings_offset:
            raise NupError('the .nup table of contents is out of bounds')
        self.dir_count, self.file_count = dir_count, file_count
        self.dirs = toc[dirs_at:files_at]
        self.files = toc[files_at:children_at]
        self.strings = toc[strings_offset:strings_offset + strings_size]
        self.blob_offset = blob_offset

        self.titles = []
        slots = 0
        for i in range(count):
            title_id, root, exefs, romfs, version, kind, pflags = struct.unpack_from(
                '<QIIIIBB', toc, TOC_HEAD + PACKAGE_SIZE * i)
            if kind > 4:
                raise NupError(f'the .nup has a package of unknown kind {kind}')
            for d in (root, exefs, romfs):
                if d != NONE and d >= dir_count:
                    raise NupError('the .nup refers to an invalid package folder')
            if root == NONE:
                raise NupError('the .nup has a package without a root folder')
            self.titles.append({'id': title_id, 'root': root, 'exefs': exefs, 'romfs': romfs, 'version': version,
                                'kind': kind, 'standalone': bool(pflags & 1), 'package': self})
        for i in range(dir_count):
            _, _, first, n, _ = struct.unpack_from('<IIIIQ', self.dirs, DIR_SIZE * i)
            slots = max(slots, first + n)
        # children[] lies between the file records and the names pool; its length is the highest slot any folder uses.
        if children_at + 4 * slots > toc_size:
            raise NupError('the .nup folder listings are out of bounds')
        self.children = struct.unpack_from(f'<{slots}I', toc, children_at) if slots else ()

    def _directory(self, index):
        if not 0 <= index < self.dir_count:
            raise NupError('the .nup refers to an invalid folder')
        return struct.unpack_from('<IIIIQ', self.dirs, DIR_SIZE * index)

    def _file(self, index):
        if not 0 <= index < self.file_count:
            raise NupError('the .nup refers to an invalid file')
        return struct.unpack_from('<IIQQQ32sB', self.files, FILE_SIZE * index)

    def _name(self, record):
        offset, length = record[:2]
        if length == 0 or offset > len(self.strings) or length > len(self.strings) - offset:
            raise NupError('the .nup contains an out-of-bounds name')
        return _safe_name(self.strings[offset:offset + length])

    def _children(self, directory):
        _, _, first, count, _ = self._directory(directory)
        return self.children[first:first + count]

    def has_file(self, directory, name):
        for node in self._children(directory):
            if node >= self.dir_count and self._name(self._file(node - self.dir_count)) == name:
                return True
        return False

    def tree_files(self, directory):
        """[(path inside the tree, file index)] of every file below directory, sorted by the UTF-8 bytes of the path."""
        output, visited_dirs, visited_files = [], set(), set()

        def walk(current, prefix, depth):
            if depth > 64 or current in visited_dirs:
                raise NupError('the .nup contains a cyclic or excessively deep folder tree')
            visited_dirs.add(current)
            names = set()
            for node in self._children(current):
                is_dir = node < self.dir_count
                index = node if is_dir else node - self.dir_count
                record = self._directory(index) if is_dir else self._file(index)
                name = self._name(record)
                if name.casefold() in names:
                    raise NupError('the .nup contains duplicate names in one folder')
                names.add(name.casefold())
                path = f'{prefix}/{name}' if prefix else name
                if is_dir:
                    walk(index, path, depth + 1)
                else:
                    if index in visited_files:
                        raise NupError('the .nup lists one file more than once')
                    visited_files.add(index)
                    output.append((path, index))

        walk(directory, '', 0)
        return sorted(output, key=lambda item: item[0].encode('utf-8'))

    def file_chunks(self, index):
        """The file's bytes in chunks, its size and SHA-256 checked at the end."""
        _, _, size, offset, stored, expected, codec = self._file(index)
        if size == 0:
            if hashlib.sha256(b'').digest() != expected:
                raise NupError('an empty .nup file does not match its SHA-256 hash')
            return
        if offset < self.blob_offset or offset > self.length or stored > self.length - offset:
            raise NupError('a .nup file points outside the package')
        self.file.seek(offset)
        digest, produced = hashlib.sha256(), 0
        if codec == 0:
            if stored != size:
                raise NupError('a stored .nup file has a size that differs from its declared size')
            while produced < size:
                chunk = self.file.read(min(CHUNK_SIZE, size - produced))
                if not chunk:
                    raise NupError('a stored .nup file ended early')
                produced += len(chunk)
                digest.update(chunk)
                yield chunk
        elif codec == 1:
            try:
                from compression import zstd
            except ImportError:
                raise NupError('a compressed .nup needs Python 3.14 or newer (compression.zstd)') from None
            with zstd.ZstdFile(_LimitedReader(self.file, stored), 'rb') as reader:
                while True:
                    try:
                        chunk = reader.read(CHUNK_SIZE)
                    except (zstd.ZstdError, EOFError) as e:
                        raise NupError(f'a compressed .nup file could not be decoded: {e}') from None
                    if not chunk:
                        break
                    produced += len(chunk)
                    if produced > size:
                        raise NupError('a decompressed .nup file exceeds its declared size')
                    digest.update(chunk)
                    yield chunk
        else:
            raise NupError(f'the .nup uses an unsupported compression method ({codec})')
        if produced != size:
            raise NupError('a .nup file is shorter than its declared size')
        if digest.digest() != expected:
            raise NupError('a .nup file does not match its SHA-256 hash (damaged file)')

    def extract_tree(self, directory, destination):
        """Writes every file below directory into destination (emptied first). Returns (files, bytes)."""
        destination = Path(destination)
        if destination.is_symlink():
            raise NupError('refusing to write through a symbolic link')
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True)
        total = 0
        files = self.tree_files(directory)
        for relative, index in files:
            path = destination.joinpath(*relative.split('/'))
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix='nup-', delete=False) as output:
                    temporary = Path(output.name)
                    for chunk in self.file_chunks(index):
                        output.write(chunk)
                        total += len(chunk)
                os.replace(temporary, path)
            finally:
                if temporary is not None and temporary.exists():
                    temporary.unlink()
        return len(files), total


class _LimitedReader:
    """At most `remaining` bytes from the current position of file: one zstd extent."""

    def __init__(self, file, remaining):
        self.file, self.remaining = file, remaining

    def readable(self):
        return True

    def read(self, size=-1):
        if self.remaining <= 0:
            return b''
        if size is None or size < 0 or size > self.remaining:
            size = self.remaining
        data = self.file.read(size)
        self.remaining -= len(data)
        return data


class Game:
    """Scarlet or Violet from one .nup (base game, maybe with its update and DLC), or the base game's .nup and a
    second .nup with the update. Use as a context manager."""

    def __init__(self, base, update=None):
        self.packages = []
        try:
            self.packages.append(Package(base))
            if update:
                self.packages.append(Package(update))
            self._select()
        except Exception:
            self.close()
            raise

    def close(self):
        for package in self.packages:
            package.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def _select(self):
        titles = [t for p in self.packages for t in p.titles]
        programs = [t for t in titles if program_id(t['id']) in GAMES and t['kind'] in (KIND_BASE, KIND_UPDATE)]
        games = {program_id(t['id']) for t in programs}
        if not games:
            found = ', '.join(sorted({f'{t["id"]:016X}' for t in titles})) or 'none'
            raise NupError(f'the .nup holds no Pokemon Scarlet or Violet (title IDs found: {found})')
        if len(games) > 1:
            raise NupError('the .nup files hold both Scarlet and Violet: choose the files of one edition')
        self.app_id = games.pop()
        self.name = GAMES[self.app_id]
        bases = [t for t in programs if t['kind'] == KIND_BASE]
        if len(self.packages) > 1 and any(t['package'] is self.packages[1] for t in bases):
            raise NupError('the update .nup holds a base game: choose a .nup with only the update, or one .nup '
                           'that holds the game with its update')
        if not bases:
            raise NupError('the game .nup holds no base game (only an update): choose the .nup of the game itself')
        if len(bases) > 1:
            raise NupError('the .nup holds more than one base game')
        self.base = bases[0]
        if self.base['romfs'] == NONE:
            raise NupError('the base game in the .nup has no RomFS')
        # Titles in version order, the base game first: later ones lay their RomFS over earlier ones.
        self.updates = sorted((t for t in programs if t['kind'] == KIND_UPDATE), key=lambda t: t['version'])
        if any(u['version'] <= self.base['version'] for u in self.updates):
            raise NupError('the .nup holds an update that is not newer than its base game')
        if len({u['version'] for u in self.updates}) != len(self.updates):
            raise NupError('the .nup files hold the same update twice')
        layers = [self.base] + self.updates
        programs_with_exefs = [t for t in layers if t['exefs'] != NONE]
        if not programs_with_exefs:
            raise NupError('the .nup holds no ExeFS (the game program) for the game')
        self.program = programs_with_exefs[-1]
        package = self.program['package']
        if not package.has_file(self.program['exefs'], 'main') or \
                not package.has_file(self.program['exefs'], 'main.npdm'):
            raise NupError('the .nup game program is missing exefs/main or exefs/main.npdm')
        self.layers = layers

    @property
    def has_update(self):
        return bool(self.updates)

    @property
    def version(self):
        return self.layers[-1]['version']

    def extract_exefs(self, destination):
        """The newest program's ExeFS into destination. Returns (files, bytes)."""
        return self.program['package'].extract_tree(self.program['exefs'], destination)

    def romfs_files(self):
        """{path: (package, file index)}: the base game's RomFS with every update laid over it in version order."""
        files = {}
        for title in self.layers:
            if title['romfs'] != NONE:
                for path, index in title['package'].tree_files(title['romfs']):
                    files[path] = (title['package'], index)
        return files

    def pack_romfs(self, image_path, index_path):
        """The RomFS as KarPur's flat image (files one after another) with its index.json, as extract_romfs.py writes
        for an XCI or NSP. Returns (files, bytes, sha256)."""
        files = sorted(self.romfs_files().items(), key=lambda item: item[0].encode('utf-8'))
        image_path, index_path = Path(image_path), Path(index_path)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        entries, digest, offset, temporary = [], hashlib.sha256(), 0, None
        try:
            with tempfile.NamedTemporaryFile(dir=image_path.parent, prefix='romfs-', delete=False) as image:
                temporary = Path(image.name)
                for relative, (package, index) in files:
                    start = offset
                    for chunk in package.file_chunks(index):
                        image.write(chunk)
                        digest.update(chunk)
                        offset += len(chunk)
                    entries.append({'path': relative, 'offset': start, 'size': offset - start})
            os.replace(temporary, image_path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        manifest = {'status': 'pass',
                    'integrity': '.nup tables, file sizes and SHA-256 of every file verified',
                    'romfs_size': offset, 'romfs_sha256': digest.hexdigest(), 'files': entries}
        partial = index_path.with_suffix(index_path.suffix + '.tmp')
        partial.write_text(json.dumps(manifest, indent=1) + '\n', encoding='utf-8')
        os.replace(partial, index_path)
        return len(entries), offset, digest.hexdigest()

    def dlc_titles(self):
        """[(index, title)] of the add-on titles of this game in every package, the newest version of each index."""
        return addon_titles(self.packages, self.app_id)


def addon_titles(packages, app_id):
    """[(index, title)] of the add-on titles (DLC) of app_id with a RomFS in the packages, the newest version of each
    index: an add-on's title ID is the application's + 0x1000 + its index."""
    selected = {}
    for package in packages:
        for title in package.titles:
            index = title['id'] - app_id - 0x1000
            if title['kind'] != KIND_ADDON or title['romfs'] == NONE or not 0 < index < 0x1000:
                continue
            if index not in selected or title['version'] > selected[index]['version']:
                selected[index] = title
            elif title['version'] == selected[index]['version']:
                raise NupError(f'the .nup files hold DLC {index} twice')
    return sorted(selected.items())


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('game', type=Path, help='the game .nup')
    ap.add_argument('update', type=Path, nargs='?', help='a second .nup with the update (optional)')
    a = ap.parse_args()
    try:
        with Game(a.game, a.update) as game:
            print(f'{game.name} ({game.app_id:016X}), base version {game.base["version"]}')
            for u in game.updates:
                print(f'  update: version {u["version"]}, from {u["package"].path.name}')
            print(f'  program from version {game.program["version"]}; DLC titles: {len(game.dlc_titles())}')
    except (NupError, OSError) as e:
        sys.exit(f'error: {e}')


if __name__ == '__main__':
    main()
