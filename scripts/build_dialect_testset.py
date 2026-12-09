"""Build eval/dialect_testset.jsonl + eval/dialect_review.md.

No real patient dialect messages exist yet, so:
  - SEEDS: developer-written standard-Malay patient messages. The seed IS the
    gold standard-Malay text, and its entities are the gold entity list, so
    gold labels are correct by construction.
  - manglish / shortform rows: developer-written variants of a seed.
  - dialect rows: the seed translated by Mesolitica's
    Malaysian-Qwen2.5-7B-Dialect-Reasoning-GRPO (local Ollama, q8_0) into the
    7 dialects it was trained/evaluated on. Each is back-translated to
    standard Malay and auto-checked (copy, lost entity, Indonesian words,
    round-trip chrF). Every dialect row is PROVISIONAL until a native speaker
    marks it OK in eval/dialect_review.md.

Caveat: rows written by the Mesolitica model will flatter that model in any
later generator bake-off. Score bake-offs on reviewer-approved rows only, and
replace synthetic rows with real patient messages as they arrive.

Model: imported on the Mac Studio by finetune/mac_studio_dialect_model.sh
(the Han Server's 14GB RAM can't convert it). Runbook: docs/mac_studio_runbook.md.

Usage (Han Server; resumable, cache in logs/dialect_gen_cache.json):
  DIALECT_OLLAMA_URL=https://ollama-internal-x9k2.computationalrd.com \
    .venv/bin/python scripts/build_dialect_testset.py
  .venv/bin/python scripts/build_dialect_testset.py --review   # rebuild review sheet only
Env: DIALECT_OLLAMA_URL (default localhost:11434), DIALECT_MODEL, DIALECT_WORKERS (2).
"""
import argparse
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from sacrebleu.metrics import CHRF

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bm_normalise import PAIRS  # noqa: E402  Indonesian words

OUT = ROOT / "eval/dialect_testset.jsonl"
REVIEW = ROOT / "eval/dialect_review.md"
CACHE = ROOT / "logs/dialect_gen_cache.json"
OLLAMA = os.environ.get("DIALECT_OLLAMA_URL", "http://localhost:11434").rstrip("/") + "/api/chat"
MODEL = os.environ.get("DIALECT_MODEL", "mesolitica-dialect-7b")
WORKERS = int(os.environ.get("DIALECT_WORKERS", "2"))
# Mesolitica's own system prompt for this checkpoint (model card).
SYSTEM = ("You are going to enter reasoning mode. First, you try to think step-by-step "
          "in Malay. After that, put your final answer within $\\boxed{}$.")
# The 7 dialects in the model's training/eval set (DBP-Dialect). Terengganu,
# Sabah, Sarawak, Perak are not, so they are left out rather than guessed.
DIALECTS = ["johor", "kedah", "kelantan", "melaka", "negeri sembilan", "pahang", "penang"]
PER_SEED = 3
LOW_CHRF = 50

# (id, standard Malay, strict entities, soft entities, manglish, shortform)
# strict = drug names / numbers: must survive translation verbatim.
# soft = food / symptom / body words: dialects legitimately respell these
#        (dada -> dado), so a miss is CHECK, not FAIL.
SEEDS = [
    ("D01", "Boleh saya makan pisang? Doktor kata buah pinggang saya tak berapa baik.", [], ["pisang", "buah pinggang"],
     "Can I makan pisang ke? Doctor cakap my kidney tak berapa baik.",
     "sy blh mkn pisang x? dr ckp buah pinggang sy x brp elok"),
    ("D02", "Saya suka makan nasi lemak setiap pagi. Adakah itu tidak elok untuk jantung saya?", [], ["nasi lemak", "jantung"],
     "I suka makan nasi lemak every morning, tak elok ke for my heart?", None),
    ("D03", "Berapa banyak air yang saya boleh minum sehari? Kaki saya selalu bengkak.", [], ["air", "bengkak"],
     "How much water can I minum sehari? My kaki always bengkak.",
     "brp byk air sy blh minum sehari? kaki sy slalu bengkak"),
    ("D04", "Saya makan ubat warfarin. Boleh saya makan sayur bayam?", ["warfarin"], ["bayam"],
     "I'm on warfarin, boleh makan bayam tak?", None),
    ("D05", "Saya terlupa makan ubat metformin pagi tadi. Patutkah saya makan 2 biji sekarang?", ["metformin", "2"], ["biji"],
     "I forgot to take my metformin this morning, should I makan 2 biji now?",
     "sy lupa mkn ubat metformin pg td. kena mkn 2 bji skrg ke?"),
    ("D06", "Dada saya rasa sakit dan berat bila saya naik tangga.", [], ["dada", "sakit", "tangga"],
     "My chest rasa sakit and berat when I naik tangga.",
     "dada sy rasa skit n brat bila naik tangga"),
    ("D07", "Saya rasa sesak nafas pada waktu malam dan terpaksa tidur dengan dua bantal.", [], ["nafas", "bantal"],
     "Night time I sesak nafas, kena tidur with two bantal.", None),
    ("D08", "Boleh saya minum teh tarik? Saya sudah kurangkan gula.", [], ["teh tarik", "gula"],
     "Teh tarik boleh tak? I dah kurang gula.",
     "blh minum teh tarik x? sy dh krg gula"),
    ("D09", "Saya makan amlodipine 5mg pada pukul 8 pagi. Boleh saya minum jus limau gedang?", ["amlodipine", "5mg", "8"], ["limau gedang"],
     "I take amlodipine 5mg at 8am, can drink limau gedang juice ke?", None),
    ("D10", "Saya pening kepala bila bangun dari duduk. Adakah ini kesan ubat darah tinggi?", [], ["pening", "darah tinggi"],
     "Every time bangun from duduk I pening, is it my darah tinggi ubat side effect?", None),
    ("D11", "Bolehkah saya makan durian sedikit sahaja? Gula dalam darah saya tinggi.", [], ["durian", "gula"],
     "Durian sikit je ok tak? My sugar tinggi.",
     "durian sikit je blh x? gula drh sy tggi"),
    ("D12", "Saya masak dengan banyak santan. Patutkah saya berhenti?", [], ["santan"],
     "I masak with a lot of santan, should I stop?", None),
    ("D13", "Ikan masin dan budu sedap, tetapi adakah terlalu banyak garam?", [], ["ikan masin", "budu", "garam"],
     "Ikan masin with budu so sedap, but too much garam ke?", None),
    ("D14", "Saya baru keluar hospital selepas serangan jantung. Bila saya boleh mula berjalan?", [], ["hospital", "jantung"],
     "Just keluar hospital after heart attack, when can I start jalan-jalan?", None),
    ("D15", "Doktor suruh saya kurangkan garam. Bagaimana nak masak supaya masih sedap?", [], ["garam"],
     "Doc suruh me reduce garam, how to masak so still sedap?", None),
    ("D16", "Kawan saya kata air rebusan misai kucing boleh ganti ubat buah pinggang. Betul ke?", [], ["misai kucing", "buah pinggang"],
     "My kawan say misai kucing water can replace buah pinggang medicine, betul ke?",
     "kwn sy ckp air misai kucing blh ganti ubat buah pinggang. btul ke?"),
    ("D17", "Saya sudah berhenti makan ubat kolesterol sebab takut rosak hati.", [], ["kolesterol", "hati"],
     "I stop my kolesterol ubat already, takut it rosak my liver.", None),
    ("D18", "Boleh saya makan telur setiap hari? Kolesterol saya tinggi.", [], ["telur", "kolesterol"],
     "Can makan telur every day ah? My kolesterol tinggi.", None),
    ("D19", "Saya minum kopi tiga cawan sehari. Adakah itu terlalu banyak?", [], ["kopi", "cawan"],
     "I minum kopi 3 cawan a day, too much ke?", None),
    ("D20", "Kaki saya kebas dan luka di kaki lambat sembuh.", [], ["kebas", "luka"],
     "My kaki kebas and the luka slow to heal.", None),
    ("D21", "Saya selalu rasa letih dan berdebar-debar selepas makan.", [], ["letih", "berdebar"],
     "Always penat and berdebar-debar after makan.", None),
    ("D22", "Boleh saya ambil aspirin bersama ubat sakit sendi yang saya beli di farmasi?", ["aspirin"], ["sendi", "farmasi"],
     "Can I take aspirin together with the sakit sendi ubat I beli at farmasi?", None),
    ("D23", "Saya sedang berpuasa. Bila masa yang sesuai untuk cucuk insulin?", ["insulin"], ["puasa"],
     "I'm puasa now, what time should I cucuk insulin?", None),
    ("D24", "Gula darah saya pagi tadi 12. Adakah itu bahaya?", ["12"], ["gula"],
     "My sugar this morning 12, bahaya tak?",
     "gula drh sy pg td 12. bahaya x?"),
    ("D25", "Tekanan darah saya 160 per 100 hari ini. Apa yang saya patut buat?", ["160", "100"], ["darah"],
     "My BP today 160/100, what should I do?",
     "BP sy 160/100 hr ni. ape sy kena buat?"),
    ("D26", "Saya makan ubat furosemide dan selalu kencing malam. Boleh saya makan ubat itu pada waktu petang?", ["furosemide"], ["kencing", "petang"],
     "I take furosemide, always kencing at night. Can I take it petang instead?",
     "sy mkn furosemide, slalu kncing mlm. blh mkn ptg x?"),
    ("D27", "Bolehkah saya makan roti canai dengan kuah dal?", [], ["roti canai", "dal"],
     "Roti canai with kuah dal ok or not?", None),
    ("D28", "Saya suka minum air kelapa. Adakah ia selamat untuk buah pinggang saya?", [], ["kelapa", "buah pinggang"],
     "I love air kelapa, safe for my kidney ke?", None),
    ("D29", "Anak saya belikan saya madu dan habbatus sauda. Boleh saya ambil setiap hari?", [], ["madu", "habbatus sauda"],
     "My anak bought me madu and habbatus sauda, can take every day?", None),
    ("D30", "Saya batuk dan kahak berbuih pada waktu malam.", [], ["batuk", "kahak"],
     "Night time I batuk and the kahak berbuih.", None),
    ("D31", "Berapa kali seminggu saya patut bersenam?", [], ["senam"],
     "How many times seminggu should I exercise?", None),
    ("D32", "Saya rasa sakit di bahu kiri dan berpeluh sejuk.", [], ["bahu", "peluh"],
     "My bahu kiri sakit and I berpeluh sejuk.",
     "bahu kiri sy skit n berpeluh sejuk"),
    ("D33", "Bolehkah saya makan mi segera kalau saya buang kuahnya?", [], ["mi segera", "kuah"],
     "Maggi ok tak if I buang the kuah?", None),
    ("D34", "Saya ambil atorvastatin pada waktu malam. Boleh saya tukar ke waktu pagi?", ["atorvastatin"], ["malam", "pagi"],
     "I take atorvastatin at night, can tukar to morning?", None),
    ("D35", "Nenek saya kata selepas pembedahan jantung tidak boleh makan ayam dan telur.", [], ["jantung", "ayam", "telur"],
     "My nenek say after heart operation cannot makan ayam and telur.", None),
    ("D36", "Saya hendak pergi kenduri kahwin hujung minggu ini. Apa yang saya patut elakkan?", [], ["kenduri"],
     "This weekend got kenduri kahwin, what should I avoid?", None),
    ("D37", "Berat badan saya naik 2 kilo dalam 3 hari.", ["2", "3"], ["berat"],
     "My weight naik 2 kilo in 3 days.",
     "berat sy naik 2 kilo dlm 3 hari"),
    ("D38", "Bolehkah saya makan buah-buahan seperti betik dan tembikai?", [], ["betik", "tembikai"],
     "Can eat buah like betik and tembikai?", None),
    ("D39", "Saya merokok sepuluh batang sehari dan mahu berhenti.", [], ["rokok", "batang"],
     "I hisap rokok 10 batang a day, want to stop.", None),
    ("D40", "Mata saya kabur dan saya rasa haus sepanjang masa.", [], ["kabur", "haus"],
     "My eyes kabur and always haus.", None),
    ("D41", "Saya makan nasi dua pinggan setiap kali makan tengah hari.", [], ["nasi", "pinggan"],
     "Lunch time I makan two pinggan nasi.", None),
    ("D42", "Doktor beri saya ubat baru tetapi saya tak faham cara makannya.", [], ["ubat"],
     "Doc gave new ubat but I tak faham how to take.", None),
    ("D43", "Bolehkah saya minum susu pekat manis dalam kopi?", [], ["susu pekat", "kopi"],
     "Can put susu pekat in my kopi?", None),
    ("D44", "Saya rasa sedih dan tak ada semangat sejak sakit jantung.", [], ["sedih", "semangat"],
     "Since my heart problem I feel sedih and no semangat.", None),
    ("D45", "Adakah ikan bilis dan ikan kembung bagus untuk jantung?", [], ["ikan bilis", "ikan kembung"],
     "Ikan bilis and ikan kembung good for heart ke?", None),
    ("D46", "Saya ambil ubat pukul 7 pagi dan pukul 7 malam. Boleh saya makan bersama makanan?", ["7"], ["pagi", "malam"],
     "I take ubat at 7am and 7pm, can take with food?", None),
    ("D47", "Selepas makan kenduri semalam, kaki saya bengkak dan susah bernafas.", [], ["bengkak", "nafas"],
     None, None),
    ("D48", "Saya kerja di kebun pagi-pagi. Bolehkah saya buat kerja berat?", [], ["kebun"],
     None, None),
]

_BOXED = re.compile(r"\\boxed\{(.*)\}", re.S)
_INDO = re.compile(r"(?<![\w-])(" + "|".join(re.escape(k) for k in PAIRS) + r")(?![\w-])", re.I)
_chrf = CHRF()


def _ask(prompt: str) -> str | None:
    """One translation; None if the model never produced a \\boxed{} answer."""
    for _ in range(3):
        # Streamed: a long reasoning reply sent in one piece would hit the
        # Cloudflare tunnel's ~100s timeout when OLLAMA is the Mac Studio.
        r = requests.post(OLLAMA, timeout=600, stream=True, json={
            "model": MODEL, "stream": True, "keep_alive": "15m",
            "options": {"temperature": 0.3, "num_predict": 3000},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
        })
        r.raise_for_status()
        text = "".join(json.loads(line).get("message", {}).get("content", "")
                       for line in r.iter_lines() if line)
        m = _BOXED.findall(text)
        if m:
            return m[-1].strip().strip("$").strip()
    return None


def _norm(s: str) -> str:
    return " ".join(re.findall(r"\w+", s.lower()))


def _flags(seed: str, out: str | None, strict: list, soft: list, back: str | None) -> list[str]:
    if out is None:
        return ["FAIL:no_answer"]
    low = out.lower()
    f = [f"FAIL:lost:{e}" for e in strict if e.lower() not in low]
    f += [f"CHECK:lost:{e}" for e in soft if e.lower() not in low]
    if _norm(out) == _norm(seed):
        f.append("CHECK:unchanged")
    f += sorted({f"CHECK:indonesian:{w.lower()}" for w in _INDO.findall(out)})
    if back is None or _chrf.sentence_score(back, [seed]).score < LOW_CHRF:
        f.append("CHECK:roundtrip_low")
    return f


def generate():
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    jobs = [(sid, d, ms) for i, (sid, ms, *_) in enumerate(SEEDS)
            for d in (DIALECTS[(PER_SEED * i + k) % len(DIALECTS)] for k in range(PER_SEED))]

    def run(job):
        sid, d, ms = job
        key = f"{sid}|{d}"
        if key not in cache:
            out = _ask(f"{ms}\n\nterjemah ke {d}")
            back = _ask(f"{out}\n\nterjemah ke melayu baku") if out else None
            cache[key] = {"text": out, "roundtrip": back}
            CACHE.parent.mkdir(exist_ok=True)
            CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
            print(f"{key}: {out}", flush=True)

    # 2 by default: on the Mac Studio this shares the GPU with production chat.
    with ThreadPoolExecutor(WORKERS) as ex:
        list(ex.map(run, jobs))
    # Free the ~8GB right away (Mac Studio memory is shared with qwen2.5:32b + training).
    requests.post(OLLAMA.replace("/api/chat", "/api/generate"), json={"model": MODEL, "keep_alive": 0}, timeout=60)

    rows = []
    for sid, ms, strict, soft, manglish, shortform in SEEDS:
        ents = {"strict": strict, "soft": soft}
        base = {"seed_id": sid, "gold_ms": ms, "entities": ents}
        rows.append({"id": f"{sid}-std", "kind": "standard", "dialect": None, "text": ms,
                     "source": "developer", "flags": [], "review": "n/a", **base})
        for kind, txt in (("manglish", manglish), ("shortform", shortform)):
            if txt:
                rows.append({"id": f"{sid}-{kind}", "kind": kind, "dialect": None, "text": txt,
                             "source": "developer", "flags": [], "review": "PENDING", **base})
        for key, g in cache.items():
            s, d = key.split("|")
            if s != sid:
                continue
            rows.append({"id": f"{sid}-{d.replace(' ', '_')}", "kind": "dialect", "dialect": d,
                         "text": g["text"], "roundtrip_ms": g["roundtrip"],
                         "roundtrip_chrf": round(_chrf.sentence_score(g["roundtrip"] or "", [ms]).score, 1),
                         "source": f"{MODEL} (q8_0)", "flags": _flags(ms, g["text"], strict, soft, g["roundtrip"]),
                         "review": "PENDING", **base})
    # keep reviewer verdicts from a previous run
    if OUT.exists():
        old = {r["id"]: r["review"] for r in map(json.loads, OUT.read_text().splitlines())}
        for r in rows:
            r["review"] = old.get(r["id"], r["review"])
    OUT.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    print(f"wrote {len(rows)} rows -> {OUT.relative_to(ROOT)}")


def review_sheet():
    rows = [json.loads(line) for line in OUT.read_text().splitlines()]
    cell = lambda s: (s or "—").replace("|", "\\|").replace("\n", " ")  # noqa: E731
    by_kind = {k: [r for r in rows if r["kind"] == k] for k in ("dialect", "manglish", "shortform")}
    n_fail = sum(any(f.startswith("FAIL") for f in r["flags"]) for r in by_kind["dialect"])
    lines = [
        "# Dialect Test Set — Native-Speaker Review Sheet", "",
        "Generated by `scripts/build_dialect_testset.py`. **All rows PROVISIONAL.**", "",
        "- **Gold** is the developer-written standard-Malay seed, so it is correct by construction.",
        "- **Dialect rows** were machine-translated by Mesolitica's dialect model, so their dialect",
        "  text may be wrong, mixed between dialects, or just standard Malay. Flags are auto-checks:",
        "  `FAIL:lost:<x>` drug/number missing, `CHECK:lost:<x>` food/symptom word missing (may be",
        "  a legitimate dialect spelling), `CHECK:unchanged`, `CHECK:indonesian:<w>`,",
        "  `CHECK:roundtrip_low` (back-translation chrF < 50).",
        "- **Manglish / short-form rows** are developer-written.", "",
        "Reviewer: in `eval/dialect_testset.jsonl` set `review` to `OK`, `FIX: <corrected text>`",
        "or `DROP`, then rerun with `--review`. Only `OK` rows count in evals.", "",
        f"Rows: {len(rows)} ({len(by_kind['dialect'])} dialect, {n_fail} with FAIL flags; "
        f"{len(by_kind['manglish'])} Manglish; {len(by_kind['shortform'])} short-form).", "",
    ]
    for d in DIALECTS:
        lines += [f"## {d.title()}", "", "| id | dialect text | gold (standard) | round-trip | chrF | flags | review |",
                  "|---|---|---|---|---|---|---|"]
        for r in by_kind["dialect"]:
            if r["dialect"] == d:
                lines.append(f"| {r['id']} | {cell(r['text'])} | {cell(r['gold_ms'])} | {cell(r['roundtrip_ms'])} "
                             f"| {r['roundtrip_chrf']} | {cell(' '.join(r['flags']))} | {r['review']} |")
        lines.append("")
    for k in ("manglish", "shortform"):
        lines += [f"## {k.title()} (developer-written)", "", "| id | text | gold (standard) | review |", "|---|---|---|---|"]
        lines += [f"| {r['id']} | {cell(r['text'])} | {cell(r['gold_ms'])} | {r['review']} |" for r in by_kind[k]]
        lines.append("")
    REVIEW.write_text("\n".join(lines))
    print(f"wrote {REVIEW.relative_to(ROOT)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--review", action="store_true", help="rebuild the review sheet from the jsonl only")
    a = ap.parse_args()
    # self-check on the flagger, no network
    assert _flags("Saya makan warfarin 5mg.", "Kawe make warfarin 5mg.", ["warfarin", "5mg"], [], "Saya makan warfarin 5mg.") == []
    assert "FAIL:lost:5mg" in _flags("x", "kawe make warfarin", ["5mg"], [], "x")
    assert "CHECK:indonesian:kesehatan" in _flags("x", "untuk kesehatan", [], [], "x")
    assert "CHECK:unchanged" in _flags("Saya makan.", "saya makan", [], [], "Saya makan.")
    assert len({s[0] for s in SEEDS}) == len(SEEDS)
    if not a.review:
        generate()
    review_sheet()
