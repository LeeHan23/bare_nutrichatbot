# Mac Studio session: fine-tune v4 + dialect model

Two jobs in one visit. Both write only new Ollama tags (`nutribot-qwen-lora-v4`,
`mesolitica-dialect-7b`). Production `qwen2.5:32b` keeps serving throughout and
changes only through `.env` on the Han Server after the eval gate passes.

| Job | Why | Mac Studio time |
|---|---|---|
| Dialect model | Writes the dialect versions of the test set (`scripts/build_dialect_testset.py`). The Han Server's 14GB RAM can't convert it (Ollama was OOM-killed trying, 2026-12-08). | ~30 min setup + ~1h generation |
| Fine-tune v4 | `finetune/data_mlx_v4`: v3's review data + scope anchors for the non-nutrition modules, where v3 drifted (eval 149/154/167/169). Built 2026-10-22, never trained. | ~2-3h train + ~1h fuse/convert |

Run the dialect job first. It unloads itself when it finishes, so the GPU and
memory are free for training. Running both at once on top of production
qwen2.5:32b + CLaRa risks memory pressure.

## 0. Before the visit (Han Server)

1. **Decide on the v4 clinician reviews.** As of 2026-12-09 the three review
   tabs on eval.computationalrd.com (`v4_anchors`, `v4_scope_fix`,
   `stance_ruling`) have **0 reviews**. Without them, v4 trains on the
   judge-passed anchors as built. Two options:
   - Train as-is. This is safe for production because the result is only a
     candidate tag, and the eval gate decides.
   - Ask the clinicians to review the tabs first, then rebuild (about 1h; it
     uses the Mac Studio's Ollama over the tunnel):
     ```bash
     .venv/bin/python finetune/build_review_data.py --base none --out finetune/data_mlx_v4 \
         --anchors finetune/data_mlx_v4/scope_anchors.json
     ```
     NEEDS FIX + note gets rewritten from the note, NEEDS FIX without a note is
     dropped, and `v4_scope_fix` rows are trained only once reviewed. A
     `stance_ruling` is trained only after `eval/test_rag.py`'s
     `acceptable_stances` includes it.
2. Read `finetune/data_mlx_v4/review_sheet.md`. It is model-written clinical
   text, so check it before training.
3. **Commit and push.** The Mac Studio gets the scripts and data via `git pull`.
   Needed: `finetune/mac_studio_dialect_model.sh`, `scripts/build_dialect_testset.py`,
   and `finetune/data_mlx_v4/` if rebuilt.
4. Check the Mac Studio has **≥ 225GB free**: 180GB for the fine-tune peak plus
   45GB for the dialect model. `setup` checks the 180GB itself.

## 1. Mac Studio: setup (once)

```bash
cd ~/nutribot-finetune && git pull    # first time: git clone https://github.com/LeeHan23/bare_nutrichatbot.git ~/nutribot-finetune
RUN=v4 DATA=finetune/data_mlx_v4 bash finetune/mac_studio_finetune.sh setup
```
This installs mlx-lm, builds llama.cpp and checks the mlx flags. If it stops
with `cmake missing`, run `brew install cmake` and rerun.

## 2. Mac Studio: dialect model

```bash
bash finetune/mac_studio_dialect_model.sh
```
It downloads about 30GB, converts to a Q8_0 GGUF with llama.cpp (piece by piece,
low RAM), runs `ollama create mesolitica-dialect-7b`, and ends with a smoke test:
a Kedah sentence inside `\boxed{}`. If the smoke test prints standard Malay
unchanged, the template is wrong, so stop and check before generating.

## 3. Han Server: generate the dialect test set

```bash
cd /home/han/Desktop/projects/bare_NutriChatbot
DIALECT_OLLAMA_URL=$(grep ^OLLAMA_BASE_URL .env | cut -d= -f2) \
  .venv/bin/python scripts/build_dialect_testset.py
```
- 144 translations + 144 back-translations, 2 at a time, streamed so the
  tunnel's ~100s limit doesn't cut long replies.
- Progress is cached in `logs/dialect_gen_cache.json`, so rerunning resumes.
- Writes `eval/dialect_testset.jsonl` + `eval/dialect_review.md`, then unloads
  the model (`keep_alive: 0`).
- Live chat keeps working but is slower while this runs. Pick a quiet hour.

Then:
```bash
.venv/bin/python eval/test_lang_id.py --all-rows   # LID on the new rows (unreviewed included)
```
On the Mac, once the test set looks sane: `rm ~/mesolitica-dialect-7b/*.safetensors` (frees 30GB; the GGUF stays).

## 4. Mac Studio: fine-tune v4

```bash
cd ~/nutribot-finetune
export RUN=v4 DATA=finetune/data_mlx_v4
bash finetune/mac_studio_finetune.sh train    # ~2-3h
bash finetune/mac_studio_finetune.sh check    # read runs/v4/check.txt before going on
bash finetune/mac_studio_finetune.sh fuse && bash finetune/mac_studio_finetune.sh gguf && bash finetune/mac_studio_finetune.sh ollama
```
- **Check stage:** does the adapter reply look like the target, not like the
  hedging base model? If not, change `ITERS` or the data. Don't fuse a bad
  adapter (fusing costs about 1h and 130GB).
- **If memory_pressure goes red during training:** run
  `sudo sysctl iogpu.wired_limit_mb=86000`. If `CLARA_COMPRESS_DOC_LIMIT=0` is
  still set in production, `sudo launchctl bootout system/com.nutribot.clara`
  is also safe (restart it later with `kickstart`).
- **After `ollama` succeeds:** `rm -rf runs/v4/fused runs/v4/f16.gguf` (about 130GB).

## 5. Han Server: eval gate for v4

Run the baseline and the candidate on the same day with the same `.env`.
The existing `rag_baseline.json` is from 2026-09-12, so it is stale.
```bash
.venv/bin/python eval/test_rag.py --out eval/results/rag_baseline.json
OLLAMA_MODEL=nutribot-qwen-lora-v4 .venv/bin/python eval/test_rag.py --out eval/results/rag_candidate_v4.json
.venv/bin/python scripts/compare_eval_runs.py --baseline eval/results/rag_baseline.json \
    --candidate eval/results/rag_candidate_v4.json --exclude finetune/data_mlx_v4/trained_case_ids.json
```
Only on **PROMOTE**: set `OLLAMA_MODEL=nutribot-qwen-lora-v4` in `.env`, then
`sudo systemctl restart nutribot`. Otherwise record the result in
`finetune/QWEN_FINETUNE.md` and leave production alone.

## 6. After the visit

- Send `eval/dialect_review.md` to a native speaker of each dialect (Johor,
  Kedah, Kelantan, Melaka, Negeri Sembilan, Pahang, Penang). They mark each row
  `OK`, `FIX: <text>` or `DROP` in `eval/dialect_testset.jsonl`. Only `OK`
  rows count in evals. Rerun with `--review`.
- Update `docs/ROADMAP.md` and the CLAUDE.md Pending Work list with both results.
