"""Advance a project's change counters at commit, not at each write.

The triggers of 0050 (checkpoint generation) and 0061 (Work observation) each
upserted one row per project after a write, and so held it until commit. Any
two units of one project then blocked each other from their first write on, and
PostgreSQL ended one as a deadlock when the first still had to write a row the
second had locked.

Those triggers now only note the changed projects for the transaction, and one
deferred trigger advances the counters while the transaction commits. No row is
locked after a counter, so no order of writes can deadlock on one. A counter
still changes in the same commit as the change it counts.

Writers share an advisory lock per project from their first write. A checkpoint
publication takes it exclusively, so it still waits for a write in progress.

A later migration that writes rows of these tables and then alters one of them
in the same transaction needs ``SET CONSTRAINTS ALL IMMEDIATE`` in between, or
PostgreSQL refuses it for pending trigger events. Restore ``DEFERRED`` before
further writes: an immediate counter trigger runs before the note it reads.

SQLite has one writer at a time and keeps its triggers.
"""

from alembic import op

revision = "0066_project_counters_at_commit"
down_revision = "0065_open_container_terminals"
branch_labels = None
depends_on = None

TABLES = ("entities", "provider_turn_queue", "provider_tool_manifests")
EVENTS = (("INSERT", ("new",)), ("UPDATE", ("old", "new")), ("DELETE", ("old",)))


def _noted(name):
    # Transaction-local, and undone with a savepoint like the rows it names.
    return f"nullif(current_setting('nebula.{name}', true), '')::text[]"


def _note(name, before=""):
    return f"""
        IF NOT affected_project = ANY(coalesce({_noted(name)}, '{{}}')) THEN
            {before}
            PERFORM set_config('nebula.{name}',
                (coalesce({_noted(name)}, '{{}}') || affected_project)::text, true);
        END IF;
    """


def _advance(table, column):
    return f"""
        INSERT INTO {table} (project_id, {column}) VALUES (affected_project, 1)
        ON CONFLICT (project_id) DO UPDATE SET {column} = {table}.{column} + 1;
    """


ADVANCE_CHECKPOINT = _advance("project_checkpoint_generations", "generation")
ADVANCE_WORK = _advance("work_observation_revisions", "revision")
NOTE_CHECKPOINT = _note(
    "checkpoint_projects",
    "PERFORM pg_advisory_xact_lock_shared("
    "hashtext('nebula:checkpoint-generation'), hashtext(affected_project));",
)
NOTE_WORK = _note("work_projects")


def _checkpoint_projects(table, transition):
    if table == "entities":
        return (
            f"SELECT engagement_id AS project_id FROM {transition} "
            f"UNION SELECT id AS project_id FROM {transition} "
            "WHERE kind = 'engagements'"
        )
    if table == "provider_turn_queue":
        return (
            "SELECT entity.engagement_id AS project_id "
            f"FROM {transition} AS changed "
            "JOIN entities AS entity ON entity.id = changed.turn_id"
        )
    return f"SELECT project_id FROM {transition}"


def _replace_write_functions(checkpoint, work):
    """Keep the triggers of 0050 and 0061; change what they do per project."""

    for table in TABLES:
        for event, prefixes in EVENTS:
            projects = " UNION ".join(
                _checkpoint_projects(table, f"{prefix}_rows") for prefix in prefixes
            )
            op.execute(
                f"""CREATE OR REPLACE FUNCTION
                    checkpoint_generation_{table}_{event.lower()}() RETURNS trigger
                LANGUAGE plpgsql AS $$
                DECLARE affected_project text;
                BEGIN
                    FOR affected_project IN
                        SELECT DISTINCT project_id FROM ({projects}) AS affected
                        WHERE project_id IS NOT NULL ORDER BY project_id
                    LOOP
                        {checkpoint}
                    END LOOP;
                    RETURN NULL;
                END $$"""
            )
    op.execute(
        f"""CREATE OR REPLACE FUNCTION nebula_mark_work_observed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            old_fields jsonb;
            new_fields jsonb;
            old_project text;
            new_project text;
            affected_project text;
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
                uncertain := uncertain
                    OR (NEW.kind = 'chat_sessions' AND new_fields IS NULL);
                new_project := CASE WHEN NEW.kind = 'engagements' THEN NEW.id
                                    ELSE coalesce(NEW.engagement_id, '') END;
            END IF;
            IF uncertain OR old_fields IS DISTINCT FROM new_fields THEN
                FOR affected_project IN
                    SELECT DISTINCT project
                    FROM (VALUES (old_project), (new_project)) AS changed(project)
                    WHERE project IS NOT NULL ORDER BY project
                LOOP
                    {work}
                END LOOP;
            END IF;
            RETURN NULL;
        END $$"""
    )


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        f"""CREATE FUNCTION nebula_advance_project_counters() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            checkpoints text[] := {_noted("checkpoint_projects")};
            observed text[] := {_noted("work_projects")};
            affected_project text;
        BEGIN
            -- The first row event of the transaction does the work of them all,
            -- in one order for every transaction.
            IF checkpoints IS NOT NULL THEN
                FOR affected_project IN
                    SELECT unnest(checkpoints) AS project ORDER BY project
                LOOP
                    {ADVANCE_CHECKPOINT}
                END LOOP;
                PERFORM set_config('nebula.checkpoint_projects', '', true);
            END IF;
            IF observed IS NOT NULL THEN
                FOR affected_project IN
                    SELECT unnest(observed) AS project ORDER BY project
                LOOP
                    {ADVANCE_WORK}
                END LOOP;
                PERFORM set_config('nebula.work_projects', '', true);
            END IF;
            RETURN NULL;
        END $$"""
    )
    for table in TABLES:
        op.execute(
            f"""CREATE CONSTRAINT TRIGGER nebula_project_counters_{table}
            AFTER INSERT OR UPDATE OR DELETE ON {table}
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION nebula_advance_project_counters()"""
        )
    _replace_write_functions(NOTE_CHECKPOINT, NOTE_WORK)


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    _replace_write_functions(ADVANCE_CHECKPOINT, ADVANCE_WORK)
    for table in TABLES:
        op.execute(f"DROP TRIGGER nebula_project_counters_{table} ON {table}")
    op.execute("DROP FUNCTION nebula_advance_project_counters()")
