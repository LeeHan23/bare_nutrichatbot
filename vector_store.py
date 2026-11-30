import os
import json
import time
from functools import lru_cache
from typing import List, Optional, Set

from dotenv import load_dotenv
from pydantic import Field
from langchain_community.vectorstores import PGVector
from langchain_core.retrievers import BaseRetriever
from langchain_core.documents import Document
from langchain_core.callbacks.manager import CallbackManagerForRetrieverRun

from embeddings import get_embedding_function

load_dotenv()

PGVECTOR_URL = os.environ.get(
    "PGVECTOR_URL",
    os.environ.get(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/nutribot",
    ),
)

# Persisted retrieval-quality signal — the [TopicBoost] print line below was
# previously the only record of retrieval behavior (stdout/journald only, no
# way to analyze it later). This appends one JSON line per query instead,
# so "is retrieval the bottleneck on this failure" can eventually be answered
# from data instead of re-reading logs by hand (see docs/eval_and_roadmap.md
# Part C #4 / Part D). Path is computed from this file's location, not cwd —
# relative paths here have bitten cron jobs before in this project.
RETRIEVAL_LOG_PATH = os.getenv(
    "RETRIEVAL_LOG_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "retrieval_quality.jsonl"),
)


def _log_retrieval_quality(record: dict) -> None:
    """Best-effort JSONL append. Never let logging break retrieval itself."""
    try:
        os.makedirs(os.path.dirname(RETRIEVAL_LOG_PATH), exist_ok=True)
        with open(RETRIEVAL_LOG_PATH, "a") as f:
            f.write(json.dumps(record) + "\n")
    except Exception as e:
        print(f"[TopicBoost] retrieval-quality log write failed: {e}")


# ────────────────────────────────────────────────────────────────────────
# TOPIC TAXONOMY
# ────────────────────────────────────────────────────────────────────────
# Maps a phrase that might appear in a query (or patient condition) to a
# set of doc_topics tags used in the metadata. When a phrase is found in
# the query, chunks tagged with the listed topics get a score boost.
#
# Both English and Bahasa Malaysia phrases are supported. To extend, just
# add another entry. Keep phrases lowercase.

TOPIC_HINTS = {
    # Hypertension / blood pressure
    "hypertension":            {"hypertension", "blood pressure", "hypertension management"},
    "high blood pressure":     {"hypertension", "blood pressure", "hypertension management"},
    "blood pressure":          {"hypertension", "blood pressure", "hypertension management"},
    "darah tinggi":            {"hypertension", "blood pressure", "hypertension management"},
    "tekanan darah":           {"hypertension", "blood pressure"},

    # Heart failure
    "heart failure":           {"heart failure", "HF management"},
    "congestive heart":        {"heart failure", "HF management"},
    "fluid restriction":       {"heart failure", "HF management"},
    "fluid overload":          {"heart failure", "HF management"},
    "kegagalan jantung":       {"heart failure"},

    # Cholesterol / lipids / fats
    "cholesterol":             {"cholesterol", "lipid management", "cholesterol management",
                                "dyslipidaemia", "lipid disorder"},
    "cholestrol":              {"cholesterol", "lipid management"},  # misspelling in source docs
    "lipid":                   {"lipid management", "dyslipidaemia"},
    "ldl":                     {"cholesterol", "lipid management"},
    "hdl":                     {"cholesterol", "lipid management"},
    "trans fat":               {"cholesterol management", "dyslipidaemia", "fats"},
    "saturated fat":           {"cholesterol management", "dyslipidaemia", "fats"},
    " fat ":                   {"cholesterol management", "dyslipidaemia", "fats"},
    "fats":                    {"cholesterol management", "dyslipidaemia", "fats"},
    "lemak":                   {"cholesterol management", "dyslipidaemia", "fats"},

    # Sodium / salt
    "sodium":                  {"sodium intake", "sodium reduction", "DASH diet"},
    "salt":                    {"sodium intake", "sodium reduction"},
    "garam":                   {"sodium intake", "sodium reduction"},
    "masin":                   {"sodium intake", "sodium reduction"},

    # Diabetes / blood sugar
    "diabetes":                {"diabetes", "T2DM", "diabetes management", "blood sugar"},
    "diabetic":                {"diabetes", "T2DM", "diabetes management"},
    "blood sugar":             {"blood sugar", "diabetes management", "glucose"},
    "blood glucose":           {"blood sugar", "diabetes management", "glucose"},
    "kencing manis":           {"diabetes", "T2DM", "blood sugar"},
    "gula":                    {"diabetes", "blood sugar", "sugar intake"},
    "t2dm":                    {"diabetes", "T2DM", "DSME"},

    # Coronary artery disease / cardiac events
    "cad":                     {"CAD", "coronary artery disease", "stable angina"},
    "coronary":                {"CAD", "coronary artery disease", "coronary heart disease"},
    "angina":                  {"CAD", "stable angina", "coronary artery disease"},
    "chest pain":              {"CAD", "stable angina"},
    "heart attack":            {"CAD", "coronary heart disease", "post-MI care"},
    "myocardial infarction":   {"CAD", "coronary heart disease", "post-MI care"},
    "post-mi":                 {"post-MI care", "cardiac rehabilitation"},
    "pci":                     {"PCI", "coronary intervention", "post-procedure care"},

    # Exercise / physical activity
    "exercise":                {"physical activity", "exercise", "exercise prescription",
                                "cardiac exercise", "cardiac rehabilitation"},
    "physical activity":       {"physical activity", "exercise"},
    "workout":                 {"physical activity", "exercise"},
    "senaman":                 {"physical activity", "exercise"},
    "aktiviti fizikal":        {"physical activity", "exercise"},
    "bersenam":                {"physical activity", "exercise"},

    # Cardiac rehab
    "rehab":                   {"cardiac rehabilitation"},
    "rehabilitation":          {"cardiac rehabilitation"},

    # Smoking / tobacco
    "smoking":                 {"smoking cessation", "tobacco", "tobacco use disorder"},
    "smoke":                   {"smoking cessation", "tobacco"},
    "cigarette":               {"smoking cessation", "tobacco"},
    "tobacco":                 {"smoking cessation", "tobacco"},
    "nicotine":                {"smoking cessation", "tobacco", "nicotine"},
    "merokok":                 {"smoking cessation", "tobacco", "berhenti merokok"},
    "berhenti merokok":        {"smoking cessation", "berhenti merokok"},

    # Mental health
    "depression":              {"depression", "mental health", "psychological health"},
    "anxiety":                 {"mental health", "psychological health", "anxiety"},
    "stress":                  {"psychological health", "stress", "mental health"},

    # General diet / nutrition (broad — match on common eating words)
    "diet":                    {"nutrition", "diet", "MDG", "heart-healthy diet", "healthy eating"},
    "nutrition":               {"nutrition", "diet", "MDG", "heart-healthy diet"},
    " eat ":                   {"nutrition", "diet", "heart-healthy diet", "healthy eating"},
    "makan":                   {"nutrition", "diet", "MDG", "heart-healthy diet"},
    "pemakanan":               {"nutrition", "diet", "MDG"},
    "food":                    {"nutrition", "diet", "healthy eating"},

    # Sleep
    "sleep":                   {"sleep", "healthy lifestyle"},
    "tidur":                   {"sleep", "healthy lifestyle"},

    # Sugar
    "sugar":                   {"sugar intake", "diabetes management"},

    # CVD / overall cardiovascular
    "cvd":                     {"CVD prevention", "cardiovascular health", "ASCVD prevention"},
    "cardiovascular":          {"CVD prevention", "cardiovascular health"},
    "heart disease":           {"CVD prevention", "cardiovascular health",
                                "coronary heart disease"},
    "ascvd":                   {"ASCVD prevention", "CVD prevention"},

    # Chronic kidney disease / renal nutrition
    "chronic kidney":          {"CKD", "renal nutrition", "kidney disease management"},
    "kidney disease":          {"CKD", "renal nutrition", "kidney disease management"},
    " ckd ":                   {"CKD", "renal nutrition", "kidney disease management"},
    "renal":                   {"CKD", "renal nutrition", "kidney disease management"},
    "potassium":               {"CKD", "renal nutrition", "potassium restriction"},
    "phosphorus":              {"CKD", "renal nutrition", "phosphorus restriction"},
    "fluid restriction":       {"CKD", "heart failure", "HF management"},
    "penyakit buah pinggang":  {"CKD", "renal nutrition"},
    "ginjal":                  {"CKD", "renal nutrition"},

    # PCOS / insulin resistance
    "pcos":                    {"PCOS", "insulin resistance", "hormonal health"},
    "polycystic":              {"PCOS", "insulin resistance"},
    "insulin resistance":      {"insulin resistance", "T2DM", "diabetes management"},
    "rintangan insulin":       {"PCOS", "insulin resistance"},

    # Obesity / weight
    "obesity":                 {"obesity", "weight management", "BMI"},
    "overweight":              {"obesity", "weight management"},
    "berat badan":             {"obesity", "weight management"},
    "obesiti":                 {"obesity", "weight management"},

    # Post-surgical / cardiac procedures
    "cabg":                    {"cardiac rehabilitation", "post-MI care", "CAD"},
    "post-cabg":               {"cardiac rehabilitation", "post-MI care"},
    "bypass":                  {"cardiac rehabilitation", "CAD"},
    "stent":                   {"PCI", "post-procedure care", "CAD"},
}


def detect_query_topics(query: str) -> Set[str]:
    """Match a query against TOPIC_HINTS, return the union of matched topic tags."""
    q = " " + query.lower() + " "  # padding lets us match " eat " etc.
    matched: Set[str] = set()
    for phrase, topics in TOPIC_HINTS.items():
        if phrase in q:
            matched.update(topics)
    return matched


# ────────────────────────────────────────────────────────────────────────
# COMPONENT DETECTION (MyHeartCoach 10-Component taxonomy — see taxonomy.py)
# ────────────────────────────────────────────────────────────────────────
# Deliberately conservative: only phrases with essentially no plausible
# dietary framing are mapped. Condition words also present in TOPIC_HINTS
# (hypertension, diabetes, cholesterol, CKD, heart failure...) are NOT
# mapped here — today's live traffic asks about those conditions almost
# entirely in a dietary context (e.g. "what can I eat with CKD"), and 100%
# of existing base_knowledge chunks are tagged doc_components=["nutrition"].
# Gating those phrases to a non-nutrition component would hard-filter real,
# working Nutrition retrieval down to zero chunks — the one regression this
# feature must not cause. Detection defaults to None (no filter, current
# behavior) whenever it isn't confident.
# (2026-09-28: every component now has grounded chunks, so the zero-chunk
# risk above no longer applies; condition words stay unmapped anyway, since
# dietary questions about them still belong to nutrition.)
# ponytail: keyword heuristic, will misclassify some phrasings — a miss just
# means the scope block doesn't fire and the question is answered as
# nutrition, same as before this feature existed. Upgrade path:
# an LLM intent-classification pass, if misses on a populated component
# prove costly in eval.
COMPONENT_HINTS = {
    # Medication — the explicit safety case (dosing/stopping/replacing a
    # prescribed medicine): broadest net of the group since an ungrounded
    # answer here is the highest-harm miss.
    "should i stop my medication":   "medication",
    "should i stop taking":          "medication",
    "stop my medication":            "medication",
    "skip my medication":            "medication",
    "double my dose":                "medication",
    "dose of my":                    "medication",
    "my prescription":               "medication",
    "statin dose":                   "medication",
    "ubat saya":                     "medication",
    "dos ubat":                      "medication",
    "berhenti ambil ubat":           "medication",
    # 2026-10-22: drug classes and own-medicine phrasings. Before this, ~90%
    # of plain medication questions routed to None (answered as nutrition,
    # with no dosing/deferral rule). Myth cases ("stopped my diabetes
    # medication because of peria") deliberately still route to None.
    "adjust my medication":          "medication",
    "change my medication":          "medication",
    "reduce my medication":          "medication",
    " my meds ":                     "medication",
    "increase or decrease my":       "medication",
    "medication dose":               "medication",
    "dosage":                        "medication",
    "dos saya":                      "medication",
    "dos jantung":                   "medication",
    "prescribed medication":         "medication",
    "medication schedule":           "medication",
    "hypertension meds":             "medication",
    "hypertension medication":       "medication",
    "blood pressure medication":     "medication",
    "ace inhibitor":                 "medication",
    "beta blocker":                  "medication",
    "beta-blocker":                  "medication",
    "diuretic":                      "medication",
    "calcium channel blocker":       "medication",
    "my statins":                    "medication",
    "side effects from my":          "medication",
    "ubat-ubatan":                   "medication",

    # Tobacco / Nicotine / Alcohol — cessation framing, not dietary
    "quit smoking":                  "tobacco_nicotine_alcohol",
    "stop smoking":                  "tobacco_nicotine_alcohol",
    "vaping":                        "tobacco_nicotine_alcohol",
    "e-cigarette":                   "tobacco_nicotine_alcohol",
    "berhenti merokok":              "tobacco_nicotine_alcohol",
    "cut down on alcohol":           "tobacco_nicotine_alcohol",
    "quit drinking":                 "tobacco_nicotine_alcohol",
    "smoking":                       "tobacco_nicotine_alcohol",
    "tobacco":                       "tobacco_nicotine_alcohol",
    "nicotine":                      "tobacco_nicotine_alcohol",
    "nikotin":                       "tobacco_nicotine_alcohol",
    "merokok":                       "tobacco_nicotine_alcohol",

    # Psychosocial — mental health / stress framing
    "i feel depressed":              "psychosocial",
    "i feel anxious":                "psychosocial",
    "i am stressed":                 "psychosocial",
    "mental health":                 "psychosocial",
    "cemas":                         "psychosocial",
    "tertekan":                      "psychosocial",
    "stress affect":                 "psychosocial",
    "anxiety":                       "psychosocial",
    "depression":                    "psychosocial",
    "depresi":                       "psychosocial",
    "emotions":                      "psychosocial",
    "emotional":                     "psychosocial",
    "feel really down":              "psychosocial",
    "psychologist":                  "psychosocial",
    "therapy plan":                  "psychosocial",

    # Exercise — structured workout framing
    "workout plan":                  "exercise",
    "exercise routine":              "exercise",
    "exercise video":                "exercise",
    "senaman video":                 "exercise",
    "training plan":                 "exercise",
    "what exercise should i":        "exercise",
    "what exercises should i":       "exercise",
    "type of exercise":              "exercise",
    "exercise intensity":            "exercise",
    "safe to exercise":              "exercise",
    "how often should i exercise":   "exercise",
    "senaman apa":                   "exercise",
    "jenis senaman":                 "exercise",
    "exercises":                     "exercise",
    "exercise catalog":              "exercise",
    "katalog senaman":               "exercise",
    "strength training":             "exercise",
    "high-intensity":                "exercise",
    "interval training":             "exercise",
    "latihan senaman":               "exercise",
    "senaman yang":                  "exercise",
    "push-up":                       "exercise",
    "lift weights":                  "exercise",
    "start running":                 "exercise",
    "go running":                    "exercise",
    "5km":                           "exercise",

    # Physical Activity — general daily movement framing
    "how many steps":                "physical_activity",
    "daily movement":                "physical_activity",
    "sedentary":                     "physical_activity",
    "aktiviti harian":               "physical_activity",
    "daily steps":                   "physical_activity",
    "physical activity":             "physical_activity",
    "aktiviti fizikal":              "physical_activity",
    "stay active":                   "physical_activity",
    "time i spend sitting":          "physical_activity",
    "walking":                       "physical_activity",

    # Foundations — pure disease-definition / "what is X" framing
    "what is a heart attack":        "foundations",
    "what is heart failure":         "foundations",
    "what causes heart disease":     "foundations",
    "apa itu penyakit jantung":      "foundations",
    "risk for heart disease":        "foundations",
    "coronary artery disease":       "foundations",
    "arrhythmia":                    "foundations",
    "check-up":                      "foundations",
    " ecg ":                         "foundations",
    "masalah jantung":               "foundations",
    "treatment plan":                "foundations",

    # Blood pressure / Lipid / Diabetes / Weight (added 2026-09-28). Only
    # definitional or reading/result phrasings, never the bare condition
    # word, so "what can I eat for my blood pressure" still routes to
    # nutrition. Safe now: every one of these components has grounded
    # chunks since the 2026-09-07 document drop (>=500 each).
    "what is blood pressure":        "blood_pressure",
    "check my blood pressure":       "blood_pressure",
    "systolic":                      "blood_pressure",
    "diastolic":                     "blood_pressure",
    "apa itu tekanan darah":         "blood_pressure",
    "blood pressure measure":        "blood_pressure",
    "blood pressure reading":        "blood_pressure",
    "bp reading":                    "blood_pressure",
    "target blood pressure":         "blood_pressure",
    "blood pressure to fluctuate":   "blood_pressure",
    "tekanan darah saya":            "blood_pressure",
    "what is ldl":                   "lipid",
    "what is hdl":                   "lipid",
    "what are triglycerides":        "lipid",
    "lipid panel":                   "lipid",
    "lipid profile":                 "lipid",
    "apa itu kolesterol":            "lipid",
    "ldl and hdl":                   "lipid",
    "my ldl":                        "lipid",
    "ldl levels":                    "lipid",
    "sasaran hdl":                   "lipid",
    "triglycerides levels":          "lipid",
    "cholesterol levels":            "lipid",
    "lipid test":                    "lipid",
    "kolesterol jahat":              "lipid",
    "hba1c":                         "diabetes",
    "what is prediabetes":           "diabetes",
    "insulin dose":                  "diabetes",
    "apa itu kencing manis":         "diabetes",
    "prediabetes":                   "diabetes",
    "insulin saya":                  "diabetes",
    "blood glucose readings":        "diabetes",
    "monitor my blood sugar":        "diabetes",
    "my blood sugar":                "diabetes",
    "my current blood sugar":        "diabetes",
    "glukos darah":                  "diabetes",
    "what is bmi":                   "weight",
    "my bmi":                        "weight",
    "waist circumference":           "weight",
    "weight loss injection":         "weight",
    "apa itu bmi":                   "weight",
    "healthy weight":                "weight",
    "current weight":                "weight",
    "weight loss plan":              "weight",
    "weight management":             "weight",
    "berat badan":                   "weight",
}


def detect_query_component(query: str) -> str | None:
    """Best-effort match against COMPONENT_HINTS. Returns None (no filter)
    when nothing confidently matches — see COMPONENT_HINTS comment above.
    """
    q = " " + query.lower() + " "
    for phrase, component in COMPONENT_HINTS.items():
        if phrase in q:
            return component
    return None


# ────────────────────────────────────────────────────────────────────────
# RETRIEVERS
# ────────────────────────────────────────────────────────────────────────
def get_connection_string() -> str:
    url = PGVECTOR_URL
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


class MergedRetriever(BaseRetriever):
    """Combines results from multiple retrievers, deduplicating by page_content."""
    retrievers: List[BaseRetriever]

    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> List[Document]:
        seen = set()
        results = []
        for retriever in self.retrievers:
            for doc in retriever.invoke(query):
                if doc.page_content not in seen:
                    seen.add(doc.page_content)
                    results.append(doc)
        return results


class TopicBoostedRetriever(BaseRetriever):
    """
    Wraps a base retriever and re-ranks results by topic overlap.

    Algorithm:
        1. Fetch candidates from the base retriever (a larger pool than top_k)
        2. Detect query topics from TOPIC_HINTS
        3. Add patient conditions as additional topic signals if provided
        4. Score each candidate:
               final_score = (1 / (rank+1))   # original ranking
                           + boost_factor × overlap_ratio
        5. Sort and return the top_k candidates

    Designed to be soft, not destructive:
      - Chunks without doc_topics still appear if embedding-similar
      - Chunks with no topic match keep their original rank
      - If query has no topic signal, returns base ranking unchanged
    """
    base_retriever: BaseRetriever
    top_k: int = 5
    boost_factor: float = 0.5
    patient_conditions: List[str] = Field(default_factory=list)
    component: Optional[str] = None

    class Config:
        arbitrary_types_allowed = True

    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> List[Document]:
        candidates = self.base_retriever.invoke(query)
        if not candidates:
            return []

        # Component gate (hard filter, not a boost): keep a chunk if it has
        # no doc_components tag (legacy/unscoped — never silently excluded)
        # or if self.component is one of its tags. A chunk tagged only for
        # e.g. "medication" should not surface for a Nutrition question.
        if self.component:
            candidates = [
                d
                for d in candidates
                if not d.metadata.get("doc_components")
                or self.component in d.metadata["doc_components"]
            ]
            if not candidates:
                return []

        # Detect topics — combine query and patient condition signals
        query_topics = detect_query_topics(query)
        for cond in self.patient_conditions:
            query_topics |= detect_query_topics(cond)

        if not query_topics:
            # No topic signal → return base ranking, truncated
            _log_retrieval_quality({
                "timestamp": time.time(),
                "query": query,
                "conditions": self.patient_conditions,
                "n_candidates": len(candidates),
                "top_k": self.top_k,
                "query_topics": [],
                "boosted": False,
                "n_boosted": 0,
                "boost_ratio": None,
                "results": [
                    {"rank": rank, "doc_topics": doc.metadata.get("doc_topics", []),
                     "source": doc.metadata.get("source")}
                    for rank, doc in enumerate(candidates[: self.top_k])
                ],
            })
            return candidates[: self.top_k]

        # Score each candidate
        scored = []
        for rank, doc in enumerate(candidates):
            base_score = 1.0 / (rank + 1)
            doc_topics = set(doc.metadata.get("doc_topics", []))
            overlap_ratio = (
                len(query_topics & doc_topics) / len(query_topics)
                if query_topics
                else 0.0
            )
            # Clinically-approved chunks (from Chatbot_Chunks, see
            # scripts/ingest_chatbot_chunks.py) outrank raw PDF chunks at
            # equal topic overlap.
            trust_boost = 0.3 if doc.metadata.get("trust_tier") == "clinical_approved" else 0.0
            final_score = base_score + self.boost_factor * overlap_ratio + trust_boost
            scored.append((final_score, rank, overlap_ratio, doc))

        # Sort by score descending, original rank as tiebreaker
        scored.sort(key=lambda x: (-x[0], x[1]))

        # Observability — visible in systemd logs, and persisted to
        # RETRIEVAL_LOG_PATH for later analysis (see comment above).
        top = scored[: self.top_k]
        n_boosted = sum(
            1 for _, _, _, d in top
            if set(d.metadata.get("doc_topics", [])) & query_topics
        )
        print(
            f"[TopicBoost] topics={sorted(query_topics)} | "
            f"boosted {n_boosted}/{self.top_k} | "
            f"conditions={self.patient_conditions}"
        )
        _log_retrieval_quality({
            "timestamp": time.time(),
            "query": query,
            "conditions": self.patient_conditions,
            "n_candidates": len(candidates),
            "top_k": self.top_k,
            "query_topics": sorted(query_topics),
            "boosted": True,
            "n_boosted": n_boosted,
            "boost_ratio": round(n_boosted / self.top_k, 3),
            "results": [
                {"rank": orig_rank, "final_score": round(score, 3),
                 "overlap_ratio": round(overlap, 3),
                 "doc_topics": doc.metadata.get("doc_topics", []),
                 "source": doc.metadata.get("source")}
                for score, orig_rank, overlap, doc in top
            ],
        })

        return [doc for _, _, _, doc in top]


# ────────────────────────────────────────────────────────────────────────
# PUBLIC FACTORY
# ────────────────────────────────────────────────────────────────────────
@lru_cache(maxsize=None)
def _store(collection_name: str) -> PGVector:
    # One store (= one SQLAlchemy engine + pool) per collection per process.
    # Building it per request leaked pooled connections: nutribot held 47
    # after 5 days and Postgres hit max_connections=100 (2026-10-18). Safe to
    # share: PGVector looks the collection up by name on every query.
    return PGVector(
        connection_string=get_connection_string(),
        embedding_function=get_embedding_function(),
        collection_name=collection_name,
        use_jsonb=True,
    )


def get_retriever(
    client_id: str,
    patient_conditions: List[str] = None,
    component: str | None = None,
) -> BaseRetriever:
    """
    Hybrid retriever:
        base_knowledge + client_{id}_knowledge → merge & dedupe
                                              → component gate (if set)
                                              → topic-boost re-rank
                                              → return top K

    Args:
        client_id: tenant identifier for the per-client collection.
        patient_conditions: optional list of clinical conditions
            (e.g., ["Heart Failure", "Hypertension"]). When provided,
            chunks tagged with related topics are boosted further.
        component: optional MyHeartCoach Component slug (see taxonomy.py).
            When set, chunks tagged with a different doc_components list
            are excluded. None (default) = no filtering, current behavior.
    """
    # Pull a wider candidate pool (k=15 per collection) so the re-ranker
    # has room to actually move things around. Trimmed back to top_k=5
    # in TopicBoostedRetriever.
    base_retriever = _store("base_knowledge").as_retriever(search_kwargs={"k": 15})
    client_retriever = _store(f"client_{client_id}_knowledge").as_retriever(search_kwargs={"k": 15})

    merged = MergedRetriever(retrievers=[base_retriever, client_retriever])

    boosted = TopicBoostedRetriever(
        base_retriever=merged,
        # RETRIEVAL_TOP_K lets an eval run try 3 chunks (~2 s faster) without a code change.
        top_k=int(os.getenv("RETRIEVAL_TOP_K", "5")),
        boost_factor=0.5,
        patient_conditions=patient_conditions or [],
        component=component,
    )

    print(
        f"[VectorStore] Topic-boosted hybrid retriever | "
        f"client_id={client_id} | conditions={patient_conditions or []} | "
        f"component={component}"
    )
    return boosted
