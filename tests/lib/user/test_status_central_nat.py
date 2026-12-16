#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import pytest
from netaddr import IPAddress, IPNetwork

from pycroft.lib.user import status
from pycroft.model.user import User
from pycroft.model.user_network import UserNetwork
from tests import factories


@pytest.fixture
def user(session) -> User:
    user = factories.UserFactory(room__central_nat=True)
    session.flush()
    return user


def add_network(session, user: User, room) -> None:
    session.add(
        UserNetwork(
            user=user,
            room=room,
            public_ipv4=IPAddress("141.30.30.1"),
            public_ipv6_prefix=IPNetwork("2a02:2121:2131:1::/64"),
            private_ipv4_prefix=IPNetwork("100.64.1.0/24"),
        )
    )
    session.flush()


def grant_access(session, user: User) -> None:
    factories.MembershipFactory(
        user=user,
        group=factories.PropertyGroupFactory(granted={"network_access"}),
        includes_today=True,
    )
    session.flush()
    session.refresh(user)


def test_network_in_room(session, user):
    add_network(session, user, user.room)
    grant_access(session, user)
    assert status(user).network_access


def test_reserve_only(session, user):
    add_network(session, user, None)
    grant_access(session, user)
    assert not status(user).network_access


def test_network_in_legacy_room(session, user):
    """Such a network is not active, see the view `central_nat_network`."""
    add_network(session, user, factories.RoomFactory())
    grant_access(session, user)
    assert not status(user).network_access


def test_without_network(session, user):
    grant_access(session, user)
    assert not status(user).network_access


def test_without_access(session, user):
    add_network(session, user, user.room)
    assert not status(user).network_access
