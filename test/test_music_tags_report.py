import logging
import shlex
from pathlib import Path

import eyed3
import pytest
from click.testing import CliRunner
from eyed3.id3 import Tag

from tools.bin.music_tags_report import Song, check_file, find_mp3s, main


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


# Smallest content eyed3 recognises as an MP3: one MPEG-1 layer III frame
MPEG_FRAME = b'\xff\xfb\x90\x64' + b'\x00' * 413


@pytest.fixture
def library(tmp_path):
    eyed3.log.setLevel(logging.ERROR)

    def make(rel_path: str, **tags) -> Path:
        path = tmp_path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(MPEG_FRAME)
        if tags:
            tag = Tag()
            for name, value in tags.items():
                setattr(tag, name, value)
            tag.save(str(path))
        return path

    yield make
    print(sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob('*')))


FULL_TAGS = dict(artist='The Artist', album='The Album', title='My Song - Live', track_num=(1, None), release_date=1999)


def test_check_file_ok(library):
    path = library('The_Artist/1999-The_Album/01-My_Song-Live.mp3', **FULL_TAGS)
    report = check_file(path)
    assert (report.problems, report.missing, report.differences) == ([], {}, [])
    assert report.fix_command() is None


def test_check_file_missing(library):
    path = library("The Artist/1999-The Album/CD2/07-It's Me.mp3", album='The Album', track_num=(7, None))
    report = check_file(path)
    assert report.problems == []
    assert report.missing == {'artist': 'The Artist', 'title': "It's Me", 'year': 1999, 'disc': 2}
    assert report.fix_command() == (
        "eyeD3 --artist 'The Artist' --title 'It'\"'\"'s Me' --release-year 1999 --disc-num 2 " + shlex.quote(str(path))
    )


def test_check_file_differences(library):
    path = library('Other/2000-Other Album/02-Another.mp3', **FULL_TAGS)
    report = check_file(path)
    assert report.missing == {}
    assert report.differences == [
        "artist 'The Artist' != 'Other'",
        "album 'The Album' != 'Other Album'",
        "title 'My Song - Live' != 'Another'",
        'track 1 != 2',
        'year 1999 != 2000',
    ]


def test_check_file_no_tag(library):
    report = check_file(library('A/1999-B/01-C.mp3'))
    assert report.problems == ['no ID3 tag']
    assert report.missing == {'artist': 'A', 'album': 'B', 'title': 'C', 'track': 1, 'year': 1999}


def test_check_file_unreadable(library):
    path = library('A/1999-B/01-C.mp3')
    path.write_bytes(b'garbage' * 10)
    report = check_file(path)
    assert report.problems == ['not recognised as an MP3 file']
    assert report.missing == {}


def test_find_mp3s(library, tmp_path):
    library('A/1999-B/01-C.mp3')
    library('A/1999-B/02-D.MP3')
    library('A/1999-B/cover.jpg')
    library('A/@eaDir/01-C.mp3')
    library('A/skip/01-C.mp3')
    found = [str(p.relative_to(tmp_path)) for p in find_mp3s(tmp_path, ['@eaDir', 'sk*'])]
    assert found == ['A/1999-B/01-C.mp3', 'A/1999-B/02-D.MP3']


@pytest.mark.parametrize(
    "extra_args,config,expect_commands",
    (
        ([], None, True),
        (['--no-commands'], None, False),
        ([], 'commands = false\n', False),
        (['--commands'], 'commands = false\n', True),
    ),
)
def test_main(library, tmp_path, extra_args, config, expect_commands):
    library('The_Artist/1999-The_Album/01-My_Song-Live.mp3', **FULL_TAGS)
    library('The_Artist/1999-The_Album/02-Second.mp3', artist='The Artist')
    config_file = tmp_path / 'config.toml'
    config_file.write_text(config or '')
    result = CliRunner().invoke(main, ['--config', str(config_file), *extra_args, str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert 'Checked 2 files: 1 with empty tags, 0 with mismatching tags, 0 with path or read problems' in result.output
    assert '02-Second.mp3: missing album, title, track, year' in result.output
    assert ('eyeD3 --album' in result.output) == expect_commands
