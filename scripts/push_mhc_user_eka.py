"""
Write each My Heart Coach user their own weekday EKA sets (MHC staging DB),
built from Nutribot's approved RulesPolicy-format EKA content (the "Task
Generation Engine" prompt, scripts/generate_rulespolicy_eka.py) for their
conditions + level. Approved content in the older format is never pushed: until
a RulesPolicy week is approved, users keep the sets they already have.
Follows myheart-content-schema.html ("Per-user EKA"): one eka_sets row per
user per weekday (risk_level NULL), items copied per set, BM in the rows,
English in content_item_translations, one content_items row per real piece
of content reused across users.

Per user per weekday, from each matched (group, level) row's 7 daily tasks:
  knowledge  = that day's K task of each group (max 3): key points, tip, warning signs
  activities = that day's A task of each group (max 3): title + suggested activity; how
               often, reminder and adaptation tip go in the EN translation's content
               (MHC's activities table has no body column yet)
  exercises  = 3 E tasks, that day's first: catalog video + instructions, stop
               conditions, contraindications, safety note, progression

    python scripts/push_mhc_user_eka.py                 # dry run: translate + preview only
    python scripts/push_mhc_user_eka.py --apply         # create/update in MHC staging (cron: daily)
    python scripts/push_mhc_user_eka.py --remove 12 34  # delete those users' own sets (cascades their logs)

--apply edits existing rows in place, so it is safe to run every day: a user
whose level changed (e.g. L2 -> L3 after an MI) gets level-appropriate
exercises by the next run, and a newly approved week replaces the content,
without deleting anyone's logs (myheart-content-schema.html: "Edit items in
place ... avoid hard deletes once users logged them").
"""
import argparse
import hashlib
import json
import math
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from dotenv import load_dotenv
load_dotenv(os.path.join(ROOT, ".env"))

import database as db
import myheart_db
from content_api_router import _feed
from exercise_lookup import list_all
from generate_content import conditions_to_groups
from generate_rulespolicy_eka import FORMAT, _loops

DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
PER_DAY = 3
DIFFICULTY = {"Light": 1, "Moderate": 2, "Vigorous": 3, "High": 3}
CACHE_PATH = os.path.join(ROOT, "data", "mhc_bm_cache.json")
MAP_PATH = os.path.join(ROOT, "data", "mhc_content_item_map.json")
PREVIEW_PATH = os.path.join(ROOT, "materials", "mhc_user_eka_preview.json")


def _clean(s, limit=None):
    """Plain text, no 4-byte characters (portal rule), trimmed to the column."""
    s = re.sub(r"[^\u0000-￿]", "", str(s or "")).strip()
    return s[:limit] if limit else s


# ---------------------------------------------------------------------------
# Plan: what each user gets, in English
# ---------------------------------------------------------------------------

def _bullets(xs):
    return "\n".join(f"\u2022 {x}" for x in xs or [] if x)


def _knowledge_piece(m, i):
    t = m["content"]["tasks"][i]
    body = "\n\n".join(x for x in (_bullets(t.get("key_points")),
                                    t.get("actionable_tip") and f"Tip: {t['actionable_tip']}",
                                    t.get("warning_signs") and f"Warning signs: {t['warning_signs']}") if x)
    return {"key": f"k{m['id']}:{i}", "type": "KNOWLEDGE", "en": {"title": t.get("title"), "content": body}}


def _activity_piece(m, i):
    t = m["content"]["tasks"][i]
    return {"key": f"a{m['id']}:{i}", "type": "ACTIVITY",
            "en": {"title": f"{t.get('title')}: {t.get('suggested_activity')}", "content": _activity_body(t)}}


def _activity_body(t):
    return "\n\n".join(x for x in (t.get("suggested_activity"),
                                    t.get("frequency") and f"How often: {t['frequency']}",
                                    t.get("reminder_or_nudge") and f"Reminder: {t['reminder_or_nudge']}",
                                    t.get("adaptation_tip") and f"If it's hard: {t['adaptation_tip']}") if x)


def _exercise_piece(m, i, allowed):
    """None when the catalog no longer allows this exercise at the user's level
    (approved text can't override the level rules)."""
    t = m["content"]["tasks"][i]
    v = allowed.get((t.get("title"), t.get("intensity"), t.get("exercise_type")))
    if not v:
        return None
    body = "\n\n".join(x for x in (
        t.get("description"),
        t.get("instructions") and "How to do it:\n" + "\n".join(f"{n}. {s}" for n, s in enumerate(t["instructions"], 1)),
        t.get("frequency") and f"How often: {t['frequency']}",
        t.get("stop_conditions") and "Stop immediately if:\n" + _bullets(t["stop_conditions"]),
        t.get("contraindications") and "Do not do this exercise if:\n" + _bullets(t["contraindications"]),
        t.get("safety_note") and f"Safety: {t['safety_note']}",
        t.get("progression") and f"Progression: {t['progression']}") if x)
    mm, ss = (v.get("video_duration") or "0:00").split(":")
    secs = (int(mm) * 60 + int(ss)) * (_loops(v.get("min_loop"), first=True) or 1)
    return {"key": f"e{m['id']}:{i}", "type": "EXERCISE", "title": _clean(v["exercise_title"], 255),
            "video_url": v.get("youtube_link"), "duration_minutes": min(255, max(1, math.ceil(secs / 60))),
            "difficulty": DIFFICULTY.get(v.get("intensity_tier")), "en": {"content": body}}


def _allowed_exercises(level):
    import taxonomy
    from exercise_lookup import _parse_allowed_levels
    rules = (taxonomy.LEVEL_EKA_CONSTRAINTS.get(level) or taxonomy.OB_EKA_CONSTRAINTS[level])["exercise"]
    catalog_level = "L2" if level.startswith("OB") else level
    return {(v["exercise_title"], v.get("intensity_tier"), v.get("type")): v for v in list_all()
            if v.get("approved", True) and catalog_level in _parse_allowed_levels(v.get("allowed_level"))
            and v.get("type") in rules["types"] and v.get("intensity_tier") in rules["intensity"]}


def _day_slots(mats, d, k):
    """(row, task index) for weekday d: that day's task of every row first, then
    the following days', up to k distinct."""
    out, seen = [], set()
    for j in range(7):
        for m in mats:
            i = (d + j) % len(m["content"]["tasks"])
            if (m["id"], i) not in seen:
                seen.add((m["id"], i))
                out.append((m, i))
    return out[:k]


def build_plan(session):
    conn = myheart_db._get_connection()
    with conn, conn.cursor() as cur:
        # phone_no is encrypted after the MHC cutover: no SQL filtering on it, decrypt here
        cur.execute("SELECT id, phone_no FROM users WHERE phone_no IS NOT NULL")
        users = [(uid, myheart_db.decrypt(ph, "users", "phone_no") if ph.startswith("enc:") else ph)
                 for uid, ph in cur.fetchall()]
    plan, week, skipped = [], None, 0
    for user_id, phone in users:
        if not phone.strip():
            continue
        p = myheart_db.get_myheart_profile(phone)
        level = p and (p["personalization_level"] or p["onboarding_stage"])
        if not level:
            continue  # OB0 / unknown: the app shows no EKA for them anyway
        groups = conditions_to_groups(p["condition"])
        f = _feed(session, groups, None, True, p["personalization_level"], p["onboarding_stage"])
        week = f["week_number"]
        feed = {t: [m for m in ms if isinstance(m["content"], dict) and m["content"].get("format") == FORMAT
                    and m["content"].get("tasks")] for t, ms in f["feed"].items()}
        if not all(feed.values()):
            skipped += 1  # no approved RulesPolicy content of every type yet: leave their sets alone
            continue
        allowed = _allowed_exercises(level)
        days = {}
        for d, day in enumerate(DAYS):
            exercises = [e for m, i in _day_slots(feed["E"], d, 7) if (e := _exercise_piece(m, i, allowed))]
            days[day] = {
                "knowledge": [_knowledge_piece(m, i) for m, i in _day_slots(feed["K"], d, PER_DAY)],
                "activities": [_activity_piece(m, i) for m, i in _day_slots(feed["A"], d, PER_DAY)],
                "exercises": exercises[:PER_DAY],
            }
        plan.append({"user_id": user_id, "name": p["name"], "level": level, "groups": groups, "days": days})
    if skipped:
        print(f"{skipped} users skipped: no approved RulesPolicy E, K and A content for them (week {week})")
    return plan, week


# ---------------------------------------------------------------------------
# BM translation (cached; English stays as the EN translation)
# ---------------------------------------------------------------------------

def _hash(en):
    return hashlib.sha1(json.dumps(en, sort_keys=True).encode()).hexdigest()[:12]


_TRANSLATE_PROMPT = """Translate this patient health education content from English to Bahasa Melayu (Malaysia), for a heart-health app.
Keep the meaning exactly. Keep numbers, units and food names. Plain text only: no markdown, no emoji, no added content.
Write standard Malaysian Malay (Bahasa Melayu as used by KKM / Malaysian hospitals), NOT Indonesian. Use these terms:
kidney = buah pinggang (never ginjal); exercise = senaman / bersenam (never olahraga); cycling = berbasikal;
level (blood pressure, sugar, cholesterol) = paras; blood pressure = tekanan darah; blood sugar = gula dalam darah;
heart failure = kegagalan jantung; salt = garam; sodium = natrium; potassium = kalium; doctor = doktor;
dietitian = pegawai dietetik; medicine = ubat; check = periksa; weight = berat badan; week = minggu.
Use natural Malay word order (e.g. "paras LDL yang tinggi", not "tingkat yang tinggi dari LDL").
Return ONLY a JSON object {"items": [...]} whose list has the same number of objects, with the same keys, in the same order."""


def translate(plan):
    from generate_weekly_eka import _call_and_parse
    cache = json.load(open(CACHE_PATH)) if os.path.exists(CACHE_PATH) else {}
    todo = {}
    for u in plan:
        for day in u["days"].values():
            for piece in day["knowledge"] + day["activities"] + day["exercises"]:
                c = cache.get(piece["key"])
                if not c or c["hash"] != _hash(piece["en"]):
                    todo[piece["key"]] = piece["en"]
    keys = list(todo)

    def _try(batch):
        src = [todo[k] for k in batch]
        prompt = _TRANSLATE_PROMPT + "\n\n" + json.dumps(src, ensure_ascii=False, indent=1)
        for _ in range(2):
            out = _call_and_parse(prompt, 2500)
            items = out.get("items") if isinstance(out, dict) else None
            if (isinstance(items, list) and len(items) == len(src)
                    and all(isinstance(t, dict) and set(t) == set(s) and all(str(t[k]).strip() for k in s)
                            for t, s in zip(items, src))):
                for k, s, t in zip(batch, src, items):
                    cache[k] = {"hash": _hash(s), "bm": t}
                return True
        return False

    for start in range(0, len(keys), 3):  # RulesPolicy bodies are long: 6 overran the token limit
        batch = keys[start:start + 3]
        if not _try(batch):  # a bad batch is usually one awkward piece: retry them one by one
            for k in batch:
                if not _try([k]):
                    print(f"  translation failed for {k}; it stays untranslated and will be skipped")
        json.dump(cache, open(CACHE_PATH, "w"), ensure_ascii=False, indent=1)
        print(f"  translated {min(start + 3, len(keys))}/{len(keys)}", flush=True)
    return cache


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def _sync_en(cur, cid, title, content, now):
    """Keep an item's EN translation in step with reviewer edits of the source text."""
    t, c = _clean(title, 255), _clean(content) or None
    cur.execute("UPDATE content_item_translations SET title = %s, content = %s, updated_at = %s "
                "WHERE content_item_id = %s AND locale = 'EN' AND NOT (title <=> %s AND content <=> %s)",
                (t, c, now, cid, t, c))


def _content_item(cur, key, ctype, en_title, en_content, item_map, now):
    if key in item_map:
        return item_map[key]
    cur.execute("INSERT INTO content_items (content_type, created_at, updated_at) VALUES (%s,%s,%s)", (ctype, now, now))
    cid = cur.lastrowid
    cur.execute("INSERT INTO content_item_translations (content_item_id, locale, title, content, equipment, media_url, created_at, updated_at) "
                "VALUES (%s,'EN',%s,%s,NULL,NULL,%s,%s)", (cid, _clean(en_title, 255), _clean(en_content) or None, now, now))
    item_map[key] = cid
    return cid


_TABLES = {  # plan key -> (table, synced columns, log table, log column)
    "knowledge": ("knowledge_articles", ("title", "publisher", "content", "content_item_id"),
                  "user_knowledge_logs", "knowledge_id"),
    "activities": ("activities", ("title", "duration_minutes", "content_item_id"),
                   "user_activity_logs", "activity_id"),
    "exercises": ("exercises", ("title", "content", "duration_minutes", "difficulty", "sets_count", "repetition_count",
                                "equipment", "video_url", "content_item_id"),
                  "user_exercise_logs", "exercise_id"),
}


def _want(items, cache, cur, item_map, now):
    """One day's desired column values per table, in display order."""
    out = {"knowledge": [], "activities": [], "exercises": []}
    for p in items["knowledge"]:
        bm = cache[p["key"]]["bm"]
        cid = _content_item(cur, p["key"], "KNOWLEDGE", p["en"]["title"], p["en"]["content"], item_map, now)
        _sync_en(cur, cid, p["en"]["title"], p["en"]["content"], now)
        out["knowledge"].append((_clean(bm["title"], 255), None, _clean(bm["content"]), cid))
    for p in items["activities"]:
        bm = cache[p["key"]]["bm"]
        cid = _content_item(cur, p["key"], "ACTIVITY", p["en"]["title"], p["en"]["content"], item_map, now)
        _sync_en(cur, cid, p["en"]["title"], p["en"]["content"], now)
        out["activities"].append((_clean(bm["title"], 255), None, cid))
    for ex in items["exercises"]:
        bm = cache[ex["key"]]["bm"]
        cid = _content_item(cur, ex["key"], "EXERCISE", ex["title"], ex["en"]["content"], item_map, now)
        _sync_en(cur, cid, ex["title"], ex["en"]["content"], now)
        out["exercises"].append((ex["title"], _clean(bm["content"]), ex["duration_minutes"], ex["difficulty"], None, None, None, ex["video_url"], cid))
    return out


def _sync_table(cur, key, set_id, want, now):
    """Make one set's rows in one table match `want`, editing rows in place by
    position so row ids (and the users' logs pointing at them) survive.
    Returns (rows changed, logs lost to surplus-row deletes)."""
    table, cols, log_table, log_col = _TABLES[key]
    cur.execute(f"SELECT id, {', '.join(cols)}, sort_order FROM {table} WHERE eka_set_id = %s ORDER BY sort_order, id", (set_id,))
    have = cur.fetchall()
    changed = 0
    for i, vals in enumerate(want):
        row = (*vals, (i + 1) * 10)
        if i < len(have):
            if tuple(have[i][1:]) != row:
                cur.execute(f"UPDATE {table} SET {', '.join(c + ' = %s' for c in cols)}, sort_order = %s, updated_at = %s WHERE id = %s",
                            (*row, now, have[i][0]))
                changed += 1
        else:
            cur.execute(f"INSERT INTO {table} (eka_set_id, {', '.join(cols)}, sort_order, created_at, updated_at) "
                        f"VALUES (%s, {', '.join(['%s'] * len(cols))}, %s, %s, %s)", (set_id, *row, now, now))
            changed += 1
    extra = [r[0] for r in have[len(want):]]
    lost = 0
    if extra:  # only when a day now has fewer items than before; deleting cascades logs
        marks = ",".join(["%s"] * len(extra))
        cur.execute(f"SELECT COUNT(*) FROM {log_table} WHERE {log_col} IN ({marks})", extra)
        lost = cur.fetchone()[0]
        cur.execute(f"DELETE FROM {table} WHERE id IN ({marks})", extra)
        changed += len(extra)
    return changed, lost


def apply(plan, cache):
    """Create or update each user's own sets in place. Safe to re-run daily:
    unchanged rows aren't touched, and a level change or a newly approved week
    rewrites the affected rows without deleting the user's logs."""
    item_map = json.load(open(MAP_PATH)) if os.path.exists(MAP_PATH) else {}
    conn = myheart_db._get_connection()
    created = updated = unchanged = skipped = lost_total = 0
    with conn:
        cur = conn.cursor()
        if item_map:  # drop mappings whose content_items row was deleted on their side
            cur.execute(f"SELECT id FROM content_items WHERE id IN ({','.join(['%s'] * len(item_map))})", list(item_map.values()))
            alive = {r[0] for r in cur.fetchall()}
            item_map = {k: v for k, v in item_map.items() if v in alive}
        for u in plan:
            pieces = [p for d in u["days"].values() for p in d["knowledge"] + d["activities"] + d["exercises"]]
            if not all(p["key"] in cache for p in pieces):
                # A translation outage must not shrink sets (and delete logged rows): leave this user as is.
                print(f"  user {u['user_id']}: untranslated pieces, sets left as is")
                skipped += 1
                continue
            now = int(time.time())
            try:
                cur.execute("SELECT day_of_week, id FROM eka_sets WHERE user_id = %s", (u["user_id"],))
                sets = dict(cur.fetchall())
                is_new = not sets
                changed = 0
                for day, items in u["days"].items():
                    if day not in sets:
                        cur.execute("INSERT INTO eka_sets (user_id, day_of_week, risk_level, created_at, updated_at) "
                                    "VALUES (%s,%s,NULL,%s,%s)", (u["user_id"], day, now, now))
                        sets[day] = cur.lastrowid
                    day_changed = 0
                    for key, want in _want(items, cache, cur, item_map, now).items():
                        c, lost = _sync_table(cur, key, sets[day], want, now)
                        day_changed += c
                        lost_total += lost
                    if day_changed:
                        cur.execute("UPDATE eka_sets SET updated_at = %s WHERE id = %s", (now, sets[day]))
                    changed += day_changed
                conn.commit()
                if is_new:
                    created += 1
                elif changed:
                    updated += 1
                    print(f"  user {u['user_id']} ({u['level']}): {changed} rows updated")
                else:
                    unchanged += 1
            except Exception:
                conn.rollback()
                raise
            finally:
                json.dump(item_map, open(MAP_PATH, "w"), indent=1)
    print(f"Own sets: {created} users created, {updated} updated, {unchanged} unchanged, {skipped} left as is (untranslated)"
          + (f"; {lost_total} logs removed with surplus rows" if lost_total else ""))


def remove(user_ids):
    conn = myheart_db._get_connection()
    with conn, conn.cursor() as cur:
        cur.execute(f"DELETE FROM eka_sets WHERE user_id IS NOT NULL AND user_id IN ({','.join(['%s'] * len(user_ids))})", user_ids)
        print(f"Deleted {cur.rowcount} own sets.")
        conn.commit()


def _preview(plan, cache, week):
    out = []
    for u in plan:
        days = {}
        for day, items in u["days"].items():
            days[day] = {
                "knowledge": [{"bm": cache.get(p["key"], {}).get("bm"), "en": p["en"]} for p in items["knowledge"]],
                "activities": [{"bm": cache.get(p["key"], {}).get("bm", {}).get("title"), "en": p["en"]} for p in items["activities"]],
                "exercises": [{**{k: e[k] for k in ("title", "duration_minutes", "difficulty", "video_url")},
                               "bm": cache.get(e["key"], {}).get("bm", {}).get("content"), "en": e["en"]["content"]}
                              for e in items["exercises"]],
            }
        out.append({"user_id": u["user_id"], "name": u["name"], "level": u["level"], "groups": u["groups"], "days": days})
    json.dump({"source_week": week, "users": out}, open(PREVIEW_PATH, "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--remove", type=int, nargs="+", metavar="USER_ID")
    a = ap.parse_args()
    if a.remove:
        remove(a.remove)
        sys.exit()
    session = db.SessionLocal()
    plan, week = build_plan(session)
    print(f"{len(plan)} users, content from week {week}")
    if not plan:
        print("Nothing to push: MHC sets left as they are.")
        sys.exit()
    cache = translate(plan)
    _preview(plan, cache, week)
    missing = {p["key"] for u in plan for d in u["days"].values()
               for p in d["knowledge"] + d["activities"] + d["exercises"] if p["key"] not in cache}
    print(f"Preview: {PREVIEW_PATH}  ({len(missing)} pieces untranslated)")
    if a.apply:
        apply(plan, cache)
