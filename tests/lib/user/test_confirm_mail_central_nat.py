#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
from datetime import date

import pytest
from netaddr import IPNetwork
from sqlalchemy import func, select

from pycroft.lib.user.mail_confirmation import confirm_mail_address
from pycroft.model.user import PreMember, User
from pycroft.model.user_network import IPPool
from tests import factories

KEY = "confirmation-key"


@pytest.fixture
def member_request(session) -> PreMember:
    """A request that is finished as soon as the mail address is confirmed."""
    request = PreMember(
        name="Neues Mitglied",
        login="neuesmitglied",
        email="neu@example.org",
        password="password",
        birthdate=date(2000, 1, 1),
        move_in_date=date.today(),
        registered_at=session.scalar(select(func.current_timestamp())),
        room=factories.RoomFactory(central_nat=True),
        swdd_person_id=4711,
        email_confirmation_key=KEY,
    )
    session.add(request)
    session.flush()
    return request


@pytest.mark.usefixtures("config", "mail_capture")
class TestConfirmMailAddress:
    def test_account_created(self, session, member_request):
        session.add_all(
            [
                IPPool(type="public_ipv4", prefix=IPNetwork("141.30.30.0/24"), slice_length=32),
                IPPool(type="public_ipv6", prefix=IPNetwork("2a02:db8::/56"), slice_length=64),
                IPPool(type="private_ipv4", prefix=IPNetwork("100.64.0.0/12"), slice_length=24),
            ]
        )
        session.flush()
        room = member_request.room
        assert confirm_mail_address(KEY) == ("pre_member", "account_created")
        assert session.scalar(select(User).filter_by(room=room)).email_confirmed

    def test_no_free_addresses(self, session, member_request, mail_capture):
        """The address is confirmed, the request is left to an admin."""
        assert confirm_mail_address(KEY) == ("pre_member", "request_pending")
        session.refresh(member_request)
        assert member_request.email_confirmed
        assert member_request.email_confirmation_key is None
        assert session.scalar(select(User).filter_by(login="neuesmitglied")) is None
        assert "request" in mail_capture[-1].subject.lower()
