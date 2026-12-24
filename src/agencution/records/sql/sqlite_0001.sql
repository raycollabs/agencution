CREATE TABLE execution (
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
    lease_until TEXT,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    started_at TEXT,
    ended_at TEXT,
    PRIMARY KEY (tenant, id),
    FOREIGN KEY (tenant, parent_id) REFERENCES execution (tenant, id)
);
CREATE INDEX execution_workflow ON execution (tenant, workflow_id, created_at);
CREATE INDEX execution_state ON execution (tenant, state, created_at);

CREATE TABLE execution_event (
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
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, execution_id, seq),
    FOREIGN KEY (tenant, execution_id) REFERENCES execution (tenant, id)
);

CREATE TABLE submission (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    manifest_digest TEXT NOT NULL CHECK (length(manifest_digest) = 64),
    finding_count INTEGER NOT NULL CHECK (finding_count >= 0),
    artifact_count INTEGER NOT NULL CHECK (artifact_count >= 0),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, id),
    UNIQUE (tenant, id, execution_id),
    UNIQUE (tenant, execution_id, manifest_digest),
    FOREIGN KEY (tenant, execution_id) REFERENCES execution (tenant, id)
);

CREATE TABLE artifact (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    path TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('PUBLIC','INTERNAL','RESTRICTED')),
    retain_until TEXT,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, id),
    UNIQUE (tenant, submission_id, path),
    FOREIGN KEY (tenant, submission_id, execution_id) REFERENCES submission (tenant, id, execution_id)
);
CREATE INDEX artifact_digest ON artifact (tenant, digest);

CREATE TABLE finding (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('FACT','DEFECT','DECISION','METRIC','LESSON','QUESTION','RISK')),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 300),
    statement TEXT NOT NULL CHECK (length(statement) BETWEEN 1 AND 4000),
    data TEXT NOT NULL CHECK (json_valid(data) AND json_type(data) = 'object'),
    data_schema TEXT NOT NULL,
    tags TEXT NOT NULL CHECK (json_valid(tags) AND json_type(tags) = 'array'),
    confidence DOUBLE PRECISION CHECK (confidence BETWEEN 0 AND 1),
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('PUBLIC','INTERNAL','RESTRICTED')),
    status TEXT NOT NULL CHECK (status IN ('PROPOSED','ACCEPTED','REFUSED','SUPERSEDED','WITHDRAWN')),
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, id),
    UNIQUE (tenant, id, digest),
    FOREIGN KEY (tenant, submission_id, execution_id) REFERENCES submission (tenant, id, execution_id)
);
CREATE INDEX finding_status ON finding (tenant, status, kind, created_at);
CREATE INDEX finding_execution ON finding (tenant, execution_id);

CREATE TABLE evidence (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    artifact_id TEXT,
    reference TEXT,
    locator TEXT NOT NULL CHECK (json_valid(locator) AND json_type(locator) = 'object'),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, id),
    CHECK ((artifact_id IS NULL) <> (reference IS NULL)),
    FOREIGN KEY (tenant, finding_id) REFERENCES finding (tenant, id),
    FOREIGN KEY (tenant, artifact_id) REFERENCES artifact (tenant, id)
);
CREATE INDEX evidence_finding ON evidence (tenant, finding_id);

CREATE TABLE finding_link (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    relation TEXT NOT NULL CHECK (relation IN ('SUPPORTS','CONTRADICTS','SUPERSEDES','CAUSED_BY','RESOLVES','ABOUT')),
    target_finding_id TEXT,
    target_ref TEXT,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, id),
    CHECK ((target_finding_id IS NULL) <> (target_ref IS NULL)),
    CHECK (target_finding_id <> finding_id),
    FOREIGN KEY (tenant, finding_id) REFERENCES finding (tenant, id),
    FOREIGN KEY (tenant, target_finding_id) REFERENCES finding (tenant, id)
);
CREATE INDEX finding_link_source ON finding_link (tenant, finding_id);
CREATE INDEX finding_link_target ON finding_link (tenant, target_finding_id);
CREATE INDEX finding_link_ref ON finding_link (tenant, target_ref);

CREATE TABLE continuation (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    plan_revision INTEGER NOT NULL CHECK (plan_revision > 0),
    input_digest TEXT NOT NULL CHECK (length(input_digest) = 64),
    done TEXT NOT NULL CHECK (json_valid(done) AND json_type(done) = 'array'),
    remaining TEXT NOT NULL CHECK (json_valid(remaining) AND json_type(remaining) = 'array'),
    next_action TEXT,
    open_questions TEXT NOT NULL CHECK (json_valid(open_questions) AND json_type(open_questions) = 'array'),
    blockers TEXT NOT NULL CHECK (json_valid(blockers) AND json_type(blockers) = 'array'),
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, id),
    FOREIGN KEY (tenant, execution_id) REFERENCES execution (tenant, id)
);
CREATE INDEX continuation_workflow ON continuation (tenant, workflow_id, created_at);

CREATE TABLE review (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    finding_digest TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('ACCEPTED','REFUSED','SUPERSEDED','WITHDRAWN')),
    reviewer TEXT NOT NULL CHECK (length(reviewer) > 0),
    reason TEXT NOT NULL CHECK (length(reason) > 0),
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    PRIMARY KEY (tenant, id),
    FOREIGN KEY (tenant, finding_id, finding_digest) REFERENCES finding (tenant, id, digest)
);
CREATE INDEX review_finding ON review (tenant, finding_id);

CREATE TABLE outbox (
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    topic TEXT NOT NULL,
    record_type TEXT NOT NULL,
    record_id TEXT NOT NULL,
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z'),
    done_at TEXT,
    PRIMARY KEY (tenant, id)
);
CREATE INDEX outbox_pending ON outbox (created_at) WHERE done_at IS NULL;

CREATE VIRTUAL TABLE finding_search USING fts5 (tenant UNINDEXED, id UNINDEXED, title, statement, tokenize = 'porter unicode61');
CREATE TRIGGER finding_search_add AFTER INSERT ON finding BEGIN
    INSERT INTO finding_search (tenant, id, title, statement) VALUES (NEW.tenant, NEW.id, NEW.title, NEW.statement);
END;
CREATE TRIGGER finding_search_drop AFTER DELETE ON finding BEGIN
    DELETE FROM finding_search WHERE tenant = OLD.tenant AND id = OLD.id;
END;

CREATE TRIGGER finding_starts_proposed BEFORE INSERT ON finding WHEN NEW.status <> 'PROPOSED' BEGIN
    SELECT RAISE(ABORT, 'a new finding must be PROPOSED');
END;
CREATE TRIGGER finding_is_fixed BEFORE UPDATE OF tenant, id, execution_id, submission_id, kind, title, statement, data, data_schema, tags, confidence, sensitivity, digest, created_at ON finding BEGIN
    SELECT RAISE(ABORT, 'submitted content cannot change');
END;
CREATE TRIGGER finding_needs_review BEFORE UPDATE OF status ON finding
WHEN NOT EXISTS (SELECT 1 FROM review r WHERE r.tenant = NEW.tenant AND r.finding_id = NEW.id
                 AND r.finding_digest = NEW.digest AND r.decision = NEW.status) BEGIN
    SELECT RAISE(ABORT, 'a status change needs a review');
END;
CREATE TRIGGER execution_event_is_fixed BEFORE UPDATE ON execution_event BEGIN SELECT RAISE(ABORT, 'submitted content cannot change'); END;
CREATE TRIGGER submission_is_fixed BEFORE UPDATE ON submission BEGIN SELECT RAISE(ABORT, 'submitted content cannot change'); END;
CREATE TRIGGER artifact_is_fixed BEFORE UPDATE ON artifact BEGIN SELECT RAISE(ABORT, 'submitted content cannot change'); END;
CREATE TRIGGER evidence_is_fixed BEFORE UPDATE ON evidence BEGIN SELECT RAISE(ABORT, 'submitted content cannot change'); END;
CREATE TRIGGER finding_link_is_fixed BEFORE UPDATE ON finding_link BEGIN SELECT RAISE(ABORT, 'submitted content cannot change'); END;
CREATE TRIGGER continuation_is_fixed BEFORE UPDATE ON continuation BEGIN SELECT RAISE(ABORT, 'submitted content cannot change'); END;
CREATE TRIGGER review_is_fixed BEFORE UPDATE ON review BEGIN SELECT RAISE(ABORT, 'submitted content cannot change'); END;
