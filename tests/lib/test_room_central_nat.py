#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import pytest
from netaddr import IPNetwork

from pycroft.lib.facilities import (
    CentralNatRoomHostsException,
    CentralNatRoomResidentsException,
    set_central_nat,
)
from pycroft.lib.user_network import IPPoolExhaustedException, create_user_network
from pycroft.model.facilities import Room
from pycroft.model.user import User
from pycroft.model.user_network import IPPool
from tests import factories
from tests.assertions import assert_one


@pytest.fixture
def pools(session) -> list[IPPool]:
    pools = [
        IPPool(
            type="public_ipv4",
            prefix=IPNetwork("141.30.30.0/24"),
            slice_length=32,
            lower_offset=1,
            upper_offset=1,
        ),
        IPPool(type="public_ipv6", prefix=IPNetwork("2a02:2121:2131::/56"), slice_length=64),
        IPPool(type="private_ipv4", prefix=IPNetwork("100.64.0.0/12"), slice_length=24),
    ]
    session.add_all(pools)
    session.flush()
    return pools


@pytest.fixture
def room(session) -> Room:
    return factories.RoomFactory(patched_with_subnet=True)


@pytest.fixture
def resident(session, room) -> User:
    user = factories.UserFactory(room=room)
    factories.HostFactory.create_batch(2, owner=user, room=room)
    session.flush()
    session.refresh(room)
    return user


@pytest.mark.usefixtures("pools")
class TestEnable:
    def test_resident_gets_network_instead_of_hosts(self, session, room, resident, processor):
        elsewhere = factories.HostFactory(owner=resident)
        set_central_nat(room, True, processor)
        session.flush()
        session.refresh(resident)
        assert room.central_nat
        assert assert_one(resident.networks).room == room
        assert resident.hosts == [elsewhere]
        assert any("Changed central NAT" in e.message for e in room.log_entries)
        assert sum("Deleted host" in e.message for e in resident.log_entries) == 2

    def test_reserve_is_used(self, session, room, resident, processor):
        reserve = create_user_network(session, resident, processor)
        set_central_nat(room, True, processor)
        assert resident.networks == [reserve]
        assert reserve.room == room

    def test_owner_of_hosts_in_room_without_residents(self, session, room, processor):
        """e.g. a technical room"""
        owner = factories.UserFactory(without_room=True)
        factories.HostFactory(owner=owner, room=room)
        session.flush()
        set_central_nat(room, True, processor)
        session.flush()
        session.refresh(owner)
        assert assert_one(owner.networks).room == room
        assert owner.hosts == []

    def test_empty_room(self, session, room, processor):
        set_central_nat(room, True, processor)
        session.refresh(room)
        assert room.central_nat
        assert room.user_network is None

    def test_switch_is_kept(self, session, processor):
        host = factories.SwitchFactory().host
        session.flush()
        set_central_nat(host.room, True, processor)
        session.flush()
        session.refresh(host.room)
        assert host.room.hosts == [host]
        assert host.room.user_network is None

    def test_hosts_of_someone_else(self, session, room, resident, processor):
        foreign = factories.HostFactory(room=room)
        session.flush()
        session.refresh(room)
        with pytest.raises(CentralNatRoomHostsException) as exc_info:
            set_central_nat(room, True, processor)
        assert exc_info.value.hosts == [foreign]
        assert not room.central_nat
        assert len(resident.hosts) == 2

    def test_several_owners_without_resident(self, session, room, processor):
        hosts = factories.HostFactory.create_batch(2, room=room)
        session.flush()
        with pytest.raises(CentralNatRoomHostsException) as exc_info:
            set_central_nat(room, True, processor)
        assert set(exc_info.value.hosts) == set(hosts)

    def test_two_residents(self, session, room, resident, processor):
        factories.UserFactory(room=room)
        session.flush()
        session.refresh(room)
        with pytest.raises(CentralNatRoomResidentsException):
            set_central_nat(room, True, processor)


def test_enable_without_free_addresses(session, room, resident, processor):
    with pytest.raises(IPPoolExhaustedException), session.begin_nested():
        set_central_nat(room, True, processor)
    session.refresh(room)
    session.refresh(resident)
    assert not room.central_nat
    assert len(resident.hosts) == 2


@pytest.mark.usefixtures("pools")
class TestDisable:
    def test_network_is_deleted(self, session, room, resident, processor):
        set_central_nat(room, True, processor)
        reserve = create_user_network(session, resident, processor)
        set_central_nat(room, False, processor)
        assert not room.central_nat
        assert resident.networks == [reserve]

    def test_network_of_someone_else_is_deleted(self, session, processor):
        room = factories.RoomFactory(central_nat=True)
        owner = factories.UserFactory()
        create_user_network(session, owner, processor, room=room)
        set_central_nat(room, False, processor)
        assert owner.networks == []

    def test_unchanged(self, session, room, processor):
        set_central_nat(room, False, processor)
        session.refresh(room)
        assert room.log_entries == []
