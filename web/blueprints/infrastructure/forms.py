import netaddr
from pycroft.model.session import session
from flask_wtf import FlaskForm as Form
from sqlalchemy.orm import Query
from wtforms import Field, ValidationError
from wtforms.validators import DataRequired, IPAddress, NumberRange, Optional

from pycroft.model.net import VLAN
from pycroft.model.user_network import IPPoolType
from web.blueprints.facilities.forms import SelectRoomForm
from wtforms_widgets.fields.core import (
    IntegerField,
    QuerySelectField,
    QuerySelectMultipleField,
    SelectField,
    TextField,
)
from wtforms_widgets.fields.filters import empty_to_none, to_uppercase, to_lowercase


def vlan_query() -> Query[VLAN]:
    return session.query(VLAN).order_by(VLAN.vid)


class SwitchPortForm(Form):
    name = TextField(label="Name", validators=[DataRequired()], filters=[to_uppercase])
    patch_port = QuerySelectField(label="Patch-Port", get_label="name", allow_blank=True)
    default_vlans = QuerySelectMultipleField(
        label="Standard VLANs",
        get_label=lambda vlan: f"{vlan.name} ({vlan.vid})",
        query_factory=vlan_query,
        allow_blank=True,
        render_kw={"size": 25},
    )


class SwitchForm(SelectRoomForm):
    name = TextField(label="Name", validators=[DataRequired()], filters=[to_lowercase])
    management_ip = TextField(label="Management IP", validators=[DataRequired(), IPAddress()])


#: The offsets are stored as `integer`
MAX_OFFSET = 2**31 - 1

IP_POOL_TYPE_LABELS = {
    IPPoolType.PUBLIC_IPV4: "Öffentliche IPv4-Adressen",
    IPPoolType.PUBLIC_IPV6: "Öffentliche IPv6-Präfixe",
    IPPoolType.PRIVATE_IPV4: "Private IPv4-Präfixe",
}


class IPPoolForm(Form):
    type = SelectField(
        label="Typ", choices=list(IP_POOL_TYPE_LABELS.items()), validators=[DataRequired()]
    )
    # not called `prefix`: that would clash with the `prefix` argument of `Form.__init__`
    network = TextField(label="Präfix", validators=[DataRequired()])
    slice_length = IntegerField(
        label="Slice-Länge",
        description="Präfixlänge der vergebenen Blöcke, z.B. 32, 64 oder 24",
        validators=[DataRequired(), NumberRange(min=0, max=128)],
    )
    lower_offset = IntegerField(
        label="Reserviert am Anfang",
        description="So viele Slices am Anfang des Pools werden nicht automatisch vergeben."
        " Mit 1 bleibt bei öffentlichen IPv4-Adressen z.B. die .0 frei.",
        default=0,
        validators=[NumberRange(min=0, max=MAX_OFFSET)],
    )
    upper_offset = IntegerField(
        label="Reserviert am Ende",
        description="So viele Slices am Ende des Pools werden nicht automatisch vergeben.",
        default=0,
        validators=[NumberRange(min=0, max=MAX_OFFSET)],
    )
    description = TextField(label="Beschreibung", validators=[Optional()], filters=[empty_to_none])

    def validate_network(self, field: Field) -> None:
        try:
            prefix = netaddr.IPNetwork(field.data)
        except netaddr.AddrFormatError, ValueError, TypeError:
            raise ValidationError("Ungültiges Präfix.") from None
        if prefix.network != prefix.ip:
            raise ValidationError(f"Keine Netzadresse, gemeint ist vermutlich {prefix.cidr}.")
        expected_version = 6 if self.type.data == IPPoolType.PUBLIC_IPV6 else 4
        if prefix.version != expected_version:
            raise ValidationError(f"Für diesen Typ wird ein IPv{expected_version}-Präfix benötigt.")

    def validate_slice_length(self, field: Field) -> None:
        if self.type.data == IPPoolType.PUBLIC_IPV4 and field.data != 32:
            raise ValidationError("Öffentliche IPv4-Adressen werden als /32 vergeben.")
        max_length = 128 if self.type.data == IPPoolType.PUBLIC_IPV6 else 32
        if field.data > max_length:
            raise ValidationError(f"Maximal /{max_length}.")
        try:
            prefixlen = self.prefix_network.prefixlen
        except netaddr.AddrFormatError, ValueError, TypeError:
            return
        if field.data < prefixlen:
            raise ValidationError("Die Slices dürfen nicht größer als das Präfix sein.")

    def validate_upper_offset(self, field: Field) -> None:
        if self.lower_offset.data is None or field.data is None or self.slice_length.data is None:
            return
        if self.slice_length.errors:
            return  # might be huge, which would make the calculation below crash
        try:
            prefixlen = self.prefix_network.prefixlen
        except netaddr.AddrFormatError, ValueError, TypeError:
            return
        if self.lower_offset.data + field.data >= 2 ** (self.slice_length.data - prefixlen):
            raise ValidationError("Mindestens ein Slice des Pools muss übrig bleiben.")

    @property
    def prefix_network(self) -> netaddr.IPNetwork:
        return netaddr.IPNetwork(self.network.data or "")
