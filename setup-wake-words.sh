#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
venv="$project_dir/.venv"
models="$project_dir/models"
model_name='sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01'
archive="$models/$model_name.tar.bz2"
model_dir="$models/$model_name"
url="https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/$model_name.tar.bz2"

if [[ ! -x "$venv/bin/python" ]]; then
  python3 -m venv "$venv"
fi
"$venv/bin/python" -m pip install --only-binary=:all: \
  'sherpa-onnx==2.0.4' 'click==8.5.1' \
  'sentencepiece==0.2.3' 'pypinyin==0.55.0' 'numpy==2.5.5'

mkdir -p "$models"
if [[ ! -f "$model_dir/tokens.txt" ]]; then
  curl -fL --retry 3 "$url" -o "$archive"
  python3 - "$archive" "$models" <<'PY'
import sys
import tarfile

with tarfile.open(sys.argv[1], "r:bz2") as archive:
    archive.extractall(sys.argv[2], filter="data")
PY
fi

if [[ ! -f "$model_dir/tokens.txt" || ! -f "$model_dir/bpe.model" ]]; then
  echo 'Model extraction failed: required vocabulary files are missing' >&2
  exit 1
fi

if [[ ! -f "$project_dir/keywords_raw.txt" ]]; then
  printf '%s\n' 'HEY ASSISTANT @HEY_ASSISTANT' > "$project_dir/keywords_raw.txt"
fi

"$venv/bin/sherpa-onnx-cli" text2token \
  --tokens "$model_dir/tokens.txt" \
  --tokens-type bpe \
  --bpe-model "$model_dir/bpe.model" \
  "$project_dir/keywords_raw.txt" "$project_dir/keywords.txt"

printf 'Wake phrase: '; cat "$project_dir/keywords_raw.txt"
printf 'Tokenized phrase: '; cat "$project_dir/keywords.txt"
printf 'Model directory: %s\n' "$model_dir"
