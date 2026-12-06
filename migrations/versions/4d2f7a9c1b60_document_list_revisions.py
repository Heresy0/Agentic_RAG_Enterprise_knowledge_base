"""创建文档列表版本表。"""

from alembic import op
import sqlalchemy as sa


revision = "4d2f7a9c1b60"
down_revision = "e9b2d4f60713"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_list_revisions",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("knowledge_base_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "knowledge_base_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.id"],
            name="fk_document_list_revisions_knowledge_base",
            ondelete="CASCADE",
        ),
    )

    if op.get_bind().dialect.name != "postgresql":
        return

    op.execute("""
        CREATE FUNCTION refresh_document_list_revision()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            old_tenant uuid;
            old_kb uuid;
            new_tenant uuid;
            new_kb uuid;
        BEGIN
            IF TG_TABLE_NAME = 'knowledge_bases' THEN
                INSERT INTO document_list_revisions (
                    tenant_id, knowledge_base_id, revision
                )
                VALUES (NEW.tenant_id, NEW.id, gen_random_uuid());
                RETURN NULL;
            END IF;

            IF TG_OP <> 'INSERT' THEN
                old_tenant := OLD.tenant_id;
                old_kb := OLD.knowledge_base_id;
            END IF;

            IF TG_OP <> 'DELETE' THEN
                new_tenant := NEW.tenant_id;
                new_kb := NEW.knowledge_base_id;
            END IF;

            UPDATE document_list_revisions
            SET revision = gen_random_uuid()
            WHERE (tenant_id, knowledge_base_id) IN (
                (old_tenant, old_kb),
                (new_tenant, new_kb)
            );

            RETURN NULL;
        END;
        $$
    """)

    op.execute("""
        CREATE TRIGGER knowledge_bases_init_list_revision
        AFTER INSERT ON knowledge_bases
        FOR EACH ROW EXECUTE FUNCTION refresh_document_list_revision()
    """)

    op.execute("""
        CREATE TRIGGER documents_refresh_list_revision
        AFTER INSERT OR UPDATE OR DELETE ON documents
        FOR EACH ROW EXECUTE FUNCTION refresh_document_list_revision()
    """)

    op.execute("""
        INSERT INTO document_list_revisions (
            tenant_id, knowledge_base_id, revision
        )
        SELECT tenant_id, id, gen_random_uuid()
        FROM knowledge_bases
        ON CONFLICT (tenant_id, knowledge_base_id) DO NOTHING
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER documents_refresh_list_revision ON documents"
        )
        op.execute(
            "DROP TRIGGER knowledge_bases_init_list_revision ON knowledge_bases"
        )
        op.execute("DROP FUNCTION refresh_document_list_revision()")

    op.drop_table("document_list_revisions")