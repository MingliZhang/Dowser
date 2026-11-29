import re

import pytest

from app import naming


def test_sanitize_replaces_illegal_characters():
    assert naming.sanitize('a/b\\c:d*e?f"g<h>i|j') == "a b c d e f g h i j"


def test_sanitize_strips_site_suffix_only_when_asked():
    assert naming.sanitize("Talk - YouTube", strip_site_suffix=True) == "Talk"
    assert naming.sanitize("Talk - YouTube") == "Talk - YouTube"


def test_sanitize_edge_cases():
    assert naming.sanitize("") == "video"
    assert naming.sanitize("  ...  ") == "video"
    assert naming.sanitize("CON") == "CON_"
    assert len(naming.sanitize("x" * 500)) == naming.MAX_STEM


def test_literal_filters_ignore_case_and_need_no_escaping():
    assert naming.apply_filters("Lecture 3 [1080P]", "[1080p]").strip() == "Lecture 3"


def test_regex_filters():
    out = naming.apply_filters("Lecture 3 | Example Site", r"/\s*\|\s*example site\s*$/i")
    assert out.strip() == "Lecture 3"


def test_overlapping_filters_take_the_longest_match_first():
    filters = " | Site\n！ | Site"
    # In written order the short pattern would strand the "！".
    assert naming.apply_filters("Title！ | Site", filters).strip() == "Title"


def test_comments_and_blank_lines_are_ignored():
    assert naming.apply_filters("A [HD]", "# note\n\n[HD]").strip() == "A"


def test_invalid_pattern_is_rejected_at_compile():
    with pytest.raises(re.error):
        naming.compile_one("/(unclosed/")


def test_numbered():
    assert naming.numbered("x", 0, 1) == "x"
    assert naming.numbered("x", 1, 3) == "x 2"


def test_unique_path(tmp_path):
    first = naming.unique_path(tmp_path, "clip", "mp4")
    assert first.name == "clip.mp4"
    first.touch()
    second = naming.unique_path(tmp_path, "clip", ".mp4")
    assert second.name == "clip (2).mp4"


@pytest.mark.parametrize(
    ("title", "folder", "expected"),
    [
        ("Avengers 1", "Avengers", "1"),
        ("Avengers - Part 2", "Avengers", "Part 2"),
        ("Avengers", "Avengers", "Avengers"),  # would empty the name: keep it
        ("Avengers (2012)", "Avengers", "(2012)"),
        ("Other", None, "Other"),
    ],
)
def test_strip_subfolder(title, folder, expected):
    assert naming.strip_subfolder(title, folder) == expected


def test_safe_subfolder_cannot_escape():
    assert naming.safe_subfolder("../../etc") == "etc"
    assert naming.safe_subfolder("a/b:c") == "a/b c"
    assert naming.safe_subfolder(None) == ""
