"""Tests for the pure, display-free logic of :class:`AddSpotDialog`.

The dialog is a ``tk.Toplevel``, so the whole widget cannot live here without a
display. What *can* be tested without Tk are the parsing/building helpers: they
only read ``self.entries`` (objects exposing ``.get()``) and
``self._is_temporary`` (an object exposing ``.get()``). We build a bare dialog
via ``__new__`` and hand it those fakes, exactly as the real methods would use
them. This covers the add/edit split, coordinate/spot/rigs validation, and the
edit-update payload (including the tritium-ring notes-only rule and the
temporary->persistent flag handling).
"""

import tkinter as tk
from typing import Any
from unittest.mock import patch

import pytest

from surface_navigator.add_spot_dialog import AddSpotDialog
from surface_navigator.models import SurfaceSpot
from surface_navigator.spot_flags import SurfaceSpotFlags


class _Entry:
    """Minimal stand-in for a ``ttk.Entry``: only ``.get()`` is exercised."""

    def __init__(self, value: str = ""):
        self._value = value

    def get(self) -> str:
        return self._value


class _Var:
    """Minimal stand-in for a ``tk.BooleanVar``."""

    def __init__(self, value: bool = False):
        self._value = value

    def get(self) -> bool:
        return self._value


class _LiveEntry:
    """A fake ``ttk.Entry`` over a live string: supports delete/insert/config.

    ``_load_from_spot`` clears each entry then inserts the loaded value, so a
    value already present (the add-mode default "1" in Rigs) would be prepended
    to unless cleared first -- this fake reproduces that so the bug cannot
    silently return.
    """

    def __init__(self, value: str = ""):
        self.value = value
        self.state = "normal"

    def delete(self, start: int, end: str | None = None) -> None:
        if end is None or end == tk.END:
            self.value = self.value[:start]
        else:
            self.value = self.value[:start] + self.value[len(end):]

    def insert(self, index: int, text: str) -> None:
        self.value = self.value[:index] + (text or "") + self.value[index:]

    def config(self, **kwargs: Any) -> None:
        if "state" in kwargs:
            self.state = kwargs["state"]


def _live_dialog(**overrides):
    """A bare dialog with live-string entries and edit-mode attributes."""
    dialog = AddSpotDialog.__new__(AddSpotDialog)
    dialog.entries = {name: _LiveEntry() for name in (
        "note", "spot", "miners_count", "mineral", "system", "body", "lat", "lon"
    )}
    dialog._is_temporary = _Var(overrides.get("is_temporary", False))
    dialog._temp_check = _Widget()
    dialog._editing = True
    dialog._spot = overrides["spot_obj"]
    return dialog


class _Widget:
    """A no-op stand-in for a ttk widget (``pack_forget`` etc.)."""

    def pack_forget(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _stub_commodities():
    """No commodity CSV in tests, so resolution fails -> raw input."""
    with patch(
        "surface_navigator.add_spot_dialog.Commodities.resolve_db_value",
        side_effect=lambda raw: raw or None,
    ):
        yield


def _dialog(**overrides):
    """A bare dialog with the attributes the pure helpers need."""
    entries = {
        "note": _Entry(overrides.get("note", "Home base")),
        "spot": _Entry(overrides.get("spot", "2")),
        "miners_count": _Entry(overrides.get("rigs", "3")),
        "mineral": _Entry(overrides.get("mineral", "Iron")),
        "system": _Entry(overrides.get("system", "Sol")),
        "body": _Entry(overrides.get("body", "B 1")),
        "lat": _Entry(overrides.get("lat", "10.0")),
        "lon": _Entry(overrides.get("lon", "20.0")),
    }
    dialog = AddSpotDialog.__new__(AddSpotDialog)
    dialog.entries = entries
    dialog._is_temporary = _Var(overrides.get("is_temporary", False))
    dialog._editing = overrides.get("editing", False)
    dialog._spot = overrides.get("spot_obj")
    return dialog


# -- parsing ----------------------------------------------------------------


def test_text_returns_none_when_blank():
    dialog = _dialog(note="   ")
    assert dialog._text("note") is None
    assert dialog._text("note") == dialog._text("note")


def test_parse_latlon_rejects_out_of_range():
    dialog = _dialog(lat="91.0", lon="0.0")
    try:
        dialog._parse_latlon()
    except ValueError as e:
        assert "out of range" in str(e)
    else:  # pragma: no cover - assertion guard
        raise AssertionError("expected ValueError")


def test_parse_latlon_rejects_non_numeric():
    dialog = _dialog(lat="abc", lon="0.0")
    try:
        dialog._parse_latlon()
    except ValueError as e:
        assert "valid numbers" in str(e)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_parse_spot_number_none_and_value():
    assert _dialog(note="", spot="")._parse_spot_number() is None
    assert _dialog(spot="5")._parse_spot_number() == 5


def test_parse_spot_number_rejects_zero():
    dialog = _dialog(spot="0")
    try:
        dialog._parse_spot_number()
    except ValueError as e:
        assert "Mining Spot" in str(e)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_parse_rigs_count_defaults_to_one():
    assert _dialog(rigs="")._parse_rigs_count() == 1
    assert _dialog(rigs="4")._parse_rigs_count() == 4


def test_parse_rigs_count_rejects_zero():
    dialog = _dialog(rigs="0")
    try:
        dialog._parse_rigs_count()
    except ValueError as e:
        assert "Rigs" in str(e)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


# -- _build_spot ------------------------------------------------------------


def test_build_spot_assembles_all_fields():
    dialog = _dialog(note="Home base", spot="7", rigs="2", mineral="Iron")
    spot = dialog._build_spot()
    assert spot.star_system == "Sol"
    assert spot.body_name == "B 1"
    assert spot.latitude == 10.0 and spot.longitude == 20.0
    assert spot.spot_number == 7
    assert spot.max_miners == 2
    assert spot.mineral_original == "Iron"
    assert spot.notes == "Home base"


# -- _edit_updates ----------------------------------------------------------


def test_edit_updates_non_ring_updates_all_editable_fields():
    dialog = _dialog(
        editing=True,
        spot_obj=SurfaceSpot(
            id=1,
            star_system="Sol",
            body_name="B 1",
            latitude=10.0,
            longitude=20.0,
            spot_number=2,
            mineral_type="Iron",
            mineral_original="Iron",
            max_miners=3,
            notes="Home base",
            flags=SurfaceSpotFlags(0),
        ),
        note="Updated",
        spot="9",
        rigs="5",
        mineral="Titanium",
    )
    updates = dialog._edit_updates(dialog._spot)
    assert updates == {
        "notes": "Updated",
        "spot_number": 9,
        "max_miners": 5,
        "mineral_type": "Titanium",
        "mineral_original": "Titanium",
        "flags": 0,
    }


def test_edit_updates_clears_mineral_when_blank():
    dialog = _dialog(
        editing=True,
        spot_obj=SurfaceSpot(
            id=1,
            star_system="Sol",
            body_name="B 1",
            latitude=10.0,
            longitude=20.0,
            flags=SurfaceSpotFlags(0),
        ),
        mineral="",
    )
    updates = dialog._edit_updates(dialog._spot)
    assert updates["mineral_type"] is None
    assert updates["mineral_original"] is None


def test_edit_updates_tritium_ring_is_notes_only():
    existing = SurfaceSpot(
        id=1,
        star_system="Sol",
        body_name="B 5 B Ring",
        latitude=0.0,
        longitude=0.0,
        mineral_type="Tritium",
        mineral_original="Tritium",
        flags=SurfaceSpotFlags.TRITIUM_RING_PRESENT,
    )
    dialog = _dialog(editing=True, spot_obj=existing, note="Fresh note", mineral="")
    updates = dialog._edit_updates(existing)
    # Only the note (and the preserved ring flag) change.
    assert updates == {
        "notes": "Fresh note",
        "flags": SurfaceSpotFlags.TRITIUM_RING_PRESENT.value,
    }


def test_edit_updates_temp_mark_promoted_when_unticked():
    existing = SurfaceSpot(
        id=1,
        star_system="Sol",
        body_name="B 1",
        latitude=10.0,
        longitude=20.0,
        flags=SurfaceSpotFlags.IS_TEMPORARY_MARK,
    )
    dialog = _dialog(editing=True, is_temporary=False, spot_obj=existing)
    updates = dialog._edit_updates(existing)
    assert updates["flags"] == 0  # temporary bit cleared -> persistent


def test_edit_updates_temp_mark_kept_when_ticked():
    existing = SurfaceSpot(
        id=1,
        star_system="Sol",
        body_name="B 1",
        latitude=10.0,
        longitude=20.0,
        flags=SurfaceSpotFlags.IS_TEMPORARY_MARK,
    )
    dialog = _dialog(editing=True, is_temporary=True, spot_obj=existing)
    updates = dialog._edit_updates(existing)
    assert updates["flags"] == SurfaceSpotFlags.IS_TEMPORARY_MARK.value


# -- _load_from_spot (edit-mode pre-fill) -----------------------------------


def test_load_from_spot_does_not_prepend_to_rigs_default():
    # Regression: the add-mode default "1" sits in the Rigs entry, so loading a
    # spot whose rigs is also "1" must not read back "11".
    dialog = _live_dialog(
        spot_obj=SurfaceSpot(
            id=1,
            star_system="Sol",
            body_name="B 1",
            latitude=10.0,
            longitude=20.0,
            max_miners=1,
        )
    )
    dialog.entries["miners_count"].value = "1"  # add-mode default already there
    dialog._load_from_spot()
    assert dialog.entries["miners_count"].value == "1"


def test_load_from_spot_locks_identity_and_loads_values():
    spot = SurfaceSpot(
        id=1,
        star_system="Sol",
        body_name="B 1",
        latitude=10.0,
        longitude=20.0,
        spot_number=4,
        max_miners=3,
        notes="Home base",
        mineral_original="Iron",
    )
    dialog = _live_dialog(spot_obj=spot)
    dialog._load_from_spot()
    assert dialog.entries["system"].value == "Sol"
    assert dialog.entries["body"].value == "B 1"
    assert dialog.entries["spot"].value == "4"
    assert dialog.entries["miners_count"].value == "3"
    assert dialog.entries["note"].value == "Home base"
    # Identity fields are read-only in edit mode.
    for key in ("system", "body", "lat", "lon"):
        assert dialog.entries[key].state == "disabled"
