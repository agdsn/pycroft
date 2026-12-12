from __future__ import annotations
# Copyright (c) 2015 The Pycroft Authors. See the AUTHORS file.
# This file is part of the Pycroft project and licensed under the terms of
# the Apache License, Version 2.0. See the LICENSE file for details.


import netaddr
from flask import url_for
from flask_wtf import FlaskForm as Form
from markupsafe import escape, Markup
from sqlalchemy import select
from sqlalchemy.orm import Query
from wtforms import Field
from wtforms.validators import Regexp, ValidationError, DataRequired, Email, Optional

from pycroft.helpers.utc import DateTimeTz
from pycroft.model.session import session
from wtforms_widgets.fields.core import (
    TextField,
    TextAreaField,
    BooleanField,
    QuerySelectField,
    QuerySelectMultipleField,
    DateField,
    IntegerField,
    TimeField,
)
from wtforms_widgets.fields.custom import LazyLoadSelectField, MacField
from wtforms_widgets.fields.filters import empty_to_none, to_lowercase
from wtforms_widgets.fields.validators import OptionalIf, MacAddress

from pycroft.helpers import utc
from pycroft.lib.user import find_similar_users
from pycroft.lib.user_network import get_network_in
from pycroft.model.address import Address
from pycroft.model.facilities import Room
from pycroft.model.user import PropertyGroup, User
from web.blueprints.facilities.forms import building_query, SelectRoomForm, CreateAddressForm
from web.blueprints.helpers.host import UniqueMac
from web.blueprints.properties.forms import property_group_query, property_group_user_create_query
from web.form.fields import DateOrDefaultField
from web.form.widgets import UserIDField
from ..helpers.form import confirmable_div, ConfirmCheckboxField, iter_prefixed_field_names


def group_query() -> Query[PropertyGroup]:
    return session.query(PropertyGroup).order_by(PropertyGroup.name)


def validate_unique_login(form: Form, field: Field) -> None:
    if User.q.filter_by(login=field.data).first():
        raise ValidationError("Nutzerlogin schon vergeben!")


class UniqueName:
    """Checks whether the name of a user in a given building is unique.

    If the form misses one of the fields ``room_number``, ``level``, ``building``,
    this validator is effectively disabled.

    :param force_field: The name of the “do it anyway” checkbox field
    """

    def __init__(self, force_field: str | None = "force") -> None:
        self.force_field = force_field
        self.building_field = "building"
        self.level_field = "level"
        self.room_number_field = "room_number"
        self.ratio = 0.6

    def force_set(self, form: Form) -> bool:
        return bool(
            self.force_field
            and hasattr(form, self.force_field)
            and getattr(form, self.force_field).data
        )

    def try_get_room(self, form: Form) -> Room | None:
        try:
            number = getattr(form, self.room_number_field).data
            level = getattr(form, self.level_field).data
            building = getattr(form, self.building_field).data
        except AttributeError:
            return None

        # TODO this should be a lib function!
        return session.scalar(select(Room).filter_by(number=number, level=level, building=building))

    def __call__(self, form: Form, field: Field) -> None:
        if self.force_set(form):
            return
        if (room := self.try_get_room(form)) is None:
            return
        if not (
            conflicting_inhabitants := find_similar_users(
                name=field.data, room=room, ratio=self.ratio
            )
        ):
            return

        user_links = ", ".join(
            f"""<a target="_blank" href="{url_for("user.user_show", user_id=user.id)}"/>
                  {escape(user.name)}
                </a>"""
            for user in conflicting_inhabitants
        )
        raise ValidationError(
            Markup(
                f"{confirmable_div(self.force_field)}"
                f"* Ähnliche Benutzer existieren bereits in diesem Zimmer:"
                f"<br/>Nutzer: {user_links}</div>"
            )
        )


class UniqueEmail:
    """Checks whether a given email is unique, i.e. already assigned to some user.

    :param force_field: The name of the “do it anyway” checkbox field
    """

    def __init__(self, force_field: str | None = "force") -> None:
        self.force_field = force_field

    def force_set(self, form: Form) -> bool:
        return bool(
            self.force_field
            and hasattr(form, self.force_field)
            and getattr(form, self.force_field).data
        )

    @staticmethod
    def get_conflicting_users(email: str) -> list[User]:
        return session.query(User).filter_by(email=email).all()

    def __call__(self, form: Form, field: Field) -> None:
        if self.force_set(form):
            return
        if not (conflicting_users := self.get_conflicting_users(field.data)):
            return

        user_links = ", ".join(
            f"""<a target="_blank" href="{url_for("user.user_show", user_id=user.id)}"/>
                {escape(user.name)}</a>"""
            for user in conflicting_users
        )
        raise ValidationError(
            Markup(
                f"{confirmable_div(self.force_field)}* E-Mail bereits in Verwendung!"
                f"<br/>Nutzer:{user_links}</div>"
            )
        )


def central_nat_residents_notice(room: Room | None, user: User | None = None) -> Markup | None:
    """Notice that `user` moving into `room` will affect other users, if it does.

    Only one user can live in a central NAT room, so moving in moves out the previous
    residents (see :func:`pycroft.lib.user.lifecycle._move_out_other_residents`).
    A network of someone living elsewhere is deleted
    (see :func:`pycroft.lib.user_network.ensure_user_network`).

    :param user: The user moving in, if they already exist
    """
    if room is None or not room.central_nat:
        return None
    residents = [u for u in session.scalars(select(User).filter_by(room=room)) if u != user]
    network = get_network_in(session, room)

    def link(u: User) -> str:
        return (
            f"""<a target="_blank" href="{url_for("user.user_show", user_id=u.id)}">"""
            f"{escape(u.name)}</a>"
        )

    notices = []
    if residents:
        notices.append(
            f"In diesem Zimmer wohnt bereits {', '.join(link(u) for u in residents)}."
            "<br/>Bisherige Bewohner werden beim Einzug automatisch ausgezogen."
            " Ihre Mitgliedschaft bleibt bestehen; sie werden per E-Mail"
            " an eine mögliche Kündigung erinnert."
        )
    if network is not None and network.user not in (user, *residents):
        notices.append(
            f"In diesem Zimmer ist das Netz {network.public_ipv4} von {link(network.user)} aktiv."
            " Es wird beim Einzug gelöscht."
        )
    return Markup("Zentrales NAT: " + "<br/>".join(notices)) if notices else None


def validate_central_nat_residents(form: UserMoveForm | UserCreateForm) -> None:
    """Show the :func:`central_nat_residents_notice` for the selected room.

    It has to be confirmed via the “do it anyway” checkbox.
    """
    if form.force.data:
        return
    user = form.user if isinstance(form, UserMoveForm) else None
    if notice := central_nat_residents_notice(UniqueName().try_get_room(form), user):
        raise ValidationError(Markup(f"{confirmable_div(form.force.name)}* {notice}</div>"))


class UserSearchForm(Form):
    id = TextField("Nutzer-ID")
    name = TextField("Name")
    login = TextField("Unix-Login")
    mac = MacField("MAC-Adresse")
    ip_address = TextField("IP-Adresse")
    property_group_id = QuerySelectField(
        "Eigenschaftsgruppe",
        get_label="name",
        query_factory=property_group_query,
        allow_blank=True,
        blank_text="<Eigenschaftsgruppe>",
    )
    building_id = QuerySelectField(
        "Wohnheim",
        get_label="short_name",
        query_factory=building_query,
        allow_blank=True,
        blank_text="<Wohnheim>",
    )
    email = TextField("E-Mail")
    person_id = TextField("Debitorennummer")


class UserResetPasswordForm(Form):
    pass


class UserEditForm(Form):
    name = TextField("Name", [DataRequired(message="Name wird benötigt!")])
    email = TextField("E-Mail", [Optional(), Email("E-Mail-Adresse ist ungültig!")])
    email_forwarded = BooleanField("E-Mail Weiterleitung", default=True)
    birthdate = DateField("Geburtsdatum", [Optional()])
    person_id = IntegerField("Debitorennummer", [Optional()], filters=[empty_to_none])


class UserEditAddressForm(CreateAddressForm):
    def set_defaults_from_adress(self, address: Address) -> None:
        self.address_street.data = address.street
        self.address_number.data = address.number
        self.address_zip_code.data = address.zip_code
        self.address_city.data = address.city
        self.address_state.data = address.state
        self.address_country.data = address.country


class UserMoveForm(SelectRoomForm):
    #: The user to be moved
    user: User | None = None

    comment = TextAreaField(
        "Kommentar",
        description="Wenn gegeben Referenz zum Ticket",
        render_kw={"placeholder": "ticket#<TicketNr> / <TicketNr> / ticket:<ticketId>"},
    )
    now = BooleanField("Sofort", default=False)
    when = DateField("Umzug am", [OptionalIf("now")])
    when_time = TimeField(
        "Genaue Zeit",
        [Optional()],
        description="Optional. In UTC angeben.",
        render_kw={"placeholder": "hh:mm"},
    )

    force = ConfirmCheckboxField("* Hinweise ignorieren")

    def validate_room_number(self, field: Field) -> None:
        validate_central_nat_residents(self)

    def get_execution_time(self, now: DateTimeTz) -> DateTimeTz:
        if self.now.data:
            return now
        assert self.when.data, "`now` checkbox deselected but no date given!"
        return utc.combine_or_midnight(self.when.data, self.when_time.data)


class UserBaseDataForm(Form):
    name = TextField("Name", [DataRequired(message="Name wird benötigt!"), UniqueName()])

    login = TextField(
        "Login",
        [
            DataRequired(message="Login wird benötigt!"),
            Regexp(regex=User.login_regex_ci, message="Login ist ungültig!"),
            validate_unique_login,
        ],
        filters=[to_lowercase],
    )
    email = TextField(
        "E-Mail", [Email(message="E-Mail ist ungueltig!"), Optional()], filters=[empty_to_none]
    )


class UserCreateForm(UserBaseDataForm, SelectRoomForm):
    birthdate = DateField("Geburtsdatum", [OptionalIf("mac", invert=True)])
    mac = MacField("MAC", [Optional(), MacAddress(message="MAC ist ungültig!"), UniqueMac()])
    property_groups = QuerySelectMultipleField(
        "Gruppen", get_label="name", query_factory=property_group_user_create_query
    )
    annex = ConfirmCheckboxField("Host annektieren")
    force = ConfirmCheckboxField("* Hinweise ignorieren")

    _order = ("name", "building", "level", "room_number")

    def validate_room_number(self, field: Field) -> None:
        validate_central_nat_residents(self)


class NonResidentUserCreateForm(UserBaseDataForm, CreateAddressForm):
    """User creation form for non-resident folks.

    Does not contain mac, since created hosts would not have a room set, anyway.
    If necessary, a device can be created afterwards.
    """

    birthdate = DateField("Geburtsdatum")
    property_groups = QuerySelectMultipleField(
        "Gruppen", get_label="name", query_factory=property_group_user_create_query
    )

    _order = (
        "name",
        "login",
        *iter_prefixed_field_names(CreateAddressForm, "address_"),
        "email",
        "birthdate",
        "property_groups",
    )


class PreMemberEditForm(UserBaseDataForm, SelectRoomForm):
    # overrides `email` from UserBaseDataForm
    email = TextField(
        "E-Mail",
        [
            DataRequired("Mitgliedschaftsanfragen benötigen E-Mail"),
            Email(message="E-Mail ist ungueltig!"),
        ],
        filters=[empty_to_none],
    )
    birthdate = DateField("Geburtsdatum", [DataRequired("Das Geburtsdatum wird benötigt!")])
    move_in_date = DateField("Einzugsdatum", [Optional()])
    person_id = IntegerField("Debitorennummer", [Optional()], filters=[empty_to_none])

    force = ConfirmCheckboxField("* Hinweise ignorieren")

    _order = ("name", "building", "level", "room_number")


class PreMemberDenyForm(Form):
    reason = TextAreaField("Begründung", [Optional()], filters=[empty_to_none])
    inform_user = BooleanField("Nutzer per E-Mail informieren", [Optional()], default=True)


class PreMemberMergeForm(Form):
    user_id = UserIDField("User-ID", [DataRequired("Nutzer-ID erforderlich!")])


class PreMemberMergeConfirmForm(Form):
    merge_name = BooleanField("Name", [Optional()], default=True)
    merge_email = BooleanField("E-Mail", [Optional()], default=True)
    merge_person_id = BooleanField("Debitorennummer", [Optional()], default=True)
    merge_room = BooleanField("Einzug/Umzug", [Optional()], default=True)
    merge_password = BooleanField("Passwort aus der Registrierung", [Optional()], default=False)
    merge_birthdate = BooleanField("Geburtsdatum", [Optional()], default=False)


class UserMoveInForm(UserMoveForm):
    now = BooleanField("Sofort", default=False)
    when = DateField("Einzug am", [OptionalIf("now")])
    birthdate = DateField("Geburtsdatum", [OptionalIf("mac", invert=True)])
    mac = MacField("MAC", [Optional()])
    begin_membership = BooleanField("Mitgliedschaft beginnen", [Optional()])


class UserLogEntry(Form):
    message = TextAreaField("", [DataRequired()])


class OptionallyDirectBeginDateForm(Form):
    now = BooleanField("Sofort", default=False)
    date = DateField("Beginn", [OptionalIf("now")])


class UserAddGroupMembership(Form):
    group = QuerySelectField("Gruppe", get_label="name", query_factory=group_query)
    begins_at = DateOrDefaultField(
        "Beginn",
        default_label=Markup("Sofort"),
        date_label=Markup('<i class="fa fa-right-from-bracket fa-sm mx-1"></i> Am…'),
    )
    ends_at = DateOrDefaultField(
        "Ende",
        default_label=Markup("Unbegrenzt"),
        date_label=Markup('<i class="fa fa-right-to-bracket fa-sm mx-1"></i> Zum…'),
    )


class UserEditGroupMembership(Form):
    begins_at = DateField("Beginn", [DataRequired()])
    ends_at = DateOrDefaultField(
        "Ende",
        default_label=Markup("Unbegrenzt"),
        date_label=Markup('<i class="fa fa-right-to-bracket fa-sm mx-1"></i> Zum…'),
    )


class UserSuspendForm(Form):
    ends_at = DateOrDefaultField(
        "Ende",
        default_label=Markup("Unbegrenzt"),
        date_label=Markup('<i class="fa fa-right-to-bracket fa-sm mx-1"></i> Zum…'),
    )
    reason = TextAreaField("Grund", [DataRequired()])
    violation = BooleanField("Verstoß")


class UserMoveOutForm(Form):
    when = DateOrDefaultField(
        "Auszug am",
        default_label="Sofort",
        date_label=Markup('<i class="fa-regular fa-calendar fa-sm mx-1"></i> Zum…'),
    )
    comment = TextAreaField("Kommentar")
    end_membership = BooleanField("Mitgliedschaft/Extern beenden", [Optional()])


def at_least_one_required(form: Form, field: Field) -> None:
    if not field.data:
        raise ValidationError("Mindestens eine Gruppe muss ausgewählt werden!")


class GroupMailForm(Form):
    groups = QuerySelectMultipleField(
        "Gruppen",
        get_label="name",
        query_factory=group_query,
        validators=[at_least_one_required],
        default=[],
    )
    buildings = QuerySelectMultipleField(
        "Wohnheime",
        get_label="short_name",
        query_factory=building_query,
        allow_blank=True,
        blank_text="<Wohnheim>",
        default=[],
    )
    subject = TextField("Betreff", [DataRequired()])
    body_plain = TextAreaField(
        "E-Mail (plaintext)",
        [DataRequired()],
        description="Verfügbar: {name}, {login}, {id}, {email}, "
        "{email_internal}, {room_short}, {swdd_person_id}",
    )
    confirm = BooleanField("Bestätigung", [DataRequired()], default=False)


def _parse_network(field: Field, *, version: int, host: bool = False) -> None:
    """Validate `field.data` as an IPv`version` prefix (or single address if `host`)."""
    if not field.data:
        return
    try:
        value = netaddr.IPAddress(field.data) if host else netaddr.IPNetwork(field.data)
    except netaddr.AddrFormatError, ValueError, TypeError:
        raise ValidationError(
            f"Keine gültige IPv{version}-{'Adresse' if host else 'Präfix-Angabe'}."
        ) from None
    if value.version != version:
        raise ValidationError(f"IPv{version} erwartet.")


class UserNetworkEditForm(SelectRoomForm):
    pass


class UserNetworkCreateForm(SelectRoomForm):
    # overrides the room fields from `SelectRoomForm`: the room is optional
    building = QuerySelectField(
        "Wohnheim (optional)",
        get_label="short_name",
        query_factory=building_query,
        allow_blank=True,
        blank_text="Kein Raum (Reserve)",
        description="Raum mit zentralem NAT, in dem das Netz aktiv ist."
        " Ohne Raum wird es als Reserve angelegt.",
    )
    level = LazyLoadSelectField(
        "Etage",
        coerce=int,
        choices=[],
        conditions=["building"],
        data_endpoint="facilities.json_levels",
    )
    room_number = LazyLoadSelectField(
        "Raumnummer",
        coerce=str,
        choices=[],
        conditions=["building", "level"],
        data_endpoint="facilities.json_rooms",
    )
    public_ipv4 = TextField(
        "Öffentliche IPv4-Adresse (optional)",
        description="z.B. 141.30.30.5",
        filters=[empty_to_none],
        render_kw={"placeholder": "automatisch aus den IP-Pools"},
    )
    public_ipv6_prefix = TextField(
        "Öffentliches IPv6-Präfix (optional)",
        description="z.B. 2a02:2121:2131:5::/64",
        filters=[empty_to_none],
        render_kw={"placeholder": "automatisch aus den IP-Pools"},
    )
    private_ipv4_prefix = TextField(
        "Privates IPv4-Präfix (optional)",
        description="z.B. 100.64.5.0/24",
        filters=[empty_to_none],
        render_kw={"placeholder": "automatisch aus den IP-Pools"},
    )

    def validate_public_ipv4(self, field: Field) -> None:
        _parse_network(field, version=4, host=True)

    def validate_public_ipv6_prefix(self, field: Field) -> None:
        _parse_network(field, version=6)

    def validate_private_ipv4_prefix(self, field: Field) -> None:
        _parse_network(field, version=4)
