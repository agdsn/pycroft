# Copyright (c) 2026 The Pycroft Authors. See the AUTHORS file.
# This file is part of the Pycroft project and licensed under the terms of
# the Apache License, Version 2.0. See the LICENSE file for details.
"""
pycroft.lib.user_network
~~~~~~~~~~~~~~~~~~~~~~~~

Allocation of user networks for central NAT rooms (see :mod:`pycroft.model.user_network`).
"""

import typing as t

import netaddr
from sqlalchemy import select
from sqlalchemy.orm import Session

from pycroft.helpers.i18n import deferred_gettext
from pycroft.lib.exc import PycroftLibException
from pycroft.lib.logging import log_user_event
from pycroft.model.facilities import Room
from pycroft.model.net import Subnet
from pycroft.model.user_network import UserNetwork, IPPool, IPPoolType
from pycroft.model.user import User


class IPPoolExhaustedException(PycroftLibException):
    def __init__(self, pool_type: IPPoolType) -> None:
        super().__init__(f"No free slice left in any IP pool of type {pool_type}")
        self.pool_type = pool_type


class RoomWithoutCentralNatException(PycroftLibException):
    """Raised when trying to put a user network into a room without central NAT."""

    def __init__(self, room: Room) -> None:
        super().__init__(f"Room {room.short_name} does not use central NAT")
        self.room = room


class RoomHasUserNetworkException(PycroftLibException):
    """Raised when trying to put a second user network into a room."""

    def __init__(self, room: Room, network: UserNetwork) -> None:
        super().__init__(
            f"Room {room.short_name} already has the user network {network.public_ipv4}"
        )
        self.room = room
        self.network = network


class CentralNatRoomException(PycroftLibException):
    """Raised when trying to put a host into a central NAT room."""

    def __init__(self, room: Room) -> None:
        super().__init__(f"Room {room.short_name} uses central NAT and cannot contain hosts")
        self.room = room


_NETWORK_COLUMNS = {
    IPPoolType.PUBLIC_IPV4: UserNetwork.public_ipv4,
    IPPoolType.PUBLIC_IPV6: UserNetwork.public_ipv6_prefix,
    IPPoolType.PRIVATE_IPV4: UserNetwork.private_ipv4_prefix,
}


def _usable_range(pool: IPPool) -> tuple[int, int]:
    """The first and last address (as `int`) of the pool without the reserved slices"""
    slice_size = pool.prefix.size >> (pool.slice_length - pool.prefix.prefixlen)
    return (
        pool.prefix.first + pool.lower_offset * slice_size,
        pool.prefix.last - pool.upper_offset * slice_size,
    )


def best_fit_slice(
    pools: t.Iterable[IPPool], used: t.Iterable[netaddr.IPNetwork]
) -> netaddr.IPNetwork | None:
    """Choose a free slice so that as many large aligned blocks as possible stay free.

    Among all free aligned blocks of all pools, the smallest one is chosen
    and its first slice is returned (best fit, like a buddy allocator).
    Ties are broken by preferring the fuller pool, then the lower address.

    Reserved slices (see :class:`IPPool`) are skipped, but do not break up a free block:
    otherwise, an unused pool would be used just because of the gaps next to them.
    """
    used_set = netaddr.IPSet(used)
    best: tuple[tuple[int, int, int], netaddr.IPNetwork] | None = None
    for pool in pools:
        free = netaddr.IPSet([pool.prefix]) - used_set
        free_size = free.size
        usable_first, usable_last = _usable_range(pool)
        for block in free.iter_cidrs():
            if block.prefixlen > pool.slice_length:
                continue  # remainder smaller than a slice
            first = max(block.first, usable_first)
            if first > min(block.last, usable_last):
                continue  # everything reserved
            key = (-block.prefixlen, free_size, block.first)
            if best is None or key < best[0]:
                address = netaddr.IPAddress(first, block.version)
                best = (key, netaddr.IPNetwork(f"{address}/{pool.slice_length}"))
    return best[1] if best is not None else None


def allocate_slice(session: Session, pool_type: IPPoolType) -> netaddr.IPNetwork:
    """Find a free slice in the pools of the given type.

    Concurrent allocations cannot hand out the same slice: as all transactions are
    ``SERIALIZABLE``, one of them fails.  The lock on the pools only makes it wait for the
    other one first.

    :raises IPPoolExhaustedException: if there is no free slice left
    """
    pools = _lock_pools(session, pool_type)
    slice_ = best_fit_slice(pools, _allocated_networks(session, pool_type))
    if slice_ is None:
        raise IPPoolExhaustedException(pool_type)
    return slice_


InvalidSliceReason = t.Literal["no_pool", "wrong_length", "not_network", "taken"]


class UserNetworkInvalidException(PycroftLibException):
    """A manually given slice cannot be allocated."""

    def __init__(
        self,
        pool_type: IPPoolType,
        slice_: netaddr.IPNetwork,
        reason: InvalidSliceReason,
        pool: IPPool | None = None,
    ) -> None:
        super().__init__(f"Cannot allocate {pool_type} slice {slice_}: {reason}")
        self.pool_type = pool_type
        self.slice = slice_
        self.reason = reason
        #: the pool containing the slice, if any
        self.pool = pool


def _lock_pools(session: Session, pool_type: IPPoolType) -> t.Sequence[IPPool]:
    return session.scalars(
        select(IPPool).where(IPPool.type == pool_type).order_by(IPPool.id).with_for_update()
    ).all()


def check_manual_slice(session: Session, pool_type: IPPoolType, slice_: netaddr.IPNetwork) -> None:
    """Check that `slice_` is a free slice of one of the pools of the given type.

    Reserved slices are allowed.

    :raises UserNetworkInvalidException: otherwise
    """
    pools = _lock_pools(session, pool_type)
    pool = next((p for p in pools if slice_ in p.prefix), None)
    if pool is None:
        raise UserNetworkInvalidException(pool_type, slice_, "no_pool")
    if slice_.prefixlen != pool.slice_length:
        raise UserNetworkInvalidException(pool_type, slice_, "wrong_length", pool)
    if slice_.ip != slice_.network:
        raise UserNetworkInvalidException(pool_type, slice_, "not_network", pool)
    if any(slice_ in n or n in slice_ for n in _allocated_networks(session, pool_type)):
        raise UserNetworkInvalidException(pool_type, slice_, "taken", pool)


def create_user_network(
    session: Session,
    user: User,
    processor: User,
    *,
    room: Room | None = None,
    public_ipv4: netaddr.IPAddress | None = None,
    public_ipv6_prefix: netaddr.IPNetwork | None = None,
    private_ipv4_prefix: netaddr.IPNetwork | None = None,
) -> UserNetwork:
    """Give the user an additional network (public IPv4, public IPv6 prefix, private IPv4 prefix).

    Every part which is not given is allocated automatically from the pools.

    :param room: The central NAT room in which the network is active.  The user does not
        have to live there.  `None` creates a reserve.

    :raises RoomWithoutCentralNatException: if the room does not use central NAT
    :raises RoomHasUserNetworkException: if the room already has a network
    :raises UserNetworkInvalidException: if a given part is not a free slice of a pool
    :raises IPPoolExhaustedException: if a part cannot be allocated automatically
    """

    if room is not None:
        _ensure_room_available(session, room)

    def get_slice(pool_type: IPPoolType, given: netaddr.IPNetwork | None) -> netaddr.IPNetwork:
        if given is None:
            return allocate_slice(session, pool_type)
        check_manual_slice(session, pool_type, given)
        return given

    network = UserNetwork(
        user=user,
        room=room,
        public_ipv4=get_slice(
            IPPoolType.PUBLIC_IPV4,
            netaddr.IPNetwork(f"{public_ipv4}/32") if public_ipv4 is not None else None,
        ).ip,
        public_ipv6_prefix=get_slice(IPPoolType.PUBLIC_IPV6, public_ipv6_prefix),
        private_ipv4_prefix=get_slice(IPPoolType.PRIVATE_IPV4, private_ipv4_prefix),
    )
    session.add(network)
    session.flush()

    message = deferred_gettext(
        "Allocated user network: {public_ipv4}, {public_ipv6_prefix}, {private_ipv4_prefix}."
    ).format(
        public_ipv4=str(network.public_ipv4),
        public_ipv6_prefix=str(network.public_ipv6_prefix),
        private_ipv4_prefix=str(network.private_ipv4_prefix),
    )
    log_user_event(author=processor, user=user, message=message.to_json())
    return network


def get_network_in(session: Session, room: Room) -> UserNetwork | None:
    """Get the network active in the room, whoever owns it."""
    return session.scalar(select(UserNetwork).where(UserNetwork.room_id == room.id))


def _ensure_room_available(session: Session, room: Room) -> None:
    """Raise if no network can be put into `room`."""
    if not room.central_nat:
        raise RoomWithoutCentralNatException(room)
    if (existing := get_network_in(session, room)) is not None:
        raise RoomHasUserNetworkException(room, existing)


def edit_user_network(session: Session, network: UserNetwork, room: Room, processor: User) -> None:
    """Change the room in which the network is active.

    :raises RoomWithoutCentralNatException: if the new room does not use central NAT
    :raises RoomHasUserNetworkException: if the new room already has a network
    """
    old_room = network.room
    if room == old_room:
        return
    _ensure_room_available(session, room)
    network.room = room
    session.flush()

    args = {"public_ipv4": str(network.public_ipv4), "new_room": room.short_name}
    if old_room is None:
        message = deferred_gettext("Assigned user network {public_ipv4} to room {new_room}.")
    else:
        message = deferred_gettext(
            "Moved user network {public_ipv4} from room {old_room} to {new_room}."
        )
        args["old_room"] = old_room.short_name
    log_user_event(author=processor, user=network.user, message=message.format(**args).to_json())


def activate_user_network(session: Session, user: User, room: Room, processor: User) -> UserNetwork:
    """Put a reserve of the user into the room, or a new network if there is none.

    See :func:`create_user_network` for the exceptions.
    """
    reserve = next((n for n in user.networks if n.room is None), None)
    if reserve is None:
        return create_user_network(session, user, processor, room=room)
    edit_user_network(session, reserve, room, processor)
    return reserve


def ensure_user_network(
    session: Session, user: User, processor: User, *, old_room: Room | None = None
) -> UserNetwork:
    """Make sure that a network of the user is active in their (central NAT) room.

    The network of the old room moves along.  Otherwise, a reserve is used if there is one,
    or a new network is created.  If a network of someone else is active in the room,
    it is released: the resident takes precedence.

    :param old_room: The room the user lived in before
    :return: the network active in the user's room
    """
    room = user.room
    assert room is not None, "user must live in a room"

    old_network = next((n for n in user.networks if old_room and n.room == old_room), None)
    current = get_network_in(session, room)
    if current is not None and current.user == user:
        # the user already had a network here before moving in
        if old_network is not None and old_network != current:
            release_user_network(session, old_network, processor)
        return current
    if current is not None:
        release_user_network(session, current, processor, new_resident=user)

    if old_network is None:
        return activate_user_network(session, user, room, processor)
    edit_user_network(session, old_network, room, processor)
    return old_network


def release_user_network(
    session: Session, network: UserNetwork, processor: User, *, new_resident: User | None = None
) -> None:
    """Release a single network of a user.

    :param new_resident: The user whose move into the room of the network is the reason
    """
    user = network.user
    args = {
        "public_ipv4": str(network.public_ipv4),
        "public_ipv6_prefix": str(network.public_ipv6_prefix),
        "private_ipv4_prefix": str(network.private_ipv4_prefix),
    }
    if new_resident is not None:
        assert network.room is not None
        message = deferred_gettext(
            "Released user network: {public_ipv4}, {public_ipv6_prefix}, {private_ipv4_prefix}."
            " User {new_resident} moved into its room {room}."
        ).format(**args, new_resident=new_resident.id, room=network.room.short_name)
    else:
        message = deferred_gettext(
            "Released user network: {public_ipv4}, {public_ipv6_prefix}, {private_ipv4_prefix}."
        ).format(**args)
    user.networks.remove(network)
    session.delete(network)
    session.flush()
    log_user_event(author=processor, user=user, message=message.to_json())


def release_user_networks(
    session: Session, user: User, processor: User, *, room: Room | None, foreign: bool = False
) -> None:
    """Release the network of the user in the given room and all reserves.

    :param room: The room the user lives in or just left
    :param foreign: Whether to release the networks in other rooms as well
    """
    for network in list(user.networks):
        if foreign or network.room is None or network.room == room:
            release_user_network(session, network, processor)


class IPPoolOverlapException(PycroftLibException):
    """The prefix overlaps with another pool or with a legacy subnet."""

    def __init__(self, other: IPPool | Subnet) -> None:
        super().__init__(f"Prefix overlaps with {other}")
        self.other = other


class IPPoolInUseException(PycroftLibException):
    def __init__(self, pool: IPPool) -> None:
        super().__init__(f"IP pool {pool} still has slices in use by user networks")
        self.pool = pool


class IPPoolUsage(t.NamedTuple):
    used: int
    #: the slices which can be allocated automatically
    free: int

    @property
    def total(self) -> int:
        """All slices except for the reserved ones not in use"""
        return self.used + self.free


def _allocated_networks(session: Session, pool_type: IPPoolType) -> list[netaddr.IPNetwork]:
    column = _NETWORK_COLUMNS[pool_type]
    return [netaddr.IPNetwork(str(a)) for a in session.scalars(select(column))]


def _pool_usage(pool: IPPool, allocated: t.Iterable[netaddr.IPNetwork]) -> IPPoolUsage:
    used = [n for n in allocated if n in pool.prefix]
    first, last = _usable_range(pool)
    slices = 2 ** (pool.slice_length - pool.prefix.prefixlen)
    return IPPoolUsage(
        used=len(used),
        free=slices
        - pool.lower_offset
        - pool.upper_offset
        - sum(1 for n in used if first <= n.first <= last),
    )


def get_ip_pools_with_usage(session: Session) -> list[tuple[IPPool, IPPoolUsage]]:
    pools = session.scalars(select(IPPool).order_by(IPPool.type, IPPool.prefix)).all()
    allocated = {
        pool_type: _allocated_networks(session, pool_type) for pool_type in _NETWORK_COLUMNS
    }
    return [(pool, _pool_usage(pool, allocated[pool.type])) for pool in pools]


def _pool_in_use(session: Session, pool: IPPool) -> bool:
    return any(n in pool.prefix for n in _allocated_networks(session, pool.type))


def _ensure_no_overlap(
    session: Session, prefix: netaddr.IPNetwork, exclude: IPPool | None = None
) -> None:
    for pool in session.scalars(select(IPPool)):
        if pool is not exclude and (prefix in pool.prefix or pool.prefix in prefix):
            raise IPPoolOverlapException(pool)
    # otherwise, addresses already used by hosts could be allocated
    for subnet in session.scalars(select(Subnet)):
        if prefix in subnet.address or subnet.address in prefix:
            raise IPPoolOverlapException(subnet)


def create_ip_pool(
    session: Session,
    pool_type: IPPoolType,
    prefix: netaddr.IPNetwork,
    slice_length: int,
    description: str | None,
    *,
    lower_offset: int = 0,
    upper_offset: int = 0,
) -> IPPool:
    """
    :raises IPPoolOverlapException: if the prefix overlaps with another pool or a subnet
    """
    _ensure_no_overlap(session, prefix)
    pool = IPPool(
        type=pool_type,
        prefix=prefix,
        slice_length=slice_length,
        lower_offset=lower_offset,
        upper_offset=upper_offset,
        description=description,
    )
    session.add(pool)
    session.flush()
    return pool


def edit_ip_pool(
    session: Session,
    pool: IPPool,
    prefix: netaddr.IPNetwork,
    slice_length: int,
    description: str | None,
    *,
    lower_offset: int,
    upper_offset: int,
) -> None:
    """Edit a pool.  Prefix and slice length can only be changed while it is unused.

    Changing the offsets does not affect slices already in use.

    :raises IPPoolInUseException: if changing prefix or slice length of a used pool
    :raises IPPoolOverlapException: if the new prefix overlaps with another pool or a subnet
    """
    # Check everything before changing anything: the queries would flush a half-edited pool,
    # whose offsets might not fit its old prefix.
    if prefix != pool.prefix or slice_length != pool.slice_length:
        if _pool_in_use(session, pool):
            raise IPPoolInUseException(pool)
        _ensure_no_overlap(session, prefix, exclude=pool)
    pool.prefix = prefix
    pool.slice_length = slice_length
    pool.lower_offset = lower_offset
    pool.upper_offset = upper_offset
    pool.description = description
    session.flush()


def delete_ip_pool(session: Session, pool: IPPool) -> None:
    """
    :raises IPPoolInUseException: if slices of the pool are still in use by user networks
    """
    if _pool_in_use(session, pool):
        raise IPPoolInUseException(pool)
    session.delete(pool)
    session.flush()
