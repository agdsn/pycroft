import typing as t

from flask import url_for
from flask_login import current_user
from pydantic import BaseModel, ConfigDict

from web.table.lazy_join import HasDunderStr, lazy_join
from web.table.table import (
    BootstrapTable,
    Column,
    LinkColumn,
    BtnColumn,
    button_toolbar,
    LinkColResponse,
    BtnColResponse,
)


def no_inf_change() -> bool:
    return not current_user.has_property("infrastructure_change")


class SubnetTable(BootstrapTable):
    id = Column("#")
    description = Column("Beschreibung")
    address = Column("IP")
    gateway = Column("Gateway")
    reserved = Column(
        "Reservierte Adressen", formatter="table.listFormatter", sortable=False, escape=False
    )
    free_ips_formatted = Column(
        "Freie IPs",
        col_args={
            "data-sort-name": "free_ips",
        },
    )


class SubnetRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    description: str | None = None
    address: str
    gateway: str
    reserved: list[str]
    free_ips: str  # the sort name
    free_ips_formatted: str


class SwitchTable(BootstrapTable):
    id = Column("#")
    name = LinkColumn("Name")
    ip = Column("Management IP")
    edit_link = BtnColumn("Editieren", width=1, hide_if=no_inf_change)
    delete_link = BtnColumn("Löschen", width=1, hide_if=no_inf_change)

    @property
    @t.override
    def toolbar(self) -> HasDunderStr | None:
        if not current_user.has_property("infrastructure_change"):
            return None

        return button_toolbar("Switch", url_for(".switch_create"))


class SwitchRow(BaseModel):
    id: int
    name: LinkColResponse
    ip: str
    edit_link: BtnColResponse
    delete_link: BtnColResponse


class VlanTable(BootstrapTable):
    id = Column("#")
    name = Column("Name")
    vid = Column("VID")


class VlanRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    vid: int


class PortTable(BootstrapTable):
    class Meta:  # ty: ignore[invalid-attribute-override]
        table_args = {
            "data-sort-name": "switchport_name",
        }

    @t.override
    def __init__(  # ty: ignore[invalid-method-override]
        self, *, switch_id: int, switch_room_id: int, **kw: t.Any
    ) -> None:
        super().__init__(**kw)
        self.switch_id = switch_id
        self.switch_room_id = switch_room_id

    switchport_name = Column("Name", width=2, col_args={"data-sorter": "table.sortPort"})
    patchport_name = Column("→ Patchport", width=2, col_args={"data-sorter": "table.sortPatchPort"})
    room = LinkColumn("→ Raum", width=8)
    central_nat = Column("Zentrales NAT", width=1, formatter="table.booleanFormatter", escape=False)
    isid = Column("I-SID", width=1)
    edit_link = BtnColumn("Editieren", hide_if=no_inf_change)
    delete_link = BtnColumn("Löschen", hide_if=no_inf_change)

    @property
    @lazy_join
    @t.override
    def toolbar(self) -> t.Iterator[HasDunderStr | None]:
        if no_inf_change():
            return None

        yield from button_toolbar(
            "Switch-Port",
            url_for(".switch_port_create", switch_id=self.switch_id),
        )
        yield from button_toolbar(
            "Patch-Port",
            url_for("facilities.patch_port_create", switch_room_id=self.switch_room_id),
        )


class PortRow(BaseModel):
    switchport_name: str
    patchport_name: str | None = None
    room: LinkColResponse | None = None
    central_nat: bool
    isid: int | None = None
    edit_link: BtnColResponse
    delete_link: BtnColResponse


class IPPoolTable(BootstrapTable):
    """The pools of one type (one table per tab on the IP pool page)."""

    @t.override
    def __init__(self, *, pool_type: str, **kw: t.Any) -> None:  # ty: ignore[invalid-method-override]
        super().__init__(**kw)
        self.pool_type = pool_type

    id = Column("#")
    prefix = Column("Präfix")
    slice_length = Column("Slice")
    offsets = Column("Reserviert (Anfang / Ende)")
    usage = Column("Belegt", col_args={"data-sort-name": "used"})
    description = Column("Beschreibung")
    edit_link = BtnColumn("Editieren", width=1, hide_if=no_inf_change)
    delete_link = BtnColumn("Löschen", width=1, hide_if=no_inf_change)

    @property
    @t.override
    def toolbar(self) -> HasDunderStr | None:
        if no_inf_change():
            return None

        return button_toolbar("IP-Pool", url_for(".ip_pool_create", type=self.pool_type))


class IPPoolRow(BaseModel):
    id: int
    prefix: str
    slice_length: str
    offsets: str
    used: int  # the sort name
    usage: str
    description: str | None = None
    edit_link: BtnColResponse
    delete_link: BtnColResponse
