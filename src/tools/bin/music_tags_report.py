#!/mnt/opt/nicola/tools/bin/python3
"""Report MP3 files whose ID3 tags are empty or don't match their path.

Expected layout (spaces, underscores and dashes are interchangeable):

    <artist>/<year>-<album>/[cd<N>|disc<N>|disk<N>/]<track>-<title>.mp3

For each file it reports:
- path problems: album directory without year, disc directory not named cdN/discN/diskN,
  file name not in the <track>-<title> form;
- empty tags: artist, album, title, track, year and, inside a numbered disc directory, disc number;
- tags differing from the path (case, accents, apostrophes and separators are ignored).
At the end it prints the eyeD3 commands that fill the empty tags from the path.

Config file (TOML, `~/.config/tags-report/config.toml`), CLI options override it:

    exclude = ["@eaDir", "#recycle"]
    commands = false
"""

from __future__ import annotations

import fnmatch
import logging
import re
import shlex
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Iterable, Iterator

import click
import eyed3

from tools.libs.config import ClickConfigReader

APP_NAME = 'tags-report'
DEFAULT_EXCLUDES = ('@eaDir',)
SEPARATORS = r'[-_\s]'
ALBUM_DIR_RE = re.compile(rf'^(\d{{4}}){SEPARATORS}+(.+)$')
DISC_DIR_RE = re.compile(rf'^(?:cd|dis[ck]){SEPARATORS}*(\d*)$', re.IGNORECASE)
FILE_NAME_RE = re.compile(rf'^(\d+){SEPARATORS}+(.+)$')
LOOSE_FILE_NAME_RE = re.compile(r'^(\d+)[-_.\s]*(.*)$')
# eyeD3 option setting each checked field
EYED3_OPTIONS = {
    'artist': 'artist',
    'album': 'album',
    'title': 'title',
    'track': 'track',
    'year': 'release-year',
    'disc': 'disc-num',
}


def tidy(text: str) -> str:
    """Underscores to spaces, collapse whitespace.

    >>> tidy(' My_Title  è ')
    'My Title è'
    """
    return re.sub(r'[_\s]+', ' ', text).strip()


def key(text: str) -> str:
    """Normalise text for comparison: case, accents, apostrophes and separators are ignored.

    >>> key("L'Été_Indien - Live") == key('lete indien-live')
    True
    """
    text = unicodedata.normalize('NFKD', text.casefold().replace("'", ''))
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(rf'{SEPARATORS}+', ' ', text).strip()


def _album_index(dirs: tuple[str, ...]) -> int:
    """Position of the album directory: -2 inside a disc sub-directory, else -1."""
    if len(dirs) >= 2 and (
        DISC_DIR_RE.match(dirs[-1]) or (not ALBUM_DIR_RE.match(dirs[-1]) and ALBUM_DIR_RE.match(dirs[-2]))
    ):
        return -2
    return -1


@dataclass
class Song:
    """Tag values expected for a file, derived from its path; `problems` lists layout deviations."""

    path: str
    artist: str | None = field(init=False, default=None)
    album: str | None = field(init=False, default=None)
    year: int | None = field(init=False, default=None)
    disc: int | None = field(init=False, default=None)
    track: int | None = field(init=False, default=None)
    name: str | None = field(init=False, default=None)
    problems: list[str] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        path = PurePath(self.path)
        dirs = path.parent.parts
        album_index = _album_index(dirs)
        if album_index == -2:
            self._parse_disc_dir(dirs[-1])
        if len(dirs) >= -album_index:
            self._parse_album_dir(dirs[album_index])
        if len(dirs) > -album_index:
            self.artist = tidy(dirs[album_index - 1])
        else:
            self.problems.append('no artist directory')
        self._parse_file_name(path.stem)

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
    differences: list[str] = field(default_factory=list)

    def fix_command(self) -> str | None:
        """eyeD3 command setting the empty tags whose value is known from the path."""
        args = [f'--{EYED3_OPTIONS[name]} {shlex.quote(str(value))}' for name, value in self.missing.items() if value]
        return f'eyeD3 {" ".join(args)} {shlex.quote(str(self.path))}' if args else None


def tag_values(tag: Any, song: Song) -> list[tuple[str, Value, Value]]:
    """(field, tag value, expected value) for each checked field."""
    if tag is None:
        actual: list[Value] = [None] * 5
    else:
        date = tag.getBestDate()
        actual = [tag.artist, tag.album, tag.title, tag.track_num.count, date.year if date else None]
    values = list(
        zip(
            ('artist', 'album', 'title', 'track', 'year'),
            actual,
            (song.artist, song.album, song.name, song.track, song.year),
        )
    )
    if song.disc is not None:
        values.append(('disc', tag.disc_num.count if tag else None, song.disc))
    return values


def same(actual: Value, expected: Value) -> bool:
    if isinstance(actual, str) and isinstance(expected, str):
        return key(actual) == key(expected)
    return actual == expected


def check_file(path: Path) -> FileReport:
    song = Song(str(path.absolute()))
    report = FileReport(path, problems=list(song.problems))
    try:
        audiofile = eyed3.load(path)
    except Exception as e:
        report.problems.append(f'cannot read: {e!r}')
        return report
    if audiofile is None:
        report.problems.append('not recognised as an MP3 file')
        return report
    if audiofile.tag is None:
        report.problems.append('no ID3 tag')
    for name, actual, expected in tag_values(audiofile.tag, song):
        if actual in (None, '', 0):
            report.missing[name] = expected
        elif expected is not None and not same(actual, expected):
            report.differences.append(f'{name} {actual!r} != {expected!r}')
    return report


def find_mp3s(top: Path, excludes: Iterable[str] = DEFAULT_EXCLUDES) -> Iterator[Path]:
    """MP3 files under `top` (case-insensitive extension), skipping any path component matching `excludes`."""
    excludes = tuple(excludes)
    for path in sorted(top.rglob('*')):
        parts = path.relative_to(top).parts
        if path.suffix.lower() != '.mp3' or any(fnmatch.fnmatch(p, pattern) for p in parts for pattern in excludes):
            continue
        if path.is_file():
            yield path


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
    '--commands/--no-commands', default=True, show_default=True, help='Print eyeD3 commands filling empty tags.'
)
@click.argument('sources', nargs=-1, type=click.Path(exists=True, path_type=Path))
def main(sources: tuple[Path, ...], exclude: tuple[str, ...], commands: bool) -> None:
    """Check the MP3 files in SOURCES (directories, scanned recursively, or files; default: current directory)."""
    eyed3.log.setLevel(logging.ERROR)
    counts = {'files': 0, 'missing': 0, 'differences': 0, 'problems': 0}
    fixes = []
    for source in sources or (Path('.'),):
        for mp3 in find_mp3s(source, exclude) if source.is_dir() else [source]:
            report = check_file(mp3)
            counts['files'] += 1
            for line in report.problems + report.differences:
                click.echo(f'{mp3} - {line}')
            if report.missing:
                click.echo(f'{mp3}: missing {", ".join(report.missing)}')
            counts['missing'] += bool(report.missing)
            counts['differences'] += bool(report.differences)
            counts['problems'] += bool(report.problems)
            fix = report.fix_command()
            if fix:
                fixes.append(fix)
    if commands and fixes:
        click.echo('\n'.join(fixes))
    click.echo(
        f'Checked {counts["files"]} files: {counts["missing"]} with empty tags, '
        f'{counts["differences"]} with mismatching tags, {counts["problems"]} with path or read problems'
    )


if __name__ == '__main__':
    main()
