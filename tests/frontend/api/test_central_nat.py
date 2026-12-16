#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import pytest
from netaddr import IPAddress, IPNetwork

from pycroft.model.user import User
from pycroft.model.user_network import UserNetwork
from tests import factories as f


def add_network(session, user: User, room, n: int = 5) -> None:
    session.add(
        UserNetwork(
            user=user,
            room=room,
            public_ipv4=IPAddress(f"192.0.2.{n}"),
            public_ipv6_prefix=IPNetwork(f"2001:db8:0:{n}::/64"),
            private_ipv4_prefix=IPNetwork(f"100.64.{n}.0/24"),
        )
    )
    session.flush()


class TestUserByIP:
    @pytest.mark.parametrize(
        "ip",
        [
            "192.0.2.5",
            # any address of the prefix
            "2001:db8:0:5::",
            "2001:db8:0:5::123",
            "2001:db8:0:5:ffff:ffff:ffff:ffff",
            "2001:0DB8:0000:0005:0000:0000:0000:0123",
        ],
    )
    def test_user_network(self, client, session, auth_header, ip):
        user = f.UserFactory(room__central_nat=True)
        add_network(session, user, user.room)
        response = client.assert_url_ok(f"api/v0/user/from-ip?ip={ip}", headers=auth_header)
        assert response.json["id"] == user.id

    def test_owner_without_room(self, client, session, auth_header):
        user = f.UserFactory(without_room=True)
        add_network(session, user, f.RoomFactory(central_nat=True))
        response = client.assert_url_ok("api/v0/user/from-ip?ip=192.0.2.5", headers=auth_header)
        assert response.json["id"] == user.id

    def test_host(self, client, session, auth_header):
        user = f.UserFactory(with_host=True)
        session.flush()
        interface = user.hosts[0].interfaces[0]
        ip = interface.ips[0].address
        response = client.assert_url_ok(f"api/v0/user/from-ip?ip={ip}", headers=auth_header)
        assert response.json["id"] == user.id
        assert response.json["room"] == user.room.short_name
        assert response.json["interfaces"] == [
            {"id": interface.id, "mac": str(interface.mac), "ips": [str(ip)]}
        ]

    @pytest.mark.parametrize("ip", ["2001:db8:0:5::123", "2001:db8:0:6::123"])
    def test_multiple_users(self, client, session, auth_header, ip):
        """Every user is only found by their own prefix."""
        users = {}
        for n in (5, 6):
            users[f"2001:db8:0:{n}::123"] = user = f.UserFactory(room__central_nat=True)
            add_network(session, user, user.room, n)
        response = client.assert_url_ok(f"api/v0/user/from-ip?ip={ip}", headers=auth_header)
        assert response.json["id"] == users[ip].id

    @pytest.mark.parametrize(
        "ip",
        [
            "192.0.2.99",
            "2001:db8:0:4:ffff:ffff:ffff:ffff",  # right before the prefix
            "2001:db8:0:6::",  # right after the prefix
            "100.64.5.1",  # private addresses are not visible from outside
        ],
    )
    def test_unknown(self, client, session, auth_header, ip):
        user = f.UserFactory(room__central_nat=True)
        add_network(session, user, user.room)
        client.assert_url_response_code(
            f"api/v0/user/from-ip?ip={ip}", code=404, headers=auth_header
        )

    @pytest.mark.parametrize("query", ["", "?ip=", "?ip=kaputt", "?ip=2001:db8:0:5::/64"])
    def test_invalid(self, client, auth_header, query):
        client.assert_url_response_code(
            f"api/v0/user/from-ip{query}", code=422, headers=auth_header
        )


@pytest.mark.parametrize("central_nat", [True, False])
def test_activate_network_access(client, session, auth_header, central_nat):
    user = f.UserFactory(room__central_nat=central_nat, room__patched_with_subnet=True)
    user.password = "password"
    f.MembershipFactory(
        user=user,
        group=f.PropertyGroupFactory(granted={"network_access"}),
        includes_today=True,
    )
    session.flush()
    session.refresh(user)
    response = client.assert_url_response_code(
        f"api/v0/user/{user.id}/activate-network-access",
        code=412 if central_nat else 200,
        headers=auth_header,
        method="POST",
        data={"password": "password", "birthdate": "2000-01-01", "mac": "00:de:ad:be:ef:01"},
    )
    session.refresh(user)
    if central_nat:
        assert "central NAT" in response.json["message"]
        assert user.hosts == []
    else:
        assert len(user.hosts) == 1
