"""
weekly_eka_scheduler.py — Cron entry point for weekly E/K/A content generation.

Retired 2026-08-12 (pre-taxonomy generator), restored 2026-08-14 on the
rebuilt, taxonomy-guardrailed generate_weekly_eka.py — see that file's
docstring and docs/component_taxonomy_contract.md for why.

Runs every Monday at 06:00 via cron:
    0 6 * * 1 /home/han/Desktop/projects/bare_NutriChatbot/.venv/bin/python /home/han/Desktop/projects/bare_NutriChatbot/scripts/weekly_eka_scheduler.py >> /home/han/Desktop/projects/bare_NutriChatbot/logs/weekly_eka.log 2>&1

What it does each Monday:
  1. Archives, then deletes expired EKA materials (expires_at < now, set to
     created_at + database.EKA_EXPIRY_DAYS — 30 days as of 2026-09-08, was
     56 days/8 weeks before that, 14 before that). Every affected week's
     full state (content + approval status + reviewer notes) is written to
     materials/eka_week{N}_reviewed.xlsx via
     generate_weekly_eka.export_reviewed_excel() BEFORE its rows are
     deleted — see database.cleanup_expired_eka_materials() — so a week
     rolling off is archived, never silently lost.
  2. Checks if content for THIS week already exists (idempotent — won't regenerate unless --force)
  3. Generates all E/K/A items across every group (4-week topic rotation) in the
     RulesPolicy "Task Generation Engine" format, 7 daily tasks per group x level
     (scripts/generate_rulespolicy_eka.py)
  4. Saves to DB (is_active=False pending admin review — nothing here reaches a patient
     until a human calls POST /content/materials/{id}/approve)
  5. Exports Excel to materials/ for the design team, and is browsable at
     https://docs-api.computationalrd.com/eka-review (X-API-Key gated)

Expiry lifecycle example (EKA_EXPIRY_DAYS=30):
  Mon week 22: cleanup (nothing old) → generate week 22 (expires_at = +30 days, ~week 26)
  Mon week 23-25: cleanup (nothing old yet) → generate that week
  Mon week 26: cleanup archives + DELETES week 22 (expires_at passed) → generate week 26

Usage:
    python scripts/weekly_eka_scheduler.py
    python scripts/weekly_eka_scheduler.py --dry-run
    python scripts/weekly_eka_scheduler.py --force        # overwrite existing rows
    python scripts/weekly_eka_scheduler.py --week 22      # generate for specific week
"""
import argparse, sys, os
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _week_already_generated(iso_week: int) -> bool:
    """Return True if at least one EKA material exists for this week (not yet expired)."""
    import database as db_module
    session = db_module.SessionLocal()
    try:
        count = session.query(db_module.ContentMaterial).filter(
            db_module.ContentMaterial.week_number == iso_week,
            db_module.ContentMaterial.content_type.isnot(None),
        ).count()
        return count > 0
    finally:
        session.close()


def _cleanup(dry_run: bool) -> int:
    """Delete expired EKA materials. Returns count of deleted rows."""
    import database as db_module
    session = db_module.SessionLocal()
    try:
        if dry_run:
            count = session.query(db_module.ContentMaterial).filter(
                db_module.ContentMaterial.content_type.isnot(None),
                db_module.ContentMaterial.expires_at.isnot(None),
                db_module.ContentMaterial.expires_at < datetime.utcnow(),
            ).count()
            return count
        return db_module.cleanup_expired_eka_materials(session)
    finally:
        session.close()


def run(dry_run: bool = False, force: bool = False, iso_week: int = None, client_id: int = 4):
    if iso_week is None:
        iso_week = date.today().isocalendar()[1]

    print(f"\nNutriBot Weekly EKA Scheduler — {date.today()}  (ISO week {iso_week})")

    # Step 1: cleanup expired materials
    expired_count = _cleanup(dry_run)
    if expired_count:
        tag = "[DRY RUN] Would delete" if dry_run else "Deleted"
        print(f"  {tag} {expired_count} expired EKA material(s) from previous weeks")
    else:
        print("  No expired materials to clean up")

    # Step 2: idempotency check
    if not force and not dry_run and _week_already_generated(iso_week):
        print(f"  Week {iso_week} content already exists — skipping. Use --force to regenerate.")
        return

    # Step 3: generate
    # RulesPolicy "Task Generation Engine" format since 2026-11-26 (what My Heart
    # Coach gets); generate_weekly_eka.py now only supplies the weekly topics.
    if dry_run:
        print(f"  [DRY RUN] Would generate week {iso_week} in RulesPolicy format")
        return
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from generate_rulespolicy_eka import main as generate_rulespolicy
    generate_rulespolicy(iso_week, client_id=client_id, retry_failed=not force, do_save=True)

    if not dry_run:
        import database as db_module
        print(f"\nScheduler done. Materials saved to DB (is_active=False, expires in {db_module.EKA_EXPIRY_DAYS} days).")
        print(f"Approve via: POST /content/materials/{{id}}/approve  (X-Admin-Password required)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Weekly EKA content scheduler")
    parser.add_argument("--dry-run",   action="store_true")
    parser.add_argument("--force",     action="store_true", help="Overwrite existing rows")
    parser.add_argument("--week",      type=int, help="ISO week number (default: current)")
    parser.add_argument("--client-id", type=int, default=4)
    args = parser.parse_args()

    run(dry_run=args.dry_run, force=args.force, iso_week=args.week, client_id=args.client_id)
