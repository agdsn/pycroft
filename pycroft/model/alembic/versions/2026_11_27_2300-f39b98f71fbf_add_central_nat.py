"""add central nat

Adds `ip_pool`, `user_network`, the room column `central_nat`, the view
`central_nat_network`, and constraint triggers ensuring that a central NAT room has
at most one resident.

Revision ID: f39b98f71fbf
Revises: a0fd5bf93d1d
Create Date: 2026-11-27 23:00:00.000000+00:00

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = "f39b98f71fbf"
down_revision = "a0fd5bf93d1d"
branch_labels = None
depends_on = None


def upgrade():
    ip_pool_type = postgresql.ENUM(
        "public_ipv4", "public_ipv6", "private_ipv4", name="ip_pool_type", create_type=False
    )
    ip_pool_type.create(op.get_bind(), checkfirst=False)

    op.create_table(
        "ip_pool",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("type", ip_pool_type, nullable=False),
        sa.Column("prefix", postgresql.INET(), nullable=False),
        sa.Column("slice_length", sa.Integer(), nullable=False),
        sa.Column("lower_offset", sa.Integer(), server_default="0", nullable=False),
        sa.Column("upper_offset", sa.Integer(), server_default="0", nullable=False),
        sa.Column("description", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("prefix = network(prefix)", name="ip_pool_prefix_is_network"),
        sa.CheckConstraint("masklen(prefix) <= slice_length", name="ip_pool_slice_fits_prefix"),
        sa.CheckConstraint(
            "(type = 'public_ipv4' AND family(prefix) = 4 AND slice_length = 32)"
            " OR (type = 'public_ipv6' AND family(prefix) = 6 AND slice_length <= 128)"
            " OR (type = 'private_ipv4' AND family(prefix) = 4 AND slice_length <= 32)",
            name="ip_pool_type_matches_prefix",
        ),
        sa.CheckConstraint(
            "lower_offset >= 0 AND upper_offset >= 0"
            " AND lower_offset::numeric + upper_offset < power(2::numeric, slice_length - masklen(prefix))",
            name="ip_pool_offsets_fit_prefix",
        ),
        postgresql.ExcludeConstraint(
            ("prefix", "&&"),
            using="gist",
            ops={"prefix": "inet_ops"},
            name="ip_pool_prefix_excl",
        ),
    )

    op.create_table(
        "user_network",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("room_id", sa.Integer(), nullable=True),
        sa.Column("public_ipv4", postgresql.INET(), nullable=False),
        sa.Column("public_ipv6_prefix", postgresql.INET(), nullable=False),
        sa.Column("private_ipv4_prefix", postgresql.INET(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["room_id"], ["room.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("room_id"),
        sa.UniqueConstraint("public_ipv4"),
        sa.CheckConstraint(
            "family(public_ipv4) = 4 AND masklen(public_ipv4) = 32",
            name="user_network_public_ipv4_check",
        ),
        sa.CheckConstraint(
            "family(public_ipv6_prefix) = 6 AND public_ipv6_prefix = network(public_ipv6_prefix)",
            name="user_network_public_ipv6_prefix_check",
        ),
        sa.CheckConstraint(
            "family(private_ipv4_prefix) = 4"
            " AND private_ipv4_prefix = network(private_ipv4_prefix)",
            name="user_network_private_ipv4_prefix_check",
        ),
        postgresql.ExcludeConstraint(
            ("public_ipv6_prefix", "&&"),
            using="gist",
            ops={"public_ipv6_prefix": "inet_ops"},
            name="user_network_public_ipv6_prefix_excl",
        ),
        postgresql.ExcludeConstraint(
            ("private_ipv4_prefix", "&&"),
            using="gist",
            ops={"private_ipv4_prefix": "inet_ops"},
            name="user_network_private_ipv4_prefix_excl",
        ),
    )
    op.create_index(op.f("ix_user_network_user_id"), "user_network", ["user_id"], unique=False)

    op.add_column(
        "room",
        sa.Column("central_nat", sa.Boolean(), server_default=sa.false(), nullable=False),
    )

    op.execute("""
        CREATE OR REPLACE FUNCTION room_central_nat_single_user() RETURNS trigger
        VOLATILE STRICT LANGUAGE plpgsql AS $$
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
        $$
    """)
    for name, table, events in (
        ("user_central_nat_single_user_trigger", '"user"', "INSERT OR UPDATE OF room_id"),
        ("room_central_nat_single_user_trigger", "room", "UPDATE OF central_nat"),
    ):
        op.execute(f"""
            CREATE CONSTRAINT TRIGGER {name}
            AFTER {events} ON {table}
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE PROCEDURE room_central_nat_single_user()
        """)

    op.execute("""
        CREATE VIEW central_nat_network AS
        SELECT
            10000000 + room.id AS isid,
            1000 + room.id / 1000 AS qinq_outer,
            1000 + room.id % 1000 AS qinq_inner,
            un.public_ipv4,
            un.public_ipv6_prefix,
            un.private_ipv4_prefix,
            CASE
                WHEN access.granted THEN NULL
                WHEN access.violation THEN 'violation'
                WHEN access.payment_in_default THEN 'payment_in_default'
                WHEN access.denied THEN 'blocked'
                ELSE 'no_network_access'
            END AS blocked_reason
        FROM user_network un
        JOIN room ON room.id = un.room_id
        LEFT JOIN (
            SELECT
                user_id,
                bool_or(property_name = 'network_access' AND NOT denied) AS granted,
                bool_or(property_name = 'network_access' AND denied) AS denied,
                bool_or(property_name = 'violation' AND NOT denied) AS violation,
                bool_or(property_name = 'payment_in_default' AND NOT denied)
                    AS payment_in_default
            FROM current_property
            GROUP BY user_id
        ) access ON access.user_id = un.user_id
        WHERE room.central_nat
    """)


def downgrade():
    op.execute("DROP VIEW IF EXISTS central_nat_network")

    for name, table in (
        ("user_central_nat_single_user_trigger", '"user"'),
        ("room_central_nat_single_user_trigger", "room"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
    op.execute("DROP FUNCTION IF EXISTS room_central_nat_single_user()")

    op.drop_column("room", "central_nat")

    op.drop_index(op.f("ix_user_network_user_id"), table_name="user_network")
    op.drop_table("user_network")
    op.drop_table("ip_pool")
    sa.Enum(name="ip_pool_type").drop(op.get_bind(), checkfirst=False)
