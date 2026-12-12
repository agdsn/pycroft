#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import re

import pytest
from flask import url_for
from netaddr import IPAddress, IPNetwork
from sqlalchemy.orm import Session

from pycroft.model.user import User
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
