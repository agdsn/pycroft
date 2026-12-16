#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
from datetime import UTC, datetime

import pytest
from netaddr import IPAddress, IPNetwork
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from pycroft.helpers.interval import single
from pycroft.model.facilities import Room
from pycroft.model.user import User
from pycroft.model.user_network import (
    BlockedReason,
    IPPool,
    IPPoolType,
    UserNetwork,
    central_nat_network,
)
from tests import factories


def test_room_isid(session):
    room = factories.RoomFactory()
    session.flush()
    assert room.isid == 10_000_000 + room.id
    assert session.scalar(select(Room.isid).where(Room.id == room.id)) == room.isid


@pytest.mark.parametrize(
    "room_id, outer, inner",
    [
        (1, 1000, 1001),
        (999, 1000, 1999),
        (1000, 1001, 1000),
        (6613, 1006, 1613),
        (7999, 1007, 1999),
    ],
)
def test_room_qinq(session, room_id, outer, inner):
    room = factories.RoomFactory(id=room_id)
    session.flush()
    assert (room.qinq_outer, room.qinq_inner) == (outer, inner)
    row = session.execute(select(Room.qinq_outer, Room.qinq_inner).where(Room.id == room_id)).one()
    assert tuple(row) == (outer, inner)


@pytest.fixture
def immediate_central_nat_triggers(session):
    names = (
        "user_central_nat_single_user_trigger",
        "room_central_nat_single_user_trigger",
    )
    session.execute(text(f"SET CONSTRAINTS {', '.join(names)} IMMEDIATE"))
    yield
    session.execute(text(f"SET CONSTRAINTS {', '.join(names)} DEFERRED"))


@pytest.mark.usefixtures("immediate_central_nat_triggers")
class TestCentralNatRoomSingleUser:
    def test_single_resident_ok(self, session):
        factories.UserFactory(room=factories.RoomFactory(central_nat=True))
        session.flush()

    def test_second_resident_fails(self, session):
        room = factories.RoomFactory(central_nat=True)
        factories.UserFactory(room=room)
        session.flush()
        with pytest.raises(IntegrityError, match="more than one resident"), session.begin_nested():
            factories.UserFactory(room=room)

    def test_moving_second_resident_in_fails(self, session):
        room = factories.RoomFactory(central_nat=True)
        factories.UserFactory(room=room)
        other = factories.UserFactory()
        session.flush()
        with pytest.raises(IntegrityError, match="more than one resident"), session.begin_nested():
            other.room = room
            session.flush()

    def test_multiple_residents_in_legacy_room_ok(self, session):
        room = factories.RoomFactory(patched_with_subnet=True)
        factories.UserFactory.create_batch(2, room=room)
        session.flush()

    def test_enabling_central_nat_fails_with_two_residents(self, session):
        room = factories.RoomFactory()
        factories.UserFactory.create_batch(2, room=room)
        session.flush()
        with pytest.raises(IntegrityError, match="more than one resident"), session.begin_nested():
            room.central_nat = True
            session.flush()


def test_residents_can_swap_rooms(session):
    """The number of residents is only checked at the end of the transaction."""
    constraints = "user_central_nat_single_user_trigger"
    a, b = (factories.UserFactory(room=factories.RoomFactory(central_nat=True)) for _ in range(2))
    session.flush()
    room_a, room_b = a.room, b.room
    a.room = room_b
    session.flush()  # two residents in `room_b`
    b.room = room_a
    session.flush()
    # check now
    session.execute(text(f"SET CONSTRAINTS {constraints} IMMEDIATE"))
    session.execute(text(f"SET CONSTRAINTS {constraints} DEFERRED"))
    assert (a.room, b.room) == (room_b, room_a)


class TestIPPoolConstraints:
    @pytest.mark.parametrize(
        "type, prefix, slice_length",
        [
            ("public_ipv4", "141.30.30.0/24", 32),
            ("public_ipv6", "2a02:2121:2131::/56", 64),
            ("private_ipv4", "100.64.0.0/12", 24),
        ],
    )
    def test_valid_pool(self, session, type, prefix, slice_length):
        session.add(IPPool(type=type, prefix=IPNetwork(prefix), slice_length=slice_length))
        session.flush()

    @pytest.mark.parametrize("pool_type", list(IPPoolType))
    def test_type_stored_as_value(self, session, pool_type):
        prefix, slice_length = {
            IPPoolType.PUBLIC_IPV4: ("141.30.30.0/24", 32),
            IPPoolType.PUBLIC_IPV6: ("2a02:2121:2131::/56", 64),
            IPPoolType.PRIVATE_IPV4: ("100.64.0.0/12", 24),
        }[pool_type]
        pool = IPPool(type=pool_type, prefix=IPNetwork(prefix), slice_length=slice_length)
        session.add(pool)
        session.flush()
        session.refresh(pool)
        assert pool.type is pool_type
        assert session.scalar(text("SELECT type::text FROM ip_pool")) == pool_type.value

    @pytest.mark.parametrize(
        "type, prefix, slice_length, constraint",
        [
            ("public_ipv4", "141.30.30.0/24", 31, "ip_pool_type_matches_prefix"),
            ("public_ipv6", "141.30.30.0/24", 32, "ip_pool_type_matches_prefix"),
            ("private_ipv4", "2a02:2121:2131::/56", 64, "ip_pool_type_matches_prefix"),
            ("private_ipv4", "100.64.0.0/12", 8, "ip_pool_slice_fits_prefix"),
            ("private_ipv4", "100.64.0.1/12", 24, "ip_pool_prefix_is_network"),
        ],
    )
    def test_invalid_pool(self, session, type, prefix, slice_length, constraint):
        with pytest.raises(IntegrityError, match=constraint):
            session.add(IPPool(type=type, prefix=IPNetwork(prefix), slice_length=slice_length))
            session.flush()

    @pytest.mark.parametrize("lower, upper", [(-1, 0), (0, -1), (2, 2), (4, 0)])
    def test_invalid_offsets(self, session, lower, upper):
        with pytest.raises(IntegrityError, match="ip_pool_offsets_fit_prefix"):
            session.add(
                IPPool(
                    type="public_ipv4",
                    prefix=IPNetwork("141.30.30.0/30"),
                    slice_length=32,
                    lower_offset=lower,
                    upper_offset=upper,
                )
            )
            session.flush()

    def test_offsets_of_huge_pool(self, session):
        session.add(
            IPPool(type="public_ipv6", prefix=IPNetwork("::/0"), slice_length=128, lower_offset=1)
        )
        session.flush()

    def test_large_offsets(self, session):
        """The sum of the offsets does not fit into an `integer`."""
        session.add(
            IPPool(
                type="public_ipv6",
                prefix=IPNetwork("2001:db8::/32"),
                slice_length=64,
                lower_offset=2**31 - 1,
                upper_offset=2**31 - 1,
            )
        )
        session.flush()

    def test_overlapping_pools(self, session):
        session.add(IPPool(type="private_ipv4", prefix=IPNetwork("100.64.0.0/12"), slice_length=24))
        session.flush()
        with pytest.raises(IntegrityError, match="ip_pool_prefix_excl"):
            session.add(
                IPPool(type="private_ipv4", prefix=IPNetwork("100.70.0.0/16"), slice_length=24)
            )
            session.flush()


def _network(user, n: int, **kw) -> UserNetwork:
    return UserNetwork(
        user=user,
        **{
            "public_ipv4": IPAddress(f"141.30.30.{n}"),
            "public_ipv6_prefix": IPNetwork(f"2a02:2121:2131:{n:x}::/64"),
            "private_ipv4_prefix": IPNetwork(f"100.64.{n}.0/24"),
        }
        | kw,
    )


class TestUserNetworkConstraints:
    def test_valid_network(self, session):
        session.add(_network(factories.UserFactory(), 1))
        session.flush()

    def test_multiple_networks_per_user(self, session):
        user = factories.UserFactory()
        session.add_all([_network(user, 1), _network(user, 2)])
        session.flush()
        session.refresh(user)
        assert [n.public_ipv4 for n in user.networks] == [
            IPAddress("141.30.30.1"),
            IPAddress("141.30.30.2"),
        ]

    @pytest.mark.parametrize(
        "kw, constraint",
        [
            ({"public_ipv4": IPAddress("141.30.30.1")}, "user_network_public_ipv4_key"),
            (
                {"public_ipv6_prefix": IPNetwork("2a02:2121:2131::/48")},
                "user_network_public_ipv6_prefix_excl",
            ),
            (
                {"private_ipv4_prefix": IPNetwork("100.64.0.0/16")},
                "user_network_private_ipv4_prefix_excl",
            ),
        ],
    )
    def test_already_used(self, session, kw, constraint):
        session.add(_network(factories.UserFactory(), 1))
        session.flush()
        with pytest.raises(IntegrityError, match=constraint):
            session.add(_network(factories.UserFactory(), 2, **kw))
            session.flush()

    @pytest.mark.parametrize(
        "kw, constraint",
        [
            ({"public_ipv4": IPAddress("2a02::1")}, "user_network_public_ipv4_check"),
            (
                {"public_ipv6_prefix": IPNetwork("2a02:2121:2131::1/64")},
                "user_network_public_ipv6_prefix_check",
            ),
            (
                {"public_ipv6_prefix": IPNetwork("10.0.0.0/24")},
                "user_network_public_ipv6_prefix_check",
            ),
            (
                {"private_ipv4_prefix": IPNetwork("2a02:2121:2131::/64")},
                "user_network_private_ipv4_prefix_check",
            ),
            (
                {"private_ipv4_prefix": IPNetwork("100.64.1.1/24")},
                "user_network_private_ipv4_prefix_check",
            ),
        ],
    )
    def test_invalid_allocation(self, session, kw, constraint):
        with pytest.raises(IntegrityError, match=constraint):
            session.add(_network(factories.UserFactory(), 1, **kw))
            session.flush()

    def test_cascades_on_user_delete(self, session):
        user = factories.UserFactory()
        network = _network(user, 1)
        session.add(network)
        session.flush()
        network_id = network.id
        session.delete(user)
        session.flush()
        session.expunge_all()
        assert session.get(UserNetwork, network_id) is None


class TestCentralNatNetworkView:
    """The view `central_nat_network`"""

    @pytest.fixture
    def room(self, session) -> Room:
        room = factories.RoomFactory(central_nat=True)
        session.flush()
        return room

    @pytest.fixture
    def owner(self, session) -> User:
        return factories.UserFactory(without_room=True)

    @pytest.fixture
    def network(self, session, room, owner) -> UserNetwork:
        network = UserNetwork(
            user=owner,
            room=room,
            public_ipv4=IPAddress("141.30.30.1"),
            public_ipv6_prefix=IPNetwork("2a02:2121:2131:1::/64"),
            private_ipv4_prefix=IPNetwork("100.64.1.0/24"),
        )
        session.add(network)
        session.flush()
        return network

    @staticmethod
    def rows(session):
        session.flush()
        return session.execute(select(central_nat_network.table)).all()

    @staticmethod
    def add_group(user: User, granted: set[str] = frozenset(), denied: set[str] = frozenset()):
        factories.MembershipFactory(
            user=user,
            group=factories.PropertyGroupFactory(granted=set(granted), denied=set(denied)),
            includes_today=True,
        )

    def test_active_network(self, session, network, owner, room):
        self.add_group(owner, granted={"network_access"})
        (row,) = self.rows(session)
        assert row._asdict() == {
            "isid": 10_000_000 + room.id,
            "qinq_outer": room.qinq_outer,
            "qinq_inner": room.qinq_inner,
            "public_ipv4": network.public_ipv4,
            "public_ipv6_prefix": network.public_ipv6_prefix,
            "private_ipv4_prefix": network.private_ipv4_prefix,
            "blocked_reason": None,
        }

    def test_reserve_not_included(self, session, network):
        network.room = None
        assert self.rows(session) == []

    def test_legacy_room_not_included(self, session, network, room):
        room.central_nat = False
        assert self.rows(session) == []

    @pytest.mark.parametrize(
        "groups, reason",
        [
            ([], BlockedReason.NO_NETWORK_ACCESS),
            ([({"network_access"}, set())], None),
            ([({"network_access"}, set()), (set(), {"network_access"})], BlockedReason.BLOCKED),
            (
                [({"network_access"}, set()), ({"violation"}, {"network_access"})],
                BlockedReason.VIOLATION,
            ),
            (
                [({"network_access"}, set()), ({"payment_in_default"}, {"network_access"})],
                BlockedReason.PAYMENT_IN_DEFAULT,
            ),
            # several reasons → the first one
            (
                [
                    ({"network_access"}, set()),
                    ({"payment_in_default"}, {"network_access"}),
                    ({"violation"}, {"network_access"}),
                ],
                BlockedReason.VIOLATION,
            ),
            # not a reason of its own anymore
            (
                [({"network_access"}, set()), ({"traffic_limit_exceeded"}, {"network_access"})],
                BlockedReason.BLOCKED,
            ),
            # still a member of the group, but without any access to deny
            ([({"payment_in_default"}, {"network_access"})], BlockedReason.PAYMENT_IN_DEFAULT),
        ],
    )
    def test_blocked_reason(self, session, network, owner, groups, reason):
        for granted, denied in groups:
            self.add_group(owner, granted, denied)
        (row,) = self.rows(session)
        assert row.blocked_reason == reason

    def test_former_member_is_blocked(self, session, network, owner):
        factories.MembershipFactory(
            user=owner,
            group=factories.PropertyGroupFactory(granted={"network_access"}),
            active_during=single(datetime(2020, 1, 1, tzinfo=UTC)),
        )
        (row,) = self.rows(session)
        assert row.blocked_reason == BlockedReason.NO_NETWORK_ACCESS

    def test_owner_counts_not_resident(self, session, network, owner, room):
        resident = factories.UserFactory(room=room)
        self.add_group(resident, granted={"network_access"})
        (row,) = self.rows(session)
        assert row.blocked_reason == BlockedReason.NO_NETWORK_ACCESS

    def test_only_one_network_per_room(self, session, network, room):
        session.add(
            UserNetwork(
                user=factories.UserFactory(),
                room=room,
                public_ipv4=IPAddress("141.30.30.2"),
                public_ipv6_prefix=IPNetwork("2a02:2121:2131:2::/64"),
                private_ipv4_prefix=IPNetwork("100.64.2.0/24"),
            )
        )
        with pytest.raises(IntegrityError, match="user_network_room_id_key"):
            session.flush()
        # the first network has not been displaced silently
        assert network.room is room

    def test_network_of_room(self, session, network, room):
        session.expire(room)
        assert room.user_network is network

    def test_room_deletion_keeps_network(self, session, network):
        room = factories.RoomFactory()
        network.room = room
        session.flush()
        session.execute(delete(Room).where(Room.id == room.id))
        session.expire(network)
        assert network.room is None
