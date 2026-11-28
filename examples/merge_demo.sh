#!/usr/bin/env bash
# Merge demo against a running API (default http://127.0.0.1:8000).
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

json_get() { python3 -c "import sys,json; print(json.load(sys.stdin)$1)"; }

echo "== 1. 录入主表 =="
MAIN_ID=$(curl -fsS -X POST "$BASE/submissions" \
  -H 'Content-Type: application/json' \
  -d @"$HERE/merge_main.json" | json_get '["id"]')
echo "主表编号: $MAIN_ID"

echo "== 2. 录入副表 =="
SECONDARY_ID=$(curl -fsS -X POST "$BASE/submissions" \
  -H 'Content-Type: application/json' \
  -d @"$HERE/merge_secondary.json" | json_get '["id"]')
echo "副表编号: $SECONDARY_ID"

echo "== 3. 合表（唯一最优配对，另存新表）=="
MERGED=$(curl -fsS -X POST "$BASE/merges" \
  -H 'Content-Type: application/json' \
  -d "{\"main_submission_id\":\"$MAIN_ID\",\"secondary_submission_id\":\"$SECONDARY_ID\"}")
echo "$MERGED" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print(json.dumps({
    "id": d["id"],
    "pair_count": d["pair_count"],
    "pairs": [
        {"main_event_index": p["main_event_index"],
         "secondary_event_index": p["secondary_event_index"],
         "merged_event_index": p["merged_event_index"],
         "time": p["time"],
         "candidates": p["candidates"]}
        for p in d["pairs"]
    ],
    "status": d["submission"]["result"]["status"],
    "message": d["submission"]["result"]["message"],
}, ensure_ascii=False, indent=2))
'
MERGED_ID=$(echo "$MERGED" | json_get '["id"]')

echo "== 4. 查询合并记录（含两份原表的事件下标）=="
curl -fsS "$BASE/merges/$MERGED_ID" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print(json.dumps({"main_id": d["main"]["id"], "secondary_id": d["secondary"]["id"],
                  "main_events": [e["index"] for e in d["main"]["events"]],
                  "secondary_events": [e["index"] for e in d["secondary"]["events"]]},
                 ensure_ascii=False, indent=2))
'

echo "== 5. 合并表可补记（最小核实片段为空时不需补记）=="
curl -fsS "$BASE/submissions/$MERGED_ID" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print(json.dumps({"id": d["id"], "status": d["status"],
                  "min_confirmations": d["result"]["min_confirmations"]},
                 ensure_ascii=False, indent=2))
'

echo "== 6. 两份原表照旧（修订号仍为 0）=="
for ID in "$MAIN_ID" "$SECONDARY_ID"; do
  curl -fsS "$BASE/submissions/$ID" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print(d["id"], "revision", d["revision"], "status", d["status"])
'
done

echo "== 7. 打开 $BASE/docs 演示合表接口 =="
