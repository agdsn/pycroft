#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import re
import typing as t
from datetime import date

import pytest
from flask import url_for
from netaddr import IPAddress, IPNetwork
from sqlalchemy import func
from sqlalchemy.orm import Session

from pycroft.lib.mail import MailConfig, _config_var
from pycroft.model.user import PreMember, User
from pycroft.model.user_network import UserNetwork, IPPool, IPPoolType
from tests import factories as f
from tests.assertions import assert_one
from .assertions import TestClient


@pytest.fixture(scope="module")
def client(module_test_client: TestClient) -> TestClient:
    return module_test_client


@pytest.fixture
def pool(session: Session) -> IPPool:
    pool = IPPool(type="private_ipv4", prefix=IPNetwork("100.64.0.0/22"), slice_length=24)
    session.add(pool)
    session.flush()
    return pool


def add_network(session: Session, n: int = 0, user=None) -> UserNetwork:
    network = UserNetwork(
        user=user or f.UserFactory(),
        public_ipv4=IPAddress(f"141.30.30.{n}"),
        public_ipv6_prefix=IPNetwork(f"2a02:2121:2131:{n:x}::/64"),
        private_ipv4_prefix=IPNetwork(f"100.64.{n}.0/24"),
    )
    session.add(network)
    session.flush()
    return network


@pytest.mark.usefixtures("admin_logged_in", "session")
class TestIPPoolList:
    def test_list(self, client: TestClient):
        with client.renders_template("infrastructure/ip_pools_list.html"):
            client.assert_url_ok(url_for("infrastructure.ip_pools"))

    def test_json_usage(self, client: TestClient, session, pool):
        add_network(session)
        response = client.assert_url_ok(url_for("infrastructure.ip_pools_json", type=pool.type))
        item = assert_one(response.json["items"])
        assert item["prefix"] == "100.64.0.0/22"
        assert item["used"] == 1
        assert item["usage"] == "1 von 4 (3 frei)"


@pytest.mark.usefixtures("admin_logged_in", "session")
class TestIPPoolCreate:
    @pytest.fixture(scope="class")
    @classmethod
    def url(cls) -> str:
        return url_for("infrastructure.ip_pool_create")

    def test_get(self, client: TestClient, url):
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(url)

    def test_create(self, client: TestClient, session, url):
        with client.flashes_message("erfolgreich erstellt", "success"):
            client.assert_url_redirects(
                url,
                data={"type": "public_ipv6", "network": "2a02:2121:2131::/56", "slice_length": 64},
                method="POST",
            )
        pool = assert_one(session.query(IPPool).all())
        assert pool.prefix == IPNetwork("2a02:2121:2131::/56")
        assert pool.description is None
        assert (pool.lower_offset, pool.upper_offset) == (0, 0)

    def test_create_with_offsets(self, client: TestClient, session, url):
        client.assert_url_redirects(
            url,
            data={
                "type": "public_ipv4",
                "network": "141.30.30.0/24",
                "slice_length": 32,
                "lower_offset": 1,
                "upper_offset": 2,
            },
            method="POST",
        )
        pool = assert_one(session.query(IPPool).all())
        assert (pool.lower_offset, pool.upper_offset) == (1, 2)
        response = client.assert_url_ok(url_for("infrastructure.ip_pools_json", type=pool.type))
        item = assert_one(response.json["items"])
        assert item["offsets"] == "1 / 2"
        assert item["usage"] == "0 von 253 (253 frei)"

    @pytest.mark.parametrize(
        "data",
        [
            {"type": "public_ipv4", "network": "141.30.30.0/24", "slice_length": 31},
            {"type": "public_ipv4", "network": "2a02::/56", "slice_length": 32},
            {"type": "private_ipv4", "network": "100.64.0.1/12", "slice_length": 24},
            {"type": "private_ipv4", "network": "100.64.0.0/12", "slice_length": 8},
            {"type": "private_ipv4", "network": "kaputt", "slice_length": 24},
            {"type": "private_ipv4", "network": "", "slice_length": 24},
            {"type": "private_ipv4", "network": "100.64.0.0/12", "slice_length": 33},
            {"type": "private_ipv4", "network": "100.64.0.0/12", "slice_length": ""},
            {"type": "public_ipv6", "network": "141.30.30.0/24", "slice_length": 64},
            {"type": "unknown", "network": "141.30.30.0/24", "slice_length": 32},
            {
                "type": "private_ipv4",
                "network": "100.64.0.0/12",
                "slice_length": 24,
                "lower_offset": "",
            },
            {
                "type": "public_ipv4",
                "network": "141.30.30.0/31",
                "slice_length": 32,
                "lower_offset": 1,
                "upper_offset": 1,
            },
            {
                "type": "public_ipv4",
                "network": "141.30.30.0/24",
                "slice_length": 32,
                "lower_offset": -1,
            },
            {"type": "public_ipv6", "network": "2001:db8::/32", "slice_length": 10**11},
            {
                "type": "public_ipv6",
                "network": "2001:db8::/32",
                "slice_length": 64,
                "lower_offset": 2**31,
            },
        ],
    )
    def test_invalid(self, client: TestClient, session, url, data):
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(url, data=data, method="POST")
        assert session.query(IPPool).count() == 0

    def test_overlap(self, client: TestClient, session, url, pool):
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(
                url,
                data={"type": "private_ipv4", "network": "100.64.1.0/24", "slice_length": 24},
                method="POST",
            )
        assert session.query(IPPool).count() == 1

    def test_overlap_with_subnet(self, client: TestClient, session, url):
        f.SubnetFactory(address=IPNetwork("192.0.2.0/25"))
        session.flush()
        response = client.assert_url_ok(
            url,
            data={"type": "public_ipv4", "network": "192.0.2.0/24", "slice_length": 32},
            method="POST",
        )
        assert "Überschneidet sich mit Subnetz 192.0.2.0/25." in response.data.decode()
        assert session.query(IPPool).count() == 0


@pytest.mark.usefixtures("admin_logged_in", "session")
class TestIPPoolEdit:
    def test_get(self, client: TestClient, pool):
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(url_for("infrastructure.ip_pool_edit", pool_id=pool.id))

    def test_edit_unused(self, client: TestClient, session, pool):
        with client.flashes_message("erfolgreich bearbeitet", "success"):
            client.assert_url_redirects(
                url_for("infrastructure.ip_pool_edit", pool_id=pool.id),
                data={"network": "100.64.0.0/16", "slice_length": 24, "description": "groß"},
                method="POST",
            )
        session.refresh(pool)
        assert (pool.type, pool.prefix, pool.description) == (
            "private_ipv4",
            IPNetwork("100.64.0.0/16"),
            "groß",
        )

    def test_edit_prefix_of_used_pool(self, client: TestClient, session, pool):
        add_network(session)
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(
                url_for("infrastructure.ip_pool_edit", pool_id=pool.id),
                data={"network": "100.64.0.0/16", "slice_length": 24},
                method="POST",
            )
        session.refresh(pool)
        assert pool.prefix == IPNetwork("100.64.0.0/22")

    def test_edit_overlap(self, client: TestClient, session, pool):
        other = IPPool(type="private_ipv4", prefix=IPNetwork("10.0.0.0/22"), slice_length=24)
        session.add(other)
        session.flush()
        response = client.assert_url_ok(
            url_for("infrastructure.ip_pool_edit", pool_id=other.id),
            data={"network": "100.64.1.0/24", "slice_length": 24},
            method="POST",
        )
        assert "Überschneidet sich mit Pool" in response.data.decode()
        session.refresh(other)
        assert other.prefix == IPNetwork("10.0.0.0/22")

    def test_type_cannot_be_changed(self, client: TestClient, session, pool):
        client.assert_url_redirects(
            url_for("infrastructure.ip_pool_edit", pool_id=pool.id),
            data={"type": "public_ipv4", "network": "100.64.0.0/22", "slice_length": 24},
            method="POST",
        )
        session.refresh(pool)
        assert pool.type == IPPoolType.PRIVATE_IPV4

    def test_edit_description_of_used_pool(self, client: TestClient, session, pool):
        add_network(session)
        with client.flashes_message("erfolgreich bearbeitet", "success"):
            client.assert_url_redirects(
                url_for("infrastructure.ip_pool_edit", pool_id=pool.id),
                data={"network": "100.64.0.0/22", "slice_length": 24, "description": "neu"},
                method="POST",
            )
        session.refresh(pool)
        assert pool.description == "neu"

    def test_edit_offsets_of_used_pool(self, client: TestClient, session, pool):
        add_network(session)
        client.assert_url_redirects(
            url_for("infrastructure.ip_pool_edit", pool_id=pool.id),
            data={
                "network": "100.64.0.0/22",
                "slice_length": 24,
                "lower_offset": 1,
                "upper_offset": 0,
            },
            method="POST",
        )
        session.refresh(pool)
        assert (pool.lower_offset, pool.upper_offset) == (1, 0)

    def test_edit_nonexistent(self, client: TestClient):
        with client.flashes_message("nicht gefunden", "error"):
            client.assert_url_redirects(
                url_for("infrastructure.ip_pool_edit", pool_id=999),
                url_for("infrastructure.ip_pools"),
            )


@pytest.mark.usefixtures("admin_logged_in", "session")
class TestIPPoolDelete:
    def test_get_does_not_delete(self, client: TestClient, session, pool):
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(url_for("infrastructure.ip_pool_delete", pool_id=pool.id))
        assert session.query(IPPool).count() == 1

    def test_delete_nonexistent(self, client: TestClient):
        with client.flashes_message("nicht gefunden", "error"):
            client.assert_url_redirects(
                url_for("infrastructure.ip_pool_delete", pool_id=999),
                url_for("infrastructure.ip_pools"),
                method="POST",
            )

    def test_delete(self, client: TestClient, session, pool):
        with client.flashes_message("erfolgreich gelöscht", "success"):
            client.assert_url_redirects(
                url_for("infrastructure.ip_pool_delete", pool_id=pool.id), method="POST"
            )
        assert session.query(IPPool).count() == 0

    def test_delete_used(self, client: TestClient, session, pool):
        add_network(session)
        with client.flashes_message("noch vergebene", "error"):
            client.assert_url_redirects(
                url_for("infrastructure.ip_pool_delete", pool_id=pool.id), method="POST"
            )
        assert session.query(IPPool).count() == 1


@pytest.mark.usefixtures("admin_logged_in", "session")
@pytest.mark.parametrize("central_nat", [True, False])
def test_switch_port_table(client: TestClient, session, central_nat):
    patch_port = f.PatchPortFactory(patched=True, room__central_nat=central_nat)
    session.flush()
    port = patch_port.switch_port
    response = client.assert_url_ok(
        url_for("infrastructure.switch_show_json", switch_id=port.switch_id)
    )
    item = next(i for i in response.json["items"] if i["switchport_name"] == port.name)
    assert item["central_nat"] is central_nat
    assert item["isid"] == (patch_port.room.isid if central_nat else None)


@pytest.mark.usefixtures("admin_logged_in", "session")
class TestUserNetworkTab:
    @pytest.mark.parametrize("central_nat", [True, False])
    def test_central_nat_marker(self, client: TestClient, session, central_nat):
        user = f.UserFactory(room__central_nat=central_nat)
        session.flush()
        response = client.assert_url_ok(url_for("user.user_show", user_id=user.id))
        body = response.data.decode()
        assert ("user-flag-nat" in body) is central_nat
        assert ("ist in diesem Raum aktiv" in body) is central_nat

    @pytest.mark.parametrize(
        "user_args, default_tab",
        [
            ({"room__central_nat": True}, "network"),
            ({"room__central_nat": False}, "hosts"),
            ({"without_room": True}, "hosts"),
        ],
    )
    def test_default_tab(self, client: TestClient, session, user_args, default_tab):
        user = f.UserFactory(**user_args)
        session.flush()
        response = client.assert_url_ok(url_for("user.user_show", user_id=user.id))
        body = response.data.decode()
        active_panes = re.findall(
            r'class="tab-pane fade in active show" role="tabpanel"\s+id="(\w+)"', body
        )
        active_headers = re.findall(
            r'class="nav-link user-nav-link active\s*"\s+id="tab-(\w+)"', body
        )
        assert active_panes == [default_tab]
        assert active_headers == [default_tab]

    def test_central_nat_marker_without_room(self, client: TestClient, session):
        user = f.UserFactory(without_room=True)
        session.flush()
        response = client.assert_url_ok(url_for("user.user_show", user_id=user.id))
        assert "user-flag-nat" not in response.data.decode()

    def test_user_with_network(self, client: TestClient, session):
        network = add_network(session, 7)
        with client.renders_template("user/user_show.html"):
            response = client.assert_url_ok(url_for("user.user_show", user_id=network.user.id))
        body = response.data.decode()
        assert "141.30.30.7" in body
        assert "100.64.7.0/24" in body

    def test_user_with_multiple_networks(self, client: TestClient, session):
        first = add_network(session, 7)
        second = add_network(session, 8, user=first.user)
        response = client.assert_url_ok(url_for("user.user_show", user_id=first.user.id))
        body = response.data.decode()
        for network in (first, second):
            assert str(network.public_ipv4) in body
            assert (
                url_for("user.user_network_delete", user_id=first.user.id, network_id=network.id)
                in body
            )

    def test_room_shown(self, client: TestClient, session):
        user = f.UserFactory(room__central_nat=True)
        other_room = f.RoomFactory(central_nat=True)
        for n, room in enumerate((user.room, other_room, None)):
            add_network(session, n, user=user).room = room
        session.flush()
        response = client.assert_url_ok(url_for("user.user_show", user_id=user.id))
        rows = [r for r in response.data.decode().split("<tr>") if "141.30.30." in r]
        home, other, reserve = rows
        marker = "Aktueller Raum des Nutzers"
        assert url_for("facilities.room_show", room_id=user.room.id) in home
        assert str(user.room.isid) in home
        assert f"{user.room.qinq_outer}:{user.room.qinq_inner}" in home
        assert str(other_room.isid) in other
        assert marker in home
        assert url_for("facilities.room_show", room_id=other_room.id) in other
        assert marker not in other
        assert "Kein Raum (Reserve)" in reserve
        assert marker not in reserve


@pytest.fixture
def ip_pools(session: Session) -> list[IPPool]:
    pools = [
        IPPool(
            type="public_ipv4",
            prefix=IPNetwork("141.30.30.0/29"),
            slice_length=32,
            lower_offset=1,
            upper_offset=1,
        ),
        IPPool(type="public_ipv6", prefix=IPNetwork("2a02:2121:2131::/62"), slice_length=64),
        IPPool(type="private_ipv4", prefix=IPNetwork("100.64.0.0/22"), slice_length=24),
    ]
    session.add_all(pools)
    session.flush()
    return pools


@pytest.mark.usefixtures("admin_logged_in", "session", "ip_pools")
class TestUserNetworkEdit:
    def test_create_get(self, client: TestClient, session):
        user = f.UserFactory()
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(url_for("user.user_network_create", user_id=user.id))

    def test_create_automatic(self, client: TestClient, session):
        user = f.UserFactory()
        with client.flashes_message("hinzugefügt", "success"):
            client.assert_url_redirects(
                url_for("user.user_network_create", user_id=user.id), method="POST", data={}
            )
        session.refresh(user)
        assert assert_one(user.networks).public_ipv4 == IPAddress("141.30.30.1")

    def test_create_manual(self, client: TestClient, session):
        user = f.UserFactory()
        with client.flashes_message("hinzugefügt", "success"):
            client.assert_url_redirects(
                url_for("user.user_network_create", user_id=user.id),
                method="POST",
                data={"public_ipv4": "141.30.30.2", "private_ipv4_prefix": "100.64.3.0/24"},
            )
        session.refresh(user)
        network = assert_one(user.networks)
        assert network.public_ipv4 == IPAddress("141.30.30.2")
        assert network.private_ipv4_prefix == IPNetwork("100.64.3.0/24")

    @pytest.mark.parametrize(
        "data, message",
        [
            ({"public_ipv4": "kaputt"}, "Keine gültige IPv4-Adresse"),
            ({"public_ipv4": "2a02::1"}, "IPv4 erwartet"),
            ({"public_ipv4": "192.0.2.1"}, "Liegt in keinem IP-Pool"),
            ({"public_ipv4": "141.30.30.5"}, "bereits an einen anderen Nutzer vergeben"),
            ({"public_ipv6_prefix": "100.64.3.0/24"}, "IPv6 erwartet"),
            ({"private_ipv4_prefix": "100.64.3.0/25"}, "Muss ein /24 sein"),
            ({"private_ipv4_prefix": "100.64.3.0"}, "Muss ein /24 sein"),  # parsed as /32
            ({"private_ipv4_prefix": "100.64.3.1/24"}, "gemeint ist vermutlich 100.64.3.0/24"),
        ],
    )
    def test_create_invalid(self, client: TestClient, session, data, message):
        add_network(session, 5)
        user = f.UserFactory()
        with client.renders_template("generic_form.html"):
            response = client.assert_url_ok(
                url_for("user.user_network_create", user_id=user.id), method="POST", data=data
            )
        assert message in response.data.decode()
        session.refresh(user)
        assert user.networks == []

    def test_create_without_free_addresses(self, client: TestClient, session, ip_pools):
        session.delete(next(p for p in ip_pools if p.type == IPPoolType.PRIVATE_IPV4))
        user = f.UserFactory()
        session.flush()
        response = client.assert_url_ok(
            url_for("user.user_network_create", user_id=user.id), method="POST", data={}
        )
        assert "Kein freier Block mehr" in response.data.decode()
        session.refresh(user)
        assert user.networks == []

    def test_create_additional(self, client: TestClient, session):
        network = add_network(session, 1)
        user = network.user
        with client.flashes_message("hinzugefügt", "success"):
            client.assert_url_redirects(
                url_for("user.user_network_create", user_id=user.id), method="POST", data={}
            )
        session.refresh(user)
        assert len(user.networks) == 2

    @staticmethod
    def selected_values(response) -> list[str]:
        options = re.findall(r"<option[^>]*\bselected\b[^>]*>", response.data.decode())
        return [v for option in options for v in re.findall(r'value="([^"]*)"', option)]

    def test_create_preselects_room(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        user = f.UserFactory(room=room)
        session.flush()
        response = client.assert_url_ok(url_for("user.user_network_create", user_id=user.id))
        assert self.selected_values(response) == [
            str(room.building.id),
            str(room.level),
            room.number,
        ]

    @pytest.mark.parametrize("central_nat", [True, False])
    def test_create_does_not_preselect_unusable_room(
        self, client: TestClient, session, central_nat
    ):
        """The room does not use central NAT or already has a network."""
        room = f.RoomFactory(central_nat=central_nat)
        user = f.UserFactory(room=room)
        if central_nat:
            add_network(session, 1, user=user).room = room
        session.flush()
        response = client.assert_url_ok(url_for("user.user_network_create", user_id=user.id))
        assert self.selected_values(response) == ["__None"]

    def test_create_in_room(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        user = f.UserFactory()
        session.flush()
        with client.flashes_message("hinzugefügt", "success"):
            client.assert_url_redirects(
                url_for("user.user_network_create", user_id=user.id),
                method="POST",
                data=room_data(room),
            )
        session.refresh(user)
        assert assert_one(user.networks).room == room

    def test_create_reserve_for_resident(self, client: TestClient, session):
        user = f.UserFactory(room=f.RoomFactory(central_nat=True))
        session.flush()
        with client.flashes_message("hinzugefügt", "success"):
            client.assert_url_redirects(
                url_for("user.user_network_create", user_id=user.id),
                method="POST",
                data={"building": "__None"},
            )
        session.refresh(user)
        assert assert_one(user.networks).room is None

    def test_create_in_unusable_room(self, client: TestClient, session):
        legacy, occupied = f.RoomFactory(), f.RoomFactory(central_nat=True)
        add_network(session, 1).room = occupied
        user = f.UserFactory()
        session.flush()
        building_only = {"building": legacy.building.id}
        nonexistent = room_data(legacy, level=legacy.level + 1)
        for data, message in (
            (room_data(legacy), "nutzt kein zentrales NAT"),
            (room_data(occupied), "ist bereits das Netz 141.30.30.1"),
            (building_only, "Raum existiert nicht"),
            (nonexistent, "Raum existiert nicht"),
        ):
            response = client.assert_url_ok(
                url_for("user.user_network_create", user_id=user.id), method="POST", data=data
            )
            assert message in response.data.decode()
        session.refresh(user)
        assert user.networks == []

    def test_create_form_marks_fields_optional(self, client: TestClient):
        user = f.UserFactory()
        response = client.assert_url_ok(url_for("user.user_network_create", user_id=user.id))
        body = response.data.decode()
        assert body.count("(optional)") == 4
        assert 'placeholder="automatisch aus den IP-Pools"' in body

    def test_delete_single(self, client: TestClient, session):
        first = add_network(session, 1)
        user = first.user
        second = add_network(session, 2, user=user)
        with client.flashes_message("gelöscht", "success"):
            client.assert_url_redirects(
                url_for("user.user_network_delete", user_id=user.id, network_id=first.id),
                method="POST",
            )
        session.refresh(user)
        assert user.networks == [second]

    def test_delete_get_does_not_delete(self, client: TestClient, session):
        network = add_network(session, 1)
        with client.renders_template("generic_form.html"):
            client.assert_url_ok(
                url_for("user.user_network_delete", user_id=network.user.id, network_id=network.id)
            )
        session.refresh(network.user)
        assert network.user.networks == [network]

    @staticmethod
    def edit_url(network: UserNetwork) -> str:
        return url_for("user.user_network_edit", user_id=network.user.id, network_id=network.id)

    def test_edit_link_and_prefill(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        network = add_network(session, 1)
        network.room = room
        session.flush()
        response = client.assert_url_ok(url_for("user.user_show", user_id=network.user.id))
        assert self.edit_url(network) in response.data.decode()
        with client.renders_template("generic_form.html"):
            response = client.assert_url_ok(self.edit_url(network))
        selected = re.findall(r"<option[^>]*\bselected\b[^>]*>", response.data.decode())
        assert any(f'value="{room.number}"' in option for option in selected)

    def test_edit_room(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        network = add_network(session, 1)
        with client.flashes_message("bearbeitet", "success"):
            client.assert_url_redirects(self.edit_url(network), method="POST", data=room_data(room))
        session.refresh(network)
        assert network.room == room

    def test_edit_to_legacy_room(self, client: TestClient, session):
        room = f.RoomFactory(patched_with_subnet=True)
        network = add_network(session, 1)
        response = client.assert_url_ok(self.edit_url(network), method="POST", data=room_data(room))
        assert "nutzt kein zentrales NAT" in response.data.decode()
        session.refresh(network)
        assert network.room is None

    def test_edit_to_nonexistent_room(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        network = add_network(session, 1)
        data = room_data(room) | {"level": room.level + 1}
        client.assert_url_ok(self.edit_url(network), method="POST", data=data)
        session.refresh(network)
        assert network.room is None

    def test_edit_to_occupied_room(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        existing, network = add_network(session, 1), add_network(session, 2)
        existing.room = room
        session.flush()
        response = client.assert_url_ok(self.edit_url(network), method="POST", data=room_data(room))
        assert "bereits das Netz 141.30.30.1" in response.data.decode()
        session.refresh(existing)
        assert existing.room == room

    def test_edit_of_other_user(self, client: TestClient, session):
        network = add_network(session, 1)
        with client.flashes_message("nicht gefunden", "error"):
            client.assert_url_redirects(
                url_for("user.user_network_edit", user_id=f.UserFactory().id, network_id=network.id)
            )

    def test_delete_unknown(self, client: TestClient, session):
        user = f.UserFactory()
        with client.flashes_message("nicht gefunden", "error"):
            client.assert_url_redirects(
                url_for("user.user_network_delete", user_id=user.id, network_id=999999)
            )

    def test_delete_of_other_user(self, client: TestClient, session):
        network = add_network(session, 1)
        user = f.UserFactory()
        with client.flashes_message("nicht gefunden", "error"):
            client.assert_url_redirects(
                url_for("user.user_network_delete", user_id=user.id, network_id=network.id),
                method="POST",
            )
        assert session.get(UserNetwork, network.id) is not None


@pytest.mark.usefixtures("admin_logged_in", "session")
class TestIPPoolTabs:
    def test_one_table_per_type(self, client: TestClient):
        response = client.assert_url_ok(url_for("infrastructure.ip_pools"))
        body = response.data.decode()
        for pool_type in ("public_ipv4", "public_ipv6", "private_ipv4"):
            assert f'id="{pool_type}"' in body
            assert url_for("infrastructure.ip_pools_json", type=pool_type) in body

    def test_json_filtered_by_type(self, client: TestClient, session, pool):
        session.add(IPPool(type="public_ipv4", prefix=IPNetwork("141.30.30.0/24"), slice_length=32))
        session.flush()
        response = client.assert_url_ok(
            url_for("infrastructure.ip_pools_json", type="private_ipv4")
        )
        assert assert_one(response.json["items"])["prefix"] == "100.64.0.0/22"

    def test_create_prefills_type(self, client: TestClient):
        response = client.assert_url_ok(
            url_for("infrastructure.ip_pool_create", type="public_ipv6")
        )
        selected = re.findall(r"<option[^>]*\bselected\b[^>]*>", response.data.decode())
        assert any('value="public_ipv6"' in option for option in selected)


@pytest.fixture
def nat_room_resident(session: Session) -> User:
    resident = f.UserFactory(room=f.RoomFactory(central_nat=True))
    session.flush()
    return resident


@pytest.fixture
def no_mails(monkeypatch) -> t.Iterator[None]:
    """Render mails, but do not send them."""

    class TaskStub:
        @staticmethod
        def delay(mails):
            pass

    monkeypatch.setattr("pycroft.lib.user.mail.send_mails_async", TaskStub)
    token = _config_var.set(
        MailConfig(
            mail_envelope_from="noreply@agdsn.de",
            mail_from="noreply@agdsn.de",
            mail_reply_to="support@agdsn.de",
            smtp_host="agdsn.de",
            smtp_user="pycroft",
            smtp_password="password",
        )
    )
    yield
    _config_var.reset(token)


def room_data(room, **kw) -> dict:
    return {
        "building": room.building.id,
        "level": room.level,
        "room_number": room.number,
        "now": "y",
        **kw,
    }


def assert_notice(response, resident: User) -> None:
    body = response.data.decode()
    assert "Zentrales NAT: In diesem Zimmer wohnt bereits" in body
    assert url_for("user.user_show", user_id=resident.id) in body


@pytest.mark.usefixtures("admin_logged_in", "session", "ip_pools", "no_mails", "config")
class TestCentralNatResidentNotice:
    def test_move_shows_notice(self, client: TestClient, session, nat_room_resident):
        room = nat_room_resident.room
        user = f.UserFactory()
        response = client.assert_url_ok(
            url_for("user.move", user_id=user.id), method="POST", data=room_data(room)
        )
        assert_notice(response, nat_room_resident)
        session.refresh(nat_room_resident)
        assert nat_room_resident.room == room

    def test_move_confirmed(self, client: TestClient, session, nat_room_resident):
        room = nat_room_resident.room
        user = f.UserFactory()
        with client.flashes_message("Benutzer umgezogen", "success"):
            client.assert_url_redirects(
                url_for("user.move", user_id=user.id),
                method="POST",
                data=room_data(room, force="y"),
            )
        session.refresh(nat_room_resident)
        session.refresh(user)
        assert nat_room_resident.room is None
        assert user.room == room

    def test_move_in_shows_notice(self, client: TestClient, session, nat_room_resident):
        room = nat_room_resident.room
        user = f.UserFactory(without_room=True)
        response = client.assert_url_response_code(
            url_for("user.move_in", user_id=user.id), code=400, method="POST", data=room_data(room)
        )
        assert_notice(response, nat_room_resident)

    def test_move_in_confirmed(self, client: TestClient, session, nat_room_resident):
        room = nat_room_resident.room
        user = f.UserFactory(without_room=True)
        with client.flashes_message("Benutzer eingezogen", "success"):
            client.assert_url_redirects(
                url_for("user.move_in", user_id=user.id),
                method="POST",
                data=room_data(room, force="y", comment="ticket#4711"),
            )
        session.refresh(nat_room_resident)
        assert nat_room_resident.room is None
        session.refresh(user)
        assert_one([e for e in user.log_entries if "ticket#4711" in e.message])

    def test_network_of_non_resident(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        network = add_network(session, 1)
        network.room = room
        session.flush()
        network_id, owner_id = network.id, network.user_id
        user = f.UserFactory()
        session.flush()
        url = url_for("user.move", user_id=user.id)
        response = client.assert_url_ok(url, method="POST", data=room_data(room))
        body = response.data.decode()
        assert f"das Netz {network.public_ipv4} von" in body
        assert url_for("user.user_show", user_id=owner_id) in body
        assert "wohnt bereits" not in body
        assert session.get(UserNetwork, network_id) is not None

        with client.flashes_message("Benutzer umgezogen", "success"):
            client.assert_url_redirects(url, method="POST", data=room_data(room, force="y"))
        session.expire_all()
        assert session.get(UserNetwork, network_id) is None

    def test_own_network_in_new_room(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        network = add_network(session, 1)
        network.room = room
        session.flush()
        with client.flashes_message("Benutzer umgezogen", "success"):
            client.assert_url_redirects(
                url_for("user.move", user_id=network.user_id), method="POST", data=room_data(room)
            )

    def test_no_notice_for_empty_nat_room(self, client: TestClient, session):
        room = f.RoomFactory(central_nat=True)
        user = f.UserFactory(without_room=True)
        session.flush()
        with client.flashes_message("Benutzer eingezogen", "success"):
            client.assert_url_redirects(
                url_for("user.move_in", user_id=user.id), method="POST", data=room_data(room)
            )

    def test_create_shows_notice(self, client: TestClient, nat_room_resident, config):
        response = client.assert_url_response_code(
            url_for("user.create"),
            code=400,
            method="POST",
            data=room_data(
                nat_room_resident.room,
                name="Neue Nutzerin",
                login="neuenutzerin",
                email="",
                property_groups=config.member_group.id,
            ),
        )
        assert_notice(response, nat_room_resident)


@pytest.mark.usefixtures("admin_logged_in", "session", "ip_pools", "no_mails", "config")
class TestMemberRequestCentralNat:
    """The residents of the room must not be moved out without a notice."""

    @pytest.fixture
    def member_request(self, session, nat_room_resident) -> PreMember:
        request = PreMember(
            name="Neues Mitglied",
            login="neuesmitglied",
            email="neu@example.org",
            password="password",
            birthdate=date(2000, 1, 1),
            move_in_date=date.today(),
            registered_at=session.scalar(func.current_timestamp()),
            room=nat_room_resident.room,
        )
        session.add(request)
        session.flush()
        return request

    @pytest.fixture
    def finish_url(self, member_request) -> str:
        return url_for("user.member_request_finish", pre_member_id=member_request.id)

    def test_finish_asks(self, client: TestClient, session, nat_room_resident, finish_url):
        room = nat_room_resident.room
        response = client.assert_url_ok(finish_url)
        assert_notice(response, nat_room_resident)
        session.refresh(nat_room_resident)
        assert nat_room_resident.room == room
        assert session.query(PreMember).count() == 1

    def test_finish_confirmed(self, client: TestClient, session, nat_room_resident, finish_url):
        room = nat_room_resident.room
        with client.flashes_message("Nutzer erfolgreich erstellt", "success"):
            client.assert_url_redirects(finish_url, method="POST")
        session.refresh(nat_room_resident)
        assert nat_room_resident.room is None
        assert session.query(User).filter_by(room=room).one().login == "neuesmitglied"

    def test_finish_empty_room(self, client: TestClient, session, member_request, finish_url):
        member_request.room = f.RoomFactory(central_nat=True)
        session.flush()
        with client.flashes_message("Nutzer erfolgreich erstellt", "success"):
            client.assert_url_redirects(finish_url)

    def test_merge_shows_notice(
        self, client: TestClient, session, nat_room_resident, member_request
    ):
        user = f.UserFactory()
        session.flush()
        url = url_for(
            "user.member_request_merge_confirm", pre_member_id=member_request.id, user_id=user.id
        )
        assert_notice(client.assert_url_ok(url), nat_room_resident)

    def test_merge_confirmed(self, client: TestClient, session, nat_room_resident, member_request):
        room = nat_room_resident.room
        user = f.UserFactory()
        session.flush()
        client.assert_url_redirects(
            url_for(
                "user.member_request_merge_confirm",
                pre_member_id=member_request.id,
                user_id=user.id,
            ),
            method="POST",
            data={"merge_room": "y"},
        )
        session.refresh(user)
        session.refresh(nat_room_resident)
        assert user.room == room
        assert assert_one(user.networks).room == room
        assert nat_room_resident.room is None

    def test_merge_without_room(
        self, client: TestClient, session, nat_room_resident, member_request
    ):
        room = nat_room_resident.room
        user = f.UserFactory()
        session.flush()
        client.assert_url_redirects(
            url_for(
                "user.member_request_merge_confirm",
                pre_member_id=member_request.id,
                user_id=user.id,
            ),
            method="POST",
            data={"merge_name": "y"},
        )
        session.refresh(nat_room_resident)
        assert nat_room_resident.room == room

    def test_merge_with_resident_has_no_notice(
        self, client: TestClient, nat_room_resident, member_request
    ):
        url = url_for(
            "user.member_request_merge_confirm",
            pre_member_id=member_request.id,
            user_id=nat_room_resident.id,
        )
        response = client.assert_url_ok(url)
        assert "In diesem Zimmer wohnt bereits" not in response.data.decode()


@pytest.mark.usefixtures("admin_logged_in", "session", "no_mails", "config")
def test_merge_without_free_addresses_shows_form(client: TestClient, session):
    """There are no IP pools, so nothing of the request is merged."""
    request = PreMember(
        name="Neues Mitglied",
        login="neuesmitglied",
        email="neu@example.org",
        password="password",
        birthdate=date(2000, 1, 1),
        move_in_date=date.today(),
        registered_at=session.scalar(func.current_timestamp()),
        room=f.RoomFactory(central_nat=True),
    )
    session.add(request)
    user = f.UserFactory()
    session.flush()
    old_room, old_name = user.room, user.name
    url = url_for("user.member_request_merge_confirm", pre_member_id=request.id, user_id=user.id)
    with (
        client.renders_template("generic_form.html"),
        client.flashes_message("kein Block mehr frei", "error"),
    ):
        client.assert_url_ok(url, method="POST", data={"merge_name": "y", "merge_room": "y"})
    session.refresh(user)
    assert (user.room, user.name) == (old_room, old_name)
    assert session.query(PreMember).count() == 1


@pytest.mark.usefixtures("admin_logged_in", "session", "no_mails", "config")
def test_move_without_free_addresses_shows_form(client: TestClient, session):
    """There are no IP pools, so moving into a central NAT room fails."""
    room = f.RoomFactory(central_nat=True)
    user = f.UserFactory()
    session.flush()
    old_room = user.room
    with (
        client.renders_template("user/user_move.html"),
        client.flashes_message("kein Block mehr frei", "error"),
    ):
        client.assert_url_ok(
            url_for("user.move", user_id=user.id), method="POST", data=room_data(room)
        )
    session.refresh(user)
    assert user.room == old_room


@pytest.mark.usefixtures("admin_logged_in", "session", "ip_pools")
class TestRoomEditCentralNat:
    @pytest.fixture
    def resident(self, session) -> User:
        user = f.UserFactory()
        f.HostFactory(owner=user, room=user.room)
        session.flush()
        return user

    @staticmethod
    def form_data(room) -> dict[str, str]:
        return {"number": room.number, "inhabitable": "y"} | {
            f"address_{k}": getattr(room.address, k) or ""
            for k in ("street", "number", "addition", "zip_code", "city", "state", "country")
        }

    def post(self, client: TestClient, room, **kw) -> None:
        client.assert_url_redirects(
            url_for("facilities.room_edit", room_id=room.id),
            method="POST",
            data=self.form_data(room) | kw,
        )

    def test_notice(self, client: TestClient, session, resident):
        url = url_for("facilities.room_edit", room_id=resident.room.id)
        with client.flashes_message("bekommt .* ein Netz.*Hosts werden .*gelöscht", "info"):
            client.assert_url_ok(url)

    @pytest.mark.parametrize("central_nat", [True, False])
    def test_empty_room(self, client: TestClient, session, central_nat):
        """Nobody is affected, so there is no notice."""
        room = f.RoomFactory(central_nat=central_nat)
        session.flush()
        url = url_for("facilities.room_edit", room_id=room.id)
        body = client.assert_url_ok(url).data.decode()
        assert "Wird zentrales NAT" not in body
        self.post(client, room, **({} if central_nat else {"central_nat": "y"}))
        session.refresh(room)
        assert room.central_nat is not central_nat

    def test_enable_with_hosts_of_someone_else(self, client: TestClient, session, resident):
        room = resident.room
        foreign = f.HostFactory(room=room, name="fremder-host")
        session.flush()
        url = url_for("facilities.room_edit", room_id=room.id)
        client.assert_url_ok(url)
        with client.flashes_message(f"fremder-host .{foreign.owner.name}", "error"):
            client.assert_url_ok(
                url, method="POST", data=self.form_data(room) | {"central_nat": "y"}
            )
        session.refresh(room)
        session.refresh(resident)
        assert not room.central_nat
        assert_one(resident.hosts)

    def test_enable_and_disable(self, client: TestClient, session, resident):
        room = resident.room
        self.post(client, room, central_nat="y")
        session.refresh(resident)
        session.refresh(room)
        assert room.central_nat
        assert resident.hosts == []
        network = assert_one(resident.networks)
        assert network.room == room

        with client.flashes_message(f"{network.public_ipv4}.*gelöscht", "info"):
            client.assert_url_ok(url_for("facilities.room_edit", room_id=room.id))
        response = client.assert_url_ok(url_for("facilities.room_show", room_id=room.id))
        for text in (str(room.isid), str(network.public_ipv4)):
            assert text in response.data.decode()

        self.post(client, room)
        session.refresh(resident)
        session.refresh(room)
        assert not room.central_nat
        assert resident.networks == []

    def test_enable_with_two_residents(self, client: TestClient, session, resident):
        room = resident.room
        f.UserFactory(room=room)
        session.flush()
        data = self.form_data(room) | {"central_nat": "y"}
        with (
            client.renders_template("generic_form.html"),
            client.flashes_message("höchstens einem Bewohner", "error"),
        ):
            client.assert_url_ok(
                url_for("facilities.room_edit", room_id=room.id), method="POST", data=data
            )
        session.refresh(room)
        assert not room.central_nat
