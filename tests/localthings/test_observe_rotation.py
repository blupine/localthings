"""Observe mode reads a few hrefs in turn instead of /device/0 (#846)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import cbor2
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from smartthings_local.errors import SessionTimeoutError

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.observe import (
    MODE_OBSERVE,
    MODE_POLL,
    STALE_SWEEPS_TO_FALLBACK,
)
from custom_components.localthings.registry.batch import parse_device0_batch
from custom_components.localthings.registry.capability import Capability
from custom_components.localthings.registry.discovery import BoundEntity
from custom_components.localthings.registry.entities import ButtonDesc
from custom_components.localthings.registry.registry import PROBE_HREFS
from custom_components.localthings.registry.subdevices import (
    MAIN,
    Subdevice,
    normalize_seed_batch,
)
from tests.conftest import _load_device_full
from tests.localthings.conftest import FakeObserveSession

FILTER = "/filter/airdustfilter/vs/0"
MODE = "/mode/vs/0"
TEMP = "/temperature/desired/0"
USAGE = "x.com.samsung.da.usage"
CMD = "/hood/control/vs/0"


class _Board(FakeObserveSession):
    """A 2-in-1 air conditioner that pushes, recording what is read from it."""

    def __init__(self, pushes: bool = True) -> None:
        super().__init__()
        main, _, seeds = _load_device_full("airconditioner_fac_bora_2in1")
        self.seed, raw = next((h, b) for h, b in seeds.items() if h.endswith("/device/0"))
        self.unit = self.seed.removesuffix("/device/0")
        key = self.unit.strip("/")
        unit = Subdevice(kind="prefixed", key=key, seed_path=(key, "device", "0"))
        self.main = dict(main)
        self.sub = normalize_seed_batch(unit, parse_device0_batch(raw))
        self.pushes = pushes
        self.reads: list[str] = []
        self.silent: set[str] = set()
        self.dead = False

    def subscribe(self, path_segs):
        href = "/" + "/".join(path_segs)
        token = super().subscribe(path_segs)
        rep = self.main.get(href) or self.sub.get(href)
        if self.pushes and rep is not None and self.on_notification is not None:
            self.on_notification(href, cbor2.dumps(rep), registration=True)
        return token

    def push(self, href: str) -> None:
        rep = self.main.get(href) or self.sub.get(href)
        if rep is not None and self.on_notification is not None:
            self.on_notification(href, cbor2.dumps(rep))

    def read(self, path_segs, timeout=None, query=(), **_caps):
        href = "/" + "/".join(path_segs)
        self.reads.append(href)
        if self.dead or href in self.silent:
            raise SessionTimeoutError()
        if href == "/oic/d":
            return 0x45, {"n": "Air conditioner"}
        if href == "/device/0":
            return 0x45, [{}, *({"href": h, "rep": r} for h, r in self.main.items())]
        if href == self.seed:
            reps = {h.removeprefix(self.unit): r for h, r in self.sub.items()}
            return 0x45, [{}, *({"href": h, "rep": r} for h, r in reps.items())]
        rep = self.main.get(href) or self.sub.get(href)
        return (0x45, rep) if rep is not None else (0x84, None)


def _aim_before(coordinator: LocalThingsCoordinator, href: str) -> None:
    """Position the rotation cursor so the next slice starts at `href`."""
    used, _ = coordinator._rotation_hrefs()
    coordinator._rotation_after[0] = used[(used.index(href) - 1) % len(used)]


@pytest.fixture
async def run(hass: HomeAssistant, mock_entry, monkeypatch):
    """Start a coordinator on the given boards, one per connection. It is
    past the first full sweeps unless `settled` is False."""
    started: list[LocalThingsCoordinator] = []

    async def _start(*boards: _Board, settled: bool = True) -> LocalThingsCoordinator:
        queue = list(boards)

        def _connect(self):
            board = queue.pop(0)
            board.on_notification = self._observe.on_notification
            self._session = board

        monkeypatch.setattr(LocalThingsCoordinator, "_connect_session", _connect)
        monkeypatch.setattr(LocalThingsCoordinator, "_RECONNECT_PAUSE_S", 0)
        monkeypatch.setattr(LocalThingsCoordinator, "_OBSERVE_GRACE_PERIOD_S", 0.01)
        monkeypatch.setattr(LocalThingsCoordinator, "_run_subpolls", AsyncMock())
        coordinator = LocalThingsCoordinator(hass, mock_entry)
        started.append(coordinator)
        await coordinator._async_update_data()
        if boards[0].pushes:
            # One real push clears registration-only fallbacks (#1064/#1328).
            boards[0].push(MODE)
        if settled:
            coordinator._cycles = coordinator._ROTATE_AFTER_CYCLES
        boards[0].reads.clear()
        return coordinator

    yield _start
    for coordinator in started:
        await coordinator.async_close()


async def test_a_lap_reads_every_used_href_and_no_collection(run) -> None:
    """Both units, pushed hrefs included, with a subdevice and a fallback href
    present. What the sub-polls and the probe pass read is left to them."""
    board = _Board()
    coordinator = await run(board)
    assert coordinator.observe_mode == MODE_OBSERVE
    coordinator._observe.fallback_hrefs = {MODE}
    used, rest = coordinator._rotation_hrefs()
    hrefs = {*used, *rest}
    assert {FILTER, board.unit + MODE} <= set(used)
    assert not {MODE, *PROBE_HREFS} & hrefs

    board.main[FILTER] = {**board.main[FILTER], USAGE: "42"}
    before = coordinator.last_resources
    for _ in range(-(-len(used) // coordinator._ROTATION_BATCH)):
        seen = len(board.reads)
        await coordinator._async_update_data()
        assert len(board.reads) - seen == 5
    assert set(used) <= set(board.reads)
    for _ in rest:
        await coordinator._async_update_data()

    assert set(board.reads) == hrefs
    assert coordinator.last_resources[FILTER][USAGE] == "42"
    assert set(before) <= set(coordinator.last_resources)


async def test_the_first_cycles_stay_full(run) -> None:
    """A short first read is caught up by the sweeps after it (#807)."""
    board = _Board()
    coordinator = await run(board, settled=False)
    for _ in range(coordinator._ROTATE_AFTER_CYCLES):
        await coordinator._async_update_data()
    assert board.reads.count("/device/0") == coordinator._ROTATE_AFTER_CYCLES
    assert board.reads.count(board.seed) == coordinator._ROTATE_AFTER_CYCLES
    board.reads.clear()
    await coordinator._async_update_data()
    assert not {"/device/0", board.seed} & set(board.reads)


async def test_an_unconfirmed_href_keeps_full_sweeps_only_so_long(run) -> None:
    board = _Board()
    coordinator = await run(board)
    coordinator._unconfirmed = {"/gone/vs/0": MAIN.key}
    await coordinator._async_update_data()
    assert "/device/0" in board.reads

    coordinator._unconfirmed = {"/gone/vs/0": MAIN.key}
    coordinator._cycles = coordinator._PRUNE_AFTER_CYCLES
    board.reads.clear()
    await coordinator._async_update_data()
    assert "/device/0" not in board.reads


async def test_dormant_and_dynamic_unconfirmed_hrefs_do_not_delay_rotation(run) -> None:
    board = _Board()
    coordinator = await run(board)
    coordinator._unconfirmed = {"/dormant/vs/0": "dormant-unit"}
    await coordinator._async_update_data()
    assert "/device/0" not in board.reads

    dyn_href = "/probe/vs/0"
    coordinator.bound = (
        *coordinator.bound,
        BoundEntity(
            href=dyn_href,
            capability=Capability(),
            desc=ButtonDesc(key="probe", dynamic_presence=True),
        ),
    )
    coordinator._unconfirmed = {dyn_href: MAIN.key}
    board.reads.clear()
    await coordinator._async_update_data()
    assert "/device/0" not in board.reads

    coordinator._pruned.add(FILTER)
    used, rest = coordinator._rotation_hrefs()
    assert FILTER not in used and FILTER not in rest


async def test_cursor_does_not_skip_when_fallback_changes_mid_lap(run) -> None:
    """Changing fallback_hrefs mid-lap must not jump past unread hrefs."""
    board = _Board()
    coordinator = await run(board)
    initial_used, _ = coordinator._rotation_hrefs()
    target = initial_used[len(initial_used) // 2]
    toggled = initial_used[0]

    board.reads.clear()
    for step in range(-(-len(initial_used) // coordinator._ROTATION_BATCH)):
        if step == 1:
            coordinator._observe.fallback_hrefs.add(toggled)
        elif step == 2:
            coordinator._observe.fallback_hrefs.discard(toggled)
        await coordinator._async_update_data()

    assert target in board.reads


async def test_poll_mode_keeps_the_full_sweep(run) -> None:
    board = _Board(pushes=False)
    coordinator = await run(board)
    assert coordinator.observe_mode == MODE_POLL
    await coordinator._async_update_data()
    assert board.reads == ["/device/0", board.seed]


async def test_an_href_that_stopped_pushing_goes_back_to_sub_polls(run) -> None:
    """Rotation finds lost pushes (#507) with #1328's own-change threshold."""
    board = _Board()
    coordinator = await run(board)

    # MODE pushed its own change in `run`, so it takes STALE_SWEEPS_TO_FALLBACK misses.
    for miss in range(STALE_SWEEPS_TO_FALLBACK):
        board.main[MODE] = {**board.main[MODE], "changed": str(miss)}
        coordinator._cache.apply_rep(MODE, {**board.main[MODE], "changed": "old"}, source="observe")
        _aim_before(coordinator, MODE)
        await coordinator._async_update_data()
        assert coordinator.last_resources[MODE]["changed"] == str(miss)
    assert MODE in coordinator._observe.fallback_hrefs
    assert MODE not in coordinator._rotation_hrefs()[0]

    # TEMP only answered registration=True, so one miss puts it back on sub-polls.
    board.main[TEMP] = {**board.main[TEMP], "changed": "new"}
    coordinator._cache.apply_rep(TEMP, {**board.main[TEMP], "changed": "old"}, source="observe")
    _aim_before(coordinator, TEMP)
    await coordinator._async_update_data()
    assert coordinator.last_resources[TEMP]["changed"] == "new"
    assert TEMP in coordinator._observe.fallback_hrefs
    assert TEMP not in coordinator._rotation_hrefs()[0]


async def test_silent_hrefs_leave_an_answering_session_open(run) -> None:
    board = _Board()
    coordinator = await run(board)
    board.silent = {href for hrefs in coordinator._rotation_hrefs() for href in hrefs}
    await coordinator._async_update_data()
    assert board.reads[-1] == "/oic/d"
    assert not board.closed
    assert coordinator.observe_mode == MODE_OBSERVE


async def test_a_dead_session_reconnects_with_one_full_read(run) -> None:
    first, second = _Board(), _Board()
    coordinator = await run(first, second)
    first.dead = True
    await coordinator._async_update_data()
    assert first.closed
    assert second.reads == ["/device/0", second.seed]
    assert coordinator.observe_mode == MODE_OBSERVE
    assert coordinator._observe.session is second
    second.reads.clear()
    await coordinator._async_update_data()
    assert "/device/0" not in second.reads


async def test_a_session_a_raw_read_opened_is_read_in_full_and_subscribed(run) -> None:
    """Outside the poll nothing resubscribes, so observe mode would go on with
    no subscriptions behind it."""
    first, second = _Board(), _Board()
    coordinator = await run(first, second)
    reset = patch.object(first, "read", side_effect=ConnectionError("reset"))
    with reset, pytest.raises(HomeAssistantError):
        await coordinator.async_raw_read(MODE)
    await coordinator.async_raw_read(MODE)
    assert coordinator.observe_mode == MODE_OBSERVE
    assert not second.subscribed

    await coordinator._async_update_data()
    assert "/device/0" in second.reads
    assert second.subscribed
    assert coordinator._observe.session is second


async def test_a_write_the_appliance_dropped_is_corrected_after_it_settles(run) -> None:
    """Nothing pushes for it, and its href's turn can be minutes away."""
    board = _Board()
    board.main[FILTER] = {**board.main[FILTER], USAGE: "7"}
    coordinator = await run(board)
    reported = coordinator.last_resources[FILTER]
    await coordinator._async_put(FILTER.strip("/").split("/"), {USAGE: "42"}, FILTER)
    coordinator._observe.apply(FILTER, {**reported, USAGE: "42"}, source="optimistic")
    coordinator._observe.mark_write_pending(FILTER, settle_s=60)
    hrefs, _ = coordinator._rotation_hrefs()
    away = hrefs[(hrefs.index(FILTER) + 2) % len(hrefs)]

    coordinator._rotation_after[0] = away
    await coordinator._async_update_data()
    assert coordinator.last_resources[FILTER][USAGE] == "42"

    coordinator._observe._settle_until[FILTER] = 0.0
    coordinator._rotation_after[0] = away
    await coordinator._async_update_data()
    assert coordinator.last_resources[FILTER][USAGE] == "7"

    board.reads.clear()
    coordinator._rotation_after[0] = away
    await coordinator._async_update_data()
    assert FILTER not in board.reads


async def test_command_write_to_uncached_path_rereads_bound_status(run) -> None:
    """A write-only command path has no cache entry, so refresh its bound href."""
    board = _Board()
    coordinator = await run(board)
    desc = ButtonDesc(
        key="hood_cmd",
        write_only=True,
        needs_remote_control=False,
        write_fn=lambda payload, rep, href=None: (["hood", "control", "vs", "0"], {"cmd": "1"}),
    )
    bound = BoundEntity(href=FILTER, capability=Capability(), desc=desc)
    hrefs, _ = coordinator._rotation_hrefs()
    coordinator._rotation_after[0] = hrefs[(hrefs.index(FILTER) + 2) % len(hrefs)]

    coordinator.async_request_refresh = AsyncMock()
    board.reads.clear()
    await coordinator.async_send_command(bound, "")
    coordinator.async_request_refresh.assert_awaited_once()
    await coordinator._async_update_data()
    assert FILTER in board.reads
    assert CMD not in board.reads
