#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${1:-.}"
CSV_PATH="${2:-kindle_books.csv}"
CONFIG_PATH="${3:-config.yaml}"

python3 kindle_pipeline.py upload \
  --root "$ROOT_DIR" \
  --csv "$CSV_PATH" \
  --config "$CONFIG_PATH" \
  --rewrite-epub-metadata
