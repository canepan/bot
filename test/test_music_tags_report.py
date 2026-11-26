from pathlib import Path

import mutagen
import pytest
from click.testing import CliRunner

from tools.bin.music_tags_report import Song, check_file, find_audio_files, main, write_tags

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
    assert report.fixes == {}


@pytest.mark.parametrize('ext', EXTENSIONS)
def test_check_file_missing(library, ext):
    path = library(f"The Artist/1999-The Album/CD2/07-It's Me.{ext}", album='The Album', tracknumber='7')
    report = check_file(path)
    assert report.problems == []
    assert report.missing == {'artist': 'The Artist', 'title': "It's Me", 'year': 1999, 'disc': 2}
    assert report.fixes == report.missing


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
    'extra_args,config,expect_written',
    (
        ([], None, False),
        (['--fix'], None, True),
        ([], 'fix = true\n', True),
    ),
)
def test_main(library, tmp_path, extra_args, config, expect_written):
    library('The_Artist/1999-The_Album/01-My_Song-Live.flac', **FULL_TAGS)
    second = library('The_Artist/1999-The_Album/02-Second.m4a', artist='The Artist')
    config_file = tmp_path / 'config.toml'
    config_file.write_text(config or '')
    result = CliRunner().invoke(main, ['--config', str(config_file), *extra_args, str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert 'Checked 2 files: 1 with empty tags, 0 with mismatching tags, 0 with path or read problems' in result.output
    assert '02-Second.m4a: missing album, title, track, year' in result.output
    verb = 'set' if expect_written else 'would set'
    assert f"02-Second.m4a: {verb} album='The Album', title='Second', track=2, year=1999" in result.output
    assert (check_file(second).missing == {}) == expect_written
