-- Note: State of the qBittorrent compatible API that rTorrent itself cannot hold: categories with a path, share limits and additions still in the job queue.
CREATE TABLE IF NOT EXISTS qbt_categories (
  profile_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  save_path TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(profile_id, name)
);
CREATE TABLE IF NOT EXISTS qbt_torrents (
  profile_id INTEGER NOT NULL,
  torrent_hash TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  save_path TEXT NOT NULL DEFAULT '',
  size INTEGER NOT NULL DEFAULT 0,
  is_magnet INTEGER NOT NULL DEFAULT 0,
  job_id TEXT,
  ratio_limit REAL NOT NULL DEFAULT -2,
  seeding_time_limit INTEGER NOT NULL DEFAULT -2,
  inactive_seeding_time_limit INTEGER NOT NULL DEFAULT -2,
  added_at INTEGER NOT NULL,
  seeding_since INTEGER NOT NULL DEFAULT 0,
  limit_job_id TEXT,
  missing_since INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(profile_id, torrent_hash)
);
