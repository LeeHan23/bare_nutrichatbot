"""Self-check for database.latest_served_week, the rule behind the feed, the
MHC push and cleanup. Runs on a throwaway in-memory SQLite DB.
    python scripts/test_served_week.py"""
import os, sys
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import database as db

engine = create_engine("sqlite://")
db.ContentMaterial.__table__.create(engine)
s = sessionmaker(bind=engine)()

def week(n, total, approved):
    for i in range(total):
        s.add(db.ContentMaterial(condition_group="G", condition_tags=[], content_type="K", week_number=n,
                                 topic=f"t{i}", title="x", raw_tips={}, is_active=i < approved,
                                 created_at=datetime.utcnow()))
    s.commit()

assert db.latest_served_week(s) is None
week(42, 231, 230)   # approved but for one
week(48, 231, 3)     # reviewers just started
assert db.latest_served_week(s) == 42, db.latest_served_week(s)
week(49, 10, 9)      # 90% approved counts
assert db.latest_served_week(s) == 49
print("ok")
