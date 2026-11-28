"""Widget-level tests for builder groups (Option A: one nesting level).

These exercise the two new widgets that make ``(A or B) and C`` expressible:

* :class:`GroupWidget` -- a nested OR/AND cell with its own combinator and NOT
  toggle.
* :class:`LineWidget` -- now holds a mix of leaf cells and group cells, and its
  ``build`` / ``load`` / ``iter_widgets`` reach into groups.

A real Tk root is required (the widgets pack into frames); a module-scoped one
mirrors ``test_to_visit_spot_widget``.
"""

import tkinter as tk
import types

import pytest

from surface_navigator.predicates import MineralIs, OnBody, WithinLightYears
from surface_navigator.query_builder.base import DataContext
from surface_navigator.query_builder.group_widget import GroupWidget
from surface_navigator.query_builder.line_widget import LineWidget
from surface_navigator.query_builder.render import GroupNode


@pytest.fixture(scope="module")
def root():
    r = tk.Tk()
    yield r
    r.destroy()


@pytest.fixture
def data():
    # A minimal fake db_manager: OnBody needs known_bodies; commodities need
    # nothing DB-side; WithinLightYears needs neither.
    db = types.SimpleNamespace(
        known_systems=list, known_bodies=list
    )
    return DataContext(db_manager=db, current_system_name=None)


# ---- GroupWidget -----------------------------------------------------------


def test_group_builds_or_node_by_default(root, data):
    g = GroupWidget(root, data=data, on_remove=lambda _g: None)
    g.add_widget(MineralIs("iridium"), False)
    g.add_widget(OnBody("Earth"), False)
    node = g.build()
    assert isinstance(node, GroupNode)
    assert node.combinator == "or"
    assert [m.predicate for m in node.members] == [
        MineralIs("iridium"),
        OnBody("Earth"),
    ]
    g.destroy()


def test_group_combinator_toggle_switches_join(root, data):
    g = GroupWidget(root, data=data, on_remove=lambda _g: None, combinator="or")
    g.add_widget(MineralIs("iridium"), False)
    g._toggle_comb()
    assert g.build().combinator == "and"
    g.destroy()


def test_group_negation_is_captured(root, data):
    g = GroupWidget(root, data=data, on_remove=lambda _g: None)
    g.add_widget(MineralIs("iridium"), False)
    g._not.set(True)
    assert g.build().not_ is True
    g.destroy()


def test_group_iter_widgets_yields_members(root, data):
    g = GroupWidget(root, data=data, on_remove=lambda _g: None)
    g.add_widget(MineralIs("iridium"), False)
    g.add_widget(OnBody("Earth"), False)
    assert [w.get_predicate() for w in g.iter_widgets()] == [
        MineralIs("iridium"),
        OnBody("Earth"),
    ]
    g.destroy()


# ---- LineWidget with groups ------------------------------------------------


def test_line_build_reaches_into_group(root, data):
    line = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    line.add_widget(WithinLightYears(5.0), False)
    line.add_group("or")
    line._cells[-1].add_widget(MineralIs("iridium"), False)
    line._cells[-1].add_widget(OnBody("Earth"), False)

    node = line.build()
    assert len(node.widgets) == 2
    leaf, group = node.widgets
    assert leaf.predicate == WithinLightYears(5.0)
    assert group.group is not None
    assert group.group.combinator == "or"
    assert [m.predicate for m in group.group.members] == [
        MineralIs("iridium"),
        OnBody("Earth"),
    ]
    line.destroy()


def test_add_group_defaults_to_or(root, data):
    # The menu offers a single "OR/AND group" entry; OR is the default, and the
    # group's own toggle switches it to AND -- so callers never pick on create.
    line = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    line.add_group()
    group = line._cells[-1]
    assert isinstance(group, GroupWidget)
    assert group.build().combinator == "or"
    line.destroy()


def test_line_iter_widgets_recurses_into_group(root, data):
    line = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    line.add_widget(WithinLightYears(5.0), False)
    line.add_group("or")
    line._cells[-1].add_widget(MineralIs("iridium"), False)

    yielded = [w.get_predicate() for w in line.iter_widgets()]
    assert yielded == [WithinLightYears(5.0), MineralIs("iridium")]
    line.destroy()


def test_line_group_roundtrip(root, data):
    line = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    line.add_widget(WithinLightYears(5.0), False)
    line.add_group("or")
    line._cells[-1].add_widget(MineralIs("iridium"), False)
    line._cells[-1].add_widget(OnBody("Earth"), True)  # negated member
    node = line.build()

    rebuilt = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    rebuilt.load(node)
    assert len(rebuilt._cells) == 2
    leaf, group = rebuilt._cells
    assert not isinstance(leaf, GroupWidget)  # a leaf cell is a (container, editor) tuple
    assert isinstance(group, GroupWidget)
    assert group.build().combinator == "or"
    members = list(group.iter_widgets())
    assert [w.get_predicate() for w in members] == [MineralIs("iridium"), OnBody("Earth")]
    # The second member was negated inside the group.
    assert members[1].is_not() is True
    rebuilt.destroy()


def test_remove_last_group_member_removes_group(root, data):
    line = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    line.add_group("or")
    group = line._cells[-1]
    group.add_widget(MineralIs("iridium"), False)

    # Removing the group's last member tears the whole group down -- via the
    # line, which is what notices the group went empty.
    widget = next(group.iter_widgets())
    line.remove_widget(widget)
    assert group not in line._cells
    line.destroy()


def test_load_group_preserves_combinator_and_negation(root, data):
    line = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    line.add_group("and")
    line._cells[-1].add_widget(MineralIs("iridium"), False)
    line._cells[-1]._not.set(True)
    node = line.build()

    rebuilt = LineWidget(root, data=data, on_activate=lambda _l: None, on_remove=lambda _l: True)
    rebuilt.load(node)
    group = rebuilt._cells[0]
    assert group.build().combinator == "and"
    assert group.build().not_ is True
    rebuilt.destroy()
