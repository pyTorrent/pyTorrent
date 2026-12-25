-- Note: Alert targets are places outside pyTorrent that get messages about a profile (webhook, Discord, ntfy, Gotify, Telegram).
CREATE TABLE IF NOT EXISTS alert_targets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  url TEXT DEFAULT '',
  recipient TEXT DEFAULT '',
  secret TEXT DEFAULT '',
  events_json TEXT NOT NULL DEFAULT '[]',
  enabled INTEGER DEFAULT 1,
  last_sent_at TEXT,
  last_error TEXT DEFAULT '',
  created_by_user_id INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alert_targets_profile ON alert_targets(profile_id, enabled);
