"""A nested OR/AND group cell inside a builder line (Option A).

A group is one AND-sibling in its parent :class:`LineWidget`. Its members are
OR'd (default) or AND'd, and the whole group may be negated -- this is the
single nesting level that lets the builder express ``(A or B) and C``. The
group owns the round-trip for its own level: :meth:`build` produces a
:class:`GroupNode`; :meth:`load` recreates its members from one.
"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Iterator
from tkinter import ttk

from ..predicates import KNOWN_PREDICATES, Predicate
from ..ui_tooltip import Tooltip
from .base import DataContext, PredicateEditor
from .render import GroupNode, WidgetNode, build_group


class GroupWidget(ttk.Frame):
    """One nested OR/AND group: an AND-sibling holding OR'd/AND'd leaves."""

    #: Placeholder shown in the line preview while the group has no members.
    _EMPTY_LABEL = "Group"

    def __init__(
        self,
        parent: tk.Widget,
        *,
        data: DataContext,
        on_remove: Callable[[GroupWidget], None],
        combinator: str = "or",
    ) -> None:
        super().__init__(parent)
        self.data = data
        self._widgets: list[tuple[ttk.Frame, PredicateEditor]] = []
        self._not = tk.BooleanVar(value=False)
        # The combinator rides a StringVar so the toggle button can show the
        # live "OR"/"AND" label; it is not a Checkbutton because we draw the
        # word itself rather than a box.
        self._combinator = tk.StringVar(value=combinator)
        self._on_remove = on_remove
        self._tooltips: list[Tooltip] = []
        self._widget_tooltips: dict[PredicateEditor, Tooltip] = {}

        self._build_ui()
        # A freshly created group is the natural target for the palette.
        self._on_activate(self)

    # -- UI ---------------------------------------------------------------
    def _build_ui(self) -> None:
        # Group header: combinator toggle + NOT toggle + live label + remove.
        # Pack the whole group a little in so the nesting reads visually under
        # its line. The line-level ``-- OR --`` separator is untouched.
        header = ttk.Frame(self)
        header.pack(fill=tk.X, pady=(4, 2), padx=6)

        self._comb_btn = ttk.Button(
            header, text=self._combinator.get().upper(), width=4, command=self._toggle_comb
        )
        self._comb_btn.pack(side=tk.LEFT)
        self._group_not = ttk.Checkbutton(
            header, text="🔁 Neg", variable=self._not, command=self._refresh_label
        )
        self._group_not.pack(side=tk.LEFT)
        self._label = ttk.Label(header, text="")
        self._label.pack(side=tk.LEFT, padx=(6, 6))
        self._remove_btn = ttk.Button(header, text="✕", width=3, command=self.remove)
        self._remove_btn.pack(side=tk.RIGHT)

        # Members sit on their own row, indented under the header.
        self._members_row = ttk.Frame(self)
        self._members_row.pack(fill=tk.X, padx=10)

        self._add_btn = ttk.Button(
            self._members_row, text="＋", width=3, command=self._open_add_menu
        )
        self._add_btn.pack(side=tk.RIGHT, pady=2)

        self._refresh_label()
        self._add_tooltip(
            self._comb_btn,
            "Toggle this group's combinator: OR (match any) or AND (match all).",
        )
        self._add_tooltip(
            self._group_not,
            "Negate this whole group -- inverts the whole OR/AND cell.",
        )
        self._add_tooltip(self._remove_btn, "Remove this whole group from the query.")
        self._add_tooltip(
            self._add_btn,
            "Add a condition to this group. Press to see the list.",
        )

    def _toggle_comb(self) -> None:
        self._combinator.set("and" if self._combinator.get() == "or" else "or")
        self._comb_btn.config(text=self._combinator.get().upper())
        self._refresh_label()

    def _open_add_menu(self) -> None:
        menu = tk.Menu(self._add_btn, tearoff=0)
        for cls in KNOWN_PREDICATES:
            label = cls().describe()
            menu.add_command(label=label, command=lambda c=cls: self._add(c, False))
            menu.add_command(
                label=f"NOT {label}",
                command=lambda c=cls: self._add(c, True),
            )
        menu.add_separator()
        menu.add_command(label="Cancel", command=lambda: None)
        try:
            menu.tk_popup(
                self._add_btn.winfo_rootx(),
                self._add_btn.winfo_rooty() + self._add_btn.winfo_height(),
            )
        finally:
            menu.grab_release()

    # -- adding / removing members ----------------------------------------
    def add_widget(self, pred: Predicate, not_: bool) -> None:
        """Create an editor for ``pred`` and append it to this group."""
        container = ttk.Frame(self._members_row)
        container.pack(side=tk.LEFT, padx=2)
        widget: PredicateEditor = pred.make_widget(parent=container, data=self.data)
        if not_:
            widget.set_not(True)
        self._widgets.append((container, widget))
        not_btn = widget.get_not_button()
        if not_btn is not None:
            self._widget_tooltips[widget] = Tooltip(
                not_btn, "Toggle the negation of this condition."
            )
        self._refresh_label()

    def remove_widget(self, widget: PredicateEditor) -> None:
        for container, other in self._widgets:
            if other is widget:
                self._widgets.remove((container, widget))
                tip = self._widget_tooltips.pop(widget, None)
                if tip is not None:
                    tip.detach()
                container.destroy()
                self._refresh_label()
                break

    def has_widgets(self) -> bool:
        """Whether the group still holds members (used by the parent line)."""
        return bool(self._widgets)

    def destroy_internal(self) -> None:
        """Detach tooltips and tear down members without notifying the host.

        Every removal path must run this so internal state never leaks and
        orphaned tip windows can't outlive their widgets.
        """
        for tip in self._widget_tooltips.values():
            tip.detach()
        self._widget_tooltips.clear()
        for container, _ in self._widgets:
            container.destroy()
        self._widgets.clear()
        for tip in self._tooltips:
            tip.detach()
        self._tooltips.clear()

    def remove(self) -> None:
        self.destroy_internal()
        self._on_remove(self)

    # -- round-trip -------------------------------------------------------
    def iter_widgets(self) -> Iterator[PredicateEditor]:
        """Yield the live member editors (used by the host to refresh them)."""
        for _container, widget in self._widgets:
            yield widget

    def build(self) -> GroupNode:
        return GroupNode(
            members=[
                WidgetNode(predicate=w.get_predicate(), not_=w.is_not())
                for _container, w in self._widgets
            ],
            combinator=self._combinator.get(),
            not_=self._not.get(),
        )

    def load(self, node: GroupNode) -> None:
        self._combinator.set(node.combinator)
        self._comb_btn.config(text=node.combinator.upper())
        self._not.set(node.not_)
        for wn in node.members:
            # Option A: group members are leaves only.
            assert wn.predicate is not None
            self.add_widget(wn.predicate, wn.not_)
        self._refresh_label()

    # -- helpers ----------------------------------------------------------
    def _add(self, cls: type[Predicate], not_: bool) -> None:
        self.add_widget(cls(), not_)

    def _add_tooltip(self, widget: tk.Widget, text: str) -> None:
        tip = Tooltip(widget, text)
        self._tooltips.append(tip)

    def _refresh_label(self) -> None:
        node = self.build()
        text = (
            build_group(node).describe()
            if node.members
            else self._EMPTY_LABEL
        )
        if node.not_:
            text = f"NOT {text}"
        self._label.config(text=f"| {text}")

    def _on_activate(self, widget: GroupWidget) -> None:
        # A group is targeted through its own ＋ button (not the line palette),
        # so there is nothing to activate -- kept so ``__init__`` reads the same
        # as ``LineWidget``.
        pass
