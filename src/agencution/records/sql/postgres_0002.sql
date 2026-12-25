DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'agencution_eraser') THEN
        BEGIN
            CREATE ROLE agencution_eraser NOLOGIN;
        EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;
        END;
    END IF;
END $$;

CREATE INDEX outbox_topic ON agencution.outbox (tenant, topic) WHERE done_at IS NULL;

CREATE FUNCTION agencution.check_deleted() RETURNS TRIGGER LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    old_row JSONB := to_jsonb(OLD) - 'search';
    wanted JSONB;
    box TEXT;
BEGIN
    box := old_row->>'execution_id';
    CASE TG_TABLE_NAME
    WHEN 'execution' THEN
        box := old_row->>'id';
        wanted := '{"goal": "[deleted]"}';
    WHEN 'finding' THEN
        wanted := '{"title": "[deleted]", "statement": "[deleted]", "data": {}, "tags": [], "confidence": null}';
    WHEN 'artifact' THEN
        wanted := jsonb_build_object('path', '[deleted]/' || (old_row->>'id'));
    WHEN 'evidence' THEN
        wanted := '{"locator": {}}';
        IF old_row->>'reference' IS NOT NULL THEN
            wanted := wanted || '{"reference": "[deleted]"}';
        END IF;
    WHEN 'finding_link' THEN
        wanted := '{}';
        IF old_row->>'target_ref' IS NOT NULL THEN
            wanted := '{"target_ref": "[deleted]"}';
        END IF;
    WHEN 'continuation' THEN
        wanted := '{"done": [], "remaining": [], "next_action": null, "open_questions": [], "blockers": []}';
    WHEN 'execution_event' THEN
        IF old_row->>'note' IS NOT NULL AND old_row->>'state' IN ('FAILED','HOLD') THEN
            wanted := '{"note": "[deleted]"}';
        END IF;
    END CASE;
    IF TG_TABLE_NAME IN ('evidence','finding_link') THEN
        SELECT f.execution_id INTO box FROM agencution.finding f
        WHERE f.tenant = old_row->>'tenant' AND f.id = old_row->>'finding_id';
    END IF;
    IF (to_jsonb(NEW) - 'search') IS DISTINCT FROM (old_row || wanted) OR NOT EXISTS (
        SELECT 1 FROM agencution.execution x
        JOIN agencution.execution_event e ON e.tenant = x.tenant AND e.execution_id = x.id
        WHERE x.tenant = old_row->>'tenant' AND x.id = box AND e.event_type = 'DELETED'
        AND x.state IN ('DESTROYED','FAILED','CANCELLED','LOST')
    ) THEN
        RAISE EXCEPTION 'submitted content cannot change' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER execution_goal_is_fixed BEFORE UPDATE OF goal ON agencution.execution
    FOR EACH ROW EXECUTE FUNCTION agencution.check_deleted();
DROP TRIGGER finding_is_fixed ON agencution.finding;
CREATE TRIGGER finding_is_fixed BEFORE UPDATE OF tenant, id, execution_id, submission_id, kind, title, statement, data, data_schema, tags, confidence, sensitivity, digest, created_at ON agencution.finding
    FOR EACH ROW EXECUTE FUNCTION agencution.check_deleted();
DROP TRIGGER execution_event_is_fixed ON agencution.execution_event;
CREATE TRIGGER execution_event_is_fixed BEFORE UPDATE ON agencution.execution_event FOR EACH ROW EXECUTE FUNCTION agencution.check_deleted();
DROP TRIGGER artifact_is_fixed ON agencution.artifact;
CREATE TRIGGER artifact_is_fixed BEFORE UPDATE ON agencution.artifact FOR EACH ROW EXECUTE FUNCTION agencution.check_deleted();
DROP TRIGGER evidence_is_fixed ON agencution.evidence;
CREATE TRIGGER evidence_is_fixed BEFORE UPDATE ON agencution.evidence FOR EACH ROW EXECUTE FUNCTION agencution.check_deleted();
DROP TRIGGER finding_link_is_fixed ON agencution.finding_link;
CREATE TRIGGER finding_link_is_fixed BEFORE UPDATE ON agencution.finding_link FOR EACH ROW EXECUTE FUNCTION agencution.check_deleted();
DROP TRIGGER continuation_is_fixed ON agencution.continuation;
CREATE TRIGGER continuation_is_fixed BEFORE UPDATE ON agencution.continuation FOR EACH ROW EXECUTE FUNCTION agencution.check_deleted();

GRANT USAGE ON SCHEMA agencution TO agencution_eraser;
GRANT EXECUTE ON FUNCTION agencution.my_tenants() TO agencution_eraser;
GRANT SELECT ON agencution.execution, agencution.execution_event, agencution.submission, agencution.artifact, agencution.finding, agencution.evidence, agencution.finding_link, agencution.continuation, agencution.review, agencution.outbox TO agencution_eraser;
GRANT INSERT ON agencution.execution_event, agencution.outbox TO agencution_eraser;
GRANT UPDATE (goal) ON agencution.execution TO agencution_eraser;
GRANT UPDATE (done_at) ON agencution.outbox TO agencution_eraser;
GRANT UPDATE (title, statement, data, tags, confidence) ON agencution.finding TO agencution_eraser;
GRANT UPDATE (path) ON agencution.artifact TO agencution_eraser;
GRANT UPDATE (reference, locator) ON agencution.evidence TO agencution_eraser;
GRANT UPDATE (target_ref) ON agencution.finding_link TO agencution_eraser;
GRANT UPDATE (done, remaining, next_action, open_questions, blockers) ON agencution.continuation TO agencution_eraser;
GRANT UPDATE (note) ON agencution.execution_event TO agencution_eraser;
