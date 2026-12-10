"""Tests for the pure helpers used by the main table: note rendering and the
open-space check that decides between the planetary and system views."""

from surface_navigator.main_gui_widget import is_in_open_space, render_note
from surface_navigator.models import SurfaceSpot
from surface_navigator.player_location import NavigationUtils
from surface_navigator.spot_flags import SurfaceSpotFlags

# Fuel-pump marker (U+26FD) shown for tritium rings in the note column.
# Falls back to "Tritium Ring" when the ring carries no note of its own.
TRITIUM_RING_NOTE = "\u26fd Tritium Ring"


def test_render_note_plain_when_no_flag():
    spot = SurfaceSpot(notes="tritium spot")
    assert render_note(spot) == "tritium spot"


def test_render_note_defaults_to_dash():
    assert render_note(SurfaceSpot(notes=None)) == "-"


def test_render_note_prefixes_clock_for_temporary_mark():
    spot = SurfaceSpot(notes="temp here", flags=SurfaceSpotFlags.IS_TEMPORARY_MARK)
    # 🕐 clock face one o'clock followed by the note.
    assert render_note(spot) == "\U0001F550 temp here"


def test_render_note_clock_with_empty_notes():
    spot = SurfaceSpot(notes=None, flags=SurfaceSpotFlags.IS_TEMPORARY_MARK)
    assert render_note(spot) == "\U0001F550 -"


def test_render_note_tritium_ring_marker():
    # Tritium rings carry no note, so the fuel-pump marker + fallback name show.
    spot = SurfaceSpot(mineral_type="tritium", flags=SurfaceSpotFlags.TRITIUM_RING_PRESENT)
    assert render_note(spot) == TRITIUM_RING_NOTE


def test_render_note_tritium_wins_over_clock():
    # A ring is not a temporary mark; the tritium marker takes precedence.
    # The ring's own note is shown instead of the fallback name.
    spot = SurfaceSpot(
        notes="Scan at 3312-01-01 00:00:00",
        flags=SurfaceSpotFlags.TRITIUM_RING_PRESENT | SurfaceSpotFlags.IS_TEMPORARY_MARK,
    )
    assert render_note(spot) == "\u26fd Scan at 3312-01-01 00:00:00"


def test_render_note_tritium_uses_fuel_pump_glyph():
    # Pin the exact glyph: U+26FD FUEL PUMP, not U+26BE (BASEBALL) or U+2622
    # (RADIATION) - the symbol is the whole point of the marker.
    assert TRITIUM_RING_NOTE.startswith("\u26FD")
    assert "\u26BE" not in TRITIUM_RING_NOTE
    assert "\u2622" not in TRITIUM_RING_NOTE


def test_format_distance_short_is_in_meters():
    assert NavigationUtils.format_distance(0) == "0 m"
    assert NavigationUtils.format_distance(340) == "340 m"
    assert NavigationUtils.format_distance(999) == "999 m"


def test_format_distance_long_is_in_km():
    assert NavigationUtils.format_distance(1000) == "1.00 km"
    assert NavigationUtils.format_distance(12300) == "12.30 km"


def test_format_distance_without_coordinates_is_dash():
    assert NavigationUtils.format_distance(float("inf")) == "—"


# ---- is_in_open_space ------------------------------------------------------
# This decides the main table's view: planetary (only the body we are on/near)
# vs system (every spot in the system). It only works if a star is recognised as
# open space -- the single-star case where the star shares the system name, and
# the multi-star case where the cleaned name is a lone letter. A regression here
# is what turned a binary-system cruise exit into a phantom "B" body and an
# empty table.

OPEN_SPACE_SYSTEM = "Hypeae Broo SS-U d2-0"


def test_open_space_when_no_body_named():
    # Deep space: Status.json carries no body at all.
    assert is_in_open_space("", OPEN_SPACE_SYSTEM) is True


def test_open_space_single_star_shares_system_name():
    # Single-star system: the "A" designation is omitted, so the star *is* the
    # system name.
    assert is_in_open_space("Hypeae Broo SS-U d2-0", "Hypeae Broo SS-U d2-0") is True


def test_open_space_multi_star_lone_letter():
    # A binary system's companion is just "A"/"B" once the system prefix is
    # stripped -- a star, not a body.
    assert is_in_open_space("B", OPEN_SPACE_SYSTEM) is True
    assert is_in_open_space("A", OPEN_SPACE_SYSTEM) is True


def test_planetary_view_on_a_planet():
    # A numbered body of a star is a place to stand, so the planetary view wins.
    assert is_in_open_space("B 5", OPEN_SPACE_SYSTEM) is False
    assert is_in_open_space("B 2", OPEN_SPACE_SYSTEM) is False


def test_planetary_view_on_a_ring_or_moon():
    # Rings and moons keep their number, so they are bodies too -- never open
    # space -- even though a ring lives in space.
    assert is_in_open_space("B 5 B Ring", OPEN_SPACE_SYSTEM) is False
    assert is_in_open_space("A 1 f", OPEN_SPACE_SYSTEM) is False


def test_open_space_rejects_multi_letter_and_numeric_bodies():
    # A lone digit (a moonless numbered body) or a multi-letter name is not a
    # star, so neither counts as open space.
    assert is_in_open_space("4", OPEN_SPACE_SYSTEM) is False
    assert is_in_open_space("BB", OPEN_SPACE_SYSTEM) is False
