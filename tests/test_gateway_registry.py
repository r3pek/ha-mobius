"""
Tests for gateway_registry.py -- the shared per-pan_id gateway
registry: election (including RSSI-based selection among concurrent
joiners), failover/promotion, pan_id moves, and cross-group isolation.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from unittest.mock import AsyncMock, MagicMock

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from mobius import Model

from custom_components.mobius import _shared_state, coordinator as coordinator_module
from custom_components.mobius.coordinator import GatewayReplaced, MobiusConnectionManager
from custom_components.mobius.gateway_registry import K32W_RADIO_LABEL, GatewayRegistry, RestartAction, RestartPolicy
from custom_components.mobius.const import (
    GATEWAY_FAILURE_THRESHOLD, RELAY_FAILURE_THRESHOLD, RESTART_ESCALATION_RESET_AFTER,
    RESTART_RECOVERY_WINDOW, TANK_RESTART_LOCKOUT,
)


PAN_A = 0x3D0F
PAN_B = 0x1234


async def _fail_gateway(registry, pan_id):
    """Fetches the group's own CURRENT generation right before the
    call, matching exactly how a real coordinator captures it at its
    own fetch-start (see coordinator.py's own _fetch()) -- correct for
    every call in a test, including the threshold-reaching one itself
    (the promotion it triggers hasn't happened yet at the moment this
    reads group.generation), and for round-robin tests where multiple
    promotions happen across the test (each subsequent batch of calls
    picks up whatever the NEW, post-promotion generation now is)."""
    group = registry.group(pan_id)
    return await registry.record_gateway_failure(pan_id, group.generation if group else 0)


async def _fail_relay(registry, pan_id, target_serial):
    """Same reasoning as _fail_gateway() above, for the relay-specific
    counterpart."""
    group = registry.group(pan_id)
    return await registry.record_relay_failure(pan_id, target_serial, group.generation if group else 0)


def _disable_restarts(registry, pan_id):
    registry.group(pan_id).restart_policy = RestartPolicy(enabled=False)


@pytest.fixture
def registry():
    hass = MagicMock()
    # The election runs as a Home Assistant background task: a real task here.
    hass.async_create_background_task = lambda coro, name, **kwargs: asyncio.get_running_loop().create_task(coro)
    semaphore = asyncio.Semaphore(2)
    # A tiny settle window -- real tests don't need to wait out the real
    # multi-second production window, just confirm the election logic
    # itself (best-RSSI-among-concurrent-joiners) works correctly.
    return GatewayRegistry(hass, semaphore, election_settle_seconds=0.05)


class TestBasicJoin:
    @pytest.mark.asyncio
    async def test_single_device_becomes_gateway(self, registry):
        group = await registry.join(PAN_A, "serial-1", rssi=-50)
        assert group.gateway_serial == "serial-1"
        assert group.gateway_connection is not None
        assert "serial-1" in group.members

    @pytest.mark.asyncio
    async def test_join_with_no_rssi_still_works(self, registry):
        group = await registry.join(PAN_A, "serial-1")
        assert group.gateway_serial == "serial-1"

    @pytest.mark.asyncio
    async def test_second_device_after_group_established_does_not_displace_gateway(self, registry):
        group = await registry.join(PAN_A, "serial-1", rssi=-80)  # weak signal, joins first
        assert group.gateway_serial == "serial-1"

        # Second device joins later, with a MUCH better signal -- must
        # NOT displace the already-established gateway. This is the
        # actual point of this test: signal strength alone never
        # triggers reassignment after a group is already formed.
        group2 = await registry.join(PAN_A, "serial-2", rssi=-20)
        assert group2 is group
        assert group.gateway_serial == "serial-1"
        assert "serial-2" in group.members


class TestReElection:
    @pytest.mark.asyncio
    async def test_a_tank_that_loses_its_gateway_twice_gets_one_back_both_times(self, registry):
        """The tank check recovers a tank without a gateway by join()ing a
        member, which starts an election. The election used to leave
        _electing set, so after one recovery the next join() started none
        and the tank stayed without a gateway."""
        group = await registry.join(PAN_A, "serial-1", rssi=-50)
        await registry.join(PAN_A, "serial-2", rssi=-60)

        for _ in range(2):
            async with group.lock:
                registry._assign_gateway(group, None)  # the gateway is gone
            assert group.gateway_serial is None

            await registry.join(PAN_A, "serial-1", rssi=-50)  # the tank check's recovery
            await asyncio.sleep(0.1)  # the election's settle window

            assert group.gateway_serial is not None
            assert group._electing is False


class TestConcurrentElection:
    @pytest.mark.asyncio
    async def test_best_rssi_wins_among_concurrent_joiners(self, registry):
        """The actual point of the settle-window mechanism: devices
        joining a BRAND NEW group within the settle window should have
        the best-RSSI one elected, regardless of call order."""
        # Weakest signal calls join() FIRST -- if selection just picked
        # "whoever called first," this would incorrectly become gateway.
        results = await asyncio.gather(
            registry.join(PAN_A, "weak", rssi=-90),
            registry.join(PAN_A, "strong", rssi=-30),
            registry.join(PAN_A, "medium", rssi=-60),
        )
        group = results[0]
        assert group.gateway_serial == "strong"
        assert all(r is group for r in results)  # all three see the same group object

    @pytest.mark.asyncio
    async def test_falls_back_to_first_available_with_no_rssi_info(self, registry):
        results = await asyncio.gather(
            registry.join(PAN_A, "first"),
            registry.join(PAN_A, "second"),
        )
        group = results[0]
        # No RSSI info at all for either -- some deterministic member
        # must still be chosen (not None/crash).
        assert group.gateway_serial in ("first", "second")

    @pytest.mark.asyncio
    async def test_all_concurrent_joiners_are_registered_as_members(self, registry):
        await asyncio.gather(
            registry.join(PAN_A, "a", rssi=-50),
            registry.join(PAN_A, "b", rssi=-60),
            registry.join(PAN_A, "c", rssi=-70),
        )
        group = registry.group(PAN_A)
        assert set(group.members.keys()) == {"a", "b", "c"}


class TestGatewayFailover:
    @pytest.mark.asyncio
    async def test_no_promotion_below_threshold(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "backup", rssi=-40)

        for _ in range(GATEWAY_FAILURE_THRESHOLD - 1):
            triggered = await _fail_gateway(registry, PAN_A)
            assert triggered is False

        group = registry.group(PAN_A)
        assert group.gateway_serial == "gw"

    @pytest.mark.asyncio
    async def test_every_individual_failure_is_logged_not_just_the_threshold_one(self, registry, caplog):
        """A real, confirmed gap in earlier debugging this integration:
        only the FINAL failure in a run used to be visible in the logs
        at all (the one that triggers promotion). Confirms every single
        failure leading up to that point is now logged too, so the full
        progression -- not just the outcome -- is visible with debug
        logging enabled."""
        caplog.set_level(logging.DEBUG, logger="custom_components.mobius")
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "backup", rssi=-40)

        for i in range(1, GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)
            assert f"failed ({i}/{GATEWAY_FAILURE_THRESHOLD} consecutive)" in caplog.text

    @pytest.mark.asyncio
    async def test_promotes_at_threshold(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "backup", rssi=-40)

        triggered = None
        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            triggered = await _fail_gateway(registry, PAN_A)

        assert triggered is True
        group = registry.group(PAN_A)
        assert group.gateway_serial == "backup"
        assert group.consecutive_gateway_failures == 0  # reset for the new gateway

    @pytest.mark.asyncio
    async def test_promotes_best_remaining_candidate_by_rssi(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "weak_backup", rssi=-80)
        await registry.join(PAN_A, "strong_backup", rssi=-30)

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)

        assert registry.group(PAN_A).gateway_serial == "strong_backup"

    @pytest.mark.asyncio
    async def test_does_not_ping_pong_between_the_two_best_rssi_members(self, registry):
        """The real, confirmed production bug this whole mechanism
        exists to fix: a tank with two much-stronger-RSSI members and
        two weaker ones. Before this fix, repeated failures ping-ponged
        forever between exactly the two strong members -- the weak ones
        were never tried even once, however long this went on for,
        because promotion only ever excluded whichever member was
        CURRENTLY failing, not any of its own prior failures."""
        await registry.join(PAN_A, "strong_a", rssi=-30)
        await registry.join(PAN_A, "strong_b", rssi=-35)
        await registry.join(PAN_A, "weak_c", rssi=-90)
        await registry.join(PAN_A, "weak_d", rssi=-95)

        # strong_a is the initial pick (best RSSI overall).
        assert registry.group(PAN_A).gateway_serial == "strong_a"

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)
        # strong_b is the next-best remaining candidate -- expected,
        # same as the existing by-RSSI test above.
        assert registry.group(PAN_A).gateway_serial == "strong_b"

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)
        # The actual point: NOT strong_a again (the old, buggy
        # behavior) -- both strong members have now failed since the
        # last success, so a weak one gets a real turn.
        assert registry.group(PAN_A).gateway_serial in ("weak_c", "weak_d")

    @pytest.mark.asyncio
    async def test_round_robin_eventually_tries_every_member(self, registry):
        """Continues the scenario above through a full cycle -- confirms
        every one of 4 members gets an actual turn before any of them is
        reconsidered a second time."""
        await registry.join(PAN_A, "a", rssi=-30)
        await registry.join(PAN_A, "b", rssi=-35)
        await registry.join(PAN_A, "c", rssi=-90)
        await registry.join(PAN_A, "d", rssi=-95)

        seen_as_gateway = {registry.group(PAN_A).gateway_serial}
        for _ in range(3):  # 3 more promotions covers the remaining 3 members
            for _ in range(GATEWAY_FAILURE_THRESHOLD):
                await _fail_gateway(registry, PAN_A)
            seen_as_gateway.add(registry.group(PAN_A).gateway_serial)

        assert seen_as_gateway == {"a", "b", "c", "d"}

    @pytest.mark.asyncio
    async def test_success_does_not_clear_recently_failed_gateways(self, registry):
        """A real, confirmed production bug lived in the opposite of
        this test: clearing recently_failed_gateways on the very next
        success let a promoted gateway's own first successful self-poll
        immediately make the device it just replaced eligible again --
        see test_two_best_rssi_members_no_longer_ping_pong_forever below
        for the full scenario this caused. The only correct reset is a
        full round (every member having failed since the last one),
        confirmed separately by test_round_robin_resets_rather_than_
        getting_stuck_when_everyone_has_failed."""
        await registry.join(PAN_A, "a", rssi=-30)
        await registry.join(PAN_A, "b", rssi=-35)

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)
        assert registry.group(PAN_A).gateway_serial == "b"
        assert "a" in registry.group(PAN_A).recently_failed_gateways

        registry.record_gateway_success(PAN_A)
        assert "a" in registry.group(PAN_A).recently_failed_gateways

    @pytest.mark.asyncio
    async def test_two_best_rssi_members_no_longer_ping_pong_forever(self, registry):
        """The real, confirmed production incident this fixes: two
        pumps with far better RSSI than two lights on the same tank,
        each pump's own weak link being the OTHER pump specifically
        (not either light) -- so every promotion succeeds at least once
        (a real self-poll, or a successful relay to either light) before
        eventually failing again to relay to the other pump. Before the
        fix, that one intervening success was enough to immediately
        re-open the door to whichever pump had just failed, so the
        gateway role traded between the two pumps forever and neither
        light was ever promoted -- confirmed here by running well past
        the point where that would have to happen, and seeing a light
        finally get a real turn."""
        await registry.join(PAN_A, "pump_a", rssi=-40)
        await registry.join(PAN_A, "pump_b", rssi=-42)
        await registry.join(PAN_A, "light_1", rssi=-70)
        await registry.join(PAN_A, "light_2", rssi=-75)

        seen_as_gateway = set()
        for _ in range(8):  # comfortably more than one full round of 4
            for _ in range(GATEWAY_FAILURE_THRESHOLD):
                await _fail_gateway(registry, PAN_A)
            seen_as_gateway.add(registry.group(PAN_A).gateway_serial)
            # A real intervening success -- the exact condition that
            # triggered the pre-fix bug, since it's what used to clear
            # the exclusion prematurely.
            registry.record_gateway_success(PAN_A)

        assert "light_1" in seen_as_gateway or "light_2" in seen_as_gateway, (
            f"a light was never promoted -- stuck ping-ponging between: {seen_as_gateway}"
        )

    @pytest.mark.asyncio
    async def test_round_robin_resets_rather_than_getting_stuck_when_everyone_has_failed(self, registry):
        """If every member has failed since the last reset (no
        candidates left to exclude-and-pick-from), the whole tank
        keeps cycling rather than getting permanently stuck -- confirmed
        by running well past one full cycle and seeing every member
        promoted again, not just the first time around."""
        await registry.join(PAN_A, "a", rssi=-30)
        await registry.join(PAN_A, "b", rssi=-35)

        promotions = []
        for _ in range(6):  # 3 full ping-pong cycles between the only 2 members
            for _ in range(GATEWAY_FAILURE_THRESHOLD):
                await _fail_gateway(registry, PAN_A)
            promotions.append(registry.group(PAN_A).gateway_serial)

        # Never gatewayless, never stuck -- alternates cleanly between
        # the only 2 members that exist, same as the pre-fix behavior
        # would for exactly 2 members (this case was never broken --
        # confirms the fix doesn't regress the simple case).
        assert None not in promotions
        assert set(promotions) == {"a", "b"}

    @pytest.mark.asyncio
    async def test_success_resets_failure_counter(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "backup", rssi=-40)

        await _fail_gateway(registry, PAN_A)
        await _fail_gateway(registry, PAN_A)
        registry.record_gateway_success(PAN_A)

        # Counter reset -- should take another full threshold's worth of
        # failures to trigger promotion, not just one more.
        triggered = await _fail_gateway(registry, PAN_A)
        assert triggered is False
        assert registry.group(PAN_A).gateway_serial == "gw"

    @pytest.mark.asyncio
    async def test_no_promotion_possible_leaves_group_gatewayless(self, registry):
        await registry.join(PAN_A, "solo", rssi=-50)

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)

        group = registry.group(PAN_A)
        assert group.gateway_serial is None
        assert group.gateway_connection is None
        # The failing (now-former) member is still tracked as a group
        # member -- just not gateway anymore.
        assert "solo" in group.members

    @pytest.mark.asyncio
    async def test_failure_on_nonexistent_group_is_a_safe_noop(self, registry):
        triggered = await _fail_gateway(registry, 0x9999)
        assert triggered is False

    @pytest.mark.asyncio
    async def test_success_on_nonexistent_group_is_a_safe_noop(self, registry):
        registry.record_gateway_success(0x9999)  # must not raise


class TestRelayFailoverWithRestartsDisabled:
    """With RestartPolicy(enabled=False), RELAY_FAILURE_THRESHOLD failed
    relays to one target switch gateway."""

    @pytest.mark.asyncio
    async def test_below_threshold_does_not_promote(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "target", rssi=-40)
        await registry.join(PAN_A, "backup", rssi=-30)
        _disable_restarts(registry, PAN_A)

        for _ in range(RELAY_FAILURE_THRESHOLD - 1):
            triggered = await _fail_relay(registry, PAN_A, "target")
            assert triggered is None

        assert registry.group(PAN_A).gateway_serial == "gw"

    @pytest.mark.asyncio
    async def test_threshold_reached_promotes_even_though_gateway_itself_is_healthy(self, registry):
        """The actual point: the gateway's own direct reads succeeding
        the whole time (record_gateway_success() called between every
        relay failure, exactly like a real healthy gateway would) must
        NOT prevent promotion once relay-to-one-target failures alone
        cross their own, separate threshold."""
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "target", rssi=-40)
        await registry.join(PAN_A, "backup", rssi=-30)
        _disable_restarts(registry, PAN_A)

        for _ in range(RELAY_FAILURE_THRESHOLD):
            registry.record_gateway_success(PAN_A)  # gateway's own reads keep succeeding
            await _fail_relay(registry, PAN_A, "target")

        group = registry.group(PAN_A)
        assert group.gateway_serial != "gw"
        assert group.gateway_serial in ("target", "backup")

    @pytest.mark.asyncio
    async def test_relay_failures_do_not_affect_gateways_own_failure_counter(self, registry):
        """Confirms the two counters are genuinely independent, not
        just independently-named -- relay failures alone must never
        move consecutive_gateway_failures at all."""
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "target", rssi=-40)
        _disable_restarts(registry, PAN_A)

        for _ in range(RELAY_FAILURE_THRESHOLD + 5):
            await _fail_relay(registry, PAN_A, "target")

        assert registry.group(PAN_A).consecutive_gateway_failures == 0

    @pytest.mark.asyncio
    async def test_success_resets_the_targets_own_counter(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "target", rssi=-40)
        await registry.join(PAN_A, "backup", rssi=-30)
        _disable_restarts(registry, PAN_A)

        for _ in range(RELAY_FAILURE_THRESHOLD - 1):
            await _fail_relay(registry, PAN_A, "target")
        registry.record_relay_success(PAN_A, "target")
        assert registry.group(PAN_A).members["target"].consecutive_relay_failures == 0

        # Now needs the FULL threshold again -- confirms the count
        # actually reset, not just got close and stalled.
        for _ in range(RELAY_FAILURE_THRESHOLD - 1):
            triggered = await _fail_relay(registry, PAN_A, "target")
            assert triggered is None
        assert registry.group(PAN_A).gateway_serial == "gw"

    @pytest.mark.asyncio
    async def test_promotion_resets_every_members_relay_failure_count(self, registry):
        """Not just the target that triggered the promotion -- the
        failure was specific to the OLD gateway's own route, which may
        not still be relevant at all under the newly-promoted one."""
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "target", rssi=-40)
        await registry.join(PAN_A, "other", rssi=-35)
        await registry.join(PAN_A, "backup", rssi=-30)
        _disable_restarts(registry, PAN_A)

        # "other" has some accumulated (but not yet threshold-reached)
        # relay trouble of its own, separate from "target".
        for _ in range(RELAY_FAILURE_THRESHOLD - 1):
            await _fail_relay(registry, PAN_A, "other")
        for _ in range(RELAY_FAILURE_THRESHOLD):
            await _fail_relay(registry, PAN_A, "target")

        group = registry.group(PAN_A)
        assert group.gateway_serial != "gw"
        for member in group.members.values():
            assert member.consecutive_relay_failures == 0

    @pytest.mark.asyncio
    async def test_failure_on_nonexistent_group_is_a_safe_noop(self, registry):
        triggered = await _fail_relay(registry, 0x9999, "nobody")
        assert triggered is None

    @pytest.mark.asyncio
    async def test_failure_for_nonexistent_member_is_a_safe_noop(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        _disable_restarts(registry, PAN_A)
        triggered = await _fail_relay(registry, PAN_A, "nonexistent")
        assert triggered is None

    def test_success_on_nonexistent_group_is_a_safe_noop(self, registry):
        registry.record_relay_success(0x9999, "nobody")  # must not raise


T0 = datetime(2026, 9, 28, 6, 0, tzinfo=timezone.utc)


async def _fail_relay_times(registry, pan_id, target_serial, times, now):
    """Records `times` relay failures for `target_serial` at `now`, returning
    the last result."""
    result = None
    for _ in range(times):
        group = registry.group(pan_id)
        result = await registry.record_relay_failure(pan_id, target_serial, group.generation, now=now)
    return result


class TestAutomaticRestarts:
    @pytest.fixture
    async def tank(self, registry):
        for serial, rssi in (("gw", -80), ("pump1", -50), ("pump2", -50), ("light", -85)):
            await registry.join(PAN_A, serial, rssi=rssi)
        group = registry.group(PAN_A)
        group.gateway_serial = "gw"
        for member in group.members.values():
            member.restart_protected = False
        registry.update_mesh_peers(PAN_A, set(group.members), 0.0)
        return group

    @pytest.mark.asyncio
    async def test_step_1_restarts_only_the_failing_target(self, registry, tank):
        assert await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD - 1, T0) is None
        action = await _fail_relay_times(registry, PAN_A, "pump1", 1, T0)

        assert action == RestartAction(PAN_A, step=1, serials=("pump1",))
        assert tank.gateway_serial == "gw"
        assert tank.members["pump1"].consecutive_relay_failures == 0
        assert tank.members["pump1"].is_recovering(T0)
        assert not tank.members["pump2"].is_recovering(T0)

    @pytest.mark.asyncio
    async def test_failures_during_recovery_are_not_counted(self, registry, tank):
        await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        during = T0 + RESTART_RECOVERY_WINDOW - timedelta(seconds=1)

        assert await _fail_relay_times(registry, PAN_A, "pump1", 5, during) is None
        assert tank.members["pump1"].consecutive_relay_failures == 0

    @pytest.mark.asyncio
    async def test_another_target_gets_its_own_step_1(self, registry, tank):
        await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        action = await _fail_relay_times(registry, PAN_A, "pump2", RELAY_FAILURE_THRESHOLD, T0)

        assert action == RestartAction(PAN_A, step=1, serials=("pump2",))

    @pytest.mark.asyncio
    async def test_escalates_to_every_failing_member_then_the_tank(self, registry, tank):
        await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        after_recovery = T0 + RESTART_RECOVERY_WINDOW
        await _fail_relay_times(registry, PAN_A, "light", 1, after_recovery)

        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, after_recovery)
        assert action == RestartAction(PAN_A, step=2, serials=("light", "pump1"))

        later = after_recovery + RESTART_RECOVERY_WINDOW
        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, later)
        assert action == RestartAction(PAN_A, step=3)
        assert action.tank
        assert all(m.is_recovering(later) for m in tank.members.values())
        assert tank.restart_lockout_until == later + TANK_RESTART_LOCKOUT

    @pytest.mark.asyncio
    async def test_gateway_failures_are_ignored_while_the_gateway_recovers(self, registry, tank):
        tank.members["gw"].recovering_until = T0 + RESTART_RECOVERY_WINDOW
        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            assert await registry.record_gateway_failure(PAN_A, tank.generation, now=T0) is False
        assert tank.gateway_serial == "gw"
        assert tank.consecutive_gateway_failures == 0

    @pytest.mark.asyncio
    async def test_no_restart_during_the_lockout_then_step_1_again(self, registry, tank):
        tank.restarted_individually.add("pump1")
        tank.restart_step = 3
        tank.restart_lockout_until = T0 + TANK_RESTART_LOCKOUT

        assert await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0) is None
        assert tank.gateway_serial == "gw"

        after = T0 + TANK_RESTART_LOCKOUT
        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, after)
        assert action == RestartAction(PAN_A, step=1, serials=("pump1",))

    @pytest.mark.asyncio
    async def test_episode_ends_after_a_quiet_period(self, registry, tank):
        await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)

        registry.record_relay_success(PAN_A, "pump1", now=T0 + RESTART_ESCALATION_RESET_AFTER - timedelta(seconds=1))
        assert tank.restarted_individually == {"pump1"}

        quiet = T0 + RESTART_ESCALATION_RESET_AFTER
        registry.record_relay_success(PAN_A, "pump1", now=quiet)
        assert tank.restarted_individually == set()

        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, quiet)
        assert action.step == 1

    @pytest.mark.asyncio
    async def test_episode_does_not_end_while_a_member_is_failing(self, registry, tank):
        await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        await _fail_relay_times(registry, PAN_A, "pump2", 1, T0)

        registry.record_gateway_success(PAN_A, now=T0 + timedelta(hours=1))

        assert tank.restarted_individually == {"pump1"}

    @pytest.mark.asyncio
    async def test_a_protected_target_is_not_restarted(self, registry, tank, caplog):
        tank.members["pump1"].restart_protected = True

        assert await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0) is None
        assert "restarting nothing (left out as dosing or return pump, or of unknown type: pump1)" in caplog.text
        assert not tank.members["pump1"].is_recovering(T0)
        assert tank.gateway_serial == "gw"

    @pytest.mark.asyncio
    async def test_a_tank_with_a_protected_device_is_restarted_one_by_one(self, registry, tank):
        """No reboot_all(), which would reach the protected one; the gateway
        comes last."""
        tank.members["pump1"].restart_protected = True
        await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        await _fail_relay_times(registry, PAN_A, "light", 1, T0)
        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        assert action == RestartAction(PAN_A, step=2, serials=("light",))

        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        assert action == RestartAction(PAN_A, step=3, serials=("light", "pump2", "gw"))
        assert not action.tank
        assert tank.restart_lockout_until == T0 + TANK_RESTART_LOCKOUT

    @pytest.mark.parametrize(("model", "whole_tank"), [(Model.VersaVX1, False), (Model.RadionXR30wG6Pro, True)])
    @pytest.mark.asyncio
    async def test_reboot_all_spares_a_pump_that_is_not_in_home_assistant(self, registry, tank, model, whole_tank):
        registry.update_mesh_peers(PAN_A, {*tank.members, "other"}, 0.0, models={"other": int(model)})
        tank.restarted_individually.add("pump1")
        tank.restart_step = 2

        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        assert action.step == 3
        assert action.tank is whole_tank

    @pytest.mark.parametrize("restart_pumps", [False, True])
    @pytest.mark.asyncio
    async def test_no_reboot_all_before_the_peer_list_is_read(self, registry, tank, restart_pumps):
        """A pump that isn't in Home Assistant may be on the mesh."""
        tank.mesh_serials = None
        registry.update_restart_policy(PAN_A, restart_pumps=restart_pumps)
        tank.restarted_individually.add("pump1")
        tank.restart_step = 2

        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        assert action.step == 3
        assert action.tank is restart_pumps

    @pytest.mark.asyncio
    async def test_protected_devices_are_restarted_when_allowed(self, registry, tank):
        tank.members["pump1"].restart_protected = True
        registry.update_restart_policy(PAN_A, restart_pumps=True)

        action = await _fail_relay_times(registry, PAN_A, "pump1", RELAY_FAILURE_THRESHOLD, T0)
        assert action == RestartAction(PAN_A, step=1, serials=("pump1",))

    @pytest.mark.asyncio
    async def test_the_model_decides_until_a_device_is_polled(self, registry, tank):
        member = tank.members["pump1"]
        member.restart_protected = None
        assert tank.restart_protected("pump1")  # nothing known
        for model, protected in (
            (Model.VersaVX1, True), (Model.VectraS2, True), (Model.Nero5, False), (Model.RadionXR30wG6Pro, False),
            (9999, True),
        ):
            registry.update_mesh_peers(PAN_A, set(tank.members), 0.0, models={"pump1": int(model)})
            assert tank.restart_protected("pump1") is protected, model

        # A Vectra whose poll says closed loop.
        registry.update_mesh_peers(PAN_A, set(tank.members), 0.0, models={"pump1": int(Model.VectraS2)})
        registry.update_restart_protected(PAN_A, "pump1", False)
        assert not tank.restart_protected("pump1")
        registry.update_restart_protected(PAN_A, "pump1", None)
        assert not tank.restart_protected("pump1")

    @pytest.mark.asyncio
    async def test_the_policy_outlives_its_group(self, registry):
        """An entry reload removes the group and creates it again."""
        registry.update_restart_policy(PAN_A, enabled=False)
        await registry.join(PAN_A, "solo", rssi=-50)
        assert registry.group(PAN_A).restart_policy == RestartPolicy(enabled=False)
        await registry.leave(PAN_A, "solo")
        await registry.join(PAN_A, "solo", rssi=-50)
        registry.update_restart_policy(PAN_A, restart_pumps=True)
        assert registry.group(PAN_A).restart_policy == RestartPolicy(enabled=False, restart_pumps=True)


class TestLeave:
    @pytest.mark.asyncio
    async def test_non_gateway_member_leaving_does_not_affect_gateway(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "member", rssi=-40)

        await registry.leave(PAN_A, "member")

        group = registry.group(PAN_A)
        assert group.gateway_serial == "gw"
        assert "member" not in group.members

    @pytest.mark.asyncio
    async def test_gateway_leaving_promotes_another_member(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "backup", rssi=-40)

        await registry.leave(PAN_A, "gw")

        group = registry.group(PAN_A)
        assert group.gateway_serial == "backup"
        assert "gw" not in group.members

    @pytest.mark.asyncio
    async def test_last_member_leaving_removes_the_group_entirely(self, registry):
        await registry.join(PAN_A, "solo", rssi=-50)
        await registry.leave(PAN_A, "solo")
        assert registry.group(PAN_A) is None

    @pytest.mark.asyncio
    async def test_leaving_a_nonexistent_group_is_a_safe_noop(self, registry):
        await registry.leave(0x9999, "nobody")  # must not raise


class TestUpdateMeshAddress:
    @pytest.mark.asyncio
    async def test_updates_existing_member(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        address = bytes.fromhex("fd11223344556677000000fffe001234")
        registry.update_mesh_address(PAN_A, "gw", address)
        assert registry.group(PAN_A).members["gw"].mesh_address == address

    def test_nonexistent_group_is_a_safe_noop(self, registry):
        registry.update_mesh_address(0x9999, "nobody", b"\x00" * 16)  # must not raise

    @pytest.mark.asyncio
    async def test_nonexistent_member_is_a_safe_noop(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        registry.update_mesh_address(PAN_A, "nonexistent", b"\x00" * 16)  # must not raise
        assert "nonexistent" not in registry.group(PAN_A).members

    @pytest.mark.asyncio
    async def test_new_member_starts_with_no_cached_address(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        assert registry.group(PAN_A).members["gw"].mesh_address is None


class TestRadioTypePreference:
    @pytest.mark.asyncio
    async def test_k32w_member_is_skipped_when_another_member_exists(self, registry):
        await registry.join(PAN_A, "light", rssi=-80)
        await registry.join(PAN_A, "pump", rssi=-40)
        registry.update_radio_type(PAN_A, "light", "KW41")
        registry.update_radio_type(PAN_A, "pump", K32W_RADIO_LABEL)
        group = registry.group(PAN_A)
        group.gateway_serial = "light"

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)

        # The only other member is K32W, so it is picked.
        assert group.gateway_serial == "pump"

    @pytest.mark.asyncio
    async def test_non_k32w_member_is_preferred_over_better_rssi(self, registry):
        await registry.join(PAN_A, "gw", rssi=-60)
        await registry.join(PAN_A, "pump", rssi=-40)
        await registry.join(PAN_A, "light", rssi=-85)
        registry.update_radio_type(PAN_A, "pump", K32W_RADIO_LABEL)
        registry.update_radio_type(PAN_A, "light", "KW41")
        group = registry.group(PAN_A)
        group.gateway_serial = "gw"

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)

        assert group.gateway_serial == "light"

    @pytest.mark.asyncio
    async def test_unknown_radio_type_is_not_treated_as_k32w(self, registry):
        await registry.join(PAN_A, "gw", rssi=-60)
        await registry.join(PAN_A, "unknown", rssi=-40)
        await registry.join(PAN_A, "light", rssi=-85)
        registry.update_radio_type(PAN_A, "light", "KW41")
        group = registry.group(PAN_A)
        group.gateway_serial = "gw"

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)

        assert group.gateway_serial == "unknown"

    @pytest.mark.asyncio
    async def test_none_keeps_the_stored_radio_type(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        registry.update_radio_type(PAN_A, "gw", "KW41")
        registry.update_radio_type(PAN_A, "gw", None)
        assert registry.group(PAN_A).members["gw"].radio_type == "KW41"

    def test_unknown_group_or_member_is_a_noop(self, registry):
        registry.update_radio_type(0x9999, "nobody", "KW41")  # must not raise


class TestGenerationFencing:
    """The actual fix for a real, confirmed production incident: two
    devices in one tank, gateway election alternating indefinitely, one
    log line reading "gateway X failed to relay to X". Root cause: a
    fetch that started before a promotion can still be sitting in its
    own timeout well after that promotion already happened (a torn-down
    connection doesn't make an in-flight read fail instantly) -- when
    it finally fails, is_gateway (captured back at fetch-start) is
    stale, so the failure gets misattributed against whatever the
    CURRENT gateway happens to be by then, which can itself trigger
    ANOTHER promotion on top of one that already superseded it. These
    tests confirm a failure carrying an outdated generation number is
    recognized and dropped, not misattributed."""

    @pytest.mark.asyncio
    async def test_assign_gateway_bumps_generation(self, registry):
        await registry.join(PAN_A, "a", rssi=-50)
        gen_after_join = registry.group(PAN_A).generation

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)

        # "a" was solo -- no promotion possible, but _assign_gateway()
        # still ran (to clear the gateway), so generation still bumps.
        assert registry.group(PAN_A).generation > gen_after_join

    @pytest.mark.asyncio
    async def test_stale_gateway_failure_is_dropped_not_recorded(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "backup", rssi=-40)
        stale_generation = registry.group(PAN_A).generation - 1  # deliberately outdated

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            triggered = await registry.record_gateway_failure(PAN_A, stale_generation)
            assert triggered is False

        # Even GATEWAY_FAILURE_THRESHOLD calls with a stale generation
        # must never promote -- the counter itself should never move.
        group = registry.group(PAN_A)
        assert group.gateway_serial == "gw"
        assert group.consecutive_gateway_failures == 0

    @pytest.mark.asyncio
    async def test_stale_relay_failure_is_dropped_not_recorded(self, registry):
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "target", rssi=-40)
        stale_generation = registry.group(PAN_A).generation - 1

        for _ in range(RELAY_FAILURE_THRESHOLD):
            triggered = await registry.record_relay_failure(PAN_A, "target", stale_generation)
            assert triggered is None

        group = registry.group(PAN_A)
        assert group.gateway_serial == "gw"  # never promoted away
        assert group.members["target"].consecutive_relay_failures == 0

    @pytest.mark.asyncio
    async def test_reproduces_the_real_incident_self_relay_scenario(self, registry):
        """The exact production sequence: a relay attempt starts under
        the CURRENT generation, a concurrent promotion happens (bumping
        the generation) before that attempt's own failure is recorded,
        and the failure -- captured with the OLD generation, exactly as
        coordinator.py's own _fetch() would -- must be dropped rather
        than counted against whichever gateway is current by the time
        it's finally recorded."""
        await registry.join(PAN_A, "AAAA", rssi=-50)
        await registry.join(PAN_A, "BBBB", rssi=-40)
        assert registry.group(PAN_A).gateway_serial == "AAAA"

        # AAAA's own coordinator "starts a relay attempt to BBBB"
        # (there is no actual connection here -- this test is purely
        # about the registry's own bookkeeping) and captures the
        # CURRENT generation, exactly as _fetch() does.
        captured_generation = registry.group(PAN_A).generation

        # While that relay attempt is still "in flight", AAAA's OWN
        # gateway health fails independently and promotes BBBB.
        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)
        assert registry.group(PAN_A).gateway_serial == "BBBB"

        # The original relay attempt (to BBBB, captured back when AAAA
        # was still gateway) NOW fails, and reports it using the
        # generation it captured back at its own start -- stale by now.
        for _ in range(RELAY_FAILURE_THRESHOLD):
            triggered = await registry.record_relay_failure(PAN_A, "BBBB", captured_generation)
            assert triggered is None

        # The actual point: BBBB must still be gateway -- the stale
        # relay failure must NOT have promoted anyone else (which, in
        # the real incident, could cascade into an oscillating loop).
        assert registry.group(PAN_A).gateway_serial == "BBBB"

    @pytest.mark.asyncio
    async def test_current_generation_failure_still_promotes_normally(self, registry):
        """Confirms the fencing check doesn't just always return False
        -- a failure carrying the group's ACTUAL current generation
        still counts and can still promote, same as before this fix."""
        await registry.join(PAN_A, "gw", rssi=-50)
        await registry.join(PAN_A, "backup", rssi=-40)

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            triggered = await _fail_gateway(registry, PAN_A)

        assert triggered is True
        assert registry.group(PAN_A).gateway_serial == "backup"


class TestCrossGroupIsolation:
    @pytest.mark.asyncio
    async def test_two_groups_are_fully_independent(self, registry):
        await registry.join(PAN_A, "a1", rssi=-50)
        await registry.join(PAN_A, "a2", rssi=-40)
        await registry.join(PAN_B, "b1", rssi=-50)

        for _ in range(GATEWAY_FAILURE_THRESHOLD):
            await _fail_gateway(registry, PAN_A)

        group_a = registry.group(PAN_A)
        group_b = registry.group(PAN_B)
        # PAN_A's failover must not touch PAN_B at all.
        assert group_a.gateway_serial == "a2"
        assert group_b.gateway_serial == "b1"
        assert group_b.consecutive_gateway_failures == 0

    @pytest.mark.asyncio
    async def test_same_serial_string_in_two_different_groups_does_not_collide(self, registry):
        # Contrived, but confirms membership keys are scoped per-group,
        # not globally -- a real-world equivalent would be impossible
        # (serials are globally unique), but this is a cheap way to
        # confirm the two members dicts are genuinely separate objects.
        await registry.join(PAN_A, "shared-name", rssi=-50)
        await registry.join(PAN_B, "shared-name", rssi=-90)

        assert registry.group(PAN_A).members["shared-name"].rssi == -50
        assert registry.group(PAN_B).members["shared-name"].rssi == -90


class TestPreferAsGateway:
    """prefer_as_gateway=True -- the hint used by the tank config flow,
    which already proved a specific device is reachable (it just
    connected to it to run discover_tank()) and shouldn't have to wait
    out the normal settle-window election to find that out again."""

    @pytest.mark.asyncio
    async def test_immediately_assigns_gateway_no_settle_wait(self, registry):
        # No sleep/settle window involved at all -- if this actually
        # waited out election_settle_seconds, a badly-broken version of
        # this feature would still eventually return the right answer,
        # so the real point of this test is checking it does NOT go
        # through _elect_initial_gateway()'s asyncio.sleep() at all.
        group = await registry.join(PAN_A, "preferred", rssi=-80, prefer_as_gateway=True)
        assert group.gateway_serial == "preferred"
        assert group.gateway_connection is not None

    @pytest.mark.asyncio
    async def test_preferred_wins_even_with_worse_rssi_than_a_concurrent_joiner(self, registry):
        """The whole point: skips RSSI comparison entirely for a
        brand-new group, rather than possibly losing an election to a
        stronger-signal-but-never-actually-connected-to member."""
        results = await asyncio.gather(
            registry.join(PAN_A, "preferred", rssi=-90, prefer_as_gateway=True),
            registry.join(PAN_A, "untested-but-strong-signal", rssi=-30),
        )
        for group in results:
            assert group.gateway_serial == "preferred"

    @pytest.mark.asyncio
    async def test_does_not_displace_an_already_established_gateway(self, registry):
        """An existing, working gateway is never displaced just because
        a later joiner asks to be preferred -- matches the same
        reasoning GATEWAY_FAILURE_THRESHOLD's own docstring gives for
        why signal strength alone doesn't churn an established
        gateway."""
        await registry.join(PAN_A, "original-gateway", rssi=-70)
        group = await registry.join(PAN_A, "late-preferred", rssi=-10, prefer_as_gateway=True)
        assert group.gateway_serial == "original-gateway"
        assert "late-preferred" in group.members  # still joined as a regular member

    @pytest.mark.asyncio
    async def test_prefer_as_gateway_false_by_default_matches_prior_behavior(self, registry):
        """Confirms the parameter is opt-in, not a default-on behavior
        change for every existing join() call site."""
        group = await registry.join(PAN_A, "solo", rssi=-70)
        assert group.gateway_serial == "solo"  # still elected normally, no regression


class TestLocalTimeInLogs:
    @pytest.fixture
    def lisbon(self):
        from zoneinfo import ZoneInfo
        from homeassistant.util import dt as dt_util
        previous = dt_util.get_default_time_zone()
        dt_util.set_default_time_zone(ZoneInfo("Europe/Lisbon"))
        yield
        dt_util.set_default_time_zone(previous)

    def test_format_local_until_uses_local_time_and_minutes_left(self, lisbon):
        from custom_components.mobius.gateway_registry import format_local_until
        until = datetime(2026, 10, 6, 8, 36, 47, tzinfo=timezone.utc)  # 09:36:47 in Lisbon (UTC+1)
        now = datetime(2026, 10, 6, 7, 44, 17, tzinfo=timezone.utc)

        assert format_local_until(until, now) == "09:36:47 (53 min left)"
        assert format_local_until(until, until) == "09:36:47 (0 min left)"

    @pytest.mark.asyncio
    async def test_lockout_message_shows_local_time(self, registry, lisbon, caplog):
        import logging
        caplog.set_level(logging.DEBUG, logger="custom_components.mobius.gateway_registry")
        await registry.join(PAN_A, "gw", rssi=-60)
        await registry.join(PAN_A, "pump", rssi=-50)
        group = registry.group(PAN_A)
        group.gateway_serial = "gw"
        group.restarted_individually.add("pump")
        group.restart_step = 3
        group.restart_lockout_until = T0 + TANK_RESTART_LOCKOUT

        await _fail_relay_times(registry, PAN_A, "pump", RELAY_FAILURE_THRESHOLD, T0)

        # T0 is 06:00 UTC: the lockout ends at 07:00 UTC, 08:00 in Lisbon.
        assert "no automatic restart until 08:00:00 (60 min left)" in caplog.text


async def test_async_shutdown_closes_and_retires_gateway_connections(registry):
    """On Home Assistant stop every gateway connection is closed and
    retired, so the Bluetooth link isn't left open (or reopened) while
    Home Assistant shuts down."""
    group_a = registry._group_for(PAN_A)
    group_b = registry._group_for(PAN_B)
    registry._assign_gateway(group_a, "A1")
    registry._assign_gateway(group_b, "B1")
    disconnected = []

    for serial, group in (("A1", group_a), ("B1", group_b)):
        async def _disconnect(serial=serial):
            disconnected.append(serial)
        group.gateway_connection.disconnect = _disconnect

    await registry.async_shutdown()

    assert sorted(disconnected) == ["A1", "B1"]
    assert group_a.gateway_connection.retired and group_b.gateway_connection.retired


async def test_async_shutdown_survives_a_failing_disconnect(registry):
    group_a = registry._group_for(PAN_A)
    group_b = registry._group_for(PAN_B)
    registry._assign_gateway(group_a, "A1")
    registry._assign_gateway(group_b, "B1")
    closed = []

    async def _boom():
        raise RuntimeError("adapter gone")

    async def _ok():
        closed.append("B1")

    group_a.gateway_connection.disconnect = _boom
    group_b.gateway_connection.disconnect = _ok

    await registry.async_shutdown()

    assert closed == ["B1"]
    assert group_a.gateway_connection.retired


async def test_async_shutdown_closes_direct_connections(registry):
    """Bluetooth-only devices' connections are closed and retired too."""
    connection = MobiusConnectionManager(registry.hass, "D1", registry.semaphore)
    device = MagicMock(is_connected=True, disconnect=AsyncMock())
    connection._device = device

    await registry.async_shutdown([connection])

    device.disconnect.assert_awaited_once()
    assert connection.retired


async def test_no_connection_is_opened_after_shutdown(registry):
    await registry.async_shutdown()
    group = registry._group_for(PAN_A)
    registry._assign_gateway(group, "A1")

    assert group.gateway_connection.retired


async def test_shutdown_waits_for_a_connect_in_progress_and_closes_it(registry, monkeypatch):
    connecting, finish = asyncio.Event(), asyncio.Event()
    device = MagicMock(is_connected=True, disconnect=AsyncMock())

    async def _connect(ble_device, serial):
        connecting.set()
        await finish.wait()
        return device

    monkeypatch.setattr(coordinator_module, "_connect", _connect)
    monkeypatch.setattr(coordinator_module, "_resolve_connectable_ble_device", AsyncMock(return_value=object()))
    group = registry._group_for(PAN_A)
    registry._assign_gateway(group, "A1")
    connect = asyncio.create_task(group.gateway_connection.ensure_connected())
    await connecting.wait()

    shutdown = asyncio.create_task(registry.async_shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()
    finish.set()
    await shutdown

    device.disconnect.assert_awaited_once()
    assert not group.gateway_connection.is_connected
    with pytest.raises(GatewayReplaced):
        await connect


async def test_shutdown_survives_a_cancelled_close(registry):
    """A pending close that was cancelled doesn't stop the other
    connections from being closed."""
    cancelled = MobiusConnectionManager(registry.hass, "D1", registry.semaphore)
    cancelled._closing = asyncio.get_running_loop().create_future()
    cancelled._closing.cancel()
    other = MobiusConnectionManager(registry.hass, "D2", registry.semaphore)
    device = MagicMock(is_connected=True, disconnect=AsyncMock())
    other._device = device

    await registry.async_shutdown([cancelled, other])

    device.disconnect.assert_awaited_once()


async def test_home_assistant_stop_shuts_the_registry_down(hass):
    _semaphore, registry = _shared_state(hass)
    group = registry._group_for(PAN_A)
    registry._assign_gateway(group, "A1")

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    assert group.gateway_connection.retired
