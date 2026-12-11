"""Tests for ``QueryBuilderWindow._render_row`` -- the results-table note cell.

The row is inserted via ``self._result_tree.insert(...)``, so a fake tree that
captures the ``values`` tuple lets us assert on the rendered note column without
a real Tk window. ``_render_row`` only touches that tree and a few static
formatters, so the builder is built via ``__new__``.
"""

import tkinter as tk

# ``icons_cache`` builds ``PhotoImage``s at import time, which needs a default
# Tk root to exist first.
_root = tk.Tk()

from surface_navigator.models import SurfaceSpot
from surface_navigator.query_builder.builder_window import QueryBuilderWindow
from surface_navigator.spot_flags import SurfaceSpotFlags

# The note column is the 5th value in the row tuple (see ``_render_row``).
_NOTE_COLUMN = 4


class _FakeTree:
    """Captures the last ``values`` tuple passed to ``insert``."""

    def __init__(self):
        self.values: tuple | None = None

    def insert(self, *args: object, **kwargs: object) -> None:
        self.values = kwargs["values"]


def _builder(tree: _FakeTree) -> QueryBuilderWindow:
    w = QueryBuilderWindow.__new__(QueryBuilderWindow)
    w._result_tree = tree
    return w


def test_render_row_note_plain_when_no_flags():
    tree = _FakeTree()
    _builder(tree)._render_row(
        SurfaceSpot(
            star_system="Sol",
            body_name="B 1",
            notes="Home base",
            mineral_type="Iron",
            spot_number=2,
            max_miners=3,
        )
    )
    assert tree.values[_NOTE_COLUMN] == "nav_id: 2, rigs: 3 • Home base"


def test_render_row_prefixes_clock_for_temporary_mark():
    tree = _FakeTree()
    _builder(tree)._render_row(
        SurfaceSpot(
            star_system="Sol",
            body_name="B 1",
            notes="Home base",
            mineral_type="Iron",
            spot_number=2,
            max_miners=3,
            flags=SurfaceSpotFlags.IS_TEMPORARY_MARK,
        )
    )
    # Clock prefix (same marker as the main table) so temporals stand out.
    assert tree.values[_NOTE_COLUMN].startswith("\U0001f550 ")
    assert "nav_id: 2, rigs: 3 • Home base" in tree.values[_NOTE_COLUMN]


def test_render_row_temporary_without_meta_still_gets_clock():
    tree = _FakeTree()
    _builder(tree)._render_row(
        SurfaceSpot(
            star_system="Sol",
            body_name="B 1",
            notes="Quick note",
            flags=SurfaceSpotFlags.IS_TEMPORARY_MARK,
        )
    )
    assert tree.values[_NOTE_COLUMN] == "\U0001f550 Quick note"
