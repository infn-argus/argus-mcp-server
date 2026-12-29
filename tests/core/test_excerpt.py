"""Shortening long files and logs: what is left out must always be said (core/excerpt.py)."""

from datetime import datetime, timedelta, timezone

from argus.core.excerpt import (
    MAX_LINE_CHARS,
    MAX_VALUES,
    LogLine,
    group_lines,
    outline,
    read_lines,
    search_lines,
    shorten,
)

T0 = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
POD = ("lab", "ioc-psu-0", "ioc")

CONFIG = """\
beamline: lab
iocDefaults:
  psu:
    devgroup: mag
    template: psu
epicsConfiguration:
  iocs:
    - name: ioc-psu
      template: psu
      devices:
        - name: QF01
          server: moxa-1
          port: 4001

        - name: QF02
          server: moxa-1
          port: 4002
    - name: ioc-vac
      devices:
        - name: VGC01
          server: moxa-2
          port: 4001
"""


def lines(*texts, source=POD):
    """Newest first, as Loki returns them, one second apart."""
    return [LogLine(T0 - timedelta(seconds=n), source, text) for n, text in enumerate(texts)]


# --- one line ---


def test_short_line_is_untouched():
    assert shorten("a" * MAX_LINE_CHARS) == "a" * MAX_LINE_CHARS


def test_long_line_is_cut_and_says_so():
    cut = shorten("a" * 2000)
    assert len(cut) < MAX_LINE_CHARS + 80
    assert f"{MAX_LINE_CHARS} of 2000 characters shown" in cut


def test_cut_keeps_the_searched_text_in_view():
    assert "port 4001 REFUSED" in shorten("a" * 1500 + " port 4001 REFUSED " + "b" * 1500, "4001 refused")
    assert "the end" in shorten("a" * 1500 + "the end", "the end")


# --- files ---


def test_outline_gives_sections_and_items_with_their_line_numbers():
    text, complete = outline(CONFIG)
    assert complete
    assert "2| iocDefaults:" in text
    assert "8|     - name: ioc-psu" in text
    assert "15|         - name: QF02" in text
    assert "port" not in text


def test_outline_stops_at_the_depth_that_fits_and_never_drops_an_entry_of_that_depth():
    text, complete = outline(CONFIG, limit=80)
    assert complete
    assert "7|   iocs:" in text
    assert "ioc-psu" not in text and "ioc-vac" not in text


def test_outline_too_long_even_at_the_first_level_says_it_is_cut():
    text, complete = outline("\n".join(f"key{n}:" for n in range(1000)), limit=200)
    assert not complete
    assert text.startswith("1| key0:") and len(text) <= 200


def test_outline_of_a_file_that_is_not_yaml_uses_the_lines_without_indentation():
    text, _ = outline('record(ai, "A") {\n  field(DESC, "x")\n}\nrecord(ao, "B") {\n  field(DESC, "y")\n}\n')
    assert '1| record(ai, "A") {' in text and '4| record(ao, "B") {' in text
    assert "field" not in text


def test_search_returns_the_whole_entry_and_where_it_belongs():
    found = search_lines(CONFIG, "qf02")
    assert (found.matches, found.shown, found.next_start_line) == (1, 1, None)
    for expected in ("6| epicsConfiguration:", "8|     - name: ioc-psu", "15|         - name: QF02",
                     "17|           port: 4002"):
        assert expected in found.text
    assert "VGC01" not in found.text


def test_search_on_an_inner_line_finds_the_name_of_its_entry():
    found = search_lines(CONFIG, "4001")
    assert found.matches == 2
    assert "- name: QF01" in found.text and "- name: VGC01" in found.text
    assert "\n...\n" in found.text


def test_search_that_does_not_fit_can_be_continued_until_every_match_was_seen():
    text = "\n".join(f"- name: dev{n}\n  type: psu" for n in range(300))
    start, seen = 1, 0
    while start:
        found = search_lines(text, "type: psu", start, limit=2000)
        assert found.shown >= 1
        seen += found.shown
        start = found.next_start_line
    assert seen == 300


def test_search_without_a_match():
    found = search_lines(CONFIG, "QF99")
    assert (found.text, found.matches) == ("", 0)


def test_read_lines_goes_on_where_it_stopped():
    text = "\n".join(f"line {n}" for n in range(1, 101))
    part, last = read_lines(text, 1, 100, limit=300)
    assert last < 100 and part.splitlines()[-1] == f"{last}| line {last}"
    assert read_lines(text, 99, 50) == ("99| line 99\n100| line 100", 100)


# --- logs ---


def test_same_line_is_shown_once_with_its_count_and_times():
    (group,) = group_lines(lines("No route to host", "No route to host", "No route to host"))
    assert group.count == 3
    assert group.last == T0 and group.first == T0 - timedelta(seconds=2)
    assert group.differences() == []


def test_ports_and_devices_that_differ_are_never_lost():
    # The risk of grouping: one line for all, and the model reports one broken port instead of two.
    (group,) = group_lines(lines("port 4001 QF01: refused", "port 4002 QF02: refused", "port 4001 QF01: refused"))
    assert group.line == "port 4001 QF01: refused"
    assert group.differences() == ["4001, 4002", "QF01:, QF02:"]


def test_many_different_values_are_counted():
    (group,) = group_lines(lines(*(f"val={n}.5 A" for n in range(MAX_VALUES + 30))))
    assert group.differences()[0].endswith("and 30 more")


def test_times_inside_the_line_do_not_count_as_a_difference():
    (group,) = group_lines(lines("2030-01-01T12:00:02.123Z ERR timeout", "2030-01-01T12:00:01.456Z ERR timeout"))
    assert group.count == 2 and group.differences() == []


def test_different_messages_and_different_pods_stay_apart():
    other = ("lab", "ioc-vac-0", "ioc")
    groups = group_lines([*lines("timeout", "refused"), *lines("timeout", source=other)])
    assert [(g.source[1], g.line) for g in groups] == [
        ("ioc-psu-0", "timeout"), ("ioc-psu-0", "refused"), ("ioc-vac-0", "timeout")
    ]


def test_a_list_of_names_is_not_a_repeated_message():
    assert len(group_lines(lines("LAB:QF01:CURRENT", "LAB:QF02:CURRENT", "LAB:QF03:CURRENT"))) == 3


def test_every_line_on_request():
    assert len(group_lines(lines("val=1", "val=1", "val=2"), similar=False)) == 3


def test_terminal_colours_are_removed():
    (group,) = group_lines(lines("\x1b[31;1mERR\x1b[0m timeout"))
    assert group.line == "ERR timeout"
