"""Tests for the managing-table delete flow.

Two things are covered:

* ``_build_context_menu`` offers **Delete** only for a *permanent, non-ring*
  record -- a temporary mark gets "Clone as persistent" instead, and a tritium
  ring (auto-generated, never a user entry) is never deletable.
* ``_confirm_delete`` asks "Are you sure?", soft-deletes on confirmation, and
  re-runs the query. A cancel leaves the row alone.

The menu is built on a bare ``__new__`` builder with ``tk.Menu`` faked out (a
real ``tk.Menu`` needs a live Tk master); ``_confirm_delete`` runs against a
real in-memory DB so the hide-on-delete is genuinely exercised.
"""

import tkinter as tk
from unittest.mock import patch

# ``icons_cache`` builds ``PhotoImage``s at import time, which needs a default
# Tk root to exist first.
_root = tk.Tk()

from surface_navigator.database import DatabaseManager
from surface_navigator.models import SurfaceSpot
from surface_navigator.query_builder.builder_window import QueryBuilderWindow


class _FakeMenu:
    """Captures the command labels added to a menu (no Tk master needed)."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        self._labels: list[str] = []

    def add_command(self, label: str | None = None, **kwargs: object) -> None:
        if label is not None:
            self._labels.append(label)

    def add_separator(self, **kwargs: object) -> None:
        pass

    def index(self, *args: object) -> int:
        return len(self._labels) - 1 if args == ("end",) else args[0]

    def destroy(self) -> None:
        pass


def _menu_builder() -> QueryBuilderWindow:
    w = QueryBuilderWindow.__new__(QueryBuilderWindow)
    # The menu lambdas capture ``self``; give them the attributes they reference
    # so building a menu never raises. They are only *invoked* on a click, which
    # these tests do not perform.
    w._copy = lambda *a, **k: None
    w._visit_edsm = lambda *a, **k: None
    w._open_edit_dialog = lambda *a, **k: None
    w._confirm_delete = lambda *a, **k: None
    w._clone_as_persistent = lambda *a, **k: None
    w._navigate = None
    return w


def _menu_labels(**kwargs) -> list[str]:
    w = _menu_builder()
    with patch("surface_navigator.query_builder.builder_window.tk.Menu", _FakeMenu):
        menu = w._build_context_menu(
            full_name="Sol B 1",
            location='{"lat": 1.0, "lon": 2.0}',
            system="Sol",
            spot_id=kwargs.get("spot_id", 1),
            is_temporary=kwargs.get("is_temporary", False),
            is_tritium_ring=kwargs.get("is_tritium_ring", False),
        )
    return list(menu._labels)


def test_delete_offered_for_permanent_record():
    labels = _menu_labels(is_temporary=False, is_tritium_ring=False)
    assert "Edit" in labels
    assert "Delete" in labels


def test_delete_not_offered_for_temporary_mark():
    # A temporary mark gets "Clone as persistent", never "Delete".
    labels = _menu_labels(is_temporary=True, is_tritium_ring=False)
    assert "Clone as persistent" in labels
    assert "Delete" not in labels


def test_delete_not_offered_for_tritium_ring():
    # A tritium ring is auto-generated, so it is never deletable -- only Edit.
    labels = _menu_labels(is_temporary=False, is_tritium_ring=True)
    assert "Edit" in labels
    assert "Delete" not in labels


def _delete_builder(db: DatabaseManager) -> QueryBuilderWindow:
    w = QueryBuilderWindow.__new__(QueryBuilderWindow)
    w.db_manager = db
    calls: list[str] = []
    w._run = lambda: calls.append("run")
    w._calls = calls
    return w


def _seed(db: DatabaseManager) -> int:
    db._current_system = "Alpha"
    db.add_spot(
        SurfaceSpot(
            star_system="Alpha",
            body_name="b1",
            latitude=10.0,
            longitude=20.0,
            mineral_type="iron",
            mineral_original="iron",
        )
    )
    return db.get_system_spots("Alpha")[0].id


def test_confirm_delete_deletes_and_reruns(db: DatabaseManager):
    spot_id = _seed(db)
    w = _delete_builder(db)

    with patch(
        "surface_navigator.query_builder.builder_window.messagebox.askyesno",
        return_value=True,
    ):
        w._confirm_delete(spot_id)

    assert w._calls == ["run"]  # re-ran the query
    assert db.get_system_spots("Alpha") == []  # the row is hidden


def test_confirm_delete_cancelled_keeps_row(db: DatabaseManager):
    spot_id = _seed(db)
    w = _delete_builder(db)

    with patch(
        "surface_navigator.query_builder.builder_window.messagebox.askyesno",
        return_value=False,
    ):
        w._confirm_delete(spot_id)

    assert w._calls == []  # never re-ran
    assert len(db.get_system_spots("Alpha")) == 1  # row intact


def test_confirm_delete_unknown_id_does_not_crash(db: DatabaseManager):
    w = _delete_builder(db)
    with (
        patch(
            "surface_navigator.query_builder.builder_window.messagebox.askyesno",
            return_value=True,
        ),
        patch(
            "surface_navigator.query_builder.builder_window.messagebox.showerror"
        ) as error,
    ):
        w._confirm_delete(999)
    # ``set_spot_deleted`` returns False for an unknown id -> error shown, no run.
    assert w._calls == []
    error.assert_called_once()
