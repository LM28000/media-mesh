import pytest

from app.parse import Parsed, parse_path, split_title_year, subtitle_language, tmdb_id_from_nfo


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Big Buck Bunny (2008)", ("Big Buck Bunny", 2008)),
        ("Big.Buck.Bunny.2008.1080p.x265", ("Big Buck Bunny", 2008)),
        ("Blade Runner 2049 (2017)", ("Blade Runner 2049", 2017)),
        ("Blade.Runner.2049.2017.2160p", ("Blade Runner 2049", 2017)),
        ("1917 (2019)", ("1917", 2019)),
        ("1917", ("1917", None)),
        ("Sintel", ("Sintel", None)),
        ("Tears_of_Steel_1080p_BluRay", ("Tears of Steel", None)),
        ("Le Fabuleux Destin d'Amélie Poulain (2001)", ("Le Fabuleux Destin d'Amélie Poulain", 2001)),
    ],
)
def test_split_title_year(name, expected):
    assert split_title_year(name) == expected


def test_movie_in_folder():
    assert parse_path(("Sintel (2010)", "Sintel (2010).mkv"), "movie") == Parsed("movie", "Sintel", 2010)


def test_movie_year_from_folder_when_file_has_none():
    assert parse_path(("Sintel (2010)", "sintel-final.mkv"), "movie") == Parsed("movie", "Sintel", 2010)


def test_movie_scene_name_at_root():
    assert parse_path(("Big.Buck.Bunny.2008.1080p.mkv",), "movie") == Parsed("movie", "Big Buck Bunny", 2008)


def test_episode_classic_layout():
    p = parse_path(("Pioneer One (2010)", "Season 01", "Pioneer One - S01E02.mkv"), "series")
    assert p == Parsed("episode", "Pioneer One", 2010, 1, 2)


def test_episode_show_from_filename_when_flat():
    p = parse_path(("Pioneer.One.S01E03.720p.mkv",), "series")
    assert p == Parsed("episode", "Pioneer One", None, 1, 3)


def test_episode_alt_numbering():
    assert parse_path(("Pioneer One", "Pioneer One 1x04.mkv"), "series") == Parsed("episode", "Pioneer One", None, 1, 4)


def test_series_library_rejects_unparseable_file():
    assert parse_path(("Pioneer One", "bonus.mkv"), "series") is None


def test_auto_library_detects_both():
    assert parse_path(("Show", "Show S02E01.mkv"), "auto").kind == "episode"
    assert parse_path(("Film (1999).mkv",), "auto").kind == "movie"


def test_nfo():
    assert tmdb_id_from_nfo("<movie><tmdbid>10378</tmdbid></movie>") == 10378
    assert tmdb_id_from_nfo('<tvshow><uniqueid type="tmdb" default="true">33870</uniqueid></tvshow>') == 33870
    assert tmdb_id_from_nfo("<movie></movie>") is None


def test_subtitle_language():
    assert subtitle_language("Sintel (2010)", "Sintel (2010).fr.srt") == ("fr", False)
    assert subtitle_language("Sintel (2010)", "Sintel (2010).en.forced.srt") == ("en", True)
    assert subtitle_language("Sintel (2010)", "Sintel (2010).srt") == (None, False)


def test_source_id_matches_gateway():
    # Même valeur que gateway/tests : l'agent et la gateway doivent calculer le même identifiant.
    from app.sources import source_id

    assert source_id("n1", "films/a.mkv") == "f31d74fc-d34b-59b6-aa1f-1fd9f2ce490c"
