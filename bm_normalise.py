"""Swap Bahasa Indonesia words that qwen2.5 slips into Bahasa Malaysia replies.

Deterministic, whole-word only, case-preserving. Runs on the finished answer in
rag.py, so the patient, chat history and eval all see the corrected text.

Only words that are NOT also correct Malaysian Malay are listed. Left out on
purpose (valid BM in some sense, would break good sentences): dapat, senang,
waktu, tubuh, jam, setelah, sesudah, sering, agar, kebiasaan, saja, mulai,
sementara, teratur, lemas, jeruk, resep, sodium, nutrisi, stres.
Self-check: python bm_normalise.py
"""
import functools
import re
from pathlib import Path

# Indonesian -> Malaysian. Multi-word entries win over their single words.
PAIRS = {
    # health / body
    "kesehatan": "kesihatan",
    "sehat": "sihat",
    "ginjal": "buah pinggang",
    "kronis": "kronik",
    "cairan": "cecair",
    "nyeri": "sakit",
    "napas": "nafas",
    "bernapas": "bernafas",
    "pusing": "pening",
    "mual": "loya",
    "obesitas": "obesiti",
    "gizi": "pemakanan",
    "bergizi": "berkhasiat",
    "potassium": "kalium",
    # care / medication
    "obat": "ubat",
    "obat-obatan": "ubat-ubatan",
    "dokter": "doktor",
    "pasien": "pesakit",
    "perawat": "jururawat",
    "rumah sakit": "hospital",
    "diresepkan": "ditetapkan",
    "efek samping": "kesan sampingan",
    "efek": "kesan",
    "cek": "periksa",
    # activity
    "aktivitas fisik": "aktiviti fizikal",
    "aktivitas": "aktiviti",
    "fisik": "fizikal",
    "olahraga": "senaman",
    "berolahraga": "bersenam",
    "istirahat": "rehat",
    "beristirahat": "berehat",
    "berenergi": "bertenaga",
    "energi": "tenaga",
    "intensitas": "intensiti",
    "frekuensi": "kekerapan",
    "durasi": "tempoh",
    "menit": "minit",
    "rutinitas": "rutin",
    # food
    "semangka": "tembikai",
    "porsi": "bahagian",
    "sendok": "sudu",
    "piring": "pinggan",
    "asin": "masin",
    "air putih": "air kosong",
    "makan siang": "makan tengah hari",
    "pola makan": "corak pemakanan",
    "makanan olahan": "makanan diproses",
    "makanan cepat saji": "makanan segera",
    "sosis": "sosej",
    "cabai": "cili",
    "kecap": "kicap",
    "saus": "sos",
    "camilan": "snek",
    "daging sapi": "daging lembu",
    "sapi": "lembu",
    "wortel": "lobak merah",
    "pepaya": "betik",
    "alpukat": "avokado",
    # verbs
    "hindari": "elakkan",
    "menghindari": "mengelakkan",
    "dihindari": "dielakkan",
    "coba": "cuba",
    "cobalah": "cubalah",
    "mencoba": "mencuba",
    "batasi": "hadkan",
    "membatasi": "mengehadkan",
    "dibatasi": "dihadkan",
    "kurangi": "kurangkan",
    "mengurangi": "mengurangkan",
    "mengonsumsi": "mengambil",
    "dikonsumsi": "diambil",
    "konsumsi": "pengambilan",
    "asupan": "pengambilan",
    "mengandung": "mengandungi",
    "mendukung": "menyokong",
    "dukungan": "sokongan",
    "disarankan": "disyorkan",
    "menyarankan": "mencadangkan",
    "saran": "cadangan",
    "rekomendasi": "cadangan",
    "kebutuhan": "keperluan",
    "membutuhkan": "memerlukan",
    "merusak": "merosakkan",
    "terbebani": "terbeban",
    # general
    "karena": "kerana",
    "kamu": "anda",
    "untukmu": "untuk anda",
    "dirimu": "diri anda",
    "aman": "selamat",
    "bisa": "boleh",
    "rencana": "pelan",
    "silakan": "sila",
    "kondisi": "keadaan",
    "bahwa": "bahawa",
    "berlanjut": "berlarutan",
    "berkonsultasi": "berbincang",
    "mengontrol": "mengawal",
    "dikontrol": "dikawal",
    "darahmu": "darah anda",
    "tubuhmu": "badan anda",
}

# Same BM detector the prompt uses: common function words, no food names, so an
# English answer that mentions nasi lemak is left alone.
_BM_WORDS = frozenset(
    "saya aku boleh tak tidak apa apakah makan minum untuk dengan ini itu yang sihat ubat "
    "berapa macam mana nak hendak bagus kalau sebab hari ke dah sudah ada kena perlu "
    "bagaimana kenapa mengapa air sakit doktor jantung darah gula garam berhenti".split()
)


def _word_count_malay(text: str) -> bool:
    return len(set(re.findall(r"[a-z]+", text.lower())) & _BM_WORDS) >= 2


_LID_MALAY = {"standard-malay", "local-malay", "socialmedia-indonesian"}


def looks_malay(text: str) -> bool:
    """fastText says Malay, or 2+ BM function words. Additive on purpose:
    fastText calls Manglish like "can I makan nasi tak?" local-english, and the
    word count already routed that to Malay. fastText adds the dialect lines the
    word count misses (eval/test_lang_id.py, 4,611 real DBP-Dialect sentences:
    word count alone 16% Malay)."""
    got = detect_language(text)
    return bool(got and got[0] in _LID_MALAY) or _word_count_malay(text)


# Mesolitica fastText LID (malaya), 227 MB, CPU, sub-ms. Labels: standard-malay,
# local-malay, socialmedia-indonesian, manglish, standard-english, local-english,
# other. It cannot name a regional dialect: Kelantan etc. come out as local-malay
# or socialmedia-indonesian. Download:
#   hf download mesolitica/fasttext-language-detection-v2 fasttext.ftz \
#     --local-dir models/fasttext-language-detection-v2
_LID_PATH = Path(__file__).parent / "models/fasttext-language-detection-v2/fasttext.ftz"


@functools.cache
def _lid():
    try:
        import fasttext
        return fasttext.load_model(str(_LID_PATH))
    except Exception:  # package or model file missing: callers fall back
        return None


def detect_language(text: str) -> tuple[str, float] | None:
    """(label, prob) from the fastText LID, or None if it isn't installed."""
    model = _lid()
    if model is None or not text or not text.strip():
        return None
    # model.f.predict skips fasttext's np.array(copy=False), which breaks on numpy 2
    preds = model.f.predict(" ".join(text.split()), 1, 0.0, "strict")
    if not preds:  # happens on some inputs (no usable tokens)
        return None
    prob, label = preds[0]
    return label.removeprefix("__label__"), min(prob, 1.0)


_EN_WORDS = frozenset(
    "i can could should what how is are the my me do does you it this that for about of "
    "with to and eat drink much many which when why will would have has any".split()
)


def looks_english(text: str) -> bool:
    # Same heuristic as looks_malay; Manglish with 2+ BM words counts as Malay.
    words = set(re.findall(r"[a-z]+", text.lower()))
    return len(words & _EN_WORDS) >= 2 and not looks_malay(text)


# Longest first so "efek samping" beats "efek". (?<![\w-]) / (?![\w-]) keep
# hyphenated words (agar-agar, ubat-ubatan) and longer words untouched.
_RE = re.compile(
    r"(?<![\w-])(" + "|".join(re.escape(k) for k in sorted(PAIRS, key=len, reverse=True)) + r")(?![\w-])",
    re.IGNORECASE,
)


def _swap(m: re.Match) -> str:
    src = m.group(0)
    out = PAIRS[src.lower()]
    if src.isupper() and len(src) > 1:
        return out.upper()
    if src[0].isupper():
        return out[0].upper() + out[1:]
    return out


def fix(answer: str) -> str:
    """Return the answer with Indonesian words swapped, only if it reads as Malay."""
    if not answer or not looks_malay(answer):
        return answer
    return _RE.sub(_swap, answer)


# Chinese / Japanese characters and full-width punctuation: never valid in an
# English or Malay reply, so any hit means qwen2.5 drifted language.
_CJK = re.compile(r"[　-〿぀-ヿ㐀-鿿＀-￯]")


def has_cjk(text: str | None) -> bool:
    return bool(text) and bool(_CJK.search(text))


def cut_cjk(text: str) -> str:
    """Keep only the complete sentences before the first Chinese character."""
    head = text[: _CJK.search(text).start()] if has_cjk(text) else text
    end = max(head.rfind("."), head.rfind("!"), head.rfind("?"))
    return head[: end + 1].strip() if end >= 0 else ""


if __name__ == "__main__":
    teh = ("Teh tarik boleh diminum. Anda perlu memantau cecair. Adakah anda biasa minum "
           "teh tarik pada masa特定的文化术语需要保持一致，我将直接回答问题：")
    assert has_cjk(teh) and not has_cjk("Boleh, tapi kurangkan gula. 2-3 cawan?") and not has_cjk(None)
    assert cut_cjk(teh) == "Teh tarik boleh diminum. Anda perlu memantau cecair.", cut_cjk(teh)
    assert cut_cjk("我将直接回答问题") == ""
    assert len(PAIRS) == 100, len(PAIRS)
    cases = {
        # Indonesian in, Malaysian out
        "Coba kurangi garam untuk kesehatan ginjal kamu.": "Cuba kurangkan garam untuk kesihatan buah pinggang anda.",
        "Ubat yang diresepkan tidak boleh dihentikan. Efek samping perlu dilaporkan.":
            "Ubat yang ditetapkan tidak boleh dihentikan. Kesan sampingan perlu dilaporkan.",
        "Hindari makanan cepat saji dan sosis yang tinggi garam untuk jantung anda.":
            "Elakkan makanan segera dan sosej yang tinggi garam untuk jantung anda.",
        "Pisang mengandung potassium yang tinggi, tidak aman untuk anda.":
            "Pisang mengandungi kalium yang tinggi, tidak selamat untuk anda.",
        # valid Malaysian Malay must come back byte-identical
        "Agar-agar boleh dimakan sedikit. Ubat-ubatan perlu diambil setiap hari.": None,
        "Ikan masin tinggi garam, jadi hadkan pengambilan. Saya rumah dekat hospital.": None,
        "Mulai esok, cuba jalan kaki selepas waktu makan, tubuh badan akan rasa segar.": None,
        "Dapatkan nasihat doktor tentang ubat anda, sakit dada perlu diperiksa.": None,
        # English answers are never touched, even with listed words in them
        "Can I eat nasi lemak? Try to avoid the sambal; kamu is not a word here.": None,
    }
    for src, want in cases.items():
        got = fix(src)
        assert got == (want or src), f"\n in:  {src}\n got: {got}\n want:{want or src}"
    for q in ["Can I eat banana?", "What about rice?", "How much water should I drink?"]:
        assert looks_english(q), q
    for q in ["Boleh saya makan pisang?", "hai", "ok thanks", "nasi lemak ok ke?", "can I makan nasi tak?"]:
        assert not looks_english(q), q
    print("bm_normalise ok:", len(PAIRS), "pairs,", len(cases), "cases")
