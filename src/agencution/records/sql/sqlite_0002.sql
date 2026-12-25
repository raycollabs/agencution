CREATE INDEX outbox_topic ON outbox (tenant, topic) WHERE done_at IS NULL;
CREATE VIEW deleted_execution AS
    SELECT x.tenant, x.id FROM execution x JOIN execution_event e ON e.tenant = x.tenant AND e.execution_id = x.id
    WHERE e.event_type = 'DELETED' AND x.state IN ('DESTROYED','FAILED','CANCELLED','LOST');

CREATE TRIGGER finding_search_change AFTER UPDATE OF title ON finding BEGIN
    DELETE FROM finding_search WHERE tenant = OLD.tenant AND id = OLD.id;
END;
CREATE TRIGGER execution_goal_is_fixed BEFORE UPDATE OF goal ON execution
WHEN NOT (NEW.goal IS '[deleted]' AND EXISTS (SELECT 1 FROM deleted_execution d WHERE d.tenant = OLD.tenant AND d.id = OLD.id)) BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;

DROP TRIGGER finding_is_fixed;
CREATE TRIGGER finding_is_fixed BEFORE UPDATE OF tenant, id, execution_id, submission_id, kind, title, statement, data, data_schema, tags, confidence, sensitivity, digest, created_at ON finding WHEN NOT coalesce(
    NEW.tenant IS OLD.tenant
    AND NEW.id IS OLD.id
    AND NEW.execution_id IS OLD.execution_id
    AND NEW.submission_id IS OLD.submission_id
    AND NEW.kind IS OLD.kind
    AND NEW.title IS '[deleted]'
    AND NEW.statement IS '[deleted]'
    AND NEW.data IS '{}'
    AND NEW.data_schema IS OLD.data_schema
    AND NEW.tags IS '[]'
    AND NEW.confidence IS NULL
    AND NEW.sensitivity IS OLD.sensitivity
    AND NEW.digest IS OLD.digest
    AND NEW.created_at IS OLD.created_at
    AND EXISTS (SELECT 1 FROM deleted_execution d WHERE d.tenant = OLD.tenant AND d.id = OLD.execution_id), 0) BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;

DROP TRIGGER artifact_is_fixed;
CREATE TRIGGER artifact_is_fixed BEFORE UPDATE ON artifact WHEN NOT coalesce(
    NEW.tenant IS OLD.tenant
    AND NEW.id IS OLD.id
    AND NEW.execution_id IS OLD.execution_id
    AND NEW.submission_id IS OLD.submission_id
    AND NEW.digest IS OLD.digest
    AND NEW.path IS ('[deleted]/' || OLD.id)
    AND NEW.media_type IS OLD.media_type
    AND NEW.size_bytes IS OLD.size_bytes
    AND NEW.sensitivity IS OLD.sensitivity
    AND NEW.retain_until IS OLD.retain_until
    AND NEW.created_at IS OLD.created_at
    AND EXISTS (SELECT 1 FROM deleted_execution d WHERE d.tenant = OLD.tenant AND d.id = OLD.execution_id), 0) BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;

DROP TRIGGER evidence_is_fixed;
CREATE TRIGGER evidence_is_fixed BEFORE UPDATE ON evidence WHEN NOT coalesce(
    NEW.tenant IS OLD.tenant
    AND NEW.id IS OLD.id
    AND NEW.finding_id IS OLD.finding_id
    AND NEW.artifact_id IS OLD.artifact_id
    AND NEW.reference IS (CASE WHEN OLD.reference IS NULL THEN NULL ELSE '[deleted]' END)
    AND NEW.locator IS '{}'
    AND NEW.created_at IS OLD.created_at
    AND EXISTS (SELECT 1 FROM deleted_execution d WHERE d.tenant = OLD.tenant AND d.id = (SELECT f.execution_id FROM finding f WHERE f.tenant = OLD.tenant AND f.id = OLD.finding_id)), 0) BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;

DROP TRIGGER finding_link_is_fixed;
CREATE TRIGGER finding_link_is_fixed BEFORE UPDATE ON finding_link WHEN NOT coalesce(
    NEW.tenant IS OLD.tenant
    AND NEW.id IS OLD.id
    AND NEW.finding_id IS OLD.finding_id
    AND NEW.relation IS OLD.relation
    AND NEW.target_finding_id IS OLD.target_finding_id
    AND NEW.target_ref IS (CASE WHEN OLD.target_ref IS NULL THEN NULL ELSE '[deleted]' END)
    AND NEW.created_at IS OLD.created_at
    AND EXISTS (SELECT 1 FROM deleted_execution d WHERE d.tenant = OLD.tenant AND d.id = (SELECT f.execution_id FROM finding f WHERE f.tenant = OLD.tenant AND f.id = OLD.finding_id)), 0) BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;

DROP TRIGGER continuation_is_fixed;
CREATE TRIGGER continuation_is_fixed BEFORE UPDATE ON continuation WHEN NOT coalesce(
    NEW.tenant IS OLD.tenant
    AND NEW.id IS OLD.id
    AND NEW.workflow_id IS OLD.workflow_id
    AND NEW.execution_id IS OLD.execution_id
    AND NEW.plan_revision IS OLD.plan_revision
    AND NEW.input_digest IS OLD.input_digest
    AND NEW.done IS '[]'
    AND NEW.remaining IS '[]'
    AND NEW.next_action IS NULL
    AND NEW.open_questions IS '[]'
    AND NEW.blockers IS '[]'
    AND NEW.digest IS OLD.digest
    AND NEW.created_at IS OLD.created_at
    AND EXISTS (SELECT 1 FROM deleted_execution d WHERE d.tenant = OLD.tenant AND d.id = OLD.execution_id), 0) BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;

DROP TRIGGER execution_event_is_fixed;
CREATE TRIGGER execution_event_is_fixed BEFORE UPDATE ON execution_event WHEN NOT coalesce(
    NEW.tenant IS OLD.tenant
    AND NEW.execution_id IS OLD.execution_id
    AND NEW.seq IS OLD.seq
    AND NEW.event_type IS OLD.event_type
    AND NEW.state IS OLD.state
    AND NEW.actor IS OLD.actor
    AND NEW.reason_code IS OLD.reason_code
    AND NEW.note IS '[deleted]'
    AND NEW.args_digest IS OLD.args_digest
    AND NEW.output_digest IS OLD.output_digest
    AND NEW.created_at IS OLD.created_at
    AND OLD.state IN ('FAILED','HOLD') AND OLD.note IS NOT NULL
    AND EXISTS (SELECT 1 FROM deleted_execution d WHERE d.tenant = OLD.tenant AND d.id = OLD.execution_id), 0) BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;
