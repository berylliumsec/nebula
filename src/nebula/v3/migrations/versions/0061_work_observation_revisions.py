"""Keep cheap, transactional invalidation markers for the Work observer.

Triggers also see writes from retained workers. The existing read projection
still produces every published cursor, including the first one after upgrade.
"""

from alembic import op
import sqlalchemy as sa

revision = "0061_work_observation_revisions"
down_revision = "0060_chat_message_sequence"
branch_labels = None
depends_on = None

_KINDS = "'engagements', 'work_items', 'work_updates', 'chat_sessions', 'chat_turns'"


def upgrade() -> None:
    # Keep the same relational schema on both sides of an offline DB copy.
    op.create_table(
        "work_observation_revisions",
        sa.Column("project_id", sa.String(200), primary_key=True),
        sa.Column("revision", sa.BigInteger, nullable=False),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
    CREATE FUNCTION nebula_work_observed_session_fields(e entities)
    RETURNS jsonb LANGUAGE plpgsql STABLE STRICT AS $$
    BEGIN
      RETURN jsonb_build_array(e.kind, e.id, e.engagement_id, e.created_at,
        substr(e.payload->>'title', 1, 300),
        substr((e.payload->'metadata'->'temporary_assistant')::text, 1, 512),
        substr((e.payload->'metadata'->'side_chat')::text, 1, 512),
        json_typeof(e.payload->'metadata'->'subagent_id'));
    EXCEPTION WHEN untranslatable_character THEN
      -- PostgreSQL json can store an escaped NUL or surrogate that extraction
      -- refuses. Preserve the write and conservatively invalidate Work.
      RETURN NULL;
    END
    $$
    """)
    op.execute("""
    CREATE FUNCTION nebula_work_observed_fields(e entities)
    RETURNS jsonb LANGUAGE sql STABLE STRICT AS $$
      SELECT CASE
        WHEN e.kind IN ('engagements', 'work_items', 'work_updates') THEN
          jsonb_build_array(e.kind, e.id, e.engagement_id, e.created_at, e.revision)
        WHEN e.kind = 'chat_sessions' THEN nebula_work_observed_session_fields(e)
        WHEN e.kind = 'chat_turns' AND (
          e.chat_turn_status IN ('queued', 'routing', 'waiting_approval',
                                 'waiting_callback', 'finalizing') OR
          (e.chat_turn_status = 'interrupted' AND e.chat_turn_recovery_visible IS TRUE)
        ) THEN jsonb_build_array(e.kind, e.id, e.engagement_id, e.created_at,
          e.chat_session_id, e.chat_turn_status, e.chat_turn_recovery_visible,
          e.chat_turn_core_resume_pending)
      END
    $$
    """)
    op.execute("""
    CREATE FUNCTION nebula_mark_work_observed() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
      old_fields jsonb;
      new_fields jsonb;
      old_project text;
      new_project text;
      uncertain boolean := FALSE;
    BEGIN
      IF TG_OP <> 'INSERT' THEN
        old_fields := nebula_work_observed_fields(OLD);
        uncertain := OLD.kind = 'chat_sessions' AND old_fields IS NULL;
        old_project := CASE WHEN OLD.kind = 'engagements' THEN OLD.id
                           ELSE coalesce(OLD.engagement_id, '') END;
      END IF;
      IF TG_OP <> 'DELETE' THEN
        new_fields := nebula_work_observed_fields(NEW);
        uncertain := uncertain OR (NEW.kind = 'chat_sessions' AND new_fields IS NULL);
        new_project := CASE WHEN NEW.kind = 'engagements' THEN NEW.id
                           ELSE coalesce(NEW.engagement_id, '') END;
      END IF;
      IF uncertain OR old_fields IS DISTINCT FROM new_fields THEN
        INSERT INTO work_observation_revisions (project_id, revision)
          SELECT DISTINCT project, 1
          FROM (VALUES (old_project), (new_project)) AS changed(project)
          WHERE project IS NOT NULL ORDER BY project
        ON CONFLICT (project_id) DO UPDATE
          SET revision = work_observation_revisions.revision + 1;
      END IF;
      RETURN NULL;
    END
    $$
    """)
    for event, predicate in (
        ("insert", f"NEW.kind IN ({_KINDS})"),
        ("update", f"OLD.kind IN ({_KINDS}) OR NEW.kind IN ({_KINDS})"),
        ("delete", f"OLD.kind IN ({_KINDS})"),
    ):
        op.execute(f"""
        CREATE TRIGGER nebula_work_observed_{event}
        AFTER {event} ON entities FOR EACH ROW WHEN ({predicate})
        EXECUTE FUNCTION nebula_mark_work_observed()
        """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for event in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER nebula_work_observed_{event} ON entities")
        op.execute("DROP FUNCTION nebula_mark_work_observed()")
        op.execute("DROP FUNCTION nebula_work_observed_fields(entities)")
        op.execute("DROP FUNCTION nebula_work_observed_session_fields(entities)")
    op.drop_table("work_observation_revisions")
