#  Copyright (c) 2021. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
import datetime

import pytest
from netaddr import IPAddress, IPNetwork
from sqlalchemy.orm import Session

from pycroft.helpers.interval import single
from pycroft.lib.search import user_search_query
from pycroft.model.user import User, PropertyGroup
from pycroft.model.user_network import UserNetwork
from tests.factories import UserFactory, PropertyGroupFactory, MembershipFactory


def s(**kw):
    return user_search_query(**kw).all()


@pytest.fixture(scope="module")
def other_user(module_session: Session) -> User:
    return UserFactory.create(name="Franz", login="franz", email="fr@a.nz", with_host=True)


@pytest.mark.usefixtures("session")
class TestSearchUserBaseData:
    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def property_group(cls, class_session) -> PropertyGroup:
        return PropertyGroupFactory.create()

    @pytest.fixture(scope="class")
    @classmethod
    def user(cls, class_session) -> User:
        return UserFactory.create(
            with_host=True,
            name="Hans Müller",
            login="hans.mueller",
            email="hans@mueller.com",
        )

    def test_name_search(self, user):
        assert s(name="Hans") == [user]
        assert s(name="Corect, Horse") == []

    def test_login_search(self, user):
        assert s(login="mueller") == [user]
        assert s(login="correcthorsebatterystaple") == []

    def test_email_search(self, user):
        assert s(email="mueller.com") == [user]
        assert s(email="franz.com") == []

    def test_user_id_search(self, user):
        assert s(user_id=user.id) == [user]
        assert s(user_id=1e9) == []

    # one might add tests for person_id, building, mac, query …


class TestUser:
    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def group(cls, class_session):
        return PropertyGroupFactory.create()

    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def old_group(cls, class_session):
        return PropertyGroupFactory.create()

    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def user(cls, class_session, group, old_group):
        user = UserFactory.create(
            with_host=True,
            host__interface__mac="00:de:ad:be:ef:00",
            with_membership=True,
            membership__group=group,
        )
        MembershipFactory.create(
            user=user,
            group=old_group,
            active_during=single(datetime.datetime(2020, 1, 1)),
        )
        return user

    def test_past_property_group_search(self, old_group):
        assert s(property_group_id=old_group.id) == []

    def test_property_group_search(self, group, user):
        assert s(property_group_id=group.id) == [user]


@pytest.mark.usefixtures("session")
class TestSearchByIP:
    @pytest.fixture(scope="class")
    @classmethod
    def legacy_user(cls, class_session) -> User:
        return UserFactory.create(with_host=True)

    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def nat_user(cls, class_session) -> User:
        user = UserFactory.create(room__central_nat=True)
        for i in (5, 6):
            class_session.add(
                UserNetwork(
                    user=user,
                    room=user.room if i == 5 else None,
                    public_ipv4=IPAddress(f"192.0.2.{i}"),
                    public_ipv6_prefix=IPNetwork(f"2001:db8:0:{i}::/64"),
                    private_ipv4_prefix=IPNetwork(f"100.64.{i}.0/24"),
                )
            )
        class_session.flush()
        return user

    @pytest.mark.parametrize("field", ["ip_address", "query"])
    def test_host(self, legacy_user, field):
        ip = legacy_user.hosts[0].interfaces[0].ips[0]
        assert s(**{field: str(ip.address)}) == [legacy_user]

    @pytest.mark.parametrize("field", ["ip_address", "query"])
    @pytest.mark.parametrize("ip", ["192.0.2.5", "192.0.2.6"])
    def test_user_network(self, nat_user, field, ip):
        assert s(**{field: ip}) == [nat_user]

    @pytest.mark.parametrize("field", ["ip_address", "query"])
    def test_user_network_ipv6(self, nat_user, field):
        assert s(**{field: "2001:db8:0:5::123"}) == [nat_user]
        assert s(**{field: "2001:db8:0:7::123"}) == []

    @pytest.mark.parametrize("ip", ["192.0.2.7", "100.64.5.1"])
    def test_unknown_or_private(self, ip):
        assert s(ip_address=ip) == []
