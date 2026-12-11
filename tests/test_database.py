"""Tests for the surface_navigator DatabaseManager.

These verify the ``star_systems`` normalization: ``surface_spots`` references a
dedicated ``star_systems`` table via ``star_id``, and the historical
``SurfaceSpot.star_system`` string is transparently reconstructed on read.

Every test DB is created in ``/tmp`` so the repo stays clean (see the
``db_path`` fixture).
"""

import datetime
import math
import os
import pathlib
import re
import sqlite3
import tempfile
import time
from unittest.mock import patch

import pytest

from surface_navigator.database import DatabaseManager, resolve_db_path
from surface_navigator.events_dispatcher import EventParams, KnownEvents, dispatcher
from surface_navigator.migrations import run_migrations
from surface_navigator.models import RingScanStatus, StarSystem, SurfaceSpot
from surface_navigator.player_location import PlayerLocation, SurfacePoint
from surface_navigator.predicates import (
    And,
    HasTritiumRing,
    InvalidContext,
    MineralIs,
    OnBody,
    QueryContext,
    SearchInCurrentSystem,
    SearchInExactSystem,
    StarNotFoundError,
    Within,
    WithinLightYears,
    WithinLightYearsOfStar,
)
from surface_navigator.spot_flags import SurfaceSpotFlags


@pytest.fixture(autouse=True)
def _stub_commodities():
    """The commodity CSV is not present in the test env, so ``resolve_db_value``
    cannot load. Stub it to a safe default (fuzzy fails -> raw input); tests
    that need a specific value patch it again inside their own context."""
    with patch(
        "surface_navigator.predicates.Commodities.resolve_db_value",
        return_value=None,
    ):
        yield


def _spot(
    system: str,
    body: str,
    lat: float,
    lon: float,
    mineral: str | None = None,
    num: int | None = None,
) -> SurfaceSpot:
    return SurfaceSpot(
        star_system=system,
        body_name=body,
        latitude=lat,
        longitude=lon,
        spot_number=num,
        mineral_type=mineral,
        mineral_original=mineral,
        max_miners=1,
    )


def _lat_deg_for_distance(distance_m: float, planet_radius_m: float) -> float:
    """Degrees of latitude covering ``distance_m`` along a meridian."""
    return distance_m * 180.0 / (math.pi * planet_radius_m)


def _lon_deg_for_distance(
    distance_m: float, planet_radius_m: float, lat_deg: float
) -> float:
    """Degrees of longitude covering ``distance_m`` at ``lat_deg``.

    Uses the standard small-angle relation (physical distance shrinks with
    ``cos(lat)`` for east-west travel). This is derived independently of the
    SQL so the test validates that the SQL applies the ``cos(lat)`` factor.
    """
    return (
        distance_m
        * 180.0
        / (math.pi * planet_radius_m * math.cos(math.radians(lat_deg)))
    )


def _columns(db: DatabaseManager, table: str) -> list[str]:
    conn = db._get_connection()  # type: ignore
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


# ---- schema ----


def test_star_systems_table_created(db: DatabaseManager):
    conn = db._get_connection()  # type: ignore
    names = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "star_systems" in names


def test_star_systems_columns_match_spec(db: DatabaseManager):
    assert _columns(db, "star_systems") == [
        "star_id",
        "star_name",
        "x",
        "y",
        "z",
        "systemid",
    ]


def test_surface_spots_uses_star_id_not_star_system(db: DatabaseManager):
    cols = _columns(db, "surface_spots")
    assert "star_id" in cols
    assert "star_system" not in cols


def test_incomplete_mining_indexes_are_distinct(db: DatabaseManager):
    """Both incomplete-mining-spot indexes must exist with their own name.

    They previously shared the name ``idx_incomplete_mining_spots``; SQLite
    silently ignores a second ``CREATE INDEX IF NOT EXISTS`` with a name that
    already exists, so the composite index was never created.
    """
    conn = db._get_connection()  # type: ignore
    index_names = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_incomplete_mining_spots" in index_names
    assert "idx_incomplete_mining_spots_system" in index_names
    lat_lon = {
        r[2] for r in conn.execute("PRAGMA index_info(idx_incomplete_mining_spots)")
    }
    assert lat_lon == {"latitude", "longitude"}
    system_cols = {
        r[2]
        for r in conn.execute("PRAGMA index_info(idx_incomplete_mining_spots_system)")
    }
    assert system_cols == {"star_id", "body_name", "latitude", "longitude"}


def test_surface_spots_has_flags_column(db: DatabaseManager):
    """The bit-field column exists, is NOT NULL and defaults to 0."""
    conn = db._get_connection()  # type: ignore
    info = {r[1]: r for r in conn.execute("PRAGMA table_info(surface_spots)")}
    assert "flags" in info
    col = info["flags"]
    assert col[3] == 1  # notnull
    assert col[4] == "0"  # default value


# ---- flags bit-field ----


def test_flags_default_to_zero(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    spot = db.get_system_spots("Alpha")[0]
    assert spot.flags == SurfaceSpotFlags(0)
    assert spot.flags.value == 0


def test_flags_set_and_read_back(db: DatabaseManager):
    """A flag set through ``update_spot`` is read back as the Flag enum."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    spot = db.get_system_spots("Alpha")[0]
    assert spot.id is not None
    assert (
        db.update_spot(spot.id, flags=SurfaceSpotFlags.IS_TEMPORARY_MARK.value) is True
    )

    reloaded = db.get_system_spots("Alpha")[0]
    assert reloaded.flags.value == SurfaceSpotFlags.IS_TEMPORARY_MARK.value
    assert SurfaceSpotFlags.IS_TEMPORARY_MARK in reloaded.flags


def test_flags_coerced_from_int_in_model():
    # The DB hands back a plain int; the model must normalise it to the enum.
    flag_val = SurfaceSpotFlags.IS_TEMPORARY_MARK.value
    spot = SurfaceSpot(flags=flag_val)  # type: ignore
    assert isinstance(spot.flags, SurfaceSpotFlags)
    assert spot.flags.value == flag_val


def test_flags_to_dict_roundtrip():
    spot = SurfaceSpot(flags=SurfaceSpotFlags.IS_TEMPORARY_MARK)
    assert spot.to_dict()["flags"] == SurfaceSpotFlags.IS_TEMPORARY_MARK.value


# ---- round trip ----


def test_add_and_read_all_reconstructs_star_system(db: DatabaseManager):
    for s in (
        _spot("Alpha", "b1", 10.0, 20.0, "iron"),
        _spot("Alpha", "b2", 11.0, 21.0, "iron"),
        _spot("Beta", "b3", 12.0, 22.0, "silver"),
    ):
        assert db.add_spot(s) is True

    spots = db.get_all_spots()
    assert len(spots) == 3
    assert {sp.star_system for sp in spots} == {"Alpha", "Beta"}


def test_star_names_deduped_by_name(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "b2", 11.0, 21.0, "iron"))
    count = (
        db._get_connection()  # type: ignore
        .execute("SELECT COUNT(*) FROM star_systems WHERE star_name='Alpha'")
        .fetchone()[0]
    )
    assert count == 1


def test_get_system_spots(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "b2", 11.0, 21.0, "iron"))
    db.add_spot(_spot("Beta", "b3", 12.0, 22.0, "silver"))
    assert len(db.get_system_spots("Alpha")) == 2
    assert len(db.get_system_spots("Beta")) == 1


def test_get_planetary_spots(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "b2", 11.0, 21.0, "iron"))
    loc = PlayerLocation(star_system=StarSystem(star_name="Alpha"), body_name="b1")
    assert len(db.get_planetary_spots(loc)) == 1


def test_find_by_mineral(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "b2", 11.0, 21.0, "iron"))
    db.add_spot(_spot("Beta", "b3", 12.0, 22.0, "silver"))
    iron = db.find_by_mineral("iron")
    assert len(iron) == 2
    assert all(sp.star_system == "Alpha" for sp in iron)


def test_find_incomplete_surface_mining_spot(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b4", 10.0, 20.0))  # no mineral set
    result = db.find_incomplete_surface_mining_spot(
        star="Alpha",
        body="b4",
        center=SurfacePoint(10.0, 20.0),
        radius_meters=5000.0,
        planet_radius_meters=1000000.0,
    )
    assert result is not None
    assert result.star_system == "Alpha"
    assert result.mineral_type is None


def test_closeness_radius_boundary_in_every_direction(db: DatabaseManager):
    """A spot is found by physical distance in any direction, and excluded
    beyond the radius. High latitude makes the ``cos(lat)`` longitude scaling
    sensitive: a naive SQL that ignores it would mis-classify the eastward spot."""
    planet_radius = 1_000_000.0
    center_lat, center_lon = 70.0, 30.0
    radius_m = 5_000.0

    north = _spot(
        "Closeness",
        "north",
        center_lat + _lat_deg_for_distance(0.5 * radius_m, planet_radius),
        center_lon,
    )
    east = _spot(
        "Closeness",
        "east",
        center_lat,
        center_lon + _lon_deg_for_distance(0.5 * radius_m, planet_radius, center_lat),
    )
    far = _spot(
        "Closeness",
        "far",
        center_lat + _lat_deg_for_distance(3.0 * radius_m, planet_radius),
        center_lon,
    )
    for s in (north, east, far):
        db.add_spot(s)

    # Within radius, one purely north and one purely east.
    assert (
        db.find_incomplete_surface_mining_spot(
            "Closeness",
            "north",
            SurfacePoint(center_lat, center_lon),
            radius_m,
            planet_radius,
        )
        is not None
    )
    assert (
        db.find_incomplete_surface_mining_spot(
            "Closeness",
            "east",
            SurfacePoint(center_lat, center_lon),
            radius_m,
            planet_radius,
        )
        is not None
    )
    # Beyond radius -> not found.
    assert (
        db.find_incomplete_surface_mining_spot(
            "Closeness",
            "far",
            SurfacePoint(center_lat, center_lon),
            radius_m,
            planet_radius,
        )
        is None
    )


def test_closeness_selects_nearest_of_candidates(db: DatabaseManager):
    """When several incomplete spots in the same body are inside the radius,
    the one with the smallest (formula) distance to the center is returned."""
    planet_radius = 1_000_000.0
    center_lat, center_lon = 10.0, 10.0
    radius_m = 10_000.0

    near = _spot(
        "NearFar",
        "body",
        center_lat + _lat_deg_for_distance(0.2 * radius_m, planet_radius),
        center_lon,
    )
    farther = _spot(
        "NearFar",
        "body",
        center_lat + _lat_deg_for_distance(0.8 * radius_m, planet_radius),
        center_lon,
    )
    db.add_spot(near)
    db.add_spot(farther)

    result = db.find_incomplete_surface_mining_spot(
        "NearFar", "body", SurfacePoint(center_lat, center_lon), radius_m, planet_radius
    )
    assert result is not None
    assert result.latitude == near.latitude


def test_find_any_spot_near_finds_existing(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b4", 10.0, 20.0, "gold"))
    result = db.find_any_spot_near(
        "Alpha", "b4", SurfacePoint(10.0, 20.0), 5000.0, 1_000_000.0
    )
    assert result is not None
    assert result.latitude == 10.0
    assert result.longitude == 20.0


def test_find_any_spot_near_none_when_far(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b4", 10.0, 20.0, "gold"))
    # A point far away (well beyond the radius) matches nothing.
    result = db.find_any_spot_near(
        "Alpha", "b4", SurfacePoint(11.0, 21.0), 5000.0, 1_000_000.0
    )
    assert result is None


def test_find_any_spot_near_none_when_absent(db: DatabaseManager):
    assert db.find_any_spot_near("Alpha", "b4", SurfacePoint(0.0, 0.0), 5000.0, 1_000_000.0) is None


def test_create_manual_navigation_mark_is_temporary_with_note(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b4", 10.0, 20.0))
    # Stamp the current star so ``add_spot`` records a genuine visit.
    dispatcher.dispatch(
        KnownEvents.POSITION_UPDATED,
        EventParams(system=StarSystem(star_name="Alpha")),
    )
    ok = db.create_manual_navigation_mark(
        "Alpha", "b4", SurfacePoint(10.5, 20.5), "manually navigated at 14:30:05"
    )
    assert ok is True
    spots = db.get_system_spots("Alpha")
    mark = next(s for s in spots if s.latitude == 10.5 and s.longitude == 20.5)
    assert SurfaceSpotFlags.IS_TEMPORARY_MARK in mark.flags
    assert mark.notes == "manually navigated at 14:30:05"
    # A real navigation is in the current star, so last_visit is stamped (so the
    # mark is ageable by gc_temporaries rather than left NULL).
    assert mark.last_visit_time is not None


def test_create_manual_navigation_mark_swept_by_gc(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b4", 10.0, 20.0))
    db.create_manual_navigation_mark(
        "Alpha", "b4", SurfacePoint(10.5, 20.5), "manually navigated at 14:30:05"
    )
    # Backdate the mark's timestamp so it is older than the 1-hour cutoff.
    star_id = db._get_or_create_star("Alpha")  # type: ignore
    old = (
        datetime.datetime.now(datetime.timezone.utc)  # noqa: UP017
        - datetime.timedelta(hours=2)
    ).isoformat()
    with db._get_connection() as conn:  # type: ignore
        conn.execute(
            "UPDATE surface_spots SET last_visit_time = ? "
            "WHERE star_id = ? AND latitude = ? AND longitude = ?",
            (old, star_id, 10.5, 20.5),
        )
    deleted = db.gc_temporaries(age_secs=3600)
    assert deleted == 1
    remaining = db.get_system_spots("Alpha")
    assert all(s.latitude != 10.5 or s.longitude != 20.5 for s in remaining)


def test_create_manual_navigation_mark_null_when_system_unknown(db: DatabaseManager):
    """The restart scenario: no position event has arrived yet, so
    ``_current_system`` is None and ``add_spot`` cannot stamp a visit. The mark
    is created with a NULL timestamp -- but the next GC must still sweep it."""
    # No POSITION_UPDATED dispatched -> current system is unknown.
    ok = db.create_manual_navigation_mark(
        "Alpha", "b4", SurfacePoint(10.5, 20.5), "manually navigated at 00:20:00"
    )
    assert ok is True
    spots = db.get_system_spots("Alpha")
    mark = next(s for s in spots if s.latitude == 10.5 and s.longitude == 20.5)
    assert mark.last_visit_time is None  # orphaned, as in the real bug

    # A later GC pass (age-gated) must remove the orphan, not leave it immortal.
    deleted = db.gc_temporaries(age_secs=3600)
    assert deleted == 1
    assert db.get_system_spots("Alpha") == []


def test_update_spot(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b4", 10.0, 20.0))
    spot = db.get_system_spots("Alpha")[0]
    assert spot.id is not None
    assert db.update_spot(spot.id, mineral_type="gold") is True


def test_delete_spot(db: DatabaseManager):
    db.add_spot(_spot("Beta", "b3", 12.0, 22.0, "silver"))
    spot = db.get_system_spots("Beta")[0]
    assert spot.id is not None
    assert db.delete_spot(spot.id) is True
    assert db.get_system_spots("Beta") == []


# ---- soft delete (set_spot_deleted / purge_deleted) ------------------------


def test_set_spot_deleted_hides_row(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    spot = db.get_system_spots("Alpha")[0]
    assert spot.id is not None
    assert db.set_spot_deleted(spot.id) is True
    # Hidden from the scoped reads.
    assert db.get_system_spots("Alpha") == []
    assert db.get_planetary_spots(
        PlayerLocation(star_system=StarSystem(star_name="Alpha"), body_name="b1")
    ) == []
    # Gone from the by-id lookup the edit flow uses.
    assert db.get_spot_by_id(spot.id) is None


def test_set_spot_deleted_hides_from_all_and_mineral(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "b2", 11.0, 21.0, "iron"))
    target = db.get_system_spots("Alpha")[0]
    assert db.set_spot_deleted(target.id) is True
    # get_all_spots excludes it.
    assert {s.body_name for s in db.get_all_spots()} == {"b2"}
    # find_by_mineral excludes it (note the OR precedence the SQL must honour).
    assert {s.body_name for s in db.find_by_mineral("iron")} == {"b2"}


def test_set_spot_deleted_affects_query_spots(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    target = db.get_system_spots("Alpha")[0]
    assert db.set_spot_deleted(target.id) is True
    assert db.query_spots(MineralIs("iron"), QueryContext(), system="Alpha") == []


def test_set_spot_deleted_marks_deleted_at(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    spot = db.get_system_spots("Alpha")[0]
    assert db.set_spot_deleted(spot.id) is True
    row = db._get_connection().execute(  # type: ignore
        "SELECT deleted_at FROM surface_spots WHERE id = ?", (spot.id,)
    ).fetchone()
    assert row[0] is not None  # timestamp stamped, not NULL


def test_set_spot_deleted_is_idempotent(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    spot = db.get_system_spots("Alpha")[0]
    assert db.set_spot_deleted(spot.id) is True
    # A second mark is a no-op: the row is already gone from reads.
    assert db.set_spot_deleted(spot.id) is False


def test_set_spot_deleted_unknown_id_returns_false(db: DatabaseManager):
    assert db.set_spot_deleted(999) is False


def test_purge_deleted_keeps_fresh_removes_old(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "old", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "fresh", 11.0, 21.0, "iron"))
    by_body = {s.body_name: s for s in db.get_system_spots("Alpha")}
    assert set(by_body) == {"old", "fresh"}
    assert db.set_spot_deleted(by_body["old"].id) is True

    # Backdate the deleted_at stamp so it is older than the 1-hour cutoff.
    old_ts = (
        datetime.datetime.now(datetime.timezone.utc)  # noqa: UP017
        - datetime.timedelta(hours=2)
    ).isoformat()
    with db._get_connection() as conn:  # type: ignore
        conn.execute(
            "UPDATE surface_spots SET deleted_at = ? WHERE id = ?",
            (old_ts, by_body["old"].id),
        )

    deleted = db.purge_deleted(age_secs=3600)
    assert deleted == 1
    assert {s.body_name for s in db.get_system_spots("Alpha")} == {"fresh"}


def test_purge_deleted_delete_all_ignores_age(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    target = db.get_system_spots("Alpha")[0]
    assert db.set_spot_deleted(target.id) is True
    # ``age_secs <= 0`` purges every deleted row regardless of age.
    deleted = db.purge_deleted(age_secs=0)
    assert deleted == 1
    assert db.get_system_spots("Alpha") == []


def test_purge_deleted_noop_when_nothing_deleted(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    assert db.purge_deleted(age_secs=3600) == 0
    assert len(db.get_system_spots("Alpha")) == 1


def test_purge_deleted_does_not_touch_active(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    # A backdated deleted_at on an *active* row must not happen in practice, but
    # purge_deleted keys off deleted_at alone, so an active row with a NULL
    # deleted_at is never swept.
    assert db.purge_deleted(age_secs=0) == 0
    assert len(db.get_system_spots("Alpha")) == 1


def _insert_raw(
    db: DatabaseManager, system: str, body: str, flags: int, last_visit_time: str
):
    star_id = db._get_or_create_star(system)  # type: ignore
    with db._get_connection() as conn:  # type: ignore
        conn.execute(
            "INSERT INTO surface_spots "
            "(star_id, body_name, latitude, longitude, flags, last_visit_time) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (star_id, body, 0.0, 0.0, flags, last_visit_time),
        )


def test_gc_temporaries_deletes_only_old_marks(db: DatabaseManager):
    now = datetime.datetime.now(datetime.timezone.utc)  # noqa: UP017
    old = (now - datetime.timedelta(seconds=10_000)).isoformat()
    recent = (now - datetime.timedelta(seconds=10)).isoformat()
    temp_flag = SurfaceSpotFlags.IS_TEMPORARY_MARK.value

    _insert_raw(db, "Gc", "temp_old", temp_flag, old)
    _insert_raw(db, "Gc", "temp_recent", temp_flag, recent)
    _insert_raw(db, "Gc", "normal_old", 0, old)
    _insert_raw(db, "Gc", "normal_recent", 0, recent)

    deleted = db.gc_temporaries(age_secs=3600)
    assert deleted == 1

    remaining = {sp.body_name for sp in db.get_system_spots("Gc")}
    assert remaining == {"temp_recent", "normal_old", "normal_recent"}
    # The survivor temporary mark is still flagged as temporary.
    temp_survivor = next(
        sp for sp in db.get_system_spots("Gc") if sp.body_name == "temp_recent"
    )
    assert SurfaceSpotFlags.IS_TEMPORARY_MARK in temp_survivor.flags


def test_gc_temporaries_deletes_null_timestamps(db: DatabaseManager):
    """A NULL ``last_visit_time`` means the mark was created while the current
    star was unknown (e.g. right after a restart) -- an orphan that can never
    age out on its own. It must be swept on any GC pass, age-gated or not, or it
    becomes an immortal record."""
    star_id = db._get_or_create_star("GcNull")  # type: ignore
    with db._get_connection() as conn:  # type: ignore
        conn.execute(
            "INSERT INTO surface_spots "
            "(star_id, body_name, latitude, longitude, flags, last_visit_time) "
            "VALUES (?, ?, ?, ?, ?, NULL)",
            (star_id, "temp_null", 0.0, 0.0, SurfaceSpotFlags.IS_TEMPORARY_MARK.value),
        )
    # Age-gated pass still sweeps the orphan.
    deleted = db.gc_temporaries(age_secs=1)
    assert deleted == 1
    assert db.get_system_spots("GcNull") == []


def test_gc_temporaries_delete_all_fresh_mark(db: DatabaseManager):
    """``age_secs <= 0`` means "delete everything". A mark stamped *now* (the
    same second as the query) must still be removed -- a strict ``< now`` in
    seconds would leave it behind once ``datetime()`` truncates microseconds.
    This is exactly the manually navigated mark the GUI just created."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()  # noqa: UP017
    _insert_raw(db, "Gc", "fresh_temp", SurfaceSpotFlags.IS_TEMPORARY_MARK.value, now_iso)
    # A non-temporary mark stamped at the same time must be left untouched.
    _insert_raw(db, "Gc", "fresh_normal", 0, now_iso)

    deleted = db.gc_temporaries(age_secs=0)
    assert deleted == 1
    bodies = {sp.body_name for sp in db.get_system_spots("Gc")}
    assert bodies == {"fresh_normal"}


def test_update_visit_time_advances(db: DatabaseManager):
    # add_spot stamps last_visit_time only when we are in that star.
    db._current_system = "Alpha"
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))

    # Stored value comes back parsed from the ISO string we write.
    before = db.get_system_spots("Alpha")[0].last_visit_time
    assert before is not None

    # Ensure real time has passed so the new timestamp actually differs.
    time.sleep(2)

    db.update_visit_time(
        star="Alpha",
        body="b1",
        center=SurfacePoint(10.0, 20.0),
        radius_meters=5000.0,
        planet_radius_meters=1000000.0,
    )

    after = db.get_system_spots("Alpha")[0].last_visit_time
    assert after is not None
    assert after > before  # the value was genuinely updated, not just written


# ---- conditional last_visit_time (genuine-visit stamping) ------------------


def test_add_spot_stamps_visit_when_in_current_system(db: DatabaseManager):
    db._current_system = "Alpha"
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    assert db.get_system_spots("Alpha")[0].last_visit_time is not None


def test_add_spot_leaves_null_when_in_different_system(db: DatabaseManager):
    # We are in Beta, but adding a spot in Alpha -- we have not visited it.
    db._current_system = "Beta"
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    assert db.get_system_spots("Alpha")[0].last_visit_time is None


def test_add_spot_leaves_null_when_system_unknown(db: DatabaseManager):
    # No position event yet -> current star is unknown -> do not claim a visit.
    db._current_system = None
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    assert db.get_system_spots("Alpha")[0].last_visit_time is None


def test_on_position_updated_prefers_location_system(db: DatabaseManager):
    # On a body: the location's star_system is authoritative over data.system.
    loc = PlayerLocation(
        star_system=StarSystem(star_name="Alpha"),
        body_name="Alpha 1 b",
    )
    db._on_position_updated(EventParams(location=loc, system=StarSystem(star_name="Beta")))
    assert db._current_system == "Alpha"


def test_on_position_updated_falls_back_to_event_system(db: DatabaseManager):
    # In space (no location): fall back to the event's system.
    db._on_position_updated(EventParams(system=StarSystem(star_name="Gamma")))
    assert db._current_system == "Gamma"


def test_on_position_updated_clears_when_no_system(db: DatabaseManager):
    db._current_system = "Alpha"
    db._on_position_updated(EventParams())
    assert db._current_system is None


# ---- star name uniqueness ----


def test_name_only_dedup_returns_same_id(db: DatabaseManager):
    assert db._get_or_create_star("Gamma") == db._get_or_create_star("Gamma")  # type: ignore


def test_same_name_same_id_regardless_of_systemid(db: DatabaseManager):
    # Names are unique: the systemid no longer splits same-named systems.
    a = db._get_or_create_star("Delta", systemid=111)  # type: ignore
    b = db._get_or_create_star("Delta", systemid=222)  # type: ignore
    assert a == b


def test_systemid_arriving_late_attaches_to_name_row(db: DatabaseManager):
    by_name = db._get_or_create_star("Delta")  # type: ignore # systemid unknown for now
    with_systemid = db._get_or_create_star("Delta", systemid=999)  # type: ignore
    assert by_name == with_systemid
    # No NULL-systemid row is left behind.
    leftover = (
        db._get_connection()  # type: ignore
        .execute(
            "SELECT COUNT(*) FROM star_systems WHERE star_name='Delta' AND systemid IS NULL"
        )
        .fetchone()[0]
    )
    assert leftover == 0


# ---- StarSystem partial updates (fill NULLs only) ----


def test_starsystem_creates_with_all_fields(db: DatabaseManager):
    sid = db._get_or_create_star(  # type: ignore
        StarSystem(
            star_name="Omega",
            x=1.0,
            y=2.0,
            z=3.0,
            systemid=42,
        )
    )
    row = tuple(
        db._get_connection()  # type: ignore
        .execute(
            "SELECT star_id, star_name, x, y, z, systemid FROM star_systems "
            "WHERE star_name='Omega'"
        )
        .fetchone()
    )
    assert row == (sid, "Omega", 1.0, 2.0, 3.0, 42)


def test_starsystem_fields_fill_nulls_later(db: DatabaseManager):
    # First arrival: only the name is known.
    first = db._get_or_create_star(StarSystem(star_name="Omega"))  # type: ignore
    # Second arrival: coordinates arrive late, systemid still unknown.
    second = db._get_or_create_star(StarSystem(star_name="Omega", x=1.0, y=2.0, z=3.0))  # type: ignore
    assert first == second
    row = tuple(
        db._get_connection()  # type: ignore
        .execute("SELECT x, y, z, systemid FROM star_systems WHERE star_name='Omega'")
        .fetchone()
    )
    assert row == (1.0, 2.0, 3.0, None)


def test_starsystem_does_not_overwrite_existing_values(db: DatabaseManager):
    # A complete row arrives first.
    first = db._get_or_create_star(  # type: ignore
        StarSystem(star_name="Omega", x=1.0, y=2.0, z=3.0, systemid=42)
    )
    # A partial update arrives later with conflicting values.
    db._get_or_create_star(StarSystem(star_name="Omega", x=99.0, y=99.0, z=99.0))  # type: ignore
    assert first == db._get_or_create_star(StarSystem(star_name="Omega"))  # type: ignore
    row = tuple(
        db._get_connection()  # type: ignore
        .execute("SELECT x, y, z, systemid FROM star_systems WHERE star_name='Omega'")
        .fetchone()
    )
    # Original values are preserved; the partial update is ignored.
    assert row == (1.0, 2.0, 3.0, 42)


def test_cascade_delete_star(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    assert (
        db._get_connection().execute("SELECT COUNT(*) FROM surface_spots").fetchone()[0]  # type: ignore
        == 1
    )

    with db._get_connection() as conn:  # type: ignore
        conn.execute("DELETE FROM star_systems WHERE star_name='Alpha'")

    assert (
        db._get_connection().execute("SELECT COUNT(*) FROM surface_spots").fetchone()[0]  # type: ignore
        == 0
    )


# ---- tritium ring marks ----


def _tritium_status(system: str, body: str) -> RingScanStatus:
    return RingScanStatus(
        system=StarSystem(star_name=system),
        body=body,
        name_from_log="Tritium",
        fuzzy_matched_name="tritium",
    )


def test_ensure_tritium_recorded_inserts_mark(db: DatabaseManager):
    assert db.ensure_tritium_recorded(_tritium_status("Alpha", "B 5 A Ring")) is True
    spots = db.get_system_spots("Alpha")
    assert len(spots) == 1
    spot = spots[0]
    assert spot.body_name == "B 5 A Ring"
    # Ring marks live at the origin - no real surface coordinates.
    assert spot.latitude == 0.0
    assert spot.longitude == 0.0
    # Both the raw log value and the fuzzy-matched canonical name are stored.
    assert spot.mineral_original == "Tritium"
    assert spot.mineral_type == "tritium"
    assert SurfaceSpotFlags.TRITIUM_RING_PRESENT in spot.flags


def test_ensure_tritium_recorded_ignores_non_tritium(db: DatabaseManager):
    # Alexandrite is a valid signal but not tritium - nothing is written.
    status = RingScanStatus(
        system=StarSystem(star_name="Alpha"),
        body="B 5 A Ring",
        name_from_log="Alexandrite",
        fuzzy_matched_name="alexandrite",
    )
    assert db.ensure_tritium_recorded(status) is False
    assert db.get_system_spots("Alpha") == []


def test_ensure_tritium_recorded_ignores_unmatched_name(db: DatabaseManager):
    # A signal the fuzzy matcher cannot resolve -> not tritium -> no record.
    status = RingScanStatus(
        system=StarSystem(star_name="Alpha"),
        body="B 5 A Ring",
        name_from_log="SomeUnknownThing",
        fuzzy_matched_name=None,
    )
    assert db.ensure_tritium_recorded(status) is False
    assert db.get_system_spots("Alpha") == []


def test_ensure_tritium_recorded_is_idempotent_by_ring(db: DatabaseManager):
    # First scan records the ring; the second scan finds it already known.
    # Both return True (the ring is a tritium ring), but only one row is written.
    first = db.ensure_tritium_recorded(_tritium_status("Alpha", "B 5 A Ring"))
    second = db.ensure_tritium_recorded(_tritium_status("Alpha", "B 5 A Ring"))
    assert first is True
    assert second is True  # already recorded -> still "known", no new row
    assert len(db.get_system_spots("Alpha")) == 1


def test_ensure_tritium_recorded_independent_rings(db: DatabaseManager):
    # Different rings in the same system are distinct marks.
    assert db.ensure_tritium_recorded(_tritium_status("Alpha", "B 5 A Ring")) is True
    assert db.ensure_tritium_recorded(_tritium_status("Alpha", "B 5 B Ring")) is True
    assert len(db.get_system_spots("Alpha")) == 2


def test_ensure_tritium_recorded_writes_coordinates(db: DatabaseManager):
    # A StarSystem that carries coordinates records x/y/z immediately instead
    # of leaving the star row NULL.
    status = _tritium_status("Beta", "B 5 A Ring")
    status.system.x, status.system.y, status.system.z = 1.0, 2.0, 3.0
    assert db.ensure_tritium_recorded(status) is True
    assert _star_coords(db, "Beta") == (1.0, 2.0, 3.0)


def test_ensure_tritium_recorded_backfills_existing_null_row(db: DatabaseManager):
    # A repeat visit: the star already exists with NULL coords, so the ring
    # scan fills them in rather than creating a duplicate row.
    db.ensure_tritium_recorded(_tritium_status("Gamma", "B 5 B Ring"))
    assert _star_coords(db, "Gamma") == (None, None, None)

    status = _tritium_status("Gamma", "B 5 A Ring")
    status.system.x, status.system.y, status.system.z = 4.0, 5.0, 6.0
    assert db.ensure_tritium_recorded(status) is True
    assert _star_coords(db, "Gamma") == (4.0, 5.0, 6.0)
    assert _star_row_count(db, "Gamma") == 1


# ---- star coordinate backfill ----------------------------------------------


def _star_coords(db: DatabaseManager, system: str):
    conn = db._get_connection()  # type: ignore
    row = conn.execute(
        "SELECT x, y, z FROM star_systems WHERE star_name = ?", (system,)
    ).fetchone()
    return tuple(row) if row else (None, None, None)


def _star_row_count(db: DatabaseManager, system: str) -> int:
    conn = db._get_connection()  # type: ignore
    return conn.execute(
        "SELECT COUNT(*) FROM star_systems WHERE star_name = ?", (system,)
    ).fetchone()[0]


def test_update_existing_star_coords_fills_null_columns(db: DatabaseManager):
    # A spot creates the star row with NULL coordinates.
    db.add_spot(_spot("Alpha", "Kepler-442 b", 10.0, 20.0))
    assert _star_coords(db, "Alpha") == (None, None, None)

    updated = db.update_existing_star_coords(
        StarSystem(star_name="Alpha", x=1.5, y=-2.5, z=0.75)
    )
    assert updated == 3
    assert _star_coords(db, "Alpha") == (1.5, -2.5, 0.75)


def test_update_existing_star_coords_only_fills_missing(db: DatabaseManager):
    # A row that already has x but lacks y and z.
    with db._get_connection() as conn:  # type: ignore
        conn.execute("INSERT INTO star_systems (star_name, x) VALUES ('Beta', 1.0)")
    # A later jump fills only the still-NULL columns, leaving x untouched.
    assert (
        db.update_existing_star_coords(
            StarSystem(star_name="Beta", x=9.0, y=2.0, z=3.0)
        )
        == 2
    )
    assert _star_coords(db, "Beta") == (1.0, 2.0, 3.0)


def test_update_existing_star_coords_no_op_when_complete(db: DatabaseManager):
    db.add_spot(_spot("Gamma", "Kepler-231 d", 0.0, 0.0))
    db.update_existing_star_coords(StarSystem(star_name="Gamma", x=1.0, y=2.0, z=3.0))
    assert (
        db.update_existing_star_coords(
            StarSystem(star_name="Gamma", x=4.0, y=5.0, z=6.0)
        )
        == 0
    )


def test_update_existing_star_coords_never_creates(db: DatabaseManager):
    # Systems we merely fly through are left alone - no row, no spots.
    assert (
        db.update_existing_star_coords(
            StarSystem(star_name="Nowhere", x=1.0, y=2.0, z=3.0)
        )
        == 0
    )
    assert _star_row_count(db, "Nowhere") == 0


def _star_systemid(db: DatabaseManager, system: str):
    conn = db._get_connection()  # type: ignore
    return conn.execute(
        "SELECT systemid FROM star_systems WHERE star_name = ?", (system,)
    ).fetchone()[0]


def test_update_existing_star_coords_backfills_null_systemid(db: DatabaseManager):
    # A spot creates the star row with a NULL world key.
    db.add_spot(_spot("Delta", "Kepler-9 f", 5.0, 6.0))
    assert _star_systemid(db, "Delta") is None

    # A later jump carries SystemAddress -> the NULL must be filled in.
    updated = db.update_existing_star_coords(
        StarSystem(star_name="Delta", systemid=42, x=1.0, y=2.0, z=3.0)
    )
    assert updated == 4
    assert _star_systemid(db, "Delta") == 42


def test_update_existing_star_coords_never_overwrites_systemid(db: DatabaseManager):
    # An existing world key is sacred: a later event must not clobber it.
    with db._get_connection() as conn:  # type: ignore
        conn.execute("INSERT INTO star_systems (star_name, systemid) VALUES ('Eps', 7)")
    assert (
        db.update_existing_star_coords(
            StarSystem(star_name="Eps", systemid=999, x=1.0, y=2.0, z=3.0)
        )
        == 3
    )
    assert _star_systemid(db, "Eps") == 7


# ---- query_spots (predicate engine) ----------------------------------------


def _add_coorded(db: DatabaseManager, system: str, x: float, y: float, z: float):
    """Adds a spot in ``system`` with explicit coordinates (far from origin)."""
    star_id = db._get_or_create_star(StarSystem(star_name=system, x=x, y=y, z=z))  # type: ignore
    with db._get_connection() as conn:  # type: ignore
        conn.execute(
            "INSERT INTO surface_spots "
            "(star_id, body_name, latitude, longitude, mineral_type, mineral_original) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (star_id, "b", 0.0, 0.0, "iron", "iron"),
        )


def test_query_spots_scoped_to_system(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))
    result = db.query_spots(MineralIs("iron"), QueryContext(), system="Alpha")
    assert [sp.star_system for sp in result] == ["Alpha"]


def test_query_spots_unbounded_raises(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    # ``MineralIs(None)`` has no mineral -> validate_context raises InvalidContext
    # (a ValueError). With every leaf predicate now validating its required
    # input, this is how a no-filter query fails today.
    with pytest.raises(ValueError):
        db.query_spots(MineralIs(None), QueryContext())


def test_query_spots_bounded_by_predicate(db: DatabaseManager):
    """A predicate that produces a parameter is bounded even without a scope."""
    db.add_spot(_tritium_ring_spot("Alpha", "B 5 A Ring"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))
    # HasTritiumRing filters to rings -> bounded, no system scope needed.
    result = db.query_spots(HasTritiumRing(), QueryContext())
    assert [sp.star_system for sp in result] == ["Alpha"]


def test_query_spots_mineral_does_not_match_ring(db: DatabaseManager):
    """A tritium ring carries mineral_type = 'Tritium', so a bare mineral
    match would catch it too. ``MineralIs`` must mean a *planetary* spot and
    exclude rings -- this is what makes "(ring AND mineral)" return nothing."""
    db.add_spot(_tritium_ring_spot("Alpha", "B 5 A Ring"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))
    # The ring's mineral_type is 'Tritium', but it is not a surface mineral.
    assert db.query_spots(MineralIs("tritium"), QueryContext(), system="Alpha") == []
    # A real planetary tritium spot still matches.
    db.add_spot(_spot("Gamma", "g1", 12.0, 22.0, "tritium"))
    assert [sp.star_system for sp in db.query_spots(MineralIs("tritium"), QueryContext())] == [
        "Gamma"
    ]


def test_query_spots_ring_and_mineral_is_empty(db: DatabaseManager):
    """Regression for the builder: (ring OR mineral) then AND'd back to
    (ring AND mineral) must find nothing, since a ring is not a mineral spot."""
    db.add_spot(_tritium_ring_spot("Alpha", "B 5 A Ring"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))
    result = db.query_spots(And(HasTritiumRing(), MineralIs("iron")), QueryContext())
    assert result == []


def test_query_spots_missing_input_raises_even_when_unbounded(
    db: DatabaseManager,
):
    """A missing required input raises InvalidContext even with
    ``allow_unbounded=True`` -- validate_context runs before the unbounded-query
    guard, so a predicate that needs data and has none fails loudly."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))
    with pytest.raises(InvalidContext):
        db.query_spots(MineralIs(None), QueryContext(), allow_unbounded=True)


def test_query_spots_within_light_years_includes_null_coords(db: DatabaseManager):
    """A system with NULL coordinates fits any radius (better show than miss)."""
    # "Alpha" gets NULL coords (add_spot creates the star row without coords).
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    # "Beta" gets explicit coords far away (~1732 ly from the origin).
    _add_coorded(db, "Beta", 1000.0, 1000.0, 1000.0)

    ctx = QueryContext(current_system_coords=(0.0, 0.0, 0.0))
    result = db.query_spots(WithinLightYears(100.0), ctx)
    # NULL-coord "Alpha" matches any radius; far-away "Beta" does not.
    assert {sp.star_system for sp in result} == {"Alpha"}


def test_query_spots_within_light_years_matches_by_distance(db: DatabaseManager):
    """A system within the radius is matched by euclidean distance."""
    _add_coorded(db, "Beta", 1.0, 2.0, 2.0)  # distance = sqrt(9) = 3 ly
    _add_coorded(db, "Gamma", 10.0, 10.0, 10.0)  # ~17 ly, out of range

    ctx = QueryContext(current_system_coords=(0.0, 0.0, 0.0))
    result = db.query_spots(WithinLightYears(10.0), ctx)
    assert {sp.star_system for sp in result} == {"Beta"}


def test_query_spots_computes_distance_to_current_system(db: DatabaseManager):
    """When the current system's coordinates are known, each result carries its
    euclidean distance to it in light-years."""
    _add_coorded(db, "Close", 0.0, 0.0, 3.0)  # distance = 3 ly
    _add_coorded(db, "Far", 10.0, 10.0, 10.0)  # sqrt(300) ~ 17.32 ly

    ctx = QueryContext(current_system_coords=(0.0, 0.0, 0.0))
    by_system = {
        sp.star_system: sp.distance_ly
        for sp in db.query_spots(MineralIs("iron"), ctx)
    }
    assert by_system["Close"] == pytest.approx(3.0)
    assert by_system["Far"] == pytest.approx(((10.0**2) * 3) ** 0.5)


def test_query_spots_distance_none_when_current_system_unknown(db: DatabaseManager):
    """With no current-system coordinates, the distance column is left NULL."""
    _add_coorded(db, "Close", 0.0, 0.0, 3.0)
    result = db.query_spots(MineralIs("iron"), QueryContext())
    assert result[0].distance_ly is None


def test_query_spots_missing_current_star_raises(db: DatabaseManager):
    """A radius is set but there is no current-system context (game not
    running): the engine must fail loud, not silently match everything."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))
    with pytest.raises(InvalidContext):
        db.query_spots(WithinLightYears(5.0), QueryContext())


def test_query_spots_missing_surface_position_raises(db: DatabaseManager):
    """A radius is set but the player is in space (no lat/lon): same loud
    failure rather than a match-all."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    with pytest.raises(InvalidContext):
        db.query_spots(Within(5.0), QueryContext())


def test_query_spots_combines_predicates(db: DatabaseManager):
    """AND-combined predicates restrict to the intersection."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "b2", 11.0, 21.0, "iron"))
    db.add_spot(_spot("Beta", "b3", 12.0, 22.0, "silver"))

    result = db.query_spots(
        And(MineralIs("iron"), OnBody("b2")),
        QueryContext(),
        system="Alpha",
    )
    assert [(sp.star_system, sp.body_name) for sp in result] == [("Alpha", "b2")]


# ---- query_spots star resolution (WithinLightYearsOfStar) ------------------


def test_query_spots_resolves_star_from_db(db: DatabaseManager):
    """A named-star search resolves the centre from the local DB."""
    # "Sol" is near the origin; "Kepler-442" is far away.
    _add_coorded(db, "Sol", 1.0, 0.0, 0.0)
    _add_coorded(db, "Kepler-442", 1000.0, 1000.0, 1000.0)

    result = db.query_spots(WithinLightYearsOfStar(50.0, "Sol"), QueryContext())
    assert [sp.star_system for sp in result] == ["Sol"]


def test_query_spots_star_not_in_db_raises(db: DatabaseManager):
    """A centre star with no coordinates and no resolver is a hard failure."""
    _add_coorded(db, "Sol", 1.0, 0.0, 0.0)
    with pytest.raises(StarNotFoundError):
        db.query_spots(WithinLightYearsOfStar(50.0, "Kepler-442"), QueryContext())


def test_query_spots_star_resolver_persists_coords(db: DatabaseManager):
    """A resolver persists coordinates into the DB; the search re-queries them.

    The resolver has no return value -- its only contract is to write the data
    into the DB. The engine reads the coords back from there, not from the call.
    """

    def resolver(name: str):
        # "Kepler-442" is unknown to the DB; persist it (star + a spot) online.
        db._get_or_create_star(  # type: ignore
            StarSystem(star_name=name, x=0.5, y=0.0, z=0.0)
        )
        _add_coorded(db, name, 0.5, 0.0, 0.0)

    result = db.query_spots(
        WithinLightYearsOfStar(50.0, "Kepler-442"),
        QueryContext(),
        star_resolver=resolver,
    )
    assert [sp.star_system for sp in result] == ["Kepler-442"]


def test_query_spots_resolver_can_insert_then_retry(db: DatabaseManager):
    """A resolver that persists data into the DB is picked up on the retry."""

    def resolver(name: str):
        if name == "Kepler-442":
            # Simulate an online lookup inserting the star + its spots back into
            # the DB. No return value -- the DB is the source of truth.
            db._get_or_create_star(  # type: ignore
                StarSystem(star_name=name, x=0.25, y=0.0, z=0.0)
            )
            _add_coorded(db, name, 0.25, 0.0, 0.0)

    result = db.query_spots(
        WithinLightYearsOfStar(50.0, "Kepler-442"),
        QueryContext(),
        star_resolver=resolver,
    )
    assert [sp.star_system for sp in result] == ["Kepler-442"]


# ---- query_spots system-scope predicates (exact name) ----------------------


def test_query_spots_search_in_exact_system(db: DatabaseManager):
    """A named-system predicate scopes the search to that system by name."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))
    db.add_spot(_spot("Beta", "b3", 12.0, 22.0, "silver"))
    # Beta already has a row (via add_spot) but with NULL coords -- give it a
    # complete coordinate set so the search has the data it needs and does not
    # need to trigger the resolver (this test only checks name scoping).
    db._get_or_create_star(StarSystem(star_name="Beta", x=11.0, y=21.0, z=22.0))  # type: ignore

    result = db.query_spots(SearchInExactSystem("Beta"), QueryContext())
    assert [sp.star_system for sp in result] == ["Beta", "Beta"]


def test_query_spots_search_in_exact_system_composes(db: DatabaseManager):
    """A named-system predicate ANDs with a surface predicate."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Alpha", "b2", 11.0, 21.0, "silver"))
    db.add_spot(_spot("Beta", "b3", 12.0, 22.0, "iron"))
    # Alpha has a row but with NULL coords -- complete it so the search has
    # coordinates and does not trigger the resolver (this test checks AND
    # composition, not resolution).
    db._get_or_create_star(StarSystem(star_name="Alpha", x=10.0, y=20.0, z=20.0))  # type: ignore

    result = db.query_spots(
        And(SearchInExactSystem("Alpha"), MineralIs("silver")),
        QueryContext(),
    )
    assert [(sp.star_system, sp.mineral_type) for sp in result] == [("Alpha", "silver")]


def test_query_spots_search_in_exact_system_triggers_resolver(db: DatabaseManager):
    """An exact-system search names the system, so an unknown system is fetched
    online by the resolver -- the search succeeds transparently.

    This is the "online search without an explicit online request" path: the
    resolver persists the star (and, in production, its tritium rings) and the
    same exact-name query then matches.
    """

    def resolver(name: str):
        if name == "Kepler-442":
            db._get_or_create_star(  # type: ignore
                StarSystem(star_name=name, x=0.5, y=0.0, z=0.0)
            )
            _add_coorded(db, name, 0.5, 0.0, 0.0)

    result = db.query_spots(
        SearchInExactSystem("Kepler-442"), QueryContext(), star_resolver=resolver
    )
    assert [sp.star_system for sp in result] == ["Kepler-442"]


def test_query_spots_light_year_search_backfills_null_coorded_star(
    db: DatabaseManager,
):
    """A distance search needs the centre star's coordinates.

    When the star already has a row but with NULL coords (a system we merely
    know the name of), the resolver must be triggered to backfill them -- and
    the search must then succeed. This is the regression path: ``_lookup_star_coords``
    used to return ``(None, None, None)`` for such a row, which looked "resolved"
    and never triggered the resolver.
    """

    # "Proxima" exists via add_spot, but its row has NULL coords.
    db.add_spot(_spot("Proxima", "b1", 0.0, 0.0, "iron"))

    def resolver(name: str):
        if name == "Proxima":
            db._get_or_create_star(  # type: ignore
                StarSystem(star_name=name, x=0.0, y=0.0, z=0.0)
            )

    result = db.query_spots(
        WithinLightYearsOfStar(50.0, "Proxima"),
        QueryContext(),
        star_resolver=resolver,
    )
    assert [sp.star_system for sp in result] == ["Proxima"]


def test_query_spots_search_in_current_system(db: DatabaseManager):
    """The current-system predicate scopes to ``ctx.current_system_name``."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))

    result = db.query_spots(
        SearchInCurrentSystem(), QueryContext(current_system_name="Beta")
    )
    assert [sp.star_system for sp in result] == ["Beta"]


def test_query_spots_search_in_current_system_unset_raises(db: DatabaseManager):
    """With no current system known, the current-system predicate can't be
    evaluated -- it raises InvalidContext rather than silently spanning every
    system. ``allow_unbounded`` does not bypass ``validate_context``."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_spot("Beta", "b2", 11.0, 21.0, "iron"))

    with pytest.raises(InvalidContext):
        db.query_spots(SearchInCurrentSystem(), QueryContext(), allow_unbounded=True)


def _tritium_ring_spot(system: str, body: str) -> SurfaceSpot:
    return SurfaceSpot(
        star_system=system,
        body_name=body,
        latitude=0.0,
        longitude=0.0,
        flags=SurfaceSpotFlags.TRITIUM_RING_PRESENT,
    )


def test_query_spots_on_body_excludes_rings_and_empty_bodies(db: DatabaseManager):
    """OnBody matches landing spots only -- not tritium rings (flag set,
    coords 0/0) and not empty-body rows (bad data / stars in the other table)."""
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "iron"))
    db.add_spot(_tritium_ring_spot("Alpha", "B 3 Ring"))
    db.add_spot(_spot("Alpha", "", 0.0, 0.0, "iron"))

    result = db.query_spots(OnBody("b1"), QueryContext(), system="Alpha")
    assert [(sp.star_system, sp.body_name) for sp in result] == [("Alpha", "b1")]


# ---- resolve_db_path -------------------------------------------------------


def _touch(path: str) -> None:
    """Create an empty file at ``path`` (and its parent dir)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("")


def test_resolve_db_path_prefers_existing_app_dir():
    """A DB already in the app-data dir wins over plugin_dir."""
    from config import config as config_stub

    with (
        tempfile.TemporaryDirectory() as app_dir,
        tempfile.TemporaryDirectory() as plugin_dir,
    ):
        app_db = os.path.join(app_dir, "surface_navigator.db")
        plugin_db = os.path.join(plugin_dir, "surface_navigator.db")
        _touch(app_db)
        _touch(plugin_db)

        with patch.object(config_stub, "app_dir_path", new=pathlib.Path(app_dir)):
            result = resolve_db_path(plugin_dir)
        assert result == app_db


def test_resolve_db_path_falls_back_to_plugin_dir():
    """No DB in app_dir, but one in plugin_dir -> keep the existing one."""
    from config import config as config_stub

    with (
        tempfile.TemporaryDirectory() as app_dir,
        tempfile.TemporaryDirectory() as plugin_dir,
    ):
        plugin_db = os.path.join(plugin_dir, "surface_navigator.db")
        _touch(plugin_db)
        # app_dir exists but holds no DB.

        with patch.object(config_stub, "app_dir_path", new=pathlib.Path(app_dir)):
            result = resolve_db_path(plugin_dir)
        assert result == plugin_db


def test_resolve_db_path_new_install_uses_app_dir():
    """No DB anywhere -> a new install lands in the app-data dir."""
    from config import config as config_stub

    with (
        tempfile.TemporaryDirectory() as app_dir,
        tempfile.TemporaryDirectory() as plugin_dir,
    ):
        # Neither directory has a DB yet.

        with patch.object(config_stub, "app_dir_path", new=pathlib.Path(app_dir)):
            result = resolve_db_path(plugin_dir)
        assert result == os.path.join(app_dir, "surface_navigator.db")


# ---- case-insensitive text matching (COLLATE NOCASE) ---------------------


def test_case_insensitive_star_dedup(db: DatabaseManager):
    """The reported bug: a search body that differs from the stored name only
    in case must resolve to the *same* star, not a fresh online duplicate."""
    db.add_spot(_spot("Blooe Ploe GD-Z c1-0", "B 5 A Ring", 0.0, 0.0, "tritium"))
    # A lowercase lookup of the very same system must not create a second star.
    same = db._get_or_create_star("blooe ploe gd-z c1-0")  # type: ignore
    dup = db._get_or_create_star("BLOOE PLOE GD-Z C1-0")  # type: ignore
    assert same == dup
    count = (
        db._get_connection()  # type: ignore
        .execute(
            "SELECT COUNT(*) FROM star_systems "
            "WHERE lower(star_name) = 'blooe ploe gd-z c1-0'"
        )
        .fetchone()[0]
    )
    assert count == 1


def test_case_insensitive_on_body(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "Aurelia", 10.0, 20.0, "iron"))
    found = db.query_spots(OnBody("aurelia"), QueryContext(), system="Alpha")
    assert [sp.body_name for sp in found] == ["Aurelia"]


def test_case_insensitive_mineral(db: DatabaseManager):
    db.add_spot(_spot("Alpha", "b1", 10.0, 20.0, "Iron"))
    found = db.query_spots(MineralIs("iron"), QueryContext(), system="Alpha")
    assert [sp.body_name for sp in found] == ["b1"]


def test_columns_use_nocase_collation(db: DatabaseManager):
    """The searchable text columns must carry COLLATE NOCASE so ``=`` matching
    ignores case; notes included even though nothing searches it yet."""
    conn = db._get_connection()  # type: ignore
    star_ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'star_systems'"
    ).fetchone()[0]
    spot_ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'surface_spots'"
    ).fetchone()[0]
    for ddl in (star_ddl, spot_ddl):
        assert "COLLATE NOCASE" in ddl
    assert "star_name" in star_ddl
    for col in ("body_name", "mineral_type", "mineral_original", "notes"):
        # A column is NOCASE only if its fragment carries the collation.
        assert re.search(r"\b" + col + r"\b[^\n,]*COLLATE NOCASE", spot_ddl)


# ---- migration (versioned schema) ----------------------------------------


def _write_pre_v1_db(db_path: str) -> None:
    """A pre-migration database: BINARY-collated columns, user_version 0, and a
    case-variant star dup whose losing row holds a spot (to exercise repointing)."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE star_systems (
            star_id INTEGER PRIMARY KEY AUTOINCREMENT,
            star_name TEXT NOT NULL UNIQUE,
            x REAL, y REAL, z REAL, systemid INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE surface_spots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            star_id INTEGER NOT NULL REFERENCES star_systems(star_id),
            body_name TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            spot_number INTEGER,
            mineral_type TEXT,
            mineral_original TEXT,
            amount REAL,
            density REAL,
            max_miners INTEGER DEFAULT 1,
            last_visit_time TIMESTAMP,
            notes TEXT,
            flags INTEGER NOT NULL DEFAULT 0
        )"""
    )
    cur = conn.execute("INSERT INTO star_systems (star_name) VALUES ('Sol')")
    survivor = cur.lastrowid
    conn.execute("INSERT INTO star_systems (star_name) VALUES ('sol')")  # dup, loser
    loser = cur.lastrowid
    # A spot on the losing dup, plus a normal spot on the survivor.
    conn.execute(
        "INSERT INTO surface_spots (star_id, body_name, latitude, longitude) "
        "VALUES (?, 'loser-ring', 0.0, 0.0)",
        (loser,),
    )
    conn.execute(
        "INSERT INTO surface_spots (star_id, body_name, latitude, longitude) "
        "VALUES (?, 'winner-body', 1.0, 1.0)",
        (survivor,),
    )
    conn.commit()
    conn.close()


def test_migration_merges_case_dup_and_repoints_spots(db_path: str):
    _write_pre_v1_db(db_path)
    # Opening the manager runs the migration.
    db = DatabaseManager(db_path)

    # Exactly one star remains, and it is the survivor (lowest id = first
    # inserted, capital-S "Sol").
    rows = db._get_connection().execute(  # type: ignore
        "SELECT star_id, star_name FROM star_systems"
    ).fetchall()
    assert len(rows) == 1
    assert (rows[0][0], rows[0][1]) == (1, "Sol")

    # The spot that referenced the loser now points at the survivor.
    spots = db.get_system_spots(rows[0][1])
    assert {sp.body_name for sp in spots} == {"winner-body", "loser-ring"}

    # user_version advanced past 0.
    assert (
        db._get_connection().execute("PRAGMA user_version").fetchone()[0] == 2
    )


def test_migration_is_idempotent(db_path: str):
    _write_pre_v1_db(db_path)
    DatabaseManager(db_path)
    first = DatabaseManager(db_path)  # second open runs no migration
    # Re-running must not rebuild tables or lose data.
    count = (
        first._get_connection()  # type: ignore
        .execute("SELECT COUNT(*) FROM star_systems")
        .fetchone()[0]
    )
    assert count >= 1


def test_migration_without_dupes_still_upgrades(db_path: str):
    """A perfectly normal pre-v1 DB (no case dupes) still gains NOCASE columns."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE star_systems (
            star_id INTEGER PRIMARY KEY AUTOINCREMENT,
            star_name TEXT NOT NULL UNIQUE,
            x REAL, y REAL, z REAL, systemid INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE surface_spots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            star_id INTEGER NOT NULL REFERENCES star_systems(star_id),
            body_name TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            spot_number INTEGER,
            mineral_type TEXT,
            mineral_original TEXT,
            amount REAL,
            density REAL,
            max_miners INTEGER DEFAULT 1,
            last_visit_time TIMESTAMP,
            notes TEXT,
            flags INTEGER NOT NULL DEFAULT 0
        )"""
    )
    sid = conn.execute("INSERT INTO star_systems (star_name) VALUES ('Alpha')").lastrowid
    conn.execute(
        "INSERT INTO surface_spots (star_id, body_name, latitude, longitude) "
        "VALUES (?, 'b1', 0.0, 0.0)",
        (sid,),
    )
    conn.commit()
    conn.close()

    db = DatabaseManager(db_path)
    spot_ddl = db._get_connection().execute(  # type: ignore
        "SELECT sql FROM sqlite_master WHERE name = 'surface_spots'"
    ).fetchone()[0]
    assert "COLLATE NOCASE" in spot_ddl


def test_migration_rolls_back_on_failure(monkeypatch, db_path):
    """A migration that fails partway must revert everything: the failing
    CREATE TABLE must not persist and ``user_version`` must stay 0. This pins
    the requirement that the whole migration runs in one transaction."""

    _write_pre_v1_db(db_path)
    def boom(conn):
        conn.execute("CREATE TABLE should_not_persist (a)")
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr(
        "surface_navigator.migrations.MIGRATIONS",
        [(1, "boom", boom)],
    )
    with pytest.raises(sqlite3.OperationalError):
        run_migrations(db_path)

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "should_not_persist" not in names
    finally:
        conn.close()


# -- get_spot_by_id / clone_spot --------------------------------------------


def _insert_returning_id(db: DatabaseManager, spot: SurfaceSpot) -> int:
    """Inserts ``spot`` and returns its freshly assigned DB id."""
    assert db.add_spot(spot)
    conn = db._get_connection()
    try:
        (spot_id,) = conn.execute(
            "SELECT id FROM surface_spots ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    return spot_id


def test_get_spot_by_id_returns_row_and_none_for_missing(db_path: str):
    db = DatabaseManager(db_path)
    spot = _spot("Sol", "B 1", 10.0, 20.0, mineral="Iron", num=3)
    spot_id = _insert_returning_id(db, spot)

    fetched = db.get_spot_by_id(spot_id)
    assert fetched is not None
    assert fetched.id == spot_id
    assert fetched.body_name == "B 1"
    assert fetched.mineral_type == "Iron"
    assert fetched.spot_number == 3

    assert db.get_spot_by_id(999999) is None


def test_clone_spot_promotes_temporary_to_persistent(db_path: str):
    db = DatabaseManager(db_path)
    temp = _spot("Sol", "B 1", 10.0, 20.0, mineral="Iron", num=3)
    temp.flags = SurfaceSpotFlags.IS_TEMPORARY_MARK
    temp_id = _insert_returning_id(db, temp)

    assert db.clone_spot(temp_id)

    # The original temporary mark is left untouched.
    assert db.get_spot_by_id(temp_id).flags == SurfaceSpotFlags.IS_TEMPORARY_MARK

    # The clone is a new, persistent row carrying the same identity and data.
    clones = [
        c
        for c in db.get_system_spots("Sol")
        if c.id != temp_id and c.spot_number == 3
    ]
    assert len(clones) == 1
    clone = clones[0]
    assert clone.body_name == "B 1"
    assert clone.latitude == 10.0 and clone.longitude == 20.0
    assert clone.mineral_type == "Iron"
    # Promoted: the temporary bit is gone.
    assert clone.flags == SurfaceSpotFlags(0)


def test_clone_spot_preserves_tritium_ring(db_path: str):
    db = DatabaseManager(db_path)
    ring = SurfaceSpot(
        star_system="Sol",
        body_name="B 5 B Ring",
        latitude=0.0,
        longitude=0.0,
        mineral_type="Tritium",
        mineral_original="Tritium",
        flags=SurfaceSpotFlags.TRITIUM_RING_PRESENT,
    )
    ring_id = _insert_returning_id(db, ring)

    assert db.clone_spot(ring_id)

    clones = [c for c in db.get_system_spots("Sol") if c.id != ring_id]
    assert len(clones) == 1
    # A clone of a ring is still a ring...
    assert SurfaceSpotFlags.TRITIUM_RING_PRESENT in clones[0].flags
    # ...and is persistent, not a temporary mark.
    assert SurfaceSpotFlags.IS_TEMPORARY_MARK not in clones[0].flags

