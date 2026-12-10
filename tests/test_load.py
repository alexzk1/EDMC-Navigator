"""Tests for surface_navigator.load event handling.

Last-system tracking (``_update_last_system``) and the DB backfill it feeds
live in ``test_database.py`` (``update_existing_star_coords``); here we verify
that ``_update_last_system`` rebuilds ``self.last_system`` from the event
without clobbering values the event does not carry, and that
``_extract_location_from_journal`` only rewrites the current body on a real
body event -- a cruise exit must not adopt the star it reports as dominant
(the binary-system bug).

Plugin instances are built without ``__init__`` (via ``__new__``) so the tests
control ``last_system`` directly and do not touch the overlay or the mining
updater.
"""

from surface_navigator.load import SurfaceNavigatorPlugin
from surface_navigator.models import StarSystem
from surface_navigator.player_location import PlayerLocation


def _plugin():
    plugin = SurfaceNavigatorPlugin.__new__(SurfaceNavigatorPlugin)
    plugin.db_manager = None
    plugin.current_location = None
    plugin.last_system = StarSystem(star_name="")
    return plugin


# ---- _parse_star_pos -------------------------------------------------------


def test_parse_star_pos_returns_floats():
    plugin = _plugin()
    assert plugin._parse_star_pos({"StarPos": [1.0, -2.0, 3.5]}) == (1.0, -2.0, 3.5)


def test_parse_star_pos_none_without_pos():
    plugin = _plugin()
    # A jump event without StarPos (e.g. a plain LoadGame) yields no coords.
    assert plugin._parse_star_pos({"event": "FSDJump"}) is None


def test_parse_star_pos_none_on_bad_values():
    plugin = _plugin()
    assert plugin._parse_star_pos({"StarPos": [1.0, "x", 3.0]}) is None


# ---- _update_last_system ---------------------------------------------------


def test_update_last_system_sets_name_coords_and_systemid():
    # A hyperspace jump is the canonical source of galactic coordinates.
    plugin = _plugin()
    changed, miss_xyz = plugin._update_last_system(
        "Sol",
        {"event": "FSDJump", "SystemAddress": 123, "StarPos": [1.0, 2.0, 3.0]},
    )
    assert changed is True
    # New system -> coordinates were None before StarPos was applied.
    assert miss_xyz is True
    assert plugin.last_system.star_name == "Sol"
    assert plugin.last_system.systemid == 123
    assert plugin.last_system.x == 1.0
    assert plugin.last_system.y == 2.0
    assert plugin.last_system.z == 3.0


def test_update_last_system_keeps_unknown_values():
    # Same system, event without SystemAddress/StarPos: nothing is clobbered.
    plugin = _plugin()
    plugin.last_system = StarSystem(star_name="Sol", systemid=999)
    changed, miss_xyz = plugin._update_last_system("Sol", {"event": "LoadGame"})
    assert changed is False
    # No StarPos in the event -> coordinates are still unknown.
    assert miss_xyz is True
    assert plugin.last_system.systemid == 999
    assert plugin.last_system.x is None


def test_update_last_system_carrier_jump_sets_coords():
    # A fleet carrier jump carries StarPos just like FSDJump - coordinates and
    # systemid are attached so the DB backfill can write them.
    plugin = _plugin()
    entry = {
        "event": "CarrierJump",
        "SystemAddress": 5363877956440,
        "StarPos": [-28.75, 25.0, 10.4375],
    }
    changed, miss_xyz = plugin._update_last_system("Hermitage", entry)
    assert changed is True
    # Hermitage is a brand-new system -> coordinates were None before.
    assert miss_xyz is True
    assert plugin.last_system.star_name == "Hermitage"
    assert plugin.last_system.systemid == 5363877956440
    assert plugin.last_system.x == -28.75
    assert plugin.last_system.y == 25.0
    assert plugin.last_system.z == 10.4375


def test_update_last_system_miss_xyz_flags_first_location_only():
    # The core of the "fill once" behaviour: the first Location in a system
    # reports miss_xyz=True (coordinates still unknown), the second reports
    # miss_xyz=False because coordinates are already known.
    plugin = _plugin()
    plugin.last_system = StarSystem(star_name="Sol")  # start without coords

    _, first_miss = plugin._update_last_system(
        "Sol", {"event": "Location", "StarPos": [1.0, 2.0, 3.0]}
    )
    assert first_miss is True
    assert plugin.last_system.x == 1.0

    _, second_miss = plugin._update_last_system(
        "Sol", {"event": "Location", "StarPos": [1.0, 2.0, 3.0]}
    )
    assert second_miss is False


def test_update_last_system_carrier_jump_same_system_keeps_known_xyz():
    # A carrier jump can target a body in the SAME system. Coordinates already
    # known -> miss_xyz stays False (nothing to backfill).
    plugin = _plugin()
    plugin.last_system = StarSystem(star_name="Sol", x=1.0, y=2.0, z=3.0)
    entry = {"event": "CarrierJump", "StarPos": [1.0, 2.0, 3.0]}
    changed, miss_xyz = plugin._update_last_system("Sol", entry)
    assert changed is False
    assert miss_xyz is False
    assert plugin.last_system.x == 1.0
    assert plugin.last_system.y == 2.0
    assert plugin.last_system.z == 3.0


# ---- _handle_ring_scan -----------------------------------------------------


class _FakeDB:
    """Only "records" (appends) when the signal is tritium, mirroring the real
    ``ensure_tritium_recorded`` which writes nothing for a non-tritium signal."""

    def __init__(self, tritium: bool):
        self.tritium = tritium
        self.recorded: list = []

    def ensure_tritium_recorded(self, status):
        if not self.tritium:
            return False
        self.recorded.append(status)
        return True


class _FakeOverlay:
    def __init__(self):
        self.calls = 0

    def show_tritium_detected(self):
        self.calls += 1


def test_ring_scan_triggers_overlay_on_tritium(monkeypatch):
    """A confirmed tritium ring from SAASignalsFound fires the overlay badge."""
    plugin = _plugin()
    plugin.db_manager = _FakeDB(tritium=True)
    plugin._overlay = _FakeOverlay()  # pyright: ignore[reportPrivateUsage]
    plugin.last_system = StarSystem(star_name="Sol")

    monkeypatch.setattr(
        "surface_navigator.load.Commodities.resolve_db_value",
        lambda raw: "tritium" if str(raw).lower() == "tritium" else None,
    )

    plugin._handle_ring_scan(
        {"BodyName": "Aurelia", "Signals": [{"Type": "Tritium"}]}
    )
    assert plugin._overlay.calls == 1  # pyright: ignore[reportPrivateUsage]
    assert len(plugin.db_manager.recorded) == 1


def test_ring_scan_silent_when_signal_is_not_tritium(monkeypatch):
    """A non-tritium signal records nothing and never shows the overlay."""
    plugin = _plugin()
    plugin.db_manager = _FakeDB(tritium=False)
    plugin._overlay = _FakeOverlay()  # pyright: ignore[reportPrivateUsage]
    plugin.last_system = StarSystem(star_name="Sol")

    monkeypatch.setattr(
        "surface_navigator.load.Commodities.resolve_db_value",
        lambda raw: "iron" if str(raw).lower() == "iron" else None,
    )

    plugin._handle_ring_scan(
        {"BodyName": "Aurelia", "Signals": [{"Type": "Iron"}]}
    )
    assert plugin._overlay.calls == 0  # pyright: ignore[reportPrivateUsage]
    assert plugin.db_manager.recorded == []


# ---- _extract_location_from_journal ----------------------------------------


def _located_on(system: str, body: str):
    plugin = _plugin()
    plugin.current_location = PlayerLocation(
        star_system=StarSystem(star_name=system),
        body_name=body,
    )
    return plugin


def test_supercruise_exit_does_not_adopt_reported_star_body():
    # Regression for the binary-system cruise-exit bug: a cruise exit reports the
    # gravitationally dominant body, which in a two-star system is a star
    # (cleaned to a lone letter "B"). That must NOT become "where we are" -- the
    # body only changes on a real body event (Touchdown/Liftoff/...). Adopting it
    # would make is_in_open_space flip to the system view and empty the table.
    plugin = _located_on("Hypeae Broo SS-U d2-0", "B 5")
    entry = {
        "event": "SupercruiseExit",
        "Body": "Hypeae Broo SS-U d2-0 B",
        "BodyType": "Star",
    }
    result = plugin._extract_location_from_journal(
        "Hypeae Broo SS-U d2-0", entry, {}
    )
    assert result is False
    assert plugin.current_location.body_name == "B 5"


def test_supercruise_entry_does_not_adopt_reported_star_body():
    # Same guard for the entry direction: entering cruise near a star must not
    # rewrite the current body to that star.
    plugin = _located_on("Hypeae Broo SS-U d2-0", "B 5")
    result = plugin._extract_location_from_journal(
        "Hypeae Broo SS-U d2-0", {"event": "SupercruiseEntry"}, {}
    )
    assert result is False
    assert plugin.current_location.body_name == "B 5"


def test_touchdown_still_switches_body():
    # Sanity: a real body event still updates the body, so the planetary view
    # keeps working once the pilot actually lands.
    plugin = _located_on("Hypeae Broo SS-U d2-0", "B 5")
    result = plugin._extract_location_from_journal(
        "Hypeae Broo SS-U d2-0",
        {"event": "Touchdown", "Body": "Hypeae Broo SS-U d2-0 B 1"},
        {},
    )
    assert result is True
    assert plugin.current_location.body_name == "B 1"
