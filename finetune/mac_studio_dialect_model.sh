#!/usr/bin/env bash
# Import Mesolitica's Malaysian-Qwen2.5-7B-Dialect-Reasoning-GRPO into the Mac
# Studio's Ollama as mesolitica-dialect-7b (Q8_0, ~8GB). Used only to generate
# the dialect test set (scripts/build_dialect_testset.py, run from the Han
# Server over the tunnel). Not a chat model; production is not touched.
#
#   bash finetune/mac_studio_dialect_model.sh
#
# Needs the venv + llama.cpp from `bash finetune/mac_studio_finetune.sh setup`.
# Converts with llama.cpp (streams tensors, low RAM) instead of
# `ollama create -q` from safetensors, which loads all 30GB fp32 at once and
# got Ollama OOM-killed on the Han Server (2026-12-08).
# Resumable: each step skips itself if its output exists.
set -euo pipefail

REPO_ID=mesolitica/Malaysian-Qwen2.5-7B-Dialect-Reasoning-GRPO
TAG=mesolitica-dialect-7b
DIR=${DIR:-$HOME/mesolitica-dialect-7b}
VENV=${VENV:-$HOME/mlx-finetune-env}
LLAMA_CPP=${LLAMA_CPP:-$HOME/llama.cpp}
GGUF=$DIR/q8_0.gguf

[[ -f $VENV/bin/activate && -f $LLAMA_CPP/convert_hf_to_gguf.py ]] \
  || { echo "run 'bash finetune/mac_studio_finetune.sh setup' first (venv + llama.cpp)"; exit 1; }
# shellcheck disable=SC1091
source "$VENV/bin/activate"
free_gb=$(df -g "$HOME" | awk 'NR==2 {print $4}')
(( free_gb >= 45 )) || { echo "need ~45GB free (30GB download + 8GB GGUF), have ${free_gb}GB"; exit 1; }

if [[ ! -f $GGUF ]]; then
  echo "== download (~30GB fp32)"
  pip install -q -U huggingface_hub
  # Explicit file names: `hf download --include a b c` treated b, c as file names (2026-12-08).
  hf download "$REPO_ID" config.json generation_config.json tokenizer.json tokenizer_config.json \
    special_tokens_map.json added_tokens.json vocab.json merges.txt model.safetensors.index.json \
    model-0000{1..7}-of-00007.safetensors --local-dir "$DIR"
  echo "== convert to Q8_0 GGUF"
  python "$LLAMA_CPP/convert_hf_to_gguf.py" "$DIR" --outtype q8_0 --outfile "$GGUF"
fi

echo "== ollama create $TAG"
# Qwen2.5 ChatML. No tools/thinking blocks: the model writes its reasoning as
# plain text and the answer in \boxed{} (system prompt in build_dialect_testset.py).
cat > "$DIR/Modelfile" <<EOF
FROM $GGUF
TEMPLATE """{{- if .System }}<|im_start|>system
{{ .System }}<|im_end|>
{{ end }}{{- range .Messages }}<|im_start|>{{ .Role }}
{{ .Content }}<|im_end|>
{{ end }}<|im_start|>assistant
"""
PARAMETER stop <|im_end|>
PARAMETER stop <|im_start|>
PARAMETER temperature 0.3
PARAMETER num_ctx 8192
EOF
ollama create "$TAG" -f "$DIR/Modelfile"

echo "== smoke test (expect a Kedah sentence inside \\boxed{})"
python3 - "$TAG" <<'PY'
import json, sys, urllib.request
body = {"model": sys.argv[1], "stream": False, "keep_alive": 0, "messages": [
    {"role": "system", "content": "You are going to enter reasoning mode. First, you try to think "
     "step-by-step in Malay. After that, put your final answer within $\\boxed{}$."},
    {"role": "user", "content": "Dada saya rasa sakit bila naik tangga.\n\nterjemah ke kedah"}]}
req = urllib.request.Request("http://localhost:11434/api/chat", json.dumps(body).encode(),
                             {"Content-Type": "application/json"})
print(json.load(urllib.request.urlopen(req, timeout=300))["message"]["content"][-400:])
PY

cat <<EOF

Done: Ollama tag $TAG. Next, on the Han Server (docs/mac_studio_runbook.md step 3):
  DIALECT_OLLAMA_URL=https://ollama-internal-x9k2.computationalrd.com \\
    .venv/bin/python scripts/build_dialect_testset.py
Once the tag works, free ~30GB with: rm "$DIR"/*.safetensors
EOF
