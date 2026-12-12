#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
"""Being allowed to see IP pools and user networks does not include changing them.

Central NAT of a room can only be changed with `infrastructure_change`.
"""

import pytest
from flask import url_for
from netaddr import IPAddress, IPNetwork

from pycroft.model.user_network import IPPool, UserNetwork
from tests import factories as f

from .assertions import TestClient
from .fixture_helpers import login_context


@pytest.fixture(scope="module")
def client(module_test_client: TestClient) -> TestClient:
    return module_test_client


@pytest.fixture(scope="module", autouse=True)
def reader_logged_in(module_session, client: TestClient, app, config):
    reader = f.UserFactory(
        login="reader",
        with_membership=True,
        membership__group=f.PropertyGroupFactory(
            granted={"user_show", "infrastructure_show", "facilities_show"}
        ),
        membership__includes_today=True,
    )
    module_session.flush()
    with login_context(client, app, reader.login):
        yield reader


def test_ip_pools(client: TestClient, session):
    pool = IPPool(type="private_ipv4", prefix=IPNetwork("100.64.0.0/22"), slice_length=24)
    session.add(pool)
    session.flush()

    body = client.assert_url_ok(url_for("infrastructure.ip_pools")).data.decode()
    assert url_for("infrastructure.ip_pool_create") not in body
    client.assert_url_ok(url_for("infrastructure.ip_pools_json", type=pool.type))
    for url in (
        url_for("infrastructure.ip_pool_create"),
        url_for("infrastructure.ip_pool_edit", pool_id=pool.id),
        url_for("infrastructure.ip_pool_delete", pool_id=pool.id),
    ):
        client.assert_url_forbidden(url, method="POST")
    assert session.query(IPPool).count() == 1


def test_user_networks(client: TestClient, session):
    user = f.UserFactory()
    network = UserNetwork(
        user=user,
        public_ipv4=IPAddress("141.30.30.1"),
        public_ipv6_prefix=IPNetwork("2a02:2121:2131:1::/64"),
        private_ipv4_prefix=IPNetwork("100.64.1.0/24"),
    )
    session.add(network)
    session.flush()

    client.assert_url_ok(url_for("user.user_show", user_id=user.id))
    for url in (
        url_for("user.user_network_create", user_id=user.id),
        url_for("user.user_network_edit", user_id=user.id, network_id=network.id),
        url_for("user.user_network_delete", user_id=user.id, network_id=network.id),
    ):
        client.assert_url_forbidden(url, method="POST")
    session.refresh(user)
    assert user.networks == [network]


def test_central_nat_of_room(client: TestClient, session):
    room = f.RoomFactory()
    session.flush()
    client.assert_url_ok(url_for("facilities.room_show", room_id=room.id))
    client.assert_url_forbidden(
        url_for("facilities.room_edit", room_id=room.id), method="POST", data={"central_nat": "y"}
    )
    session.refresh(room)
    assert not room.central_nat


class TestRoomEditWithoutInfrastructureChange:
    """`facilities_change` is enough to edit a room, but not for central NAT."""

    @pytest.fixture(autouse=True)
    def grant_facilities_change(self, session, reader_logged_in):
        f.MembershipFactory(
            user=reader_logged_in,
            group=f.PropertyGroupFactory(granted={"facilities_change"}),
            includes_today=True,
        )
        session.flush()
        session.refresh(reader_logged_in)

    @pytest.fixture(params=[True, False])
    def room(self, session, request):
        room = f.RoomFactory(central_nat=request.param)
        f.UserFactory(room=room)
        session.flush()
        return room

    @staticmethod
    def form_data(room, central_nat: bool) -> dict[str, str]:
        address = {
            f"address_{k}": getattr(room.address, k) or ""
            for k in ("street", "number", "addition", "zip_code", "city", "state", "country")
        }
        return (
            {"number": "neu", "inhabitable": "y"}
            | address
            | ({"central_nat": "y"} if central_nat else {})
        )

    def test_other_changes(self, client: TestClient, session, room):
        central_nat = room.central_nat
        client.assert_url_redirects(
            url_for("facilities.room_edit", room_id=room.id),
            method="POST",
            data=self.form_data(room, central_nat),
        )
        session.refresh(room)
        assert (room.number, room.central_nat) == ("neu", central_nat)

    def test_change_central_nat(self, client: TestClient, session, room):
        number, central_nat = room.number, room.central_nat
        with client.flashes_message("nur mit dem Recht", "error"):
            client.assert_url_ok(
                url_for("facilities.room_edit", room_id=room.id),
                method="POST",
                data=self.form_data(room, not central_nat),
            )
        session.refresh(room)
        assert (room.number, room.central_nat) == (number, central_nat)
