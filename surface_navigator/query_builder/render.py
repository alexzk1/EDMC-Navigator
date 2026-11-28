"""Pure (UI-independent) model + conversion for the query builder.

The builder window and its widgets translate to/from :class:`BuilderState`;
this module owns the one-way conversions so they stay testable with no
display. ``build`` turns state into a predicate tree; ``load`` splits a tree
back into state, unwrapping ``Not`` at every level.

The builder expression shape is::

    top_not? Or(
        line_not? And(entry, entry, ...),
        line_not? And(entry, ...),
        ...
    )

Lines are OR'ed, entries within a line are AND'ed, and ``Not`` may wrap a
widget, a whole line, or the entire builder. Each entry is either a leaf
predicate or a *nested group* (a single level of ``Or``/``And`` of leaves), so
a line can hold ``(A or B)`` alongside a plain leaf -- this is what lets the
builder express ``(A or B) and C``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..predicates import And, Not, Or, Predicate

__all__ = [
    "BuilderState",
    "GroupNode",
    "LineNode",
    "WidgetNode",
    "build",
    "build_group",
    "build_widget_node",
    "load",
]


@dataclass
class WidgetNode:
    """A single entry inside a line: either a leaf predicate or a nested group.

    ``predicate`` holds the leaf (``None`` for a group); ``group`` holds the
    nested group (``None`` for a leaf). The line ANDs every entry together, so a
    group is just another AND-sibling.
    """

    predicate: Predicate | None = None
    not_: bool = False
    group: GroupNode | None = None


@dataclass
class GroupNode:
    """A nested OR/AND group of leaves -- one level inside a line's AND.

    A group is a single AND-sibling in its parent line: its members are OR'd
    (default) or AND'd, and the whole group may be negated. Groups are the one
    nesting level the builder allows, so a line can hold ``(A or B)`` alongside
    a plain leaf -- this is what lets the builder express ``(A or B) and C``.
    """

    members: list[WidgetNode] = field(default_factory=list[WidgetNode])
    combinator: str = "or"  # "or" | "and"
    not_: bool = False


@dataclass
class LineNode:
    """A group of widgets AND'ed together, plus whether the group is negated."""

    widgets: list[WidgetNode] = field(default_factory=list[WidgetNode])
    not_: bool = False


@dataclass
class BuilderState:
    """The whole builder: lines OR'ed, plus whether the whole thing is negated."""

    lines: list[LineNode] = field(default_factory=list[LineNode])
    top_not: bool = False


def _unwrap_not(node: Predicate) -> tuple[bool, Predicate]:
    """Return ``(was_not, inner)`` -- one leading ``Not`` unwrapped, if present."""
    if isinstance(node, Not):
        return True, node.predicate
    return False, node


def build_group(group: GroupNode) -> Predicate | None:
    """Build the predicate for one nested group (a single AND-sibling).

    Members are OR'd or AND'd per ``combinator``; each member keeps its own
    negation and the whole group may be negated. An empty group has no effect,
    so it returns ``None`` and the caller drops it (like an empty line).
    """
    children: list[Predicate] = []
    for member in group.members:
        assert member.predicate is not None
        child: Predicate = member.predicate
        children.append(Not(child) if member.not_ else child)
    if not children:
        return None
    result: Predicate = And(*children) if group.combinator == "and" else Or(*children)
    if group.not_:
        result = Not(result)
    return result


def build_widget_node(widget: WidgetNode) -> Predicate | None:
    """Build the predicate for one line entry: a leaf, or a nested group."""
    if widget.group is not None:
        built = build_group(widget.group)
        return None if built is None else (Not(built) if widget.not_ else built)
    assert widget.predicate is not None
    return Not(widget.predicate) if widget.not_ else widget.predicate


def build(state: BuilderState) -> Predicate | None:
    """Assemble a predicate tree from builder state.

    Empty lines (and lines whose only entries are empty groups) contribute
    nothing. Returns ``None`` when there is nothing to search, so the UI can
    keep Run inert rather than run a match-all query. A line's entries are
    AND'ed; each entry is a leaf or a nested group (see :func:`build_widget_node`).
    """
    or_children: list[Predicate] = []
    for line in state.lines:
        and_children = [c for c in (build_widget_node(w) for w in line.widgets) if c]
        if not and_children:
            continue
        and_pred: Predicate = And(*and_children)
        if line.not_:
            and_pred = Not(and_pred)
        or_children.append(and_pred)
    if not or_children:
        return None
    result: Predicate = Or(*or_children)
    if state.top_not:
        result = Not(result)
    return result


def load(tree: Predicate) -> BuilderState:
    """Split a predicate tree into builder state, unwrapping ``Not`` per level.

    A bare predicate (not wrapped in ``Or``) becomes a single one-widget line,
    so ``build(load(build(s)))`` reproduces any builder-produced tree.

    The outer ``Not`` is only a *top-level* negation when it wraps an ``Or``; a
    ``Not`` around a lone ``And`` (a single, un-OR'd line) is that line's own
    negation, so it is reported as ``line.not_`` rather than ``top_not``. This
    keeps a loaded tree's negations where the UI shows them.
    """
    root = tree
    top_not = False
    if isinstance(root, Not) and isinstance(root.predicate, Or):
        top_not = True
        root = root.predicate

    or_children: list[Predicate] = root.predicates if isinstance(root, Or) else [root]

    lines: list[LineNode] = []
    for or_child in or_children:
        line_not, child = _unwrap_not(or_child)
        widgets: list[WidgetNode] = []
        if isinstance(child, And):
            # Each And-member is either a leaf (carrying its own negation) or a
            # nested group.
            for w_pred in child.predicates:
                widgets.append(_make_widget_node(w_pred))
        else:
            # A bare predicate in the Or (or a single-predicate query): one
            # widget, carrying the line's negation if any. A bare group (a lone
            # Or/And that is not the builder's top-level Or) becomes a group too.
            if isinstance(child, (Or, And)):
                widgets.append(
                    WidgetNode(group=_load_group(child, line_not, _combinator_of(child)))
                )
            else:
                widgets.append(WidgetNode(predicate=child, not_=line_not))
        lines.append(LineNode(widgets=widgets, not_=line_not))

    return BuilderState(lines=lines, top_not=top_not)


def _combinator_of(node: Predicate) -> str:
    """``"and"`` for an ``And``, ``"or"`` for anything else (``Or``)."""
    return "and" if isinstance(node, And) else "or"


def _load_group(inner: Predicate, default_not: bool, combinator: str) -> GroupNode:
    """Rebuild one nested group from its tree node (Option A: leaves only)."""
    group = GroupNode(combinator=combinator, not_=default_not)
    for member in inner.predicates: # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType, reportAttributeAccessIssue]
        m_not, m_inner = _unwrap_not(member) # pyright: ignore[reportUnknownArgumentType]
        group.members.append(WidgetNode(predicate=m_inner, not_=m_not))
    return group


def _make_widget_node(member: Predicate) -> WidgetNode:
    """Turn an And-member into a WidgetNode: a leaf (with its own negation) or
    a nested group.

    Called only for members of a line's ``And``; the member keeps the negation
    found by unwrapping its leading ``Not``.
    """
    not_flag, inner = _unwrap_not(member)
    if isinstance(inner, (Or, And)):
        return WidgetNode(group=_load_group(inner, not_flag, _combinator_of(inner)))
    return WidgetNode(predicate=inner, not_=not_flag)
