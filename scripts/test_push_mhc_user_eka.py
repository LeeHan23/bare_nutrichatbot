"""Self-check for push_mhc_user_eka's RulesPolicy plan pieces (no DB, no LLM):
    python scripts/test_push_mhc_user_eka.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import push_mhc_user_eka as p


def _mat(mid, n, **task):
    return {"id": mid, "content": {"format": "rulespolicy", "tasks": [{**task, "title": f"T{mid}-{i}"} for i in range(n)]}}


# One group: day d gets that day's task, then the next days' (7 tasks -> each shown 3x a week).
one = [_mat(1, 7)]
assert [i for _, i in p._day_slots(one, 0, 3)] == [0, 1, 2]
assert [i for _, i in p._day_slots(one, 6, 3)] == [6, 0, 1]
# Two groups: each group's task for that day comes first.
two = [_mat(1, 7), _mat(2, 7)]
assert [(m["id"], i) for m, i in p._day_slots(two, 3, 3)] == [(1, 3), (2, 3), (1, 4)]
# Fewer tasks than slots: no repeats.
assert len(p._day_slots([_mat(1, 2)], 0, 3)) == 2

k = p._knowledge_piece(_mat(5, 7, key_points=["a", "b"], actionable_tip="tip", warning_signs="ws"), 2)
assert k["key"] == "k5:2" and k["en"]["content"] == "• a\n• b\n\nTip: tip\n\nWarning signs: ws"

a = p._activity_piece(_mat(6, 7, suggested_activity="walk", frequency="daily", reminder_or_nudge="go", adaptation_tip="sit"), 1)
assert a["en"]["content"] == "walk\n\nHow often: daily\n\nReminder: go\n\nIf it's hard: sit"

# An exercise the catalog no longer allows at the user's level is dropped.
ex = _mat(9, 7, intensity="Moderate", exercise_type="Cooling Down", stop_conditions=["chest pain"],
          instructions=["sit"], safety_note="breathe", progression="Not allowed at this level.")
ex["content"]["tasks"][0]["title"] = "Senaman abdomen 1"
assert p._exercise_piece(ex, 0, {}) is None
cat = {("Senaman abdomen 1", "Moderate", "Cooling Down"): {"exercise_title": "Senaman abdomen 1", "video_duration": "1:05",
                                                            "min_loop": 2.0, "intensity_tier": "Moderate", "youtube_link": "u"}}
e = p._exercise_piece(ex, 0, cat)
assert e["duration_minutes"] == 3 and e["difficulty"] == 2 and "Stop immediately if:\n• chest pain" in e["en"]["content"]
print("ok")
