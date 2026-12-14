#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
ROOT_DIR="$(cd .. && pwd)"
PYTHON="${ROOT_DIR}/.venv/bin/python"
GRANIAN="${ROOT_DIR}/.venv/bin/granian"
UVICORN="${ROOT_DIR}/.venv/bin/uvicorn"

if ! command -v wrk >/dev/null 2>&1; then
  echo "Error: wrk is required (brew install wrk)"
  exit 1
fi

DURATION="${DURATION:-3s}"
THREADS="${THREADS:-4}"
CONNS="${CONNS:-64}"
WORKERS="${WORKERS:-4}"

export PYTHONPATH="${ROOT_DIR}:${ROOT_DIR}/benchmarks"

declare -a ENDPOINTS=(
  "GET /|/|none"
  "GET /json|/json|none"
  "GET /id/:id?name=|/id/123?name=kilat|none"
  "POST /json|/json|post.lua"
)

wait_for_server() {
  local port="$1"
  for _ in $(seq 1 80); do
    if curl -sf "http://127.0.0.1:${port}/" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.1
  done
  echo "Server on port $port did not start in time"
  return 1
}

run_wrk() {
  local url="$1"
  local lua="$2"
  if [[ "$lua" == "none" ]]; then
    wrk -t"$THREADS" -c"$CONNS" -d"$DURATION" "$url"
  else
    wrk -t"$THREADS" -c"$CONNS" -d"$DURATION" -s "$lua" "$url"
  fi
}

RESULTS_FILE=$(mktemp)
trap 'rm -f "$RESULTS_FILE"' EXIT

run_target() {
  local name="$1"
  local port="$2"
  shift 2
  echo ""
  echo "🚀 Starting $name on port $port..."
  "$@" >/dev/null 2>&1 &
  local pid=$!
  trap 'kill "$pid" >/dev/null 2>&1 || true; rm -f "$RESULTS_FILE"' EXIT

  wait_for_server "$port"
  wrk -t2 -c16 -d1s "http://127.0.0.1:${port}/" >/dev/null 2>&1

  for ep in "${ENDPOINTS[@]}"; do
    IFS="|" read -r label path lua <<< "$ep"
    out=$(run_wrk "http://127.0.0.1:${port}${path}" "$lua")
    rps=$(echo "$out" | awk '/Requests\/sec:/ {print $2}')
    lat=$(echo "$out" | awk '/Latency/ {print $2; exit}')
    printf "  %-22s -> %10s req/s  (avg latency: %s)\n" "$label" "$rps" "$lat"
    echo "$name|$label|$rps|$lat" >> "$RESULTS_FILE"
  done

  kill "$pid" >/dev/null 2>&1 || true
  wait "$pid" >/dev/null 2>&1 || true
  sleep 0.5
}

run_target "KilatPy" 4201 "$GRANIAN" --interface rsgi --host 127.0.0.1 --port 4201 --workers "$WORKERS" --no-access-log kilatpy_app:app
run_target "FastAPI" 4202 "$UVICORN" fastapi_app:app --host 127.0.0.1 --port 4202 --workers "$WORKERS" --loop uvloop --http httptools --no-access-log --log-level error

echo ""
echo "📊 Summary (Requests/sec - higher is better):"
echo "================================================================"
printf "%-24s %18s %18s\n" "Endpoint" "KilatPy (RSGI)" "FastAPI (Uvicorn)"
echo "----------------------------------------------------------------"
for ep in "${ENDPOINTS[@]}"; do
  IFS="|" read -r label _ _ <<< "$ep"
  r_kilat=$(awk -F'|' -v l="$label" '$1=="KilatPy" && $2==l {printf "%.0f req/s", $3}' "$RESULTS_FILE")
  r_fast=$(awk -F'|' -v l="$label" '$1=="FastAPI" && $2==l {printf "%.0f req/s", $3}' "$RESULTS_FILE")
  printf "%-24s %18s %18s\n" "$label" "${r_kilat:-N/A}" "${r_fast:-N/A}"
done
echo "================================================================"
