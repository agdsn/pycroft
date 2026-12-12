#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import pytest
from flask import url_for
from netaddr import IPAddress, IPNetwork
from sqlalchemy.orm import Session

from pycroft.model.user import User
from pycroft.model.user_network import UserNetwork
from tests.factories import UserFactory
from ..assertions import TestClient

pytestmark = pytest.mark.usefixtures("admin_logged_in", "session")


@pytest.fixture(scope="module")
def client(module_test_client: TestClient) -> TestClient:
    return module_test_client


@pytest.fixture(scope="module")
def nat_user(module_session: Session) -> User:
    user = UserFactory(room__central_nat=True)
    module_session.add(
        UserNetwork(
            user=user,
            room=user.room,
            public_ipv4=IPAddress("192.0.2.5"),
            public_ipv6_prefix=IPNetwork("2001:db8:0:5::/64"),
            private_ipv4_prefix=IPNetwork("100.64.5.0/24"),
        )
    )
    module_session.flush()
    return user


@pytest.mark.parametrize("field", ["ip_address", "query"])
@pytest.mark.parametrize("ip", ["192.0.2.5", "2001:db8:0:5::123"])
def test_search_by_ip(client: TestClient, nat_user: User, field: str, ip: str):
    response = client.assert_url_ok(url_for("user.json_search", **{field: ip}))
    assert [item["id"] for item in response.json["items"]] == [nat_user.id]


@pytest.mark.parametrize("ip", ["192.0.2.256", "2001:db8::/64", "kaputt"])
def test_search_by_invalid_ip(client: TestClient, ip: str):
    client.assert_url_response_code(url_for("user.json_search", ip_address=ip), code=400)
