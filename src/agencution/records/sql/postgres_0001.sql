CREATE SCHEMA agencution;

DO $$
DECLARE role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['agencution_reader','agencution_writer','agencution_reviewer'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = role_name) THEN
            BEGIN
                EXECUTE format('CREATE ROLE %I NOLOGIN', role_name);
            EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;
            END;
        END IF;
    END LOOP;
END $$;

CREATE TABLE agencution.execution (
    tenant TEXT NOT NULL CHECK (length(tenant) > 0),
    id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    parent_id TEXT,
    kind TEXT NOT NULL,
    goal TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('REQUESTED','APPROVED','RUNNING','SUBMITTING','SUBMITTED','DESTROYED','HOLD','FAILED','CANCELLED','LOST')),
    attempt INTEGER NOT NULL CHECK (attempt > 0),
    spec_digest TEXT NOT NULL CHECK (length(spec_digest) = 64),
    input_digest TEXT NOT NULL CHECK (length(input_digest) = 64),
    code_version TEXT,
    model_version TEXT,
    cost_usd_micros BIGINT NOT NULL CHECK (cost_usd_micros >= 0),
    reason_code TEXT,
    owner TEXT,
    generation INTEGER NOT NULL CHECK (generation >= 0),
    lease_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    started_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    PRIMARY KEY (tenant, id),
    FOREIGN KEY (tenant, parent_id) REFERENCES agencution.execution (tenant, id)
);
CREATE INDEX execution_workflow ON agencution.execution (tenant, workflow_id, created_at);
CREATE INDEX execution_state ON agencution.execution (tenant, state, created_at);

CREATE TABLE agencution.execution_event (
    tenant TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK (seq > 0),
    event_type TEXT NOT NULL,
    state TEXT,
    actor TEXT NOT NULL,
    reason_code TEXT,
    note TEXT CHECK (length(note) <= 1000),
    args_digest TEXT CHECK (length(args_digest) = 64),
    output_digest TEXT CHECK (length(output_digest) = 64),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, execution_id, seq),
    FOREIGN KEY (tenant, execution_id) REFERENCES agencution.execution (tenant, id)
);

CREATE TABLE agencution.submission (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    manifest_digest TEXT NOT NULL CHECK (length(manifest_digest) = 64),
    finding_count INTEGER NOT NULL CHECK (finding_count >= 0),
    artifact_count INTEGER NOT NULL CHECK (artifact_count >= 0),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, id),
    UNIQUE (tenant, id, execution_id),
    UNIQUE (tenant, execution_id, manifest_digest),
    FOREIGN KEY (tenant, execution_id) REFERENCES agencution.execution (tenant, id)
);

CREATE TABLE agencution.artifact (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    path TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('PUBLIC','INTERNAL','RESTRICTED')),
    retain_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, id),
    UNIQUE (tenant, submission_id, path),
    FOREIGN KEY (tenant, submission_id, execution_id) REFERENCES agencution.submission (tenant, id, execution_id)
);
CREATE INDEX artifact_digest ON agencution.artifact (tenant, digest);

CREATE TABLE agencution.finding (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('FACT','DEFECT','DECISION','METRIC','LESSON','QUESTION','RISK')),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 300),
    statement TEXT NOT NULL CHECK (length(statement) BETWEEN 1 AND 4000),
    data JSONB NOT NULL CHECK (jsonb_typeof(data) = 'object'),
    data_schema TEXT NOT NULL,
    tags JSONB NOT NULL CHECK (jsonb_typeof(tags) = 'array'),
    confidence DOUBLE PRECISION CHECK (confidence BETWEEN 0 AND 1),
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('PUBLIC','INTERNAL','RESTRICTED')),
    status TEXT NOT NULL CHECK (status IN ('PROPOSED','ACCEPTED','REFUSED','SUPERSEDED','WITHDRAWN')),
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, id),
    UNIQUE (tenant, id, digest),
    FOREIGN KEY (tenant, submission_id, execution_id) REFERENCES agencution.submission (tenant, id, execution_id)
);
CREATE INDEX finding_status ON agencution.finding (tenant, status, kind, created_at);
CREATE INDEX finding_execution ON agencution.finding (tenant, execution_id);

CREATE TABLE agencution.evidence (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    artifact_id TEXT,
    reference TEXT,
    locator JSONB NOT NULL CHECK (jsonb_typeof(locator) = 'object'),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, id),
    CHECK ((artifact_id IS NULL) <> (reference IS NULL)),
    FOREIGN KEY (tenant, finding_id) REFERENCES agencution.finding (tenant, id),
    FOREIGN KEY (tenant, artifact_id) REFERENCES agencution.artifact (tenant, id)
);
CREATE INDEX evidence_finding ON agencution.evidence (tenant, finding_id);

CREATE TABLE agencution.finding_link (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    relation TEXT NOT NULL CHECK (relation IN ('SUPPORTS','CONTRADICTS','SUPERSEDES','CAUSED_BY','RESOLVES','ABOUT')),
    target_finding_id TEXT,
    target_ref TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, id),
    CHECK ((target_finding_id IS NULL) <> (target_ref IS NULL)),
    CHECK (target_finding_id <> finding_id),
    FOREIGN KEY (tenant, finding_id) REFERENCES agencution.finding (tenant, id),
    FOREIGN KEY (tenant, target_finding_id) REFERENCES agencution.finding (tenant, id)
);
CREATE INDEX finding_link_source ON agencution.finding_link (tenant, finding_id);
CREATE INDEX finding_link_target ON agencution.finding_link (tenant, target_finding_id);
CREATE INDEX finding_link_ref ON agencution.finding_link (tenant, target_ref);

CREATE TABLE agencution.continuation (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    plan_revision INTEGER NOT NULL CHECK (plan_revision > 0),
    input_digest TEXT NOT NULL CHECK (length(input_digest) = 64),
    done JSONB NOT NULL CHECK (jsonb_typeof(done) = 'array'),
    remaining JSONB NOT NULL CHECK (jsonb_typeof(remaining) = 'array'),
    next_action TEXT,
    open_questions JSONB NOT NULL CHECK (jsonb_typeof(open_questions) = 'array'),
    blockers JSONB NOT NULL CHECK (jsonb_typeof(blockers) = 'array'),
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, id),
    FOREIGN KEY (tenant, execution_id) REFERENCES agencution.execution (tenant, id)
);
CREATE INDEX continuation_workflow ON agencution.continuation (tenant, workflow_id, created_at);

CREATE TABLE agencution.review (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    finding_digest TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('ACCEPTED','REFUSED','SUPERSEDED','WITHDRAWN')),
    reviewer TEXT NOT NULL CHECK (length(reviewer) > 0),
    reason TEXT NOT NULL CHECK (length(reason) > 0),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant, id),
    FOREIGN KEY (tenant, finding_id, finding_digest) REFERENCES agencution.finding (tenant, id, digest)
);
CREATE INDEX review_finding ON agencution.review (tenant, finding_id);

CREATE TABLE agencution.outbox (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    topic TEXT NOT NULL,
    record_type TEXT NOT NULL,
    record_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    done_at TIMESTAMPTZ,
    PRIMARY KEY (tenant, id)
);
CREATE INDEX outbox_pending ON agencution.outbox (created_at) WHERE done_at IS NULL;

ALTER TABLE agencution.finding ADD COLUMN search TSVECTOR GENERATED ALWAYS AS (
    setweight(to_tsvector('english'::regconfig, title), 'A') || setweight(to_tsvector('english'::regconfig, statement), 'B')
) STORED;
CREATE INDEX finding_search ON agencution.finding USING GIN (search);
CREATE INDEX finding_tags ON agencution.finding USING GIN (tags);

CREATE FUNCTION agencution.refuse_change() RETURNS TRIGGER LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'submitted content cannot change' USING ERRCODE = '23514';
END $$;
CREATE FUNCTION agencution.check_new_finding() RETURNS TRIGGER LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NEW.status <> 'PROPOSED' THEN
        RAISE EXCEPTION 'a new finding must be PROPOSED' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE FUNCTION agencution.check_status() RETURNS TRIGGER LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM agencution.review r WHERE r.tenant = NEW.tenant AND r.finding_id = NEW.id
                   AND r.finding_digest = NEW.digest AND r.decision = NEW.status) THEN
        RAISE EXCEPTION 'a status change needs a review' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER finding_starts_proposed BEFORE INSERT ON agencution.finding
    FOR EACH ROW EXECUTE FUNCTION agencution.check_new_finding();
CREATE TRIGGER finding_is_fixed BEFORE UPDATE OF tenant, id, execution_id, submission_id, kind, title, statement, data, data_schema, tags, confidence, sensitivity, digest, created_at ON agencution.finding
    FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();
CREATE TRIGGER finding_needs_review BEFORE UPDATE OF status ON agencution.finding
    FOR EACH ROW EXECUTE FUNCTION agencution.check_status();
CREATE TRIGGER execution_event_is_fixed BEFORE UPDATE ON agencution.execution_event FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();
CREATE TRIGGER submission_is_fixed BEFORE UPDATE ON agencution.submission FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();
CREATE TRIGGER artifact_is_fixed BEFORE UPDATE ON agencution.artifact FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();
CREATE TRIGGER evidence_is_fixed BEFORE UPDATE ON agencution.evidence FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();
CREATE TRIGGER finding_link_is_fixed BEFORE UPDATE ON agencution.finding_link FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();
CREATE TRIGGER continuation_is_fixed BEFORE UPDATE ON agencution.continuation FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();
CREATE TRIGGER review_is_fixed BEFORE UPDATE ON agencution.review FOR EACH ROW EXECUTE FUNCTION agencution.refuse_change();

CREATE TABLE agencution.tenant_access (
    role_name TEXT NOT NULL,
    tenant TEXT NOT NULL CHECK (length(tenant) > 0),
    PRIMARY KEY (role_name, tenant)
);
CREATE FUNCTION agencution.my_tenants() RETURNS SETOF TEXT
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
    AS 'SELECT tenant FROM agencution.tenant_access WHERE role_name = session_user';
REVOKE ALL ON FUNCTION agencution.my_tenants() FROM PUBLIC;
GRANT USAGE ON SCHEMA agencution TO agencution_reader, agencution_writer, agencution_reviewer;
GRANT EXECUTE ON FUNCTION agencution.my_tenants() TO agencution_reader, agencution_writer, agencution_reviewer;

ALTER TABLE agencution.execution ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.execution USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.execution_event ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.execution_event USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.submission ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.submission USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.artifact ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.artifact USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.finding ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.finding USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.evidence ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.evidence USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.finding_link ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.finding_link USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.continuation ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.continuation USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.review ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.review USING (tenant IN (SELECT agencution.my_tenants()));
ALTER TABLE agencution.outbox ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_only ON agencution.outbox USING (tenant IN (SELECT agencution.my_tenants()));

GRANT SELECT ON agencution.execution, agencution.execution_event, agencution.submission, agencution.artifact, agencution.finding, agencution.evidence, agencution.finding_link, agencution.continuation, agencution.review, agencution.outbox TO agencution_reader, agencution_writer, agencution_reviewer;
GRANT INSERT ON agencution.execution, agencution.execution_event, agencution.submission, agencution.artifact, agencution.finding, agencution.evidence, agencution.finding_link, agencution.continuation, agencution.outbox TO agencution_writer;
GRANT UPDATE (state, cost_usd_micros, reason_code, owner, generation, lease_until, started_at, ended_at) ON agencution.execution TO agencution_writer;
GRANT UPDATE (done_at) ON agencution.outbox TO agencution_writer;
GRANT INSERT ON agencution.review, agencution.outbox TO agencution_reviewer;
GRANT UPDATE (status) ON agencution.finding TO agencution_reviewer;
