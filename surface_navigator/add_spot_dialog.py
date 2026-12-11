import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, ttk
from typing import Any

from .database import DatabaseManager
from .mined_names import Commodities
from .models import SurfaceSpot
from .player_location import PlayerLocation
from .spot_flags import SurfaceSpotFlags


class AddSpotDialog(tk.Toplevel):
    """Adds a spot (add mode) or edits an existing one (edit mode).

    In **edit mode** (``spot`` given) the record's identity never changes:
    ``system``/``body``/``lat``/``lon`` are read-only and every value comes from
    the DB row, not the player's current location. Only the fields a pilot can
    actually reason about -- ``notes``, ``spot`` (#), ``rigs`` and ``mineral`` --
    are editable (an empty value clears that field). A tritium ring is editable
    for its note only. A temporary mark can be promoted to persistent by
    unticking the "Temporary mark" box; a persistent mark can never become
    temporary again, so that box is hidden. Saving routes through
    ``db_manager.update_spot`` instead of ``add_spot``.

    ``on_save`` (if given) fires once after a successful save, before the dialog
    closes. The query builder passes it so its results table re-runs after an
    edit; the main window needs nothing, so it is left ``None`` there.
    """

    def __init__(
        self,
        parent: tk.Tk,
        db_manager: DatabaseManager,
        current_location: PlayerLocation | None = None,
        spot: SurfaceSpot | None = None,
        on_save: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        self.db_manager = db_manager
        self.current_location = current_location
        self._editing: bool = spot is not None
        self._spot: SurfaceSpot | None = spot
        self._on_save: Callable[[], None] | None = on_save

        self.title("Edit Spot..." if self._editing else "Add Spot...")

        window_width = 400
        window_height = 580
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        x = (screen_width // 2) - (window_width // 2)
        y = (screen_height // 2) - (window_height // 2)
        self.geometry(f"{window_width}x{window_height}+{x}+{y}")

        container = ttk.Frame(self, padding="15")
        container.pack(fill=tk.BOTH, expand=True)

        # Form Fields
        fields = [
            ("Note", "note"),
            ("Mining Spot #:", "spot"),
            ("Mining Rigs Max:", "miners_count"),
            ("Mineral Type:", "mineral"),
            ("Star System:", "system"),
            ("Body Name:", "body"),
            ("Latitude:", "lat"),
            ("Longitude:", "lon"),
        ]

        self.entries: dict[str, Any] = {}
        for label_text, key in fields:
            ttk.Label(container, text=label_text).pack(anchor=tk.W)
            entry = ttk.Entry(container)
            entry.pack(fill=tk.X, pady=(0, 10))
            self.entries[key] = entry

        self.entries["miners_count"].insert(0, "1")

        # Temporary-mark checkbox: marks the spot with IS_TEMPORARY_MARK so it
        # gets swept by gc_temporaries() after GC_MAX_AGE_SECS.
        self._is_temporary = tk.BooleanVar(value=False)
        self._temp_check = ttk.Checkbutton(
            container,
            text="Temporary mark (auto-removed later)",
            variable=self._is_temporary,
        )
        self._temp_check.pack(fill=tk.X, pady=(0, 10))

        if self._editing:
            self._load_from_spot()
        elif current_location:
            self._populate_from_location()

        button_frame = ttk.Frame(container)
        button_frame.pack(fill=tk.X, pady=(15, 0))
        save_btn = ttk.Button(button_frame, text="Save", command=self._save)
        save_btn.pack(side=tk.LEFT, expand=True, padx=2)
        cancel_btn = ttk.Button(button_frame, text="Cancel", command=self.destroy)
        cancel_btn.pack(side=tk.LEFT, expand=True, padx=2)
        # Unlocking is only meaningful in add mode (to override the auto-filled
        # current-location values); in edit mode the identity fields are always
        # read-only, so hide the button.
        if not self._editing:
            unlock_btn = ttk.Button(
                button_frame, text="Unlock Inputs", command=self._unlock_inputs
            )
            unlock_btn.pack(side=tk.RIGHT, expand=True, padx=2)

    # -- edit mode --------------------------------------------------------
    def _load_from_spot(self) -> None:
        """Pre-fill every field from the record being edited and lock its
        identity (star/body/coordinates) so it can never change."""
        assert self._spot is not None
        # Drop the add-mode default ("1" in Rigs) and any stray content so the
        # loaded values land in an empty entry instead of being prepended to it
        # (e.g. rigs "1" then "1" -> "11").
        for entry in self.entries.values():
            entry.delete(0, tk.END)
        spot = self._spot
        for key, value in (
            ("note", spot.notes),
            ("spot", "" if spot.spot_number is None else str(spot.spot_number)),
            ("miners_count", str(spot.max_miners)),
            ("mineral", spot.mineral_original),
            ("system", spot.star_system),
            ("body", spot.body_name),
            ("lat", str(spot.latitude)),
            ("lon", str(spot.longitude)),
        ):
            if value:
                self.entries[key].insert(0, str(value))
        for key in ("system", "body", "lat", "lon"):
            self.entries[key].config(state="disabled")

        # A tritium ring is editable for its note only.
        if spot.flags & SurfaceSpotFlags.TRITIUM_RING_PRESENT:
            for key in ("spot", "miners_count", "mineral"):
                self.entries[key].config(state="disabled")

        # Temporary marks can be promoted to persistent by unticking the box;
        # a persistent mark can never go back, so hide the box entirely.
        if spot.flags & SurfaceSpotFlags.IS_TEMPORARY_MARK:
            self._is_temporary.set(True)
        else:
            self._temp_check.pack_forget()

    def _populate_from_location(self) -> None:
        """Auto-fill identity fields from the player's current location."""
        cl = self.current_location
        if cl is None:
            return
        if cl.star_system:
            self.entries["system"].insert(0, str(cl.star_system.star_name))
            self.entries["system"].config(state="disabled")
        if cl.body_name:
            self.entries["body"].insert(0, str(cl.body_name))
            self.entries["body"].config(state="disabled")
        if cl.player_coord is not None:
            self.entries["lat"].insert(0, str(cl.player_coord.latitude))
            self.entries["lon"].insert(0, str(cl.player_coord.longitude))
            self.entries["lat"].config(state="disabled")
            self.entries["lon"].config(state="disabled")

    def _unlock_inputs(self):
        """Unlocks disabled inputs so user may enter something else than auto populated."""
        for key in ["lat", "lon", "body", "system"]:
            self.entries[key].config(state="normal")

    # -- pure parsing (no Tk, no DB) --------------------------------------
    def _text(self, key: str) -> str | None:
        """A trimmed entry value, or ``None`` when blank."""
        val = self.entries[key].get().strip()
        return val or None

    def _parse_latlon(self) -> tuple[float, float]:
        try:
            lat = float(self.entries["lat"].get())
            lon = float(self.entries["lon"].get())
        except ValueError:
            raise ValueError("Latitude and Longitude must be valid numbers.")
        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            raise ValueError("Coordinates out of range (-90 to 90, -180 to 180).")
        return lat, lon

    def _parse_spot_number(self) -> int | None:
        raw = self._text("spot")
        if raw is None:
            return None
        number = int(raw)
        if number < 1:
            raise ValueError("Mining Spot # must be an positive integer.")
        return number

    def _parse_rigs_count(self) -> int:
        raw = self._text("miners_count")
        count = int(raw) if raw else 1
        if count < 1:
            raise ValueError("Rigs Count must be an positive integer.")
        return count

    def _build_spot(self) -> SurfaceSpot:
        """Assemble a :class:`SurfaceSpot` from the current entry values.

        Shared by both modes: parsing/validation lives here so the add and edit
        paths validate identically and can be unit-tested without a display.
        """
        lat, lon = self._parse_latlon()
        mineral = self._text("mineral")
        return SurfaceSpot(
            star_system=self.entries["system"].get(),
            body_name=self.entries["body"].get(),
            latitude=lat,
            longitude=lon,
            # Recording both - fuzzy and original input for post-mortem fixes.
            mineral_type=Commodities.resolve_db_value(mineral),
            mineral_original=mineral,
            spot_number=self._parse_spot_number(),
            notes=self._text("note"),
            max_miners=self._parse_rigs_count(),
        )

    def _edit_updates(self, existing: SurfaceSpot) -> dict[str, Any]:
        """The columns to change for ``existing`` when saving in edit mode.

        Only the editable fields are returned; identity columns are never
        touched. A tritium ring is editable for its note only. The temporary
        flag is cleared unless the box is ticked (promotion of a temp mark).
        """
        temp_bit = SurfaceSpotFlags.IS_TEMPORARY_MARK.value
        flags = existing.flags.value
        if self._is_temporary.get():
            flags |= temp_bit
        else:
            flags &= ~temp_bit
        if existing.flags & SurfaceSpotFlags.TRITIUM_RING_PRESENT:
            return {"notes": self._text("note"), "flags": flags}
        spot = self._build_spot()
        return {
            "notes": spot.notes,
            "spot_number": spot.spot_number,
            "max_miners": spot.max_miners,
            "mineral_type": spot.mineral_type,
            "mineral_original": spot.mineral_original,
            "flags": flags,
        }

    def _finish_save(self) -> None:
        """Fire the optional ``on_save`` callback, then close the dialog.

        The callback (the query builder's ``_run``) re-renders its results
        table after an edit; the main window passes no callback, so this is a
        plain ``destroy`` there.
        """
        if self._on_save is not None:
            self._on_save()
        self.destroy()

    # -- save -------------------------------------------------------------
    def _save(self):
        """Save to DB (add via ``add_spot``, edit via ``update_spot``)."""
        try:
            if self._editing:
                assert self._spot is not None and self._spot.id is not None
                updates = self._edit_updates(self._spot)
                if self.db_manager.update_spot(self._spot.id, **updates):
                    self._finish_save()
                else:
                    messagebox.showerror(
                        "Error", "Failed to update database record."
                    )
                return
            spot = self._build_spot()
            if not spot.star_system or not spot.body_name:
                messagebox.showwarning(
                    "Input Error", "System and Body are required."
                )
                return
            if self.current_location is not None:
                self.db_manager.ensure_star_exists(self.current_location.star_system)
            if self.db_manager.add_spot(spot):
                self._finish_save()
            else:
                messagebox.showerror("Error", "Failed to save to database.")
            return
        except (ValueError, TypeError) as e:
            messagebox.showerror("Input Error", f"Please enter valid numbers: {e}")
