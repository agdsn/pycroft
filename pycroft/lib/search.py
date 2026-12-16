"""
pycroft.lib.search
~~~~~~~~~~~~~~~~~~
"""

from pycroft.model.session import session
import re
from ipaddress import IPv4Address, IPv6Address

from sqlalchemy import ColumnElement, or_, func, cast, Text
from sqlalchemy.orm import Query

from pycroft.helpers.net import mac_regex, is_ip_address
from pycroft.model.facilities import Room
from pycroft.model.host import Host, Interface, IP
from pycroft.model.user import User, Membership, PropertyGroup
from pycroft.model.user_network import UserNetwork


def user_has_ip(ip_address: str | IPv4Address | IPv6Address) -> ColumnElement[bool]:
    """Whether a :class:`User` uses the public IP address, be it for a host or (central NAT)
    as part of a :class:`UserNetwork`."""
    return or_(
        User.hosts.any(Host.ips.any(IP.address == ip_address)),
        User.networks.any(
            or_(
                UserNetwork.public_ipv4 == ip_address,
                UserNetwork.public_ipv6_prefix.bool_op(">>=")(ip_address),
            )
        ),
    )


def user_search_query(
    user_id: int | None = None,
    name: str | None = None,
    login: str | None = None,
    mac: str | None = None,
    ip_address: str | None = None,
    property_group_id: int | None = None,
    building_id: int | None = None,
    email: str | None = None,
    person_id: int | None = None,
    query: str | None = None,
) -> Query[User]:
    result = session.query(User)
    if user_id is not None:
        result = result.filter(User.id == int(user_id))
    if email:
        result = result.filter(User.email.ilike(f"%{email}%"))
    if person_id is not None:
        result = result.filter(User.swdd_person_id == person_id)
    if name:
        result = result.filter(User.name.ilike(f"%{name}%"))
    if login:
        result = result.filter(User.login.ilike(f"%{login}%"))
    if mac:
        result = result.join(User.hosts).join(Host.interfaces).filter(Interface.mac == mac)
    if ip_address:
        result = result.filter(user_has_ip(ip_address))

    if property_group_id is not None:
        result = (
            result.join(Membership)
            .filter(Membership.active_during.contains(func.current_timestamp()))
            .join(PropertyGroup, PropertyGroup.id == Membership.group_id)
            .filter(PropertyGroup.id == property_group_id)
        )

    if building_id is not None:
        result = result.join(User.room).filter(Room.building_id == building_id)

    if query:
        query = query.strip()

        if re.match(mac_regex, query):
            result = result.join(User.hosts).join(Host.interfaces).filter(Interface.mac == query)
        elif is_ip_address(query):
            result = result.filter(user_has_ip(query))
        else:
            result = result.filter(
                or_(
                    func.lower(User.name).like(func.lower(f"%{query}%")),
                    func.lower(User.login).like(func.lower(f"%{query}%")),
                    cast(User.id, Text).like(f"{query}%"),
                    cast(User.swdd_person_id, Text) == query,
                    cast(User.email, Text) == query,
                )
            )
    return result
