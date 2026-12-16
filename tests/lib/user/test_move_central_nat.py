#  Copyright (c) 2026. The Pycroft Authors. See the AUTHORS file.
#  This file is part of the Pycroft project and licensed under the terms of
#  the Apache License, Version 2.0. See the LICENSE file for details
from datetime import date, timedelta

import pytest
from netaddr import IPNetwork

from pycroft.helpers.interval import closed
from pycroft.lib import user as lib_user
from pycroft.lib.mail import Mail
from pycroft.lib.membership import make_member_of
from pycroft.lib.user_network import (
    IPPoolExhaustedException,
    create_user_network,
    ensure_user_network,
)
from pycroft.model.facilities import Room
from pycroft.model.user_network import IPPool
from pycroft.model.config import Config
from pycroft.model.task import TaskStatus, TaskType
from pycroft.model.user import User
from tests import factories
from tests.assertions import assert_one
from .task_helpers import create_task_and_execute


@pytest.fixture(scope="module", autouse=True)
def pools(module_session) -> list[IPPool]:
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
    module_session.add_all(pools)
    module_session.flush()
    return pools


@pytest.fixture(scope="class")
def nat_room(class_session) -> Room:
    return factories.RoomFactory(central_nat=True)


@pytest.fixture(scope="class")
def other_nat_room(class_session) -> Room:
    return factories.RoomFactory(central_nat=True)


@pytest.fixture(scope="class")
def legacy_room(class_session) -> Room:
    return factories.RoomFactory(patched_with_subnet=True)


def move(user: User, room: Room, processor: User) -> None:
    lib_user.move(user, room.building.id, room.level, room.number, processor)


@pytest.mark.usefixtures("config", "mail_capture")
class TestMoveInCentralNat:
    def test_move_in_creates_network_and_no_host(self, session, nat_room, processor):
        user = factories.UserFactory(without_room=True, birthdate=date(2000, 1, 1))
        lib_user.move_in(
            user,
            building_id=nat_room.building.id,
            level=nat_room.level,
            room_number=nat_room.number,
            mac="12:11:11:11:11:11",
            processor=processor,
        )
        assert user.room == nat_room
        assert user.hosts == []
        assert len(user.networks) == 1

    def test_move_in_legacy_has_no_network(self, session, legacy_room, processor):
        user = factories.UserFactory(without_room=True, birthdate=date(2000, 1, 1))
        lib_user.move_in(
            user,
            building_id=legacy_room.building.id,
            level=legacy_room.level,
            room_number=legacy_room.number,
            mac="12:11:11:11:11:11",
            processor=processor,
        )
        assert_one(user.hosts)
        assert user.networks == []


@pytest.mark.usefixtures("config", "mail_capture")
class TestMoveCentralNat:
    def test_legacy_to_nat(self, session, legacy_room, nat_room, processor):
        user = factories.UserFactory(room=legacy_room, with_host=True)
        other_host = factories.HostFactory(owner=user)  # special case: in another room
        session.flush()

        move(user, nat_room, processor)
        session.flush()
        session.expire(user, ["hosts"])

        assert user.hosts == [other_host]
        assert len(user.networks) == 1

    def test_legacy_to_nat_keeps_switch(self, session, legacy_room, nat_room, processor):
        user = factories.UserFactory(room=legacy_room, with_host=True)
        switch_host = factories.SwitchFactory(host__owner=user, host__room=legacy_room).host
        session.flush()
        session.refresh(user)

        move(user, nat_room, processor)
        session.flush()
        session.refresh(user)

        assert user.hosts == [switch_host]
        assert switch_host.room == legacy_room

    def test_nat_to_nat_replaces_foreign_network(
        self, session, nat_room, other_nat_room, processor
    ):
        """The own network moves along and displaces the one already active there."""
        owner = factories.UserFactory(without_room=True)
        create_user_network(session, owner, processor, room=other_nat_room)
        user = factories.UserFactory(room=nat_room)
        network = ensure_user_network(session, user, processor)

        move(user, other_nat_room, processor)

        assert owner.networks == []
        assert user.networks == [network]
        assert network.room == other_nat_room

    def test_nat_to_nat_keeps_network(self, session, nat_room, other_nat_room, processor):
        user = factories.UserFactory(room=nat_room)
        ensure_user_network(session, user, processor)
        network = user.networks[0]

        move(user, other_nat_room, processor)

        assert user.networks == [network]
        assert network.room == other_nat_room

    def test_nat_to_nat_with_network_already_there(
        self, session, nat_room, other_nat_room, processor
    ):
        user = factories.UserFactory(room=nat_room)
        ensure_user_network(session, user, processor)
        already_there = create_user_network(session, user, processor, room=other_nat_room)

        move(user, other_nat_room, processor)

        assert user.networks == [already_there]

    def test_nat_to_legacy_releases_network(
        self, session, nat_room, other_nat_room, legacy_room, processor
    ):
        user = factories.UserFactory(room=nat_room)
        ensure_user_network(session, user, processor)
        create_user_network(session, user, processor)  # a reserve is released as well
        elsewhere = create_user_network(session, user, processor, room=other_nat_room)

        move(user, legacy_room, processor)

        assert user.networks == [elsewhere]
        assert user.hosts == []

    def test_legacy_to_legacy_keeps_reserve(self, session, legacy_room, processor):
        user = factories.UserFactory(room=factories.RoomFactory(patched_with_subnet=True))
        reserve = create_user_network(session, user, processor)

        move(user, legacy_room, processor)

        assert user.networks == [reserve]

    def test_move_replaces_network_of_non_resident(self, session, nat_room, legacy_room, processor):
        owner = factories.UserFactory(without_room=True)
        create_user_network(session, owner, processor, room=nat_room)
        user = factories.UserFactory(room=legacy_room)

        move(user, nat_room, processor)

        assert owner.networks == []
        assert assert_one(user.networks).room == nat_room

    @pytest.mark.parametrize("end_membership", [True, False])
    def test_move_out_releases_networks(
        self, session, utcnow, nat_room, other_nat_room, processor, end_membership
    ):
        user = factories.UserFactory(room=nat_room)
        ensure_user_network(session, user, processor)
        elsewhere = create_user_network(session, user, processor, room=other_nat_room)

        lib_user.move_out(
            user,
            comment=None,
            processor=processor,
            when=utcnow,
            end_membership=end_membership,
        )

        assert user.room is None
        assert user.networks == ([] if end_membership else [elsewhere])


@pytest.fixture
def previous_resident(session, nat_room, config: Config, processor, utcnow) -> User:
    """A member living in `nat_room` with a network."""
    user = factories.UserFactory(room=nat_room)
    make_member_of(user, config.member_group, processor, closed(utcnow, None))
    ensure_user_network(session, user, processor)
    session.flush()
    return user


def assert_moved_out_keeping_membership(user: User, config: Config) -> None:
    assert user.room is None
    assert user.networks == []
    assert user.member_of(config.member_group)


def assert_mail_to(mails: list[Mail], user: User) -> Mail:
    mail = assert_one([m for m in mails if m.to_name == user.name])
    assert "Moved out of your room" in mail.subject
    assert "deine AG DSN Mitgliedschaft kündigen möchtest" in mail.body_plain
    return mail


@pytest.mark.usefixtures("config")
class TestPreviousResidentMovedOut:
    def test_move_in(self, session, nat_room, previous_resident, config, processor, mail_capture):
        user = factories.UserFactory(without_room=True, birthdate=date(2000, 1, 1))
        lib_user.move_in(
            user,
            building_id=nat_room.building.id,
            level=nat_room.level,
            room_number=nat_room.number,
            mac=None,
            processor=processor,
        )
        session.flush()

        assert user.room == nat_room
        assert assert_one(user.networks).room == nat_room
        assert_moved_out_keeping_membership(previous_resident, config)
        assert_mail_to(mail_capture, previous_resident)
        assert any(
            f"User {user.id} moved into this central NAT room" in e.message
            for e in previous_resident.log_entries
        )

    def test_move(
        self, session, nat_room, legacy_room, previous_resident, config, processor, mail_capture
    ):
        user = factories.UserFactory(room=legacy_room)
        session.flush()

        move(user, nat_room, processor)
        session.flush()

        assert user.room == nat_room
        assert assert_one(user.networks).room == nat_room
        assert_moved_out_keeping_membership(previous_resident, config)
        assert_mail_to(mail_capture, previous_resident)

    @pytest.mark.parametrize("lives_elsewhere", [True, False])
    def test_nothing_happens_before_scheduled_date(
        self,
        session,
        utcnow,
        nat_room,
        legacy_room,
        previous_resident,
        processor,
        mail_capture,
        lives_elsewhere,
    ):
        network = assert_one(previous_resident.networks)
        when = utcnow + timedelta(days=1)
        room_args = (nat_room.building.id, nat_room.level, nat_room.number)
        if lives_elsewhere:
            user = factories.UserFactory(room=legacy_room)
            session.flush()
            lib_user.move(user, *room_args, processor, when=when)
        else:
            user = factories.UserFactory(without_room=True, birthdate=date(2000, 1, 1))
            session.flush()
            lib_user.move_in(user, *room_args, mac=None, processor=processor, when=when)
        session.flush()

        assert_one(user.tasks)
        assert user.networks == []
        assert previous_resident.room == nat_room
        assert previous_resident.networks == [network]
        assert not mail_capture

    def test_legacy_room_keeps_residents(self, session, legacy_room, processor, mail_capture):
        resident = factories.UserFactory(room=legacy_room)
        user = factories.UserFactory(room=factories.RoomFactory(patched_with_subnet=True))
        session.flush()

        move(user, legacy_room, processor)
        session.flush()

        assert resident.room == legacy_room
        assert not [m for m in mail_capture if m.to_name == resident.name]

    @pytest.mark.parametrize("lives_elsewhere", [True, False])
    def test_previous_resident_without_email(
        self,
        session,
        nat_room,
        legacy_room,
        processor,
        mail_capture,
        lives_elsewhere,
    ):
        """Nobody can be notified, but moving works nevertheless."""
        # not a member, so there is no internal address either
        resident = factories.UserFactory(room=nat_room, email=None)
        if lives_elsewhere:
            user = factories.UserFactory(room=legacy_room)
            session.flush()
            move(user, nat_room, processor)
        else:
            user = factories.UserFactory(without_room=True)
            session.flush()
            room_args = (nat_room.building.id, nat_room.level, nat_room.number)
            lib_user.move_in(user, *room_args, mac=None, processor=processor)
        session.flush()

        assert user.room == nat_room
        assert resident.room is None
        assert not [m for m in mail_capture if m.to_name == resident.name]

    def test_no_mail_if_move_fails(
        self,
        session,
        nat_room,
        legacy_room,
        previous_resident,
        processor,
        mail_capture,
        monkeypatch,
    ):
        def fail(*_a, **_kw):
            raise IPPoolExhaustedException("public_ipv4")

        monkeypatch.setattr("pycroft.lib.user.lifecycle.ensure_user_network", fail)
        user = factories.UserFactory(room=legacy_room)
        session.flush()

        with pytest.raises(IPPoolExhaustedException):
            move(user, nat_room, processor)

        assert not mail_capture


@pytest.mark.usefixtures("config")
@pytest.mark.parametrize("central_nat", [True, False])
def test_mail_mentions_activation_only_without_nat(session, processor, mail_capture, central_nat):
    room = factories.RoomFactory(central_nat=central_nat, patched_with_subnet=True)
    user = factories.UserFactory(without_room=True, email="user@example.org")
    session.flush()
    lib_user.move_in(user, room.building.id, room.level, room.number, None, processor)

    body = assert_one(mail_capture).body_plain
    for text in ("korrekten MAC Adresse", "correct MAC address"):
        assert (text in body) == (not central_nat)
    for text in ("bereits eingerichtet", "already set up"):
        assert (text in body) == central_nat


@pytest.mark.usefixtures("config", "mail_capture")
class TestTasksOfPreviousResident:
    """Tasks scheduled before someone else moved into the room are still executed."""

    @pytest.fixture(autouse=True)
    def no_error_mails(self, monkeypatch):
        monkeypatch.setattr("pycroft.task.send_template_mails", lambda *_a, **_kw: None)

    @pytest.fixture
    def moved_out(self, session, nat_room, legacy_room, previous_resident, processor) -> User:
        user = factories.UserFactory(room=legacy_room)
        session.flush()
        move(user, nat_room, processor)
        session.flush()
        session.refresh(previous_resident)
        assert previous_resident.room is None
        return previous_resident

    def test_cancellation_ends_membership(self, session, moved_out, config):
        task = create_task_and_execute(
            TaskType.USER_MOVE_OUT, moved_out, {"comment": "", "end_membership": True}
        )
        session.refresh(moved_out)
        assert task.status == TaskStatus.EXECUTED
        assert not moved_out.member_of(config.member_group)

    def test_move_out_keeping_membership_fails(self, session, moved_out, config):
        task = create_task_and_execute(
            TaskType.USER_MOVE_OUT, moved_out, {"comment": "", "end_membership": False}
        )
        assert task.status == TaskStatus.FAILED
        assert moved_out.member_of(config.member_group)

    @pytest.mark.parametrize("central_nat", [True, False])
    def test_move(self, session, moved_out, config, central_nat):
        room = factories.RoomFactory(central_nat=central_nat, patched_with_subnet=True)
        session.flush()
        task = create_task_and_execute(TaskType.USER_MOVE, moved_out, self.move_params(room))
        session.refresh(moved_out)
        assert task.status == TaskStatus.EXECUTED
        assert moved_out.room == room
        assert moved_out.member_of(config.member_group)
        # no additional groups: the user might have lost access in the meantime
        assert not moved_out.member_of(config.network_access_group)
        assert len(moved_out.networks) == (1 if central_nat else 0)

    def test_move_logs_comment(self, session, moved_out, legacy_room):
        params = self.move_params(legacy_room) | {"comment": "ticket#4711"}
        create_task_and_execute(TaskType.USER_MOVE, moved_out, params)
        session.refresh(moved_out)
        assert_one([e for e in moved_out.log_entries if "ticket#4711" in e.message])

    def test_move_of_former_member_fails(self, session, other_nat_room):
        user = factories.UserFactory(without_room=True)
        session.flush()
        task = create_task_and_execute(TaskType.USER_MOVE, user, self.move_params(other_nat_room))
        assert task.status == TaskStatus.FAILED
        assert user.room is None

    @staticmethod
    def move_params(room: Room) -> dict:
        return {
            "building_id": room.building_id,
            "level": room.level,
            "room_number": room.number,
            "comment": None,
        }
