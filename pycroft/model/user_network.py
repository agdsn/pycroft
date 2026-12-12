# Copyright (c) 2026 The Pycroft Authors. See the AUTHORS file.
# This file is part of the Pycroft project and licensed under the terms of
# the Apache License, Version 2.0. See the LICENSE file for details.
"""
pycroft.model.user_network
~~~~~~~~~~~~~~~~~~~~~~~~~~

Models for the *central NAT* network concept.

In contrast to the legacy concept (one VLAN per building, every host gets an
:class:`~pycroft.model.host.IP` out of a :class:`~pycroft.model.net.Subnet`),
a user living in a :attr:`~pycroft.model.facilities.Room.central_nat` room does not have
any hosts.  Instead, the user gets a :class:`UserNetwork` (or several)
consisting of a public IPv4 address, a public IPv6 prefix and a private IPv4 prefix.
These are carved out of :class:`IPPool` objects.

A network is active in its :attr:`~UserNetwork.room`, which does not have to be the room its owner lives in.  The view :data:`central_nat_network` lists all
active networks together with their I-SID and the reason why access is blocked, if any.
"""

from __future__ import annotations

import enum

import netaddr
from sqlalchemy import CheckConstraint, Enum, ForeignKey, Text, and_, case, func, literal, select
from sqlalchemy.dialects.postgresql import ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pycroft.model.base import IntegerIdModel
from pycroft.model.ddl import ConstraintTrigger, DDLManager, Function, View
from pycroft.model.facilities import Room
from pycroft.model.property import current_property
from pycroft.model.user import Membership, User


class IPPoolType(enum.StrEnum):
    """Which part of a :class:`UserNetwork` is allocated from an :class:`IPPool`."""

    PUBLIC_IPV4 = "public_ipv4"
    PUBLIC_IPV6 = "public_ipv6"
    PRIVATE_IPV4 = "private_ipv4"


class IPPool(IntegerIdModel):
    """A prefix out of which slices of size ``slice_length`` can be allocated.

    The first :attr:`lower_offset` and the last :attr:`upper_offset` slices are reserved:
    they are not allocated automatically, but can still be assigned manually.
    Use this e.g. to avoid public IPv4 addresses ending with ``.0`` or ``.255``.
    """

    type: Mapped[IPPoolType] = mapped_column(
        # by default, the names would be used instead of the values
        Enum(IPPoolType, name="ip_pool_type", values_callable=lambda e: [m.value for m in e])
    )
    prefix: Mapped[netaddr.IPNetwork]
    #: The prefix length of the slices handed out from this pool
    slice_length: Mapped[int]
    #: The number of reserved slices at the beginning of the prefix
    lower_offset: Mapped[int] = mapped_column(default=0, server_default="0")
    #: The number of reserved slices at the end of the prefix
    upper_offset: Mapped[int] = mapped_column(default=0, server_default="0")
    description: Mapped[str | None]

    __table_args__ = (
        # no host bits set: `10.0.0.0/8`, but not `10.0.0.1/8`
        CheckConstraint("prefix = network(prefix)", name="ip_pool_prefix_is_network"),
        # a slice must not be larger than the pool
        CheckConstraint("masklen(prefix) <= slice_length", name="ip_pool_slice_fits_prefix"),
        # IP version and slice length have to match the type; public IPv4 slices are single addresses
        CheckConstraint(
            "(type = 'public_ipv4' AND family(prefix) = 4 AND slice_length = 32)"
            " OR (type = 'public_ipv6' AND family(prefix) = 6 AND slice_length <= 128)"
            " OR (type = 'private_ipv4' AND family(prefix) = 4 AND slice_length <= 32)",
            name="ip_pool_type_matches_prefix",
        ),
        # offsets are not negative and leave at least one slice which is not reserved
        CheckConstraint(
            "lower_offset >= 0 AND upper_offset >= 0"
            " AND lower_offset::numeric + upper_offset < power(2::numeric, slice_length - masklen(prefix))",
            name="ip_pool_offsets_fit_prefix",
        ),
        # no two pools may overlap
        ExcludeConstraint(
            ("prefix", "&&"),
            using="gist",
            ops={"prefix": "inet_ops"},
            name="ip_pool_prefix_excl",
        ),
    )

    def __str__(self):
        return f"{self.type} {self.prefix} (/{self.slice_length})"


class UserNetwork(IntegerIdModel):
    """A network of a user, active in a central NAT room or kept as a reserve.

    It consists of a public IPv4 address, a public IPv6 prefix and a private
    IPv4 prefix (translated to the public IPv4 address by the central NAT).
    """

    user_id: Mapped[int] = mapped_column(ForeignKey(User.id, ondelete="CASCADE"), index=True)
    user: Mapped[User] = relationship(back_populates="networks")

    #: The central NAT room in which this network is active, `None` for a reserve.
    #: The I-SID is the one of the room (:attr:`.Room.isid`), so as this column is unique,
    #: each I-SID has at most one network.
    room_id: Mapped[int | None] = mapped_column(
        ForeignKey(Room.id, ondelete="SET NULL"), unique=True
    )
    room: Mapped[Room | None] = relationship(back_populates="user_network")

    public_ipv4: Mapped[netaddr.IPAddress] = mapped_column(unique=True)
    public_ipv6_prefix: Mapped[netaddr.IPNetwork]
    private_ipv4_prefix: Mapped[netaddr.IPNetwork]

    __table_args__ = (
        # a single IPv4 address, not a prefix
        CheckConstraint(
            "family(public_ipv4) = 4 AND masklen(public_ipv4) = 32",
            name="user_network_public_ipv4_check",
        ),
        # an IPv6 prefix without host bits set
        CheckConstraint(
            "family(public_ipv6_prefix) = 6 AND public_ipv6_prefix = network(public_ipv6_prefix)",
            name="user_network_public_ipv6_prefix_check",
        ),
        # an IPv4 prefix without host bits set
        CheckConstraint(
            "family(private_ipv4_prefix) = 4"
            " AND private_ipv4_prefix = network(private_ipv4_prefix)",
            name="user_network_private_ipv4_prefix_check",
        ),
        ExcludeConstraint(
            ("public_ipv6_prefix", "&&"),
            using="gist",
            ops={"public_ipv6_prefix": "inet_ops"},
            name="user_network_public_ipv6_prefix_excl",
        ),
        ExcludeConstraint(
            ("private_ipv4_prefix", "&&"),
            using="gist",
            ops={"private_ipv4_prefix": "inet_ops"},
            name="user_network_private_ipv4_prefix_excl",
        ),
    )


class BlockedReason(enum.StrEnum):
    """Why the owner of a :class:`UserNetwork` does not have network access.

    If several reasons apply, the first one wins.
    """

    VIOLATION = "violation"
    PAYMENT_IN_DEFAULT = "payment_in_default"
    #: ``network_access`` is granted, but denied by another group without a specific reason
    BLOCKED = "blocked"
    #: ``network_access`` is not granted by any group, e.g. because there is no membership
    NO_NETWORK_ACCESS = "no_network_access"


def _has_property(name: str, *, denied: bool = False):
    c = current_property.table.c
    return func.bool_or(and_(c.property_name == name, c.denied == literal(denied)))


_access = (
    select(
        current_property.table.c.user_id,
        _has_property("network_access").label("granted"),
        _has_property("network_access", denied=True).label("denied"),
        _has_property("violation").label("violation"),
        _has_property("payment_in_default").label("payment_in_default"),
    )
    .group_by(current_property.table.c.user_id)
    .subquery("access")
)


def _reason(reason: BlockedReason):
    return literal(reason.value, Text)


#: All active networks, i.e. those whose room uses central NAT.
#: ``blocked_reason`` is a :class:`BlockedReason`, or ``NULL`` if the owner has network access.
central_nat_network = View(
    name="central_nat_network",
    query=(
        select(
            Room.isid.label("isid"),
            Room.qinq_outer.label("qinq_outer"),
            Room.qinq_inner.label("qinq_inner"),
            UserNetwork.public_ipv4,
            UserNetwork.public_ipv6_prefix,
            UserNetwork.private_ipv4_prefix,
            case(
                (_access.c.granted, None),
                (_access.c.violation, _reason(BlockedReason.VIOLATION)),
                (_access.c.payment_in_default, _reason(BlockedReason.PAYMENT_IN_DEFAULT)),
                (_access.c.denied, _reason(BlockedReason.BLOCKED)),
                else_=_reason(BlockedReason.NO_NETWORK_ACCESS),
            ).label("blocked_reason"),
        )
        .select_from(UserNetwork)
        .join(UserNetwork.room)
        .outerjoin(_access, _access.c.user_id == UserNetwork.user_id)
        .where(Room.central_nat)
    ),
)

# the view has to be created after `current_property`, which is created along with `membership`
UserNetwork.__table__.add_is_dependent_on(Membership.__table__)

manager = DDLManager()
manager.add_view(UserNetwork.__table__, central_nat_network)

# Ensure that at most one user lives in a central NAT room:
# the room (I-SID) is the layer 2 domain of exactly one user.
# This cannot be a `CHECK` constraint, because it spans multiple rows and tables.
manager.add_function(
    UserNetwork.__table__,
    Function(
        "room_central_nat_single_user",
        [],
        "trigger",
        """
        DECLARE
          v_room_id integer;
        BEGIN
          IF TG_TABLE_NAME = 'room' THEN
              v_room_id := NEW.id;
          ELSE
              v_room_id := NEW.room_id;
          END IF;

          IF (SELECT central_nat FROM room WHERE id = v_room_id)
              AND (SELECT count(*) FROM "user" WHERE room_id = v_room_id) > 1 THEN
              RAISE EXCEPTION USING
                  MESSAGE = 'Room ' || v_room_id || ' uses central NAT'
                            ' and must not have more than one resident',
                  ERRCODE = 'check_violation';
          END IF;
          RETURN NULL;
        END;
        """,
        # volatile: a stable function would not see the rows changed by the triggering statement
        volatility="volatile",
        strict=True,
        language="plpgsql",
    ),
)

for _name, _table, _events in (
    ("user_central_nat_single_user_trigger", User.__table__, ("INSERT", "UPDATE OF room_id")),
    ("room_central_nat_single_user_trigger", Room.__table__, ("UPDATE OF central_nat",)),
):
    # registered on `user_network` (created last), so that the function already exists
    manager.add_constraint_trigger(
        UserNetwork.__table__,
        ConstraintTrigger(
            _name,
            _table,
            _events,
            "room_central_nat_single_user()",
            deferrable=True,
            initially_deferred=True,
        ),
    )

manager.register()
