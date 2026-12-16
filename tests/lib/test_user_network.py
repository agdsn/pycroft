#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import pytest
from netaddr import IPAddress, IPNetwork
from sqlalchemy import delete

from pycroft.lib.host import host_create, host_edit
from pycroft.lib.user_network import (
    CentralNatRoomException,
    RoomHasUserNetworkException,
    RoomWithoutCentralNatException,
    UserNetworkInvalidException,
    IPPoolExhaustedException,
    IPPoolInUseException,
    IPPoolOverlapException,
    best_fit_slice,
    create_user_network,
    edit_user_network,
    create_ip_pool,
    delete_ip_pool,
    edit_ip_pool,
    ensure_user_network,
    get_ip_pools_with_usage,
    release_user_network,
    release_user_networks,
)
from pycroft.model.user import User
from pycroft.model.user_network import UserNetwork, IPPool, IPPoolType
from tests import factories


def pool(prefix: str, slice_length: int, type="private_ipv4", lower=0, upper=0) -> IPPool:
    return IPPool(
        type=type,
        prefix=IPNetwork(prefix),
        slice_length=slice_length,
        lower_offset=lower,
        upper_offset=upper,
    )


def nat_user() -> User:
    return factories.UserFactory(room__central_nat=True)


def nets(*prefixes: str) -> list[IPNetwork]:
    return [IPNetwork(p) for p in prefixes]


class TestBestFitSlice:
    def test_empty_pool(self):
        assert best_fit_slice([pool("10.0.0.0/21", 24)], []) == IPNetwork("10.0.0.0/24")

    def test_no_pools(self):
        assert best_fit_slice([], []) is None

    def test_full_pool(self):
        assert best_fit_slice([pool("10.0.0.0/23", 24)], nets("10.0.0.0/24", "10.0.1.0/24")) is None

    def test_offsets(self):
        p = pool("141.30.30.0/29", 32, type="public_ipv4", lower=1, upper=2)
        used: list[IPNetwork] = []
        while (slice_ := best_fit_slice([p], used)) is not None:
            used.append(slice_)
        assert used == nets(*(f"141.30.30.{n}/32" for n in range(1, 6)))

    def test_offsets_ipv6(self):
        p = pool("2a02:2121:2131::/56", 64, type="public_ipv6", lower=3)
        assert best_fit_slice([p], []) == IPNetwork("2a02:2121:2131:3::/64")

    def test_offsets_do_not_break_up_unused_pool(self):
        small = pool("141.30.31.0/29", 32, type="public_ipv4", lower=1, upper=1)
        unused = pool("141.30.30.0/24", 32, type="public_ipv4", lower=1, upper=1)
        assert best_fit_slice([unused, small], nets("141.30.31.1/32")) == IPNetwork(
            "141.30.31.2/32"
        )

    def test_without_offsets(self):
        p = pool("141.30.30.0/31", 32, type="public_ipv4")
        assert best_fit_slice([p], []) == IPNetwork("141.30.30.0/32")
        assert best_fit_slice([p], nets("141.30.30.0/32")) == IPNetwork("141.30.30.1/32")

    def test_fills_hole_first(self):
        used = nets("10.0.0.0/24", "10.0.2.0/24")
        assert best_fit_slice([pool("10.0.0.0/21", 24)], used) == IPNetwork("10.0.1.0/24")

    def test_keeps_large_block_free(self):
        # free: 10.0.0.0/23 (slices 0, 1) and 10.0.7.0/24 (slice 7)
        # first fit would break up the free /23, best fit takes slice 7
        used = nets(*(f"10.0.{i}.0/24" for i in range(2, 7)))
        assert best_fit_slice([pool("10.0.0.0/21", 24)], used) == IPNetwork("10.0.7.0/24")

    def test_prefers_smaller_block_across_pools(self):
        empty = pool("10.1.0.0/23", 24)
        half_full = pool("10.0.0.0/23", 24)
        # `empty` has a free /23, `half_full` only a free /24
        assert best_fit_slice([empty, half_full], nets("10.0.0.0/24")) == IPNetwork("10.0.1.0/24")

    def test_prefers_fuller_pool_on_tie(self):
        a = pool("10.0.0.0/22", 24)  # 2 isolated slices free
        b = pool("10.1.0.0/22", 24)  # 1 slice free
        used = nets("10.0.0.0/24", "10.0.2.0/24", "10.1.0.0/24", "10.1.1.0/24", "10.1.2.0/24")
        assert best_fit_slice([a, b], used) == IPNetwork("10.1.3.0/24")

    def test_skips_partially_used_slice(self):
        # 10.0.0.128/25 is the smallest free block, but too small for a slice
        assert best_fit_slice([pool("10.0.0.0/23", 24)], nets("10.0.0.0/25")) == IPNetwork(
            "10.0.1.0/24"
        )

    def test_ipv6(self):
        p = pool("2a02:2121:2131::/56", 64, type="public_ipv6")
        assert best_fit_slice([p], nets("2a02:2121:2131::/64")) == IPNetwork(
            "2a02:2121:2131:1::/64"
        )


@pytest.fixture(scope="module")
def pools(module_session) -> list[IPPool]:
    pools = [
        pool("141.30.30.0/30", 32, type="public_ipv4", lower=1, upper=1),
        pool("2a02:2121:2131::/63", 64, type="public_ipv6"),
        pool("100.64.0.0/23", 24),
    ]
    module_session.add_all(pools)
    module_session.flush()
    return pools


@pytest.mark.usefixtures("pools")
class TestUserNetwork:
    def test_ensure_allocates(self, session, processor):
        user = nat_user()
        network = ensure_user_network(session, user, processor)
        assert user.networks == [network]
        assert network.public_ipv4 == IPAddress("141.30.30.1")
        assert network.public_ipv6_prefix == IPNetwork("2a02:2121:2131::/64")
        assert network.private_ipv4_prefix == IPNetwork("100.64.0.0/24")
        assert any("Allocated user network" in e.message for e in user.log_entries)

    def test_ensure_is_idempotent(self, session, processor):
        user = nat_user()
        network = ensure_user_network(session, user, processor)
        assert ensure_user_network(session, user, processor) is network
        assert user.networks == [network]

    def test_exhausted(self, session, processor):
        for _ in range(2):
            ensure_user_network(session, nat_user(), processor)
        with pytest.raises(IPPoolExhaustedException):
            ensure_user_network(session, nat_user(), processor)

    def test_only_one_type_exhausted(self, session, processor):
        """Nothing is created if a single part of the network cannot be allocated."""
        session.execute(delete(IPPool).where(IPPool.type == IPPoolType.PUBLIC_IPV6))
        user = factories.UserFactory()
        with pytest.raises(IPPoolExhaustedException) as e:
            create_user_network(session, user, processor)
        assert e.value.pool_type == IPPoolType.PUBLIC_IPV6
        session.refresh(user)
        assert user.networks == []

    def test_release_frees_slices(self, session, processor):
        user = nat_user()
        first = ensure_user_network(session, user, processor)
        addresses = (first.public_ipv4, first.public_ipv6_prefix, first.private_ipv4_prefix)
        release_user_network(session, first, processor)
        assert user.networks == []
        assert any("Released user network" in e.message for e in user.log_entries)

        other = ensure_user_network(session, nat_user(), processor)
        assert (other.public_ipv4, other.public_ipv6_prefix, other.private_ipv4_prefix) == addresses

    def test_release_single(self, session, processor):
        user = factories.UserFactory()
        first = create_user_network(session, user, processor)
        second = create_user_network(session, user, processor)
        release_user_network(session, first, processor)
        assert user.networks == [second]

    @pytest.mark.parametrize("foreign", [False, True])
    def test_release_all(self, session, processor, foreign):
        user = nat_user()
        other_room = factories.RoomFactory(central_nat=True)
        create_user_network(session, user, processor, room=user.room)
        elsewhere = create_user_network(session, user, processor, room=other_room)
        release_user_networks(session, user, processor, room=user.room, foreign=foreign)
        assert user.networks == ([] if foreign else [elsewhere])

    def test_release_all_includes_reserves(self, session, processor):
        user = factories.UserFactory()
        create_user_network(session, user, processor)
        release_user_networks(session, user, processor, room=None)
        assert user.networks == []
        assert sum("Released user network" in e.message for e in user.log_entries) == 1

    def test_release_all_without_networks(self, session, processor):
        release_user_networks(session, factories.UserFactory(), processor, room=None)


@pytest.mark.usefixtures("pools")
class TestUserNetworkRoom:
    def test_ensure_attaches_to_room(self, session, processor):
        user = nat_user()
        network = ensure_user_network(session, user, processor)
        assert network.room == user.room

    def test_ensure_uses_reserve(self, session, processor):
        user = nat_user()
        reserve = create_user_network(session, user, processor)
        assert reserve.room is None
        assert ensure_user_network(session, user, processor) is reserve
        assert reserve.room == user.room

    def test_ensure_keeps_network_in_other_room(self, session, processor):
        user = nat_user()
        other_room = factories.RoomFactory(central_nat=True)
        elsewhere = create_user_network(session, user, processor, room=other_room)
        network = ensure_user_network(session, user, processor)
        assert network is not elsewhere
        assert (network.room, elsewhere.room) == (user.room, other_room)

    def test_ensure_keeps_network_neither_in_old_nor_new_room(self, session, processor):
        """Only the network of the old room moves along."""
        user = nat_user()
        old_room = factories.RoomFactory(central_nat=True)
        other_room = factories.RoomFactory(central_nat=True)
        elsewhere = create_user_network(session, user, processor, room=other_room)
        network = ensure_user_network(session, user, processor, old_room=old_room)
        assert network is not elsewhere
        assert (network.room, elsewhere.room) == (user.room, other_room)

    def test_ensure_replaces_network_of_someone_else(self, session, processor):
        user, owner = nat_user(), factories.UserFactory()
        create_user_network(session, owner, processor, room=user.room)
        network = ensure_user_network(session, user, processor)
        assert network.room == user.room
        assert owner.networks == []
        assert any("moved into its room" in e.message for e in owner.log_entries)

    def test_create_in_occupied_room(self, session, processor):
        user = nat_user()
        create_user_network(session, user, processor, room=user.room)
        with pytest.raises(RoomHasUserNetworkException):
            create_user_network(session, factories.UserFactory(), processor, room=user.room)

    def test_edit_room(self, session, processor):
        user = nat_user()
        other_room = factories.RoomFactory(central_nat=True)
        network = create_user_network(session, user, processor)
        edit_user_network(session, network, user.room, processor)
        assert network.room == user.room
        edit_user_network(session, network, other_room, processor)
        assert network.room == other_room
        messages = [e.message for e in user.log_entries]
        assert any("Assigned user network" in m for m in messages)
        assert any("Moved user network" in m for m in messages)

    def test_edit_same_room(self, session, processor):
        user = nat_user()
        network = create_user_network(session, user, processor, room=user.room)
        edit_user_network(session, network, user.room, processor)
        assert network.room == user.room
        assert not any("Moved user network" in e.message for e in user.log_entries)

    def test_edit_to_unavailable_room(self, session, processor):
        user = nat_user()
        other = ensure_user_network(session, user, processor)
        network = create_user_network(session, factories.UserFactory(), processor)
        with pytest.raises(RoomHasUserNetworkException):
            edit_user_network(session, network, user.room, processor)
        with pytest.raises(RoomWithoutCentralNatException):
            edit_user_network(session, network, factories.RoomFactory(), processor)
        assert (network.room, other.room) == (None, user.room)

    def test_create_in_legacy_room(self, session, processor):
        room = factories.RoomFactory(patched_with_subnet=True)
        with pytest.raises(RoomWithoutCentralNatException):
            create_user_network(session, factories.UserFactory(), processor, room=room)


class TestCentralNatRoom:
    def test_no_host_in_nat_room(self, session, processor):
        room = factories.RoomFactory(central_nat=True)
        with pytest.raises(CentralNatRoomException):
            host_create(factories.UserFactory(), room, "host", processor)

    def test_no_host_moved_to_nat_room(self, session, processor):
        host = factories.HostFactory()
        old_room = host.room
        room = factories.RoomFactory(central_nat=True)
        session.flush()
        with pytest.raises(CentralNatRoomException):
            host_edit(host, host.owner, room, host.name, processor)
        assert host.room == old_room

    def test_switch_moved_to_nat_room(self, session, processor):
        host = factories.SwitchFactory().host
        room = factories.RoomFactory(central_nat=True)
        session.flush()
        host_edit(host, host.owner, room, host.name, processor)
        assert host.room == room


class TestIPPoolManagement:
    def test_create_and_usage(self, session):
        pool = create_ip_pool(session, "private_ipv4", IPNetwork("10.0.0.0/22"), 24, None)
        session.add(
            UserNetwork(
                user=factories.UserFactory(),
                public_ipv4=IPAddress("141.30.30.1"),
                public_ipv6_prefix=IPNetwork("2a02::/64"),
                private_ipv4_prefix=IPNetwork("10.0.1.0/24"),
            )
        )
        session.flush()
        usage = dict(get_ip_pools_with_usage(session))[pool]
        assert (usage.used, usage.total, usage.free) == (1, 4, 3)

    def test_usage_counts_only_own_slices(self, session):
        used = create_ip_pool(session, "private_ipv4", IPNetwork("10.0.0.0/22"), 24, None)
        unused = create_ip_pool(session, "private_ipv4", IPNetwork("10.1.0.0/22"), 24, None)
        session.add(
            UserNetwork(
                user=factories.UserFactory(),
                public_ipv4=IPAddress("141.30.30.1"),
                public_ipv6_prefix=IPNetwork("2a02::/64"),
                private_ipv4_prefix=IPNetwork("10.0.1.0/24"),
            )
        )
        session.flush()
        usage = dict(get_ip_pools_with_usage(session))
        assert (usage[used].used, usage[unused].used) == (1, 0)
        delete_ip_pool(session, unused)  # not considered in use

    @pytest.mark.parametrize("n, usage", [(1, (1, 2, 1)), (0, (1, 3, 2))])
    def test_usage_with_offsets(self, session, processor, n, usage):
        """A reserved slice in use counts as used, but does not reduce the free ones."""
        pool = create_ip_pool(
            session,
            "private_ipv4",
            IPNetwork("10.0.0.0/22"),
            24,
            None,
            lower_offset=1,
            upper_offset=1,
        )
        session.add(
            UserNetwork(
                user=factories.UserFactory(),
                public_ipv4=IPAddress("141.30.30.1"),
                public_ipv6_prefix=IPNetwork("2a02::/64"),
                private_ipv4_prefix=IPNetwork(f"10.0.{n}.0/24"),
            )
        )
        session.flush()
        u = dict(get_ip_pools_with_usage(session))[pool]
        assert (u.used, u.total, u.free) == usage

    def test_create_overlapping(self, session):
        create_ip_pool(session, "private_ipv4", IPNetwork("10.0.0.0/22"), 24, None)
        with pytest.raises(IPPoolOverlapException):
            create_ip_pool(session, "private_ipv4", IPNetwork("10.0.0.0/16"), 24, None)

    @pytest.mark.parametrize("prefix", ["192.0.2.0/24", "192.0.2.0/25", "192.0.2.0/26"])
    def test_overlapping_subnet(self, session, prefix):
        """Hosts might already use addresses of the subnet."""
        subnet = factories.SubnetFactory(address=IPNetwork("192.0.2.0/25"))
        session.flush()
        with pytest.raises(IPPoolOverlapException) as e:
            create_ip_pool(session, "public_ipv4", IPNetwork(prefix), 32, None)
        assert e.value.other == subnet

        pool = create_ip_pool(session, "public_ipv4", IPNetwork("192.0.2.128/25"), 32, None)
        with pytest.raises(IPPoolOverlapException):
            edit_ip_pool(session, pool, IPNetwork(prefix), 32, None, lower_offset=0, upper_offset=0)
        assert pool.prefix == IPNetwork("192.0.2.128/25")

    @pytest.mark.parametrize("prefix", ["10.0.0.0/16", "10.0.1.0/24", "10.0.0.0/22"])
    def test_edit_overlapping(self, session, prefix):
        create_ip_pool(session, "private_ipv4", IPNetwork("10.0.0.0/22"), 24, None)
        pool = create_ip_pool(session, "private_ipv4", IPNetwork("10.1.0.0/22"), 24, None)
        with pytest.raises(IPPoolOverlapException):
            edit_ip_pool(
                session, pool, IPNetwork(prefix), 24, "new", lower_offset=0, upper_offset=0
            )
        session.refresh(pool)
        assert (pool.prefix, pool.description) == (IPNetwork("10.1.0.0/22"), None)

    def test_edit_and_delete_unused(self, session):
        pool = create_ip_pool(session, "private_ipv4", IPNetwork("10.0.0.0/22"), 24, None)
        edit_ip_pool(
            session, pool, IPNetwork("10.0.0.0/21"), 25, "desc", lower_offset=1, upper_offset=2
        )
        assert (pool.lower_offset, pool.upper_offset) == (1, 2)
        assert (pool.prefix, pool.slice_length, pool.description) == (
            IPNetwork("10.0.0.0/21"),
            25,
            "desc",
        )
        delete_ip_pool(session, pool)
        assert session.get(IPPool, pool.id) is None

    def test_enlarge_and_reserve_more(self, session):
        """The new offsets do not fit the old prefix."""
        pool = create_ip_pool(session, "public_ipv4", IPNetwork("192.0.2.0/30"), 32, None)
        edit_ip_pool(
            session, pool, IPNetwork("192.0.2.0/24"), 32, None, lower_offset=1, upper_offset=10
        )
        session.refresh(pool)
        assert pool.prefix == IPNetwork("192.0.2.0/24")
        assert (pool.lower_offset, pool.upper_offset) == (1, 10)

    def test_used_pool(self, session, processor):
        # a single slice, so that best fit allocates from it (other pools may exist)
        pool = create_ip_pool(session, "private_ipv4", IPNetwork("10.0.0.0/24"), 24, None)
        create_ip_pool(session, "public_ipv4", IPNetwork("192.0.2.0/30"), 32, None)
        create_ip_pool(session, "public_ipv6", IPNetwork("2001:db8::/62"), 64, None)
        network = ensure_user_network(session, nat_user(), processor)
        assert network.private_ipv4_prefix == IPNetwork("10.0.0.0/24")

        edit_ip_pool(
            session,
            pool,
            pool.prefix,
            pool.slice_length,
            "only description",
            lower_offset=0,
            upper_offset=0,
        )
        assert pool.description == "only description"
        for prefix, slice_length in (("10.0.0.0/21", 24), ("10.0.0.0/24", 25)):
            with pytest.raises(IPPoolInUseException):
                edit_ip_pool(
                    session,
                    pool,
                    IPNetwork(prefix),
                    slice_length,
                    None,
                    lower_offset=0,
                    upper_offset=0,
                )
        with pytest.raises(IPPoolInUseException):
            delete_ip_pool(session, pool)


@pytest.mark.usefixtures("pools")
class TestCreateUserNetwork:
    def test_manual(self, session, processor):
        user = factories.UserFactory()
        network = create_user_network(
            session,
            user,
            processor,
            public_ipv4=IPAddress("141.30.30.1"),
            private_ipv4_prefix=IPNetwork("100.64.1.0/24"),
        )
        assert network.public_ipv4 == IPAddress("141.30.30.1")
        # not given → automatic
        assert network.public_ipv6_prefix == IPNetwork("2a02:2121:2131::/64")
        assert network.private_ipv4_prefix == IPNetwork("100.64.1.0/24")

    def test_manual_ipv6(self, session, processor):
        prefix = IPNetwork("2a02:2121:2131:1::/64")
        network = create_user_network(
            session, factories.UserFactory(), processor, public_ipv6_prefix=prefix
        )
        assert network.public_ipv6_prefix == prefix

    def test_manual_reserved(self, session, processor):
        network = create_user_network(
            session, factories.UserFactory(), processor, public_ipv4=IPAddress("141.30.30.0")
        )
        assert network.public_ipv4 == IPAddress("141.30.30.0")

    def test_additional_network(self, session, processor):
        user = factories.UserFactory()
        first = create_user_network(session, user, processor)
        second = create_user_network(session, user, processor)
        assert user.networks == [first, second]
        assert first.public_ipv4 != second.public_ipv4
        assert first.public_ipv6_prefix != second.public_ipv6_prefix
        assert first.private_ipv4_prefix != second.private_ipv4_prefix

    @pytest.mark.parametrize(
        "kwargs, pool_type, reason",
        [
            ({"public_ipv4": IPAddress("192.0.2.1")}, "public_ipv4", "no_pool"),
            ({"private_ipv4_prefix": IPNetwork("100.64.0.0/25")}, "private_ipv4", "wrong_length"),
            ({"private_ipv4_prefix": IPNetwork("100.64.0.0/23")}, "private_ipv4", "wrong_length"),
            ({"private_ipv4_prefix": IPNetwork("100.64.1.5/24")}, "private_ipv4", "not_network"),
            # a private prefix must not come from a public pool
            ({"private_ipv4_prefix": IPNetwork("141.30.30.0/32")}, "private_ipv4", "no_pool"),
        ],
    )
    def test_invalid(self, session, processor, kwargs, pool_type, reason):
        with pytest.raises(UserNetworkInvalidException) as e:
            create_user_network(session, factories.UserFactory(), processor, **kwargs)
        assert (e.value.pool_type, e.value.reason) == (pool_type, reason)

    def test_partially_taken(self, session, processor):
        """The slice itself is not assigned to anyone, but a part of it."""
        session.add(
            UserNetwork(
                user=factories.UserFactory(),
                public_ipv4=IPAddress("192.0.2.1"),
                public_ipv6_prefix=IPNetwork("2001:db8::/64"),
                private_ipv4_prefix=IPNetwork("100.64.1.128/25"),
            )
        )
        session.flush()
        with pytest.raises(UserNetworkInvalidException) as e:
            create_user_network(
                session,
                factories.UserFactory(),
                processor,
                private_ipv4_prefix=IPNetwork("100.64.1.0/24"),
            )
        assert e.value.reason == "taken"

    def test_taken(self, session, processor):
        create_user_network(
            session,
            factories.UserFactory(),
            processor,
            private_ipv4_prefix=IPNetwork("100.64.1.0/24"),
        )
        with pytest.raises(UserNetworkInvalidException) as e:
            create_user_network(
                session,
                factories.UserFactory(),
                processor,
                private_ipv4_prefix=IPNetwork("100.64.1.0/24"),
            )
        assert e.value.reason == "taken"
