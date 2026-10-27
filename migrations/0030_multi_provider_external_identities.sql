CREATE TABLE IF NOT EXISTS user_external_identities (
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, subject),
    UNIQUE (user_id, provider),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_user_external_identities_user ON user_external_identities(user_id);
INSERT OR IGNORE INTO user_external_identities(provider, subject, user_id, created_at, updated_at)
SELECT external_auth_provider, external_subject, id, created_at, COALESCE(updated_at, created_at)
FROM users
WHERE external_auth_provider IS NOT NULL AND external_auth_provider <> ''
  AND external_subject IS NOT NULL AND external_subject <> '';
