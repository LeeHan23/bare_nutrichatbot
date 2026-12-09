"""
eval/test_lang_id.py — fastText LID (bm_normalise.detect_language) vs the
word-count heuristic (bm_normalise._word_count_malay), no network, no LLM.

Question it answers: does the message get routed as Malay (so the reply is in
Malaysian Malay) when it should, and is dialect/colloquial text flagged as
non-standard (the hook for a later gloss/normalise step)?

Data:
  1. DBP-Dialect (malaysia-ai/DBP-Dialect): real dialect example sentences
     from a dialect dictionary, 7 dialects. Expected: Malay.
  2. eval/dialect_testset.jsonl (scripts/build_dialect_testset.py): standard,
     dialect, short-form rows expected Malay; Manglish rows reported only.
     Synthetic dialect rows count only if reviewed OK, unless --all-rows.
  3. eval/test_rag.py questions: 'bilingual' tag = Malay, untagged = English.

Usage: python eval/test_lang_id.py [--all-rows] [--out eval/results/lang_id.json]
"""
import argparse
import collections
import json
import sys
from pathlib import Path

import pandas as pd
from huggingface_hub import hf_hub_download

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))
import bm_normalise as bm  # noqa: E402

DBP_FILES = ["johor", "kedah", "kelantan", "melaka", "negeri_sembilan", "pahang", "pulau_pinang"]


ft_is_malay = bm.looks_malay  # fastText OR word count (the live routing)


def dbp_sentences() -> list[tuple[str, str]]:
    """(dialect, sentence). Columns shift between files, so take the column
    just before the last IPA ('[...]') column: that's the example sentence."""
    out = []
    for name in DBP_FILES:
        df = pd.read_parquet(hf_hub_download("malaysia-ai/DBP-Dialect", f"data/{name}-00000-of-00001.parquet",
                                             repo_type="dataset"))
        for row in df.itertuples(index=False):
            vals = [v if isinstance(v, str) else "" for v in row]
            ipa = [i for i, v in enumerate(vals) if v.startswith("[") and " " in v and i > 0]
            if ipa and len(vals[ipa[-1] - 1].split()) >= 3:
                out.append((name, vals[ipa[-1] - 1].strip()))
    return out


def score(items, want_malay: bool):
    n = len(items)
    heur = sum(bm._word_count_malay(t) == want_malay for t in items)
    ft = sum(ft_is_malay(t) == want_malay for t in items)
    return {"n": n, "heuristic": round(heur / n, 3) if n else None, "fasttext": round(ft / n, 3) if n else None}


def labels(items):
    c = collections.Counter((bm.detect_language(t) or ("none", 0))[0] for t in items)
    return {k: round(v / len(items), 3) for k, v in c.most_common()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all-rows", action="store_true", help="include unreviewed synthetic dialect rows")
    ap.add_argument("--out")
    a = ap.parse_args()
    assert bm.detect_language("boleh saya makan pisang") is not None, "fastText model/package missing"

    res = {}
    dbp = dbp_sentences()
    by_d = collections.defaultdict(list)
    for d, s in dbp:
        by_d[d].append(s)
    res["dbp_dialect_real"] = {d: {**score(v, True), "labels": labels(v)} for d, v in by_d.items()}
    res["dbp_dialect_real"]["ALL"] = score([s for _, s in dbp], True)

    ts = ROOT / "eval/dialect_testset.jsonl"
    if ts.exists():
        rows = [json.loads(line) for line in ts.read_text().splitlines()]
        rows = [r for r in rows if r["text"] and r["review"] != "DROP"
                and (a.all_rows or r["kind"] != "dialect" or r["review"] == "OK" or r["review"].startswith("FIX"))]
        txt = lambda r: r["review"][4:].strip() if r["review"].startswith("FIX") else r["text"]  # noqa: E731
        for kind in ("standard", "dialect", "shortform"):
            items = [txt(r) for r in rows if r["kind"] == kind]
            if items:
                res[f"testset_{kind}"] = {**score(items, True), "labels": labels(items)}
        mg = [txt(r) for r in rows if r["kind"] == "manglish"]
        if mg:
            res["testset_manglish"] = {"n": len(mg), "heuristic_malay": round(sum(map(bm._word_count_malay, mg)) / len(mg), 3),
                                       "fasttext_malay": round(sum(map(ft_is_malay, mg)) / len(mg), 3), "labels": labels(mg)}

    import test_rag
    qs = [(c["question"], set(c.get("tags", []))) for c in test_rag.CASES]
    res["test_rag_bm"] = score([q for q, t in qs if "bilingual" in t], True)
    res["test_rag_en"] = score([q for q, t in qs if not t & {"bilingual", "manglish"}], False)

    for k, v in res.items():
        if k == "dbp_dialect_real":
            print("dbp_dialect_real (real dialect sentences, expect Malay):")
            for d, s in v.items():
                print(f"  {d:16} n={s['n']:4}  heuristic={s['heuristic']}  fasttext={s['fasttext']}  {s.get('labels', '')}")
        else:
            print(f"{k:18} {v}")
    if a.out:
        Path(a.out).write_text(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
