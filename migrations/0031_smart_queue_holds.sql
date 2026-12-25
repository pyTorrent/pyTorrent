-- Note: Smart Queue keeps retry times for stalled torrents and failed starts, so one bad torrent cannot block the queue.
-- pytorrent:applied-if SELECT EXISTS(SELECT 1 FROM pragma_table_info('smart_queue_settings') WHERE name='stalled_retry_minutes') AS applied;
ALTER TABLE smart_queue_settings ADD COLUMN stalled_retry_minutes INTEGER DEFAULT 720;
CREATE TABLE IF NOT EXISTS smart_queue_holds (
  profile_id INTEGER NOT NULL,
  torrent_hash TEXT NOT NULL,
  reason TEXT NOT NULL,
  attempts INTEGER DEFAULT 1,
  retry_at REAL NOT NULL,
  message TEXT DEFAULT '',
  updated_at TEXT NOT NULL,
  PRIMARY KEY(profile_id, torrent_hash)
);
