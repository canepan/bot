#!/mnt/opt/nicola/tools/bin/python3
"""Report music files (MP3, FLAC, M4A) whose tags are empty or don't match their path.

Expected layout (spaces, underscores and dashes are interchangeable):

    <artist>/<year>-<album>/[cd<N>|disc<N>|disk<N>/]<track>-<title>.<mp3|flac|m4a>

For each file it reports:
- path problems: album directory without year, disc directory not named cdN/discN/diskN,
  file name not in the <track>-<title> form, names that are not valid UTF-8;
- empty tags: artist, album, title, track, year and, inside a numbered disc directory, disc number;
- tags differing from the path (case, accents, apostrophes and separators are ignored).

Names that are not valid UTF-8 (e.g. Latin-1 from old Windows/Samba copies) have their invalid
bytes decoded with --path-encoding (default cp1252), so "M\\xe5ns" compares equal to "Måns".

--fix fills the empty tags from the path and renames the non-UTF-8 files and directories to UTF-8;
tags guessed from a non-UTF-8 name are not written (rerun after the rename).
--overwrite FIELD (repeatable) makes --fix also replace the FIELD tags that differ from the path.
--fix --dry-run prints the changes instead, with the renames as bash `mv` commands.

Config file (TOML, `~/.config/tags-report/config.toml`), CLI options override it:

    exclude = ["@eaDir", "#recycle"]
    path-encoding = "cp850"
    overwrite = ["title"]
"""

from __future__ import annotations

import codecs
import fnmatch
import os
import re
import shlex
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Iterable, Iterator

import click
import mutagen

from tools.libs.config import ClickConfigReader

APP_NAME = 'tags-report'
AUDIO_EXTENSIONS = ('.mp3', '.flac', '.m4a')
DEFAULT_EXCLUDES = ('@eaDir',)
# strict separators for the well-formed <year>-<album>, cdN and <track>-<title> layout
SEPARATORS = r'[-_\s]'
# lenient separators for the loose fallback and for comparison: also '.' and '/' (the latter can't
# appear in a path component, so only a tag carries it, e.g. "AC/DC" against the "AC-DC" directory)
SOFT_SEPARATORS = r'[-_./\s]'
ALBUM_DIR_RE = re.compile(rf'^(\d{{4}}){SEPARATORS}+(.+)$')
DISC_DIR_RE = re.compile(rf'^(?:cd|dis[ck]){SEPARATORS}*(\d*)$', re.IGNORECASE)
FILE_NAME_RE = re.compile(rf'^(\d+){SEPARATORS}+(.+)$')
LOOSE_FILE_NAME_RE = re.compile(rf'^(\d+){SOFT_SEPARATORS}*(.*)$')
# mutagen "easy" key of each checked field, the same for ID3, Vorbis comments (FLAC) and MP4 atoms
TAG_KEYS = {
    'artist': 'artist',
    'album': 'album',
    'title': 'title',
    'track': 'tracknumber',
    'year': 'date',
    'disc': 'discnumber',
}
NUMBER_RE = re.compile(r'^\s*(\d+)')
DEFAULT_PATH_ENCODING = 'cp1252'
# bytes of a file name that are not valid UTF-8 are decoded by Python as lone surrogates (PEP 383)
UNDECODABLE_RE = re.compile('[\udc80-\udcff]')
SHELL_SAFE_BYTES = frozenset(range(0x20, 0x7F)) - set(b"'\\")


def is_undecodable(text: str) -> bool:
    """True for text coming from a file name that is not valid UTF-8.

    >>> is_undecodable(os.fsdecode(b'M\\xe5ns')), is_undecodable('Måns')
    (True, False)
    """
    return bool(UNDECODABLE_RE.search(text))


def recover(text: str, encoding: str = DEFAULT_PATH_ENCODING) -> str:
    """Decode the bytes of a file name that are not valid UTF-8 with a single-byte `encoding`
    (Latin-1 for bytes it doesn't define); valid UTF-8 parts are kept.

    >>> recover(os.fsdecode(b'Caf\\xe9 M\\xc3\\xa5ns \\x80\\x81'))
    'Café Måns €\\x81'
    >>> recover(os.fsdecode(b'Bj\\x94rk'), 'cp850')
    'Björk'
    """
    if not is_undecodable(text):
        return text
    raw = os.fsencode(text)
    out = []
    while raw:
        try:
            out.append(raw.decode('utf-8'))
            break
        except UnicodeDecodeError as e:
            out.append(raw[: e.start].decode('utf-8'))
            for byte in raw[e.start : e.end]:
                try:
                    out.append(bytes([byte]).decode(encoding))
                except UnicodeDecodeError:
                    out.append(bytes([byte]).decode('latin-1'))
            raw = raw[e.end :]
    return ''.join(out)


def shell_quote(text: str) -> str:
    """Quote for bash, writing the bytes of a non-UTF-8 name as $'\\xNN'.

    >>> shell_quote("It's"), shell_quote(os.fsdecode(b"M\\xe5n's"))
    ('\\'It\\'"\\'"\\'s\\'', "$'M\\\\xe5n\\\\x27s'")
    """
    if not is_undecodable(text):
        return shlex.quote(text)
    return "$'" + ''.join(chr(b) if b in SHELL_SAFE_BYTES else f'\\x{b:02x}' for b in os.fsencode(text)) + "'"


def tidy(text: str) -> str:
    """Collapse separators (dash, dot, slash, underscore, whitespace) to single spaces.

    >>> tidy(' My_Title  è ')
    'My Title è'
    >>> tidy('Greatest-Hits'), tidy('AC/DC'), tidy('Vol.2')
    ('Greatest Hits', 'AC DC', 'Vol 2')
    """
    return re.sub(rf'{SOFT_SEPARATORS}+', ' ', text).strip()


def key(text: str) -> str:
    """Normalise text for comparison: case, accents, apostrophes and separators are ignored.

    >>> key("L'Été_Indien - Live") == key('lete indien-live')
    True
    >>> key('AC/DC') == key('AC-DC') == key('ac dc')
    True
    >>> key('Vol.2') == key('Vol. 2')
    True
    """
    text = unicodedata.normalize('NFKD', text.casefold().replace("'", ''))
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(rf'{SOFT_SEPARATORS}+', ' ', text).strip()


def _album_index(dirs: tuple[str, ...]) -> int:
    """Position of the album directory: -2 inside a disc sub-directory, else -1."""
    if len(dirs) >= 2 and (
        DISC_DIR_RE.match(dirs[-1]) or (not ALBUM_DIR_RE.match(dirs[-1]) and ALBUM_DIR_RE.match(dirs[-2]))
    ):
        return -2
    return -1


@dataclass
class Song:
    """Tag values expected for a file, derived from its path; `problems` lists layout deviations.

    `guessed` lists the fields taken from a non-UTF-8 part of the path, decoded with `encoding`.
    """

    path: str
    encoding: str = DEFAULT_PATH_ENCODING
    artist: str | None = field(init=False, default=None)
    album: str | None = field(init=False, default=None)
    year: int | None = field(init=False, default=None)
    disc: int | None = field(init=False, default=None)
    track: int | None = field(init=False, default=None)
    name: str | None = field(init=False, default=None)
    problems: list[str] = field(init=False, default_factory=list)
    guessed: set[str] = field(init=False, default_factory=set)

    def __post_init__(self) -> None:
        parts = PurePath(self.path).parts
        undecodable = [is_undecodable(part) for part in parts]
        names = [recover(part, self.encoding) for part in parts]
        dirs, stem = tuple(names[:-1]), PurePath(names[-1]).stem
        album_index = _album_index(dirs)
        if album_index == -2:
            self._parse_disc_dir(dirs[-1])
            self._guess(undecodable[-2], 'disc')
        if len(dirs) >= -album_index:
            self._parse_album_dir(dirs[album_index])
            self._guess(undecodable[album_index - 1], 'album', 'year')
        if len(dirs) > -album_index:
            self.artist = tidy(dirs[album_index - 1])
            self._guess(undecodable[album_index - 2], 'artist')
        else:
            self.problems.append('no artist directory')
        self._parse_file_name(stem)
        self._guess(undecodable[-1], 'title', 'track')
        if any(undecodable):
            self.problems.append(f'path is not valid UTF-8 (decoded as {self.encoding})')

    def _guess(self, undecodable: bool, *fields: str) -> None:
        if undecodable:
            self.guessed.update(fields)

    def _parse_disc_dir(self, name: str) -> None:
        match = DISC_DIR_RE.match(name)
        if not match:
            self.problems.append(f'disc directory {name!r} is not cdN, discN or diskN')
        elif not match.group(1):
            self.problems.append(f'disc directory {name!r} has no disc number')
        else:
            self.disc = int(match.group(1))

    def _parse_album_dir(self, name: str) -> None:
        match = ALBUM_DIR_RE.match(name)
        if match:
            self.year = int(match.group(1))
            self.album = tidy(match.group(2))
        else:
            self.problems.append(f'album directory {name!r} is not <year>-<album>')
            self.album = tidy(name)

    def _parse_file_name(self, stem: str) -> None:
        match = FILE_NAME_RE.match(stem)
        if not match:
            self.problems.append(f'file name {stem!r} is not <track>-<title>')
            match = LOOSE_FILE_NAME_RE.match(stem)
        if match:
            self.track = int(match.group(1))
            self.name = tidy(match.group(2)) or None
        else:
            self.name = tidy(stem)


Value = str | int | None


@dataclass
class FileReport:
    path: Path
    problems: list[str] = field(default_factory=list)
    # empty tag -> value expected from the path (None if unknown)
    missing: dict[str, Value] = field(default_factory=dict)
    # tag differing from the path -> (tag value, expected value)
    mismatched: dict[str, tuple[Value, Value]] = field(default_factory=dict)
    # fields whose expected value was decoded from a non-UTF-8 name: compared, but not written
    guessed: set[str] = field(default_factory=set)

    @property
    def differences(self) -> list[str]:
        return [f'{name} {actual!r} != {expected!r}' for name, (actual, expected) in self.mismatched.items()]

    def fixes(self, overwrite: Iterable[str] = ()) -> dict[str, Value]:
        """Empty tags whose value is known from the path, plus the mismatching tags of the `overwrite` fields."""
        values = {name: value for name, value in self.missing.items() if value}
        values.update({name: expected for name, (_, expected) in self.mismatched.items() if name in overwrite})
        return {name: value for name, value in values.items() if name not in self.guessed}

    def describe(self, fixes: dict[str, Value]) -> str:
        """name=value list, with the value being replaced for mismatching tags."""
        return ', '.join(
            f'{name}={value!r}' + (f' (was {self.mismatched[name][0]!r})' if name in self.mismatched else '')
            for name, value in fixes.items()
        )


def read_tag(tags: Any, name: str) -> Value:
    """Value of a checked field from mutagen "easy" tags: text for artist/album/title, else the leading number.

    >>> read_tag({'tracknumber': ['3/12']}, 'track'), read_tag({'date': ['1999-05-01']}, 'year')
    (3, 1999)
    >>> read_tag({'title': ['', ' ']}, 'title') is None, read_tag(None, 'artist') is None
    (True, True)
    """
    values = [v for v in (tags or {}).get(TAG_KEYS[name], []) if str(v).strip()]
    if not values:
        return None
    if name in ('artist', 'album', 'title'):
        return str(values[0])
    match = NUMBER_RE.match(str(values[0]))
    return int(match.group(1)) if match else None


def tag_values(tags: Any, song: Song) -> list[tuple[str, Value, Value]]:
    """(field, tag value, expected value) for each checked field."""
    expected: dict[str, Value] = {
        'artist': song.artist,
        'album': song.album,
        'title': song.name,
        'track': song.track,
        'year': song.year,
    }
    if song.disc is not None:
        expected['disc'] = song.disc
    return [(name, read_tag(tags, name), value) for name, value in expected.items()]


def same(actual: Value, expected: Value) -> bool:
    if isinstance(actual, str) and isinstance(expected, str):
        return key(actual) == key(expected)
    return actual == expected


def check_file(path: Path, encoding: str = DEFAULT_PATH_ENCODING) -> FileReport:
    song = Song(str(path.absolute()), encoding)
    report = FileReport(path, problems=list(song.problems), guessed=set(song.guessed))
    try:
        audio = mutagen.File(path, easy=True)
    except (mutagen.MutagenError, OSError) as e:
        report.problems.append(f'cannot read: {e!r}')
        return report
    if audio is None:
        report.problems.append('not recognised as an audio file')
        return report
    if audio.tags is None:
        report.problems.append('no tags')
    for name, actual, expected in tag_values(audio.tags, song):
        if actual in (None, 0):
            report.missing[name] = expected
        elif expected is not None and not same(actual, expected):
            report.mismatched[name] = (actual, expected)
    return report


def write_tags(path: Path, values: dict[str, Value]) -> None:
    """Set the given fields, creating the tag block if the file has none."""
    audio = mutagen.File(path, easy=True)
    if audio.tags is None:
        audio.add_tags()
    for name, value in values.items():
        audio[TAG_KEYS[name]] = str(value)
    audio.save()


def plan_renames(files: Iterable[tuple[Path, Path]], encoding: str = DEFAULT_PATH_ENCODING) -> list[tuple[Path, Path]]:
    """(old, new) renames making the non-UTF-8 names under each (top, file) pair valid UTF-8.

    Deepest first, so each rename happens while its parent still has the old name.
    """
    targets = set()
    for top, path in files:
        parts = path.relative_to(top).parts
        for depth, part in enumerate(parts, start=1):
            if is_undecodable(part):
                targets.add(top.joinpath(*parts[:depth]))
    ordered = sorted(targets, key=lambda p: (-len(p.parts), os.fsencode(p)))
    return [(old, old.with_name(recover(old.name, encoding))) for old in ordered]


def rename(old: Path, new: Path) -> None:
    """Rename without replacing an existing file or directory."""
    if os.path.lexists(new):
        raise FileExistsError(f'{recover(str(new))} already exists')
    old.rename(new)


def find_audio_files(top: Path, excludes: Iterable[str] = DEFAULT_EXCLUDES) -> Iterator[Path]:
    """Music files under `top` (case-insensitive extension), skipping any path component matching `excludes`."""
    excludes = tuple(excludes)
    for path in sorted(top.rglob('*')):
        parts = path.relative_to(top).parts
        if path.suffix.lower() not in AUDIO_EXTENSIONS or any(
            fnmatch.fnmatch(p, pattern) for p in parts for pattern in excludes
        ):
            continue
        if path.is_file():
            yield path


def check_encoding(ctx: click.Context, param: click.Parameter, value: str) -> str:
    try:
        return codecs.lookup(value).name
    except LookupError:
        raise click.BadParameter(f'unknown encoding {value!r}', ctx=ctx, param=param) from None


def apply_fixes(
    reports: list[FileReport],
    renames: list[tuple[Path, Path]],
    encoding: str,
    dry_run: bool,
    overwrite: Iterable[str] = (),
) -> None:
    """Write the missing (and `overwrite`) tags, then rename (paths change after it); with dry_run only print them."""
    for report in reports:
        display = recover(str(report.path), encoding)
        fixes = report.fixes(overwrite)
        values = report.describe(fixes)
        if not dry_run:
            try:
                write_tags(report.path, fixes)
            except (mutagen.MutagenError, OSError) as e:
                click.echo(f'{display}: cannot set {values}: {e!r}')
                continue
        click.echo(f'{display}: {"would set" if dry_run else "set"} {values}')
    if renames and dry_run:
        click.echo('# rename to UTF-8 (bash):')
    for old, new in renames:
        if dry_run:
            click.echo(f'mv -n -- {shell_quote(str(old))} {shell_quote(str(new))}')
            continue
        try:
            rename(old, new)
            click.echo(f'renamed {recover(str(old), encoding)!r}')
        except OSError as e:
            click.echo(f'cannot rename {recover(str(old), encoding)!r}: {e}')


@click.command()
@ClickConfigReader(APP_NAME).option(envvar='TAGS_REPORT_CONFIG')
@click.option(
    '--exclude',
    '-x',
    multiple=True,
    default=DEFAULT_EXCLUDES,
    show_default=True,
    help='Glob of file or directory names to skip; repeatable, replaces the default.',
)
@click.option(
    '--path-encoding',
    default=DEFAULT_PATH_ENCODING,
    show_default=True,
    callback=check_encoding,
    help='Single-byte encoding of file names that are not valid UTF-8 (e.g. latin-1, cp850, mac-roman).',
)
@click.option('--fix', is_flag=True, help='Write the empty tags known from the path, rename non-UTF-8 names.')
@click.option(
    '--overwrite',
    '-o',
    multiple=True,
    type=click.Choice(list(TAG_KEYS)),
    help='With --fix, also replace this tag when it differs from the path; repeatable.',
)
@click.option('--dry-run', '-n', is_flag=True, help='Only print what --fix would do (renames as mv commands).')
@click.argument('sources', nargs=-1, type=click.Path(exists=True, path_type=Path))
def main(
    sources: tuple[Path, ...],
    exclude: tuple[str, ...],
    path_encoding: str,
    fix: bool,
    overwrite: tuple[str, ...],
    dry_run: bool,
) -> None:
    """Check the music files in SOURCES (directories, scanned recursively, or files; default: current directory)."""
    counts = {'files': 0, 'missing': 0, 'differences': 0, 'problems': 0}
    reports = []
    files = []
    for source in sources or (Path('.'),):
        top = source if source.is_dir() else source.parent
        for audio_file in find_audio_files(source, exclude) if source.is_dir() else [source]:
            report = check_file(audio_file, path_encoding)
            display = recover(str(audio_file), path_encoding)
            counts['files'] += 1
            for line in report.problems + report.differences:
                click.echo(f'{display} - {line}')
            if report.missing:
                click.echo(f'{display}: missing {", ".join(report.missing)}')
            counts['missing'] += bool(report.missing)
            counts['differences'] += bool(report.differences)
            counts['problems'] += bool(report.problems)
            if report.fixes(overwrite):
                reports.append(report)
            files.append((top, audio_file))
    renames = plan_renames(files, path_encoding)
    if fix or dry_run:
        apply_fixes(reports, renames, path_encoding, dry_run, overwrite)
    elif reports or renames:
        click.echo(f'{len(reports)} files with tags to fill, {len(renames)} names to rename: see --fix --dry-run')
    click.echo(
        f'Checked {counts["files"]} files: {counts["missing"]} with empty tags, '
        f'{counts["differences"]} with mismatching tags, {counts["problems"]} with path or read problems'
    )


if __name__ == '__main__':
    main()
