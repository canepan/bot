import os
import shlex
from pathlib import Path
from unittest import mock

import mutagen
import pytest
from click.testing import CliRunner

from tools.bin.music_tags_report import (
    FileReport,
    Song,
    check_file,
    find_audio_files,
    main,
    plan_renames,
    rename,
    write_tags,
)

# 0.1 s of silence, no tags (ffmpeg -f lavfi -i anullsrc=r=8000:cl=mono -t 0.1 -map_metadata -1 silence.<ext>)
FIXTURES = Path(__file__).parent / 'fixtures' / 'audio'
EXTENSIONS = ('mp3', 'flac', 'm4a')


@pytest.mark.parametrize(
    "full_path,expected_year,expected_album,expected_artist,expected_n,expected_title",
    (
        ("yaddayadda/artist/1974-album/5 - My Title.mp3", 1974, "album", "artist", 5, "My Title"),
        ("yaddayadda/artist/1974- album/3. My Title, jet-set.mp3", 1974, "album", "artist", 3, "My Title, jet-set"),
        ("yaddayadda/Artist_Name/1974 - album/disc/01-My title è.mp3", 1974, "album", "Artist Name", 1, "My title è"),
        ("yaddayadda/Artist/1974 - album/disc 1/21-Other tit.mp3", 1974, "album", "Artist", 21, "Other tit"),
    ),
)
def test_song_class(full_path, expected_year, expected_album, expected_artist, expected_n, expected_title):
    song = Song(full_path)
    assert song.year == expected_year
    assert song.album == expected_album
    assert song.artist == expected_artist
    assert song.name == expected_title
    assert song.track == expected_n


@pytest.mark.parametrize(
    "full_path,expected_disc,expected_problems",
    (
        ("Artist/1974-Album/01-Title.mp3", None, []),
        ("Artist/1974_Album_Name/01_Title.mp3", None, []),
        ("Artist/1974-Album/CD2/01-Title.mp3", 2, []),
        ("Artist/1974-Album/disk_3/01-Title.mp3", 3, []),
        ("Artist/1974-Album/disc-1/01 Title.mp3", 1, []),
        ("Artist/1974-Album/cd/01-Title.mp3", None, ["disc directory 'cd' has no disc number"]),
        ("Artist/1974-Album/Bonus/01-Title.mp3", None, ["disc directory 'Bonus' is not cdN, discN or diskN"]),
        ("Artist/Album/01-Title.mp3", None, ["album directory 'Album' is not <year>-<album>"]),
        ("Artist/1974-Album/Title.mp3", None, ["file name 'Title' is not <track>-<title>"]),
        ("Artist/1974-Album/3. Title.mp3", None, ["file name '3. Title' is not <track>-<title>"]),
    ),
)
def test_song_layout(full_path, expected_disc, expected_problems):
    song = Song(full_path)
    assert song.disc == expected_disc
    assert song.problems == expected_problems


def test_song_without_number_has_no_track():
    song = Song("Artist/1974-Album/Title.mp3")
    assert song.track is None
    assert song.name == "Title"


@pytest.fixture
def library(tmp_path):
    """make(rel_path, **easy_tags) copies the silent fixture with the same extension; no tags: tags removed."""

    def make(rel_path: str, **tags) -> Path:
        path = tmp_path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fixture = FIXTURES / f'silence{path.suffix.lower()}'
        path.write_bytes(fixture.read_bytes() if fixture.exists() else b'')
        if fixture.exists():
            audio = mutagen.File(path, easy=True)
            if tags:
                if audio.tags is None:
                    audio.add_tags()
                audio.update(tags)
                audio.save()
            else:
                audio.delete()
        return path

    yield make
    print(sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob('*')))


FULL_TAGS = dict(artist='The Artist', album='The Album', title='My Song - Live', tracknumber='1/12', date='1999-05-01')


@pytest.mark.parametrize('ext', EXTENSIONS)
def test_check_file_ok(library, ext):
    path = library(f'The_Artist/1999-The_Album/01-My_Song-Live.{ext}', **FULL_TAGS)
    report = check_file(path)
    assert (report.problems, report.missing, report.differences) == ([], {}, [])
    assert report.fixes() == {}


@pytest.mark.parametrize('ext', EXTENSIONS)
def test_check_file_missing(library, ext):
    path = library(f"The Artist/1999-The Album/CD2/07-It's Me.{ext}", album='The Album', tracknumber='7')
    report = check_file(path)
    assert report.problems == []
    assert report.missing == {'artist': 'The Artist', 'title': "It's Me", 'year': 1999, 'disc': 2}
    assert report.fixes() == report.missing


@pytest.mark.parametrize('ext', EXTENSIONS)
def test_check_file_differences(library, ext):
    path = library(f'Other/2000-Other Album/02-Another.{ext}', **FULL_TAGS)
    report = check_file(path)
    assert report.missing == {}
    assert report.differences == [
        "artist 'The Artist' != 'Other'",
        "album 'The Album' != 'Other Album'",
        "title 'My Song - Live' != 'Another'",
        'track 1 != 2',
        'year 1999 != 2000',
    ]


@pytest.mark.parametrize('ext', ('mp3', 'flac'))  # removing all MP4 atoms still leaves an empty tag block
def test_check_file_no_tag(library, ext):
    report = check_file(library(f'A/1999-B/01-C.{ext}'))
    assert report.problems == ['no tags']
    assert report.missing == {'artist': 'A', 'album': 'B', 'title': 'C', 'track': 1, 'year': 1999}


@pytest.mark.parametrize(
    'rel_path,expected_problem',
    (
        ('A/1999-B/01-C.mp3', "cannot read: HeaderNotFoundError(\"can't sync to MPEG frame\")"),
        ('A/1999-B/01-C.txt', 'not recognised as an audio file'),
    ),
)
def test_check_file_unreadable(library, rel_path, expected_problem):
    path = library(rel_path)
    path.write_bytes(b'garbage' * 10)
    report = check_file(path)
    assert report.problems == [expected_problem]
    assert report.missing == {}


@pytest.mark.parametrize('ext', EXTENSIONS)
def test_write_tags(library, ext):
    path = library(f'A/1999-B/disc2/01-C.{ext}', artist='A')
    write_tags(path, {'title': 'C', 'track': 1, 'year': 1999, 'disc': 2})
    assert check_file(path).missing == {'album': 'B'}


def test_find_audio_files(library, tmp_path):
    library('A/1999-B/01-C.mp3')
    library('A/1999-B/02-D.MP3')
    library('A/1999-B/03-E.flac')
    library('A/1999-B/04-F.m4a')
    library('A/1999-B/cover.jpg')
    library('A/@eaDir/01-C.mp3')
    library('A/skip/01-C.mp3')
    found = [str(p.relative_to(tmp_path)) for p in find_audio_files(tmp_path, ['@eaDir', 'sk*'])]
    assert found == ['A/1999-B/01-C.mp3', 'A/1999-B/02-D.MP3', 'A/1999-B/03-E.flac', 'A/1999-B/04-F.m4a']


@pytest.mark.parametrize(
    'extra_args,config,expected_line,expect_written',
    (
        ([], None, '1 files with tags to fill, 0 names to rename: see --fix --dry-run', False),
        (['--fix', '--dry-run'], None, "02-Second.m4a: would set album='The Album'", False),
        (['-n'], None, "02-Second.m4a: would set album='The Album'", False),
        (['--fix'], None, "02-Second.m4a: set album='The Album'", True),
        ([], 'fix = true\n', "02-Second.m4a: set album='The Album'", True),
    ),
)
def test_main(library, tmp_path, extra_args, config, expected_line, expect_written):
    library('The_Artist/1999-The_Album/01-My_Song-Live.flac', **FULL_TAGS)
    second = library('The_Artist/1999-The_Album/02-Second.m4a', artist='The Artist')
    config_file = tmp_path / 'config.toml'
    config_file.write_text(config or '')
    result = CliRunner().invoke(main, ['--config', str(config_file), *extra_args, str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert 'Checked 2 files: 1 with empty tags, 0 with mismatching tags, 0 with path or read problems' in result.output
    assert '02-Second.m4a: missing album, title, track, year' in result.output
    assert expected_line in result.output
    assert (check_file(second).missing == {}) == expect_written


def test_main_bad_encoding(tmp_path):
    result = CliRunner().invoke(main, ['--path-encoding', 'nope', str(tmp_path)])
    assert result.exit_code == 2
    assert "unknown encoding 'nope'" in result.output


# Non-UTF-8 names can't be created on macOS (APFS), so these use paths as Python decodes them on Linux.
def undecodable(raw: bytes) -> str:
    return os.fsdecode(raw)


@pytest.mark.parametrize(
    'raw_path,encoding,expected_artist,expected_name,expected_guessed',
    (
        (b'M\xe5ns/1999-Album/01-Title.mp3', 'cp1252', 'Måns', 'Title', {'artist'}),
        (b'Artist/1999-Caf\xe9/cd1/01-Title.mp3', 'cp1252', 'Artist', 'Title', {'album', 'year'}),
        (b'Artist/1999-Album/cd\xb2/01-Title.mp3', 'cp1252', 'Artist', 'Title', {'disc'}),
        (b'Bj\x94rk/1999-Album/01-Gr\x81n.mp3', 'cp850', 'Björk', 'Grün', {'artist', 'title', 'track'}),
    ),
)
def test_song_not_utf8(raw_path, encoding, expected_artist, expected_name, expected_guessed):
    song = Song(undecodable(raw_path), encoding)
    assert (song.artist, song.name, song.guessed) == (expected_artist, expected_name, expected_guessed)
    assert song.problems[-1] == f'path is not valid UTF-8 (decoded as {encoding})'


@pytest.mark.parametrize(
    'overwrite,expected_fixes,expected_description',
    (
        ((), {'album': 'Album'}, "album='Album'"),
        (('title',), {'album': 'Album', 'title': 'Morna'}, "album='Album', title='Morna' (was 'Track 5')"),
        (
            ('title', 'artist', 'track'),
            {'album': 'Album', 'title': 'Morna'},
            "album='Album', title='Morna' (was 'Track 5')",
        ),
    ),
)
def test_fixes(overwrite, expected_fixes, expected_description):
    report = FileReport(
        Path('x.mp3'),
        missing={'artist': 'Måns', 'album': 'Album', 'year': None},
        mismatched={'title': ('Track 5', 'Morna')},
        guessed={'artist'},
    )
    fixes = report.fixes(overwrite)
    assert fixes == expected_fixes
    assert report.describe(fixes) == expected_description
    assert report.differences == ["title 'Track 5' != 'Morna'"]


@pytest.mark.parametrize(
    'extra_args,config,expected_line,expected_title',
    (
        (['--fix'], None, None, 'Track 5'),
        (['--fix', '--overwrite', 'title', '-n'], None, "would set title='Morna' (was 'Track 5')", 'Track 5'),
        (['--fix', '-o', 'title'], None, "set title='Morna' (was 'Track 5')", 'Morna'),
        (['--fix'], 'overwrite = ["title"]\n', "set title='Morna' (was 'Track 5')", 'Morna'),
    ),
)
def test_main_overwrite(library, tmp_path, extra_args, config, expected_line, expected_title):
    path = library(
        'Artist/2003-Album/05 - Morna.mp3',
        artist='Artist',
        album='Album',
        title='Track 5',
        tracknumber='5',
        date='2003',
    )
    config_file = tmp_path / 'config.toml'
    config_file.write_text(config or '')
    result = CliRunner().invoke(main, ['--config', str(config_file), *extra_args, str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "05 - Morna.mp3 - title 'Track 5' != 'Morna'" in result.output
    if expected_line:
        assert f'05 - Morna.mp3: {expected_line}' in result.output
    else:
        assert 'set ' not in result.output
    assert mutagen.File(path, easy=True)['title'] == [expected_title]


def test_main_overwrite_invalid(tmp_path):
    result = CliRunner().invoke(main, ['--overwrite', 'genre', str(tmp_path)])
    assert result.exit_code == 2
    assert "'genre' is not one of" in result.output


def test_plan_renames():
    top = Path('/music')
    files = [
        (top, top / undecodable(b'M\xe5ns/1999-Caf\xe9/01-A.mp3')),
        (top, top / undecodable(b'M\xe5ns/1999-Caf\xe9/02-\xc9t\xe9.mp3')),
        (top, top / 'Ok/1999-Album/01-A.mp3'),
    ]
    album_dir = top / undecodable(b'M\xe5ns/1999-Caf\xe9')
    assert plan_renames(files) == [
        (album_dir / undecodable(b'02-\xc9t\xe9.mp3'), album_dir / '02-Été.mp3'),
        (album_dir, album_dir.with_name('1999-Café')),
        (top / undecodable(b'M\xe5ns'), top / 'Måns'),
    ]


def test_rename_keeps_existing(tmp_path):
    (tmp_path / 'old').write_text('old')
    (tmp_path / 'new').write_text('new')
    with pytest.raises(FileExistsError):
        rename(tmp_path / 'old', tmp_path / 'new')
    rename(tmp_path / 'old', tmp_path / 'newer')
    assert (tmp_path / 'newer').read_text() == 'old'


@pytest.fixture
def mock_rename(monkeypatch):
    mock_obj = mock.Mock(name='rename')
    monkeypatch.setattr('tools.bin.music_tags_report.rename', mock_obj)
    yield mock_obj
    print(f'{mock_obj} {mock_obj.mock_calls}')


@pytest.fixture
def mock_find_audio_files(monkeypatch, tmp_path):
    mock_obj = mock.Mock(name='find_audio_files', return_value=[tmp_path / undecodable(b'M\xe5ns/1999-Album/01-A.mp3')])
    monkeypatch.setattr('tools.bin.music_tags_report.find_audio_files', mock_obj)
    yield mock_obj
    print(f'{mock_obj} {mock_obj.mock_calls}')


@pytest.mark.parametrize('dry_run', (True, False))
def test_main_not_utf8(tmp_path, mock_find_audio_files, mock_rename, dry_run):
    result = CliRunner().invoke(main, ['--fix', *(['--dry-run'] if dry_run else []), str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert f'{tmp_path}/Måns/1999-Album/01-A.mp3 - path is not valid UTF-8 (decoded as cp1252)' in result.output
    old, new = tmp_path / undecodable(b'M\xe5ns'), tmp_path / 'Måns'
    if dry_run:
        assert f"mv -n -- $'{tmp_path}/M\\xe5ns' {shlex.quote(str(new))}" in result.output
        mock_rename.assert_not_called()
    else:
        assert f"renamed '{tmp_path}/Måns'" in result.output
        mock_rename.assert_called_once_with(old, new)
