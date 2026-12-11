import logging
import math
import os
import sqlite3
from collections.abc import Callable
from typing import Any

from .events_dispatcher import EventParams, KnownEvents, dispatcher
from .migrations import run_migrations
from .models import RingScanStatus, StarSystem, SurfaceSpot
from .player_location import PlayerLocation, SurfacePoint
from .predicates import Predicate, QueryContext, StarNotFoundError
from .spot_flags import SurfaceSpotFlags

# Resolves a named star for a star-scoped search. The resolver is a pure
# side-effecting callback with **no return value**: its only contract is to
# fetch the star (coordinates, plus anything attached -- e.g. tritium rings) and
# persist it into the DB. The engine never reads anything back from the call --
# it simply re-queries the DB afterwards, so the search that failed before the
# resolver now succeeds. See ``_resolve_referenced_stars``.
StarResolver = Callable[[str], None]

logger = logging.getLogger("SurfaceNavigator")


def resolve_db_path(plugin_dir: str) -> str:
    """Resolves the on-disk path of the surface navigator DB.

    Resolution order (so an existing database is never lost):

    1. ``config.app_dir_path`` -- the proper EDMC app-data dir (e.g.
       ``~/.local/share/EDMarketConnector`` on Linux). Used for brand-new
       installs.
    2. ``plugin_dir`` -- kept for existing installs whose DB already lives next
       to the plugin code.
    3. If neither holds a DB yet, it is a new install -> create in
       ``app_dir_path``.

    ``config`` is imported lazily because it is an EDMC-only module (stubbed in
    tests), so importing it at module top would break standalone test runs.
    """
    db_name = "surface_navigator.db"
    from config import config  # EDMC-only; kept local so tests don't need it

    app_dir = getattr(config, "app_dir_path", None)
    app_path = os.path.join(str(app_dir), db_name) if app_dir else None
    plugin_path = os.path.join(plugin_dir, db_name)

    if app_path and os.path.isfile(app_path):
        return app_path
    if plugin_path and os.path.isfile(plugin_path):
        return plugin_path

    # Nothing found yet: a new install lands in the app-data dir when available.
    return app_path or plugin_path


# Surface spots live in their own table but reference a normalized
# ``star_systems`` table via ``star_id``. Every read reconstructs the
# (historically flat) ``star_system`` string through this JOIN so the rest of
# the app keeps working with ``SurfaceSpot.star_system`` unchanged.
_SPOTS_SELECT_LIST = "surface_spots.*, star_systems.star_name AS star_system"
_SPOTS_FROM = (
    "FROM surface_spots "
    "JOIN star_systems ON surface_spots.star_id = star_systems.star_id"
)


class DatabaseManager:
    def __init__(self, db_path: str):
        self.db_path = db_path
        # The star we are currently in, from the POSITION_UPDATED stream. Used by
        # ``add_spot`` to stamp ``last_visit_time`` only for a genuine visit.
        self._current_system: str | None = None

        # Creates the tables for a fresh install or upgrades an existing one to
        # the current schema -- both handled by the versioned migration chain in
        # ``migrations`` (single source of truth for the schema).
        run_migrations(self.db_path)

        # Safe to subscribe here: the data layer already imports ``dispatcher``
        # to emit signals. Keeping the current star in the DB means ``add_spot``
        # never has to be handed position context by its callers.
        dispatcher.subscribe(KnownEvents.POSITION_UPDATED, self._on_position_updated)

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")  # Enable foreign key support
        conn.row_factory = sqlite3.Row

        return conn

    @staticmethod
    def _now_utc() -> str:
        """Returns the current UTC time as an ISO-8601 string, ready to store.

        Callers just use this value directly in an ``INSERT``/``UPDATE`` without
        any extra formatting. It is returned as a plain string (not a
        ``datetime``) so the write path never touches sqlite3's datetime
        adapters, which are deprecated in Python 3.12+. ``fromisoformat`` on the
        read path parses both this ``T``-separated format and the older
        space-separated one, so existing databases need no migration.
        """
        import datetime

        return datetime.datetime.now(datetime.timezone.utc).isoformat()  # noqa: UP017

    def _on_position_updated(self, data: EventParams) -> None:
        """Remember the star we are currently in, from the position stream.

        ``data.location`` is set while on a body/surface; its ``star_system`` is
        the authoritative source. When in space (location is None) we fall back
        to the event's ``system`` (which still carries ``star_name`` near a
        star). If both are absent we are nowhere tracked, so we clear it.
        """
        if data.location is not None and data.location.star_system is not None:  # pyright: ignore[reportUnnecessaryComparison]
            self._current_system = data.location.star_system.star_name
        elif data.system is not None:
            self._current_system = data.system.star_name
        else:
            self._current_system = None

    def _visit_timestamp_for(self, star_system: str | None) -> str | None:
        """Stamp ``now`` only for a genuine visit: the player must be in this star.

        When the current star is unknown (no position event yet) we leave ``None``
        rather than claim a visit we cannot verify -- so a spot added for a
        distant system stays "never visited" until we actually jump there.
        """
        if self._current_system is not None and self._current_system == star_system:
            return self._now_utc()
        return None

    def _get_or_create_star(
        self, star_name: str | StarSystem, systemid: int | None = None
    ) -> int:
        """Returns the star_id for ``star_name``, creating the row if needed.

        Star names are unique, so a single lookup by name is enough. When a
        ``StarSystem`` (or a plain ``systemid``) is known but the existing row
        still holds NULLs for ``systemid``/coordinates, those values are
        attached to that row instead of creating a duplicate.

        Fields are populated lazily: a value is only written into an existing
        row when that row's column is still NULL. Existing values are never
        overwritten, so partial updates that arrive at different times compose
        cleanly.
        """
        if isinstance(star_name, StarSystem):
            name = star_name.star_name
            systemid = systemid if systemid is not None else star_name.systemid
            x, y, z = star_name.x, star_name.y, star_name.z
        else:
            name = star_name
            x = y = z = None

        with self._get_connection() as conn:
            cur = conn.execute(
                "SELECT star_id, systemid, x, y, z FROM star_systems "
                "WHERE star_name = ?",
                (name,),
            )
            row = cur.fetchone()
            if row is not None:
                existing_id, existing_sid, ex_x, ex_y, ex_z = row
                updates: dict[str, object] = {}
                if systemid is not None and existing_sid is None:
                    updates["systemid"] = systemid
                if x is not None and ex_x is None:
                    updates["x"] = x
                if y is not None and ex_y is None:
                    updates["y"] = y
                if z is not None and ex_z is None:
                    updates["z"] = z
                if updates:
                    set_clause = ", ".join(f"{col} = ?" for col in updates)
                    conn.execute(
                        f"UPDATE star_systems SET {set_clause} WHERE star_id = ?",
                        (*updates.values(), existing_id),
                    )
                return existing_id

            cur = conn.execute(
                "INSERT INTO star_systems (star_name, systemid, x, y, z) "
                "VALUES (?, ?, ?, ?, ?)",
                (name, systemid, x, y, z),
            )
            star_id = cur.lastrowid
            assert star_id is not None  # a successful INSERT always sets lastrowid
            return star_id

    def ensure_star_exists(self, system: StarSystem) -> int:
        system.star_id = self._get_or_create_star(system)
        return system.star_id

    def update_existing_star_coords(self, system: StarSystem) -> int:
        """Updates x/y/z (and ``systemid``) for an existing star row that still
        holds NULLs.

        Never creates a row - only fills in coordinates and the world key for a
        system already in the table (a repeat visit, or a jump that arrives with
        data the first sighting lacked). Values that are still ``None`` on
        ``system`` are skipped, so partial updates compose cleanly. Existing
        values are never overwritten. Returns how many columns were updated
        (0-4); a system not in the table is left untouched.
        """
        with self._get_connection() as conn:
            cur = conn.execute(
                "SELECT star_id, systemid, x, y, z FROM star_systems "
                "WHERE star_name = ?",
                (system.star_name,),
            )
            row = cur.fetchone()
            if row is None:
                return 0
            existing_id, existing_sid, ex_x, ex_y, ex_z = row
            updates: dict[str, object] = {}
            if system.systemid is not None and existing_sid is None:
                updates["systemid"] = system.systemid
            if system.x is not None and ex_x is None:
                updates["x"] = system.x
            if system.y is not None and ex_y is None:
                updates["y"] = system.y
            if system.z is not None and ex_z is None:
                updates["z"] = system.z
            if not updates:
                return 0
            set_clause = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(
                f"UPDATE star_systems SET {set_clause} WHERE star_id = ?",
                (*updates.values(), existing_id),
            )
            return len(updates)

    def find_incomplete_surface_mining_spot(
        self,
        star: str | StarSystem,
        body: str,
        center: SurfacePoint,
        radius_meters: float,
        planet_radius_meters: float,
    ) -> SurfaceSpot | None:
        """
        Finds single mining spot around the center in radius which does not have mined mineral set in DB.
        Radius must be small enough to assume surface is flat.
        """
        if isinstance(star, StarSystem):
            star_name_to_use = star.star_name
        else:
            star_name_to_use = star
        if not star_name_to_use or not body:
            return None

        lat_rad = math.radians(center.latitude)
        cos_lat = math.cos(lat_rad)
        cos_lat_sq = cos_lat * cos_lat
        deg_ratio = (radius_meters / planet_radius_meters) * (180 / math.pi)
        deg_radius_sq = deg_ratio**2

        sql = f"""  
            SELECT {_SPOTS_SELECT_LIST} {_SPOTS_FROM}
            WHERE mineral_type IS NULL  
                AND mineral_original IS NULL  
                AND star_systems.star_name = ? AND body_name = ?
                AND (      
                    (latitude - ?) * (latitude - ?) +   
                    (longitude - ?) * (longitude - ?) * ?
                ) < ?      
                ORDER BY (      
                    (latitude - ?) * (latitude - ?) +    
                    (longitude - ?) * (longitude - ?) * ?    
                ) ASC  
            LIMIT 1
        """
        params = (
            star_name_to_use,
            body,
            center.latitude,  # WHERE lat1
            center.latitude,  # WHERE lat2
            center.longitude,  # WHERE lon1
            center.longitude,  # WHERE lon2
            cos_lat_sq,  # WHERE cos_sq
            deg_radius_sq,  # WHERE R^2
            center.latitude,  # ORDER BY lat1
            center.latitude,  # ORDER BY lat2
            center.longitude,  # ORDER BY lon1
            center.longitude,  # ORDER BY lon2
            cos_lat_sq,  # ORDER BY cos_sq
        )
        with self._get_connection() as conn:
            cursor = conn.execute(sql, params)
            spots = self._fetch_select_cursor(cursor)
            if len(spots) < 1:
                return None
            return spots[0]

    def find_any_spot_near(
        self,
        star: str | StarSystem,
        body: str,
        center: SurfacePoint,
        radius_meters: float,
        planet_radius_meters: float,
    ) -> SurfaceSpot | None:
        """Returns the nearest spot within ``radius_meters`` of ``center`` on
        ``body``, or ``None`` when none is that close.

        This reuses the exact flat-earth distance of
        :meth:`find_incomplete_surface_mining_spot` but drops the "unmined"
        filter -- it matches any spot regardless of mineral. It is what lets a
        manually navigated point be recognised as an existing bookmark (so we do
        not double-record it).
        """
        if isinstance(star, StarSystem):
            star_name_to_use = star.star_name
        else:
            star_name_to_use = star
        if not star_name_to_use or not body:
            return None

        lat_rad = math.radians(center.latitude)
        cos_lat = math.cos(lat_rad)
        cos_lat_sq = cos_lat * cos_lat
        deg_ratio = (radius_meters / planet_radius_meters) * (180 / math.pi)
        deg_radius_sq = deg_ratio**2

        sql = f"""  
            SELECT {_SPOTS_SELECT_LIST} {_SPOTS_FROM}
            WHERE star_systems.star_name = ? AND body_name = ?
                AND (      
                    (latitude - ?) * (latitude - ?) +   
                    (longitude - ?) * (longitude - ?) * ?
                ) < ?      
                ORDER BY (      
                    (latitude - ?) * (latitude - ?) +    
                    (longitude - ?) * (longitude - ?) * ?    
                ) ASC  
            LIMIT 1
        """
        params = (
            star_name_to_use,
            body,
            center.latitude,  # WHERE lat1
            center.latitude,  # WHERE lat2
            center.longitude,  # WHERE lon1
            center.longitude,  # WHERE lon2
            cos_lat_sq,  # WHERE cos_sq
            deg_radius_sq,  # WHERE R^2
            center.latitude,  # ORDER BY lat1
            center.latitude,  # ORDER BY lat2
            center.longitude,  # ORDER BY lon1
            center.longitude,  # ORDER BY lon2
            cos_lat_sq,  # ORDER BY cos_sq
        )
        with self._get_connection() as conn:
            cursor = conn.execute(sql, params)
            spots = self._fetch_select_cursor(cursor)
            return spots[0] if spots else None

    def create_manual_navigation_mark(
        self,
        star: str | StarSystem,
        body: str,
        point: SurfacePoint,
        note: str,
    ) -> bool:
        """Creates a temporary mark at ``point`` for a manual navigation.

        The mark carries ``IS_TEMPORARY_MARK`` so ``gc_temporaries(3600)`` (the
        "clear temporaries older than an hour" action) sweeps it after roughly an
        hour; ``note`` records when it was created (e.g. "manually navigated at
        14:30:05"). ``last_visit_time`` is stamped ``now`` only when we are
        actually in ``star`` (see ``add_spot``), which is always the case for a
        navigation we just performed.
        """
        star_name = star.star_name if isinstance(star, StarSystem) else star
        spot = SurfaceSpot(
            star_system=star_name,
            body_name=body,
            latitude=point.latitude,
            longitude=point.longitude,
            notes=note,
            flags=SurfaceSpotFlags.IS_TEMPORARY_MARK,
        )
        return self.add_spot(spot)

    def update_visit_time(
        self,
        star: str | StarSystem,
        body: str,
        center: SurfacePoint,
        radius_meters: float,
        planet_radius_meters: float,
    ):
        if isinstance(star, StarSystem):
            star_name_to_use = star.star_name
        else:
            star_name_to_use = star
        if not star_name_to_use or not body:
            return

        lat_rad = math.radians(center.latitude)
        cos_lat = math.cos(lat_rad)
        cos_lat_sq = cos_lat * cos_lat

        deg_ratio = (radius_meters / planet_radius_meters) * (180 / math.pi)
        deg_radius_sq = deg_ratio**2

        sql = f"""    
            SELECT surface_spots.id 
            {_SPOTS_FROM}
            WHERE star_systems.star_name = ? AND body_name = ?      
                      AND (      
                          (latitude - ?) * (latitude - ?) +   
                          (longitude - ?) * (longitude - ?) * ?
                      ) < ?      
            ORDER BY (      
                (latitude - ?) * (latitude - ?) +    
                (longitude - ?) * (longitude - ?) * ?    
            ) ASC      
            LIMIT 1    
        """

        params = (
            star_name_to_use,  # WHERE star_systems.star_name
            body,  # WHERE body_name
            center.latitude,  # WHERE lat1
            center.latitude,  # WHERE lat2
            center.longitude,  # WHERE lon1
            center.longitude,  # WHERE lon2
            cos_lat_sq,  # WHERE cos_sq
            deg_radius_sq,  # WHERE R^2
            center.latitude,  # ORDER BY lat1
            center.latitude,  # ORDER BY lat2
            center.longitude,  # ORDER BY lon1
            center.longitude,  # ORDER BY lon2
            cos_lat_sq,  # ORDER BY cos_sq
        )

        try:
            with self._get_connection() as conn:
                cursor = conn.execute(sql, params)
                row = cursor.fetchone()
                if row:
                    target_id = row[0]
                    # Step 2: Update that specific ID
                    conn.execute(
                        "UPDATE surface_spots SET last_visit_time = ? WHERE id = ?",
                        (DatabaseManager._now_utc(), target_id),
                    )

            # Let the transaction to finish!
            dispatcher.dispatch(KnownEvents.DATABASE_MODIFIED, EventParams())
        except sqlite3.Error as e:
            logger.error(f"Database error during update_visit_time: {e}")

    def add_spot(self, spot: SurfaceSpot) -> bool:
        try:
            success: bool = False
            with self._get_connection() as conn:
                star_id = self._get_or_create_star(spot.star_system)
                # Stamp the visit only when we are actually in this star; otherwise
                # the spot stays "never visited" until we jump here (see _on_position_updated).
                last_visit = self._visit_timestamp_for(spot.star_system)
                cursor = conn.execute(
                    """
                    INSERT INTO surface_spots (
                        star_id, body_name, latitude, longitude, 
                        spot_number, mineral_type, mineral_original, amount, density, max_miners, last_visit_time, notes, flags
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        star_id,
                        spot.body_name,
                        spot.latitude,
                        spot.longitude,
                        spot.spot_number,
                        spot.mineral_type,
                        spot.mineral_original,
                        spot.amount,
                        spot.density,
                        spot.max_miners,
                        last_visit,
                        spot.notes,
                        spot.flags.value,
                    ),
                )
                success = cursor.lastrowid is not None

            # Let the transaction to finish!
            if success:
                dispatcher.dispatch(
                    KnownEvents.DATABASE_MODIFIED,
                    EventParams(
                        params={
                            "new_record": True,
                            "latitude": spot.latitude,
                            "longitude": spot.longitude,
                        }
                    ),
                )
            return success
        except sqlite3.Error as e:
            logger.error(f"Database error during add_spot: {e}")
        return False

    def ensure_tritium_recorded(self, status: RingScanStatus) -> bool:
        """Ensures the ring is recorded as a tritium (He3 fuel) ring.

        A signal counts as tritium when either its fuzzy-matched name or its
        lowercased original log name equals "tritium" (the fuzzy matcher is a
        convenience, so a raw log name still matches when the matcher did not
        resolve it). Rings are globally unique, so this is idempotent: a second
        scan of the same ring (same star + body) is a no-op and never
        overwrites the first record.

        Returns True when the ring is a tritium ring - whether it was just
        recorded or was already known - and False when the signal is not
        tritium. Callers can treat True as "this ring is fuel, stop looking".
        """
        if (
            status.fuzzy_matched_name or status.name_from_log.strip().lower()
        ) != "tritium":
            return False

        # ``status.system`` is the current StarSystem, so its x/y/z and
        # systemid are written to the star row right away (or backfilled into
        # an existing NULL row) instead of being left NULL.
        star_id = self._get_or_create_star(status.system)
        with self._get_connection() as conn:
            cur = conn.execute(
                "SELECT 1 FROM surface_spots WHERE star_id = ? AND body_name = ?",
                (star_id, status.body),
            )
            if cur.fetchone() is not None:
                # Already recorded this ring - leave the original untouched.
                return True

        spot = SurfaceSpot(
            star_system=status.system.star_name,
            body_name=status.body,
            latitude=0.0,
            longitude=0.0,
            mineral_type=status.fuzzy_matched_name,
            mineral_original=status.name_from_log,
            flags=SurfaceSpotFlags.TRITIUM_RING_PRESENT,
        )
        return self.add_spot(spot)

    def update_tritium_ring_visit(
        self,
        star: str | StarSystem,
        body: str,
    ):
        """Refreshes ``last_visit_time`` for a confirmed tritium ring.

        Rings live in ``surface_spots`` with dummy coordinates, so matching is
        by name, not by proximity. The ``TRITIUM_RING_PRESENT`` guard means a
        ring the scanner never confirmed -- e.g. a hand-written DB fake -- is
        left alone until the scanner reports it.
        """
        if isinstance(star, StarSystem):
            star_name = star.star_name
        else:
            star_name = star
        if not star_name or not body:
            return

        sql = f"""
            UPDATE surface_spots
            SET last_visit_time = ?
            WHERE id IN (
                SELECT surface_spots.id
                {_SPOTS_FROM}
                WHERE star_systems.star_name = ?
                  AND body_name = ?
                  AND (flags & ?) != 0
            )
        """
        try:
            with self._get_connection() as conn:
                conn.execute(
                    sql,
                    (
                        self._now_utc(),
                        star_name,
                        body,
                        SurfaceSpotFlags.TRITIUM_RING_PRESENT.value,
                    ),
                )
        except sqlite3.Error as e:
            logger.error(f"Database error during update_tritium_ring_visit: {e}")
            return

        # Let the transaction to finish!
        dispatcher.dispatch(KnownEvents.DATABASE_MODIFIED, EventParams())

    @staticmethod
    def _fetch_select_cursor(cursor: sqlite3.Cursor) -> list[SurfaceSpot]:
        """Does actual fetch from the cursor and validates datetime."""
        spots: list[SurfaceSpot] = []
        for row in cursor:
            data = dict(row)
            # surface_spots.star_id is an internal FK; the star name is
            # reconstructed by the JOIN in every query. SurfaceSpot keeps its
            # historical star_system field.
            data.pop("star_id", None)
            # SQLite might return timestamp as string or datetime depending on driver/version
            if data["last_visit_time"] and not (
                data["last_visit_time"] is None
            ):  # Simple check
                import datetime

                try:
                    # If it is a string, convert it.
                    if isinstance(data["last_visit_time"], str):
                        data["last_visit_time"] = datetime.datetime.fromisoformat(
                            data["last_visit_time"]
                        )
                except (ValueError, TypeError) as e:
                    logger.error(f"Database error during _fetch_select_cursor: {e}")
            spots.append(SurfaceSpot(**data))
        return spots

    def get_all_spots(self) -> list[SurfaceSpot]:
        """Fetches ALL records from DB. Warning! It can explode things.

        Soft-deleted rows (``deleted_at IS NOT NULL``) are excluded -- they are
        hidden until :meth:`purge_deleted` removes them.
        """
        with self._get_connection() as conn:
            return DatabaseManager._fetch_select_cursor(
                conn.execute(
                    f"SELECT {_SPOTS_SELECT_LIST} {_SPOTS_FROM} WHERE deleted_at IS NULL"
                )
            )

    def get_planetary_spots(self, location: PlayerLocation | None) -> list[SurfaceSpot]:
        """Fetches records for the current planet if any."""
        if location is None or not location.body_name:
            return []
        with self._get_connection() as conn:
            return DatabaseManager._fetch_select_cursor(
                conn.execute(
                    f"SELECT {_SPOTS_SELECT_LIST} {_SPOTS_FROM} "
                    "WHERE star_systems.star_name = ? AND body_name = ? "
                    "AND deleted_at IS NULL "
                    "ORDER BY surface_spots.id",
                    (location.star_system.star_name, location.body_name),
                )
            )

    def get_system_spots(self, system: str | StarSystem | None) -> list[SurfaceSpot]:
        """Fetches records for the current planet if any."""
        if system is None:
            return []
        star = system if isinstance(system, str) else system.star_name
        if not star:
            return []
        with self._get_connection() as conn:
            return DatabaseManager._fetch_select_cursor(
                conn.execute(
                    f"SELECT {_SPOTS_SELECT_LIST} {_SPOTS_FROM} "
                    "WHERE star_systems.star_name = ? AND deleted_at IS NULL",
                    (star,),
                )
            )

    def known_systems(self) -> list[str]:
        """Distinct star names known to the DB, ordered for a stable dropdown.

        Used by the query builder's star/system widgets to offer autocomplete
        instead of requiring the user to type a name from memory.
        """
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT star_name FROM star_systems WHERE star_name != '' "
                "ORDER BY star_name"
            ).fetchall()
        return [row[0] for row in rows]

    def known_bodies(self) -> list[str]:
        """Distinct body names known to the DB, ordered for a stable dropdown.

        Used by the query builder's ``on body`` widget to offer autocomplete
        instead of requiring the user to type a body name from memory.
        """
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT body_name FROM surface_spots "
                "WHERE body_name != '' AND deleted_at IS NULL "
                "ORDER BY body_name"
            ).fetchall()
        return [row[0] for row in rows]

    def update_spot(self, spot_id: int, **kwargs: Any) -> bool:
        if not kwargs:
            return False
        keys = [f"{k} = ?" for k in kwargs]
        values = list(kwargs.values())
        sql = f"UPDATE surface_spots SET {', '.join(keys)} WHERE id = ?"
        values.append(spot_id)

        try:
            with self._get_connection() as conn:
                conn.execute(sql, values)

            # Let the transaction to finish!
            dispatcher.dispatch(KnownEvents.DATABASE_MODIFIED, EventParams())
            return True
        except sqlite3.Error as e:
            logger.error(f"Database error during update_spot: {e}")
            return False

    def delete_spot(self, spot_id: int) -> bool:
        try:
            with self._get_connection() as conn:
                conn.execute("DELETE FROM surface_spots WHERE id = ?", (spot_id,))

            # Let the transaction to finish!
            dispatcher.dispatch(KnownEvents.DATABASE_MODIFIED, EventParams())
            return True
        except sqlite3.Error as e:
            logger.error(f"Database error during delete_spot: {e}")
            return False

    def set_spot_deleted(self, spot_id: int) -> bool:
        """Soft-deletes a permanent record by stamping ``deleted_at``.

        The row is *not* removed -- it is simply hidden from every read (the
        filter is ``deleted_at IS NULL``) and swept permanently once it is old
        enough (see :meth:`purge_deleted`). This is a safe, reversible delete:
        a wrong deletion can be undone by clearing ``deleted_at`` again, and the
        row stays available to any other reader of the DB (e.g. a second
        project). Only permanent records are offered this way; temporary marks
        are swept by :meth:`gc_temporaries` as before.

        Returns ``True`` when a still-active row was marked, ``False`` when the
        id is unknown (never existed, already deleted, or gone by cascade).
        """
        try:
            with self._get_connection() as conn:
                # The ``deleted_at IS NULL`` guard makes this idempotent: marking
                # an already-deleted row is a no-op, so the count stays honest.
                cursor = conn.execute(
                    "UPDATE surface_spots "
                    "SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                    (self._now_utc(), spot_id),
                )
                marked = cursor.rowcount > 0

            if marked:
                # Let the transaction to finish!
                dispatcher.dispatch(KnownEvents.DATABASE_MODIFIED, EventParams())
            return marked
        except sqlite3.Error as e:
            logger.error(f"Database error during set_spot_deleted: {e}")
            return False

    def purge_deleted(self, age_secs: int) -> int:
        """Permanently removes soft-deleted rows once they are old enough.

        The counterpart to :meth:`set_spot_deleted`: rows flagged
        ``deleted_at IS NOT NULL`` sit hidden until they age past ``age_secs``.
        Age is measured from ``deleted_at`` against now (UTC), exactly as
        :meth:`gc_temporaries` measures temporary marks.

        ``age_secs <= 0`` is the "delete everything" sentinel (purge *all*
        deleted rows regardless of age).

        Returns the number of removed rows.
        """
        import datetime

        try:
            with self._get_connection() as conn:
                if age_secs <= 0:
                    cursor = conn.execute(
                        "DELETE FROM surface_spots WHERE deleted_at IS NOT NULL"
                    )
                else:
                    cutoff = (
                        datetime.datetime.now(datetime.timezone.utc)  # noqa: UP017
                        - datetime.timedelta(seconds=age_secs)
                    ).strftime("%Y-%m-%d %H:%M:%S")
                    cursor = conn.execute(
                        """
                        DELETE FROM surface_spots
                        WHERE deleted_at IS NOT NULL
                          AND datetime(deleted_at) < ?
                        """,
                        (cutoff,),
                    )
                deleted = cursor.rowcount

            # Let the transaction to finish!
            dispatcher.dispatch(
                KnownEvents.DATABASE_MODIFIED,
                EventParams(params={"deleted": deleted}),
            )
            return deleted
        except sqlite3.Error as e:
            logger.error(f"Database error during purge_deleted: {e}")
            return 0

    def get_spot_by_id(self, spot_id: int) -> SurfaceSpot | None:
        """Fetches a single spot by its DB id, or ``None`` when it is gone.

        Used by the edit flow, which needs the full record to pre-fill the
        dialog, and by ``clone_spot`` to promote a temporary mark.
        """
        with self._get_connection() as conn:
            cursor = conn.execute(
                f"SELECT {_SPOTS_SELECT_LIST} {_SPOTS_FROM} "
                "WHERE id = ? AND deleted_at IS NULL",
                (spot_id,),
            )
            spots = self._fetch_select_cursor(cursor)
            return spots[0] if spots else None

    def clone_spot(self, spot_id: int) -> bool:
        """Creates a persistent copy of a spot (promotes a temporary mark).

        The clone carries every field of the original except the id (which is
        freshly assigned by ``add_spot``) and the ``IS_TEMPORARY_MARK`` bit,
        which is always cleared -- a clone is a *persistent* record, so it can
        then be edited by the regular rules. A tritium ring keeps its
        ``TRITIUM_RING_PRESENT`` bit, so the clone stays a fuel ring.
        """
        spot = self.get_spot_by_id(spot_id)
        if spot is None:
            return False
        clone = SurfaceSpot(
            star_system=spot.star_system,
            body_name=spot.body_name,
            latitude=spot.latitude,
            longitude=spot.longitude,
            spot_number=spot.spot_number,
            mineral_type=spot.mineral_type,
            mineral_original=spot.mineral_original,
            amount=spot.amount,
            density=spot.density,
            max_miners=spot.max_miners,
            notes=spot.notes,
            flags=spot.flags & ~SurfaceSpotFlags.IS_TEMPORARY_MARK,
        )
        return self.add_spot(clone)

    def gc_temporaries(self, age_secs: int) -> int:
        """Removes temporary marks older than ``age_secs`` seconds.

        A spot is "temporary" when the ``IS_TEMPORARY_MARK`` bit is set in its
        ``flags``. Age is measured from ``last_visit_time`` against now (UTC).

        A NULL ``last_visit_time`` is treated as "infinitely old": such a mark
        was created while the current star was unknown (e.g. right after a
        restart, before the first position event -- see ``_visit_timestamp_for``),
        so it is an orphan that can never age out on its own. Leaving it behind
        would make it an immortal record, so every GC pass -- age-gated or the
        "delete everything" one -- sweeps NULL timestamps too.

        ``age_secs <= 0`` is the "delete everything" sentinel (the "Clear all
        temporaries" button): it removes *every* temporary mark with a known
        timestamp, not just ones strictly older than "now". That last part
        matters because a freshly created mark shares the current second with
        the query, and ``datetime()`` truncates to whole seconds -- a strict
        ``< now`` would otherwise leave a mark created in the same second
        behind.

        Returns the number of deleted rows.
        """
        import datetime

        try:
            with self._get_connection() as conn:
                if age_secs <= 0:
                    cursor = conn.execute(
                        """
                        DELETE FROM surface_spots
                        WHERE (flags & ?) != 0
                        """,
                        (SurfaceSpotFlags.IS_TEMPORARY_MARK.value,),
                    )
                else:
                    cutoff = (
                        datetime.datetime.now(datetime.timezone.utc)  # noqa: UP017
                        - datetime.timedelta(seconds=age_secs)
                    ).strftime("%Y-%m-%d %H:%M:%S")
                    cursor = conn.execute(
                        """
                        DELETE FROM surface_spots
                        WHERE (flags & ?) != 0
                          AND (
                            last_visit_time IS NULL
                            OR datetime(last_visit_time) < ?
                          )
                        """,
                        (SurfaceSpotFlags.IS_TEMPORARY_MARK.value, cutoff),
                    )
                deleted = cursor.rowcount

            # Let the transaction to finish!
            dispatcher.dispatch(
                KnownEvents.DATABASE_MODIFIED,
                EventParams(params={"deleted": deleted}),
            )
            return deleted
        except sqlite3.Error as e:
            logger.error(f"Database error during gc_temporaries: {e}")
            return 0

    def find_by_mineral(self, mineral_type: str) -> list[SurfaceSpot]:
        """Lists all spots by mineral. Warning! This can be a lot."""
        to_find = f"%{mineral_type}%"
        with self._get_connection() as conn:
            cursor = conn.execute(
                f"SELECT {_SPOTS_SELECT_LIST} {_SPOTS_FROM} "
                "WHERE (mineral_type LIKE ? OR mineral_original LIKE ?) "
                "AND deleted_at IS NULL",
                (
                    to_find,
                    to_find,
                ),
            )
            return self._fetch_select_cursor(cursor)

    def query_spots(
        self,
        predicate: Predicate,
        ctx: QueryContext,
        system: str | None = None,
        allow_unbounded: bool = False,
        star_resolver: StarResolver | None = None,
    ) -> list[SurfaceSpot]:
        """Runs a predicate tree and returns the matching ``SurfaceSpot`` rows.

        The tree is rendered to a single parameterized WHERE fragment -- all the
        filtering happens inside SQLite. When ``system`` is given the query is
        scoped to that system; otherwise it spans every system (regional,
        light-year searches).

        Always returns ``SurfaceSpot`` rows: the INNER JOIN to ``star_systems``
        drops any star with no spots, and every tritium ring is itself a spot.

        Star-scoped predicates (``WithinLightYearsOfStar``) name a centre star
        whose coordinates must exist in the DB before the search can run. If a
        centre star is unknown, ``star_resolver`` is invoked to fetch and
        persist it online (a side effect with no return value); the lookup is
        then retried. With no resolver a missing centre star is a hard
        :class:`StarNotFoundError`.

        Raises ``ValueError`` for an effectively unbounded query -- one with no
        system scope and no predicate that produces a parameter -- unless
        ``allow_unbounded`` is set. Such a query would scan the whole table.

        Raises ``StarNotFoundError`` if a referenced centre star has no
        coordinates and the resolver cannot supply any.

        Raises :class:`InvalidContext` (a ``ValueError``) before running when a
        predicate can't be evaluated -- a required field left blank, or a
        location-dependent predicate whose context (current position/star) is
        absent. This is checked in a dedicated pass so a bad predicate reports a
        reason instead of silently rendering the match-all ``1 = 1``.
        """
        # Dedicated validation pass: walk the whole tree once, up front, so a
        # missing radius or unknown current star fails with a clear message
        # rather than degrading to an unbounded match-all.
        predicate.validate_context(ctx)

        self._resolve_referenced_stars(predicate, ctx, star_resolver)

        fragment, params = predicate.sql(ctx)

        where_parts: list[str] = []
        where_params: list[object] = []
        # Soft-deleted rows (``deleted_at IS NOT NULL``) are hidden from every
        # search -- this is the one filter that always applies, so it goes first.
        where_parts.append("deleted_at IS NULL")
        if fragment and fragment != "1 = 1":
            where_parts.append(f"({fragment})")
            where_params.extend(params)
        if system:
            where_parts.append("star_systems.star_name = ?")
            where_params.append(system)

        if not where_parts and not allow_unbounded:
            raise ValueError(
                "query has no restriction; scope it to a system or add a predicate"
            )

        where_sql = f"WHERE {' AND '.join(where_parts)} " if where_parts else ""
        # When the current system's coordinates are known, compute each result's
        # distance to it (light-years) as an extra column. The SELECT's ``?``
        # placeholders bind first, so the six distance params are prepended.
        select_extra = ""
        if ctx.current_system_coords is not None:
            cx, cy, cz = ctx.current_system_coords
            select_extra = (
                ", sqrt("
                "(star_systems.x - ?)*(star_systems.x - ?) +"
                "(star_systems.y - ?)*(star_systems.y - ?) +"
                "(star_systems.z - ?)*(star_systems.z - ?)"
                ") AS distance_ly"
            )
            where_params = [cx, cx, cy, cy, cz, cz, *where_params]
        sql = (
            f"SELECT {_SPOTS_SELECT_LIST}{select_extra} {_SPOTS_FROM} "
            f"{where_sql}ORDER BY surface_spots.id"
        )
        with self._get_connection() as conn:
            return self._fetch_select_cursor(conn.execute(sql, where_params))

    def _lookup_star_coords(self, star_name: str) -> tuple[float, float, float] | None:
        """Look up a star's (x, y, z) in the local DB, or None if unknown.

        A row that exists but still holds NULLs (a system we merely know the
        name of) counts as unknown too: a partial coordinate set is unusable for
        distance math, and returning ``(None, None, None)`` here would hide that
        from :meth:`_resolve_referenced_stars` -- it would look "resolved" and
        never trigger the resolver. So any NULL among the three means "fetch it".
        """
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT x, y, z FROM star_systems WHERE star_name = ?", (star_name,)
            ).fetchone()
        if row is None:
            return None
        x, y, z = row
        if x is None or y is None or z is None:
            return None
        return (x, y, z)

    def _resolve_referenced_stars(
        self,
        predicate: Predicate,
        ctx: QueryContext,
        star_resolver: StarResolver | None,
        max_attempts: int = 3,
    ) -> None:
        """Populate ``ctx.star_coords`` for every star the tree centers on.

        A star-scoped predicate names a centre star whose coordinates must exist
        in the DB before the search can run. Each referenced star is looked up
        first; if it is still unknown the ``star_resolver`` callback is invoked.

        The resolver is a pure side effect: it has **no return value**. Its only
        contract is to fetch the star (coordinates, plus anything attached --
        e.g. tritium rings) from an online source and persist it into the DB. It
        runs **outside any transaction** so its writes commit independently.
        After the call we simply re-run the same ``SELECT`` -- the search that
        failed before the resolver now succeeds because the data is there. The
        bounded retry loop covers a resolver that discovers several stars across
        successive calls.
        """
        for _ in range(max_attempts):
            unresolved = [
                name
                for name in predicate.referenced_stars()
                if name not in ctx.star_coords
            ]
            if not unresolved:
                return
            for name in unresolved:
                coords = self._lookup_star_coords(name)
                if coords is None and star_resolver is not None:
                    # No return value: the resolver's only contract is to
                    # persist the data into the DB. Re-query to pick up what it
                    # wrote rather than trusting anything else.
                    star_resolver(name)
                    coords = self._lookup_star_coords(name)
                if coords is None:
                    raise StarNotFoundError(name)
                ctx.star_coords[name] = coords

    # TODO (follow-up): many read methods here are just ``query_spots`` with a
    # specific predicate, so the engine could own them and we can delete the
    # duplicates. Callers above only use: get_system_spots, get_planetary_spots,
    # get_all_spots, find_by_mineral. Suggested rewrites:
    #   get_system_spots(s)      -> query_spots(<match-all>, system=s)
    #   get_planetary_spots(loc) -> query_spots(OnBody(loc.body_name), system=loc.star_name)
    #   get_all_spots()          -> query_spots(<match-all>, allow_unbounded=True)
    #   find_by_mineral(m)       -> query_spots(MineralIs(m), allow_unbounded=True)
    # (find_incomplete_surface_mining_spot / update_visit_time stay: they need
    # ORDER BY distance + LIMIT 1, which the engine does not express.)
