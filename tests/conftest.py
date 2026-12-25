import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# Tests never touch the real database.
os.environ["PYTORRENT_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="pytorrent-test-")) / "test.sqlite3")
os.environ.setdefault("PYTORRENT_SECRET_KEY", "test-secret-key-that-is-long-enough")
