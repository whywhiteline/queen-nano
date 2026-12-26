#!/usr/bin/env bash
# Запускає модель і API. Якщо хтось із них впаде, контейнер завершується, і Render запускає його знову.
set -u
: "${PORT:=10000}" "${MODEL_PATH:=/models/queen-nano.gguf}" "${LLAMA_BIN:=llama-server}" "${APP_DIR:=/app/server}"
"$LLAMA_BIN" -m "$MODEL_PATH" --host 127.0.0.1 --port 8719 -c "${CTX:-3072}" --parallel "${PARALLEL:-1}" \
  -t "${THREADS:-1}" --jinja --reasoning-format deepseek \
  -b 64 -ub 64 --cache-ram 0 --ctx-checkpoints 2 --no-repack --no-warmup --no-ui &
uvicorn --app-dir "$APP_DIR" app:app --host 0.0.0.0 --port "$PORT" \
  --proxy-headers --forwarded-allow-ips '*' --no-access-log &
wait -n
exit 1
