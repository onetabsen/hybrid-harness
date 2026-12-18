"""Migrations applied in a single transaction after a verified backup."""

MIGRATIONS = (
    (
        """CREATE TABLE projects (
               project_id TEXT PRIMARY KEY, root TEXT NOT NULL UNIQUE,
               demo TEXT NOT NULL, created_at REAL NOT NULL
           )""",
        """CREATE TABLE runs (
               run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects,
               idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
               base_commit TEXT NOT NULL, provider TEXT NOT NULL, workers INTEGER NOT NULL,
               created_at REAL NOT NULL, UNIQUE (project_id, idempotency_key)
           )""",
        """CREATE TABLE tasks (
               task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs,
               task_key TEXT NOT NULL, spec TEXT NOT NULL, write_paths TEXT NOT NULL,
               ordinal INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT,
               revision INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0,
               current_attempt_id TEXT REFERENCES attempts,
               revision_feedback TEXT, previous_attempt_id TEXT REFERENCES attempts,
               UNIQUE (run_id, task_key)
           )""",
        """CREATE TABLE dependencies (
               task_id TEXT NOT NULL REFERENCES tasks, predecessor TEXT NOT NULL REFERENCES tasks,
               PRIMARY KEY (task_id, predecessor)
           )""",
        """CREATE TABLE attempts (
               attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
               generation INTEGER NOT NULL, revision INTEGER NOT NULL,
               state TEXT NOT NULL, reason TEXT, input_sha256 TEXT NOT NULL,
               previous_attempt_id TEXT REFERENCES attempts,
               resumed_from_attempt_id TEXT REFERENCES attempts,
               revision_feedback TEXT, created_at REAL NOT NULL, lease_until REAL,
               sent_at REAL, response_at REAL, finished_at REAL,
               response TEXT, evidence TEXT, UNIQUE (task_id, generation)
           )""",
        """CREATE TABLE reviews (
               review_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts,
               source TEXT NOT NULL, verdict TEXT NOT NULL, decision TEXT NOT NULL,
               created_at REAL NOT NULL
           )""",
        """CREATE TABLE events (
               cursor INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL REFERENCES projects,
               run_id TEXT REFERENCES runs, task_id TEXT REFERENCES tasks,
               attempt_id TEXT REFERENCES attempts,
               type TEXT NOT NULL, data TEXT NOT NULL, created_at REAL NOT NULL
           )""",
    ),
    (
        "ALTER TABLE projects ADD COLUMN last_claimed INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE attempts ADD COLUMN validation_base TEXT",
        "ALTER TABLE attempts ADD COLUMN patch_sha256 TEXT",
        "ALTER TABLE attempts ADD COLUMN passed INTEGER",
        """CREATE TABLE review_receipts (
               project_id TEXT NOT NULL REFERENCES projects, idempotency_key TEXT NOT NULL,
               request_sha256 TEXT NOT NULL, response TEXT NOT NULL,
               PRIMARY KEY (project_id, idempotency_key)
           )""",
        "CREATE INDEX events_project_cursor ON events (project_id, cursor)",
        "CREATE INDEX events_run_type ON events (run_id, type, cursor)",
        "CREATE INDEX tasks_status_run ON tasks (status, run_id)",
        "CREATE INDEX attempts_active ON attempts (lease_until, task_id) WHERE lease_until IS NOT NULL",
        "CREATE INDEX reviews_attempt ON reviews (attempt_id, created_at)",
    ),
    (
        "ALTER TABLE tasks ADD COLUMN retry_not_before REAL",
        "ALTER TABLE tasks ADD COLUMN network_retry INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE attempts ADD COLUMN network_retry INTEGER NOT NULL DEFAULT 0",
    ),
)
