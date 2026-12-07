#!/usr/bin/env bash
# 端到端演示：对 docker compose 启动的服务跑一遍完整换证流程。
# 用法：./demo.sh [base_url]
set -euo pipefail

BASE="${1:-http://localhost:8000}"
say() { printf '\n== %s ==\n' "$1"; }

say "1. 预置画作"
curl -s "$BASE/api/prints" | python3 -I -c '
import json,sys
for p in json.load(sys.stdin)["prints"]:
    print(p["print_no"], p["title"], p["artist"], [c["cert_no"] for c in p["certificates"]])
'

say "2. 展位按画号批量取清单（有效 300 秒），离线保存"
curl -s -X POST "$BASE/api/manifests" \
  -H 'content-type: application/json' \
  -d '{"print_nos":["PR-001","PR-002"],"valid_seconds":300}' > /tmp/bundle.json
python3 -I -c '
import json
b=json.load(open("/tmp/bundle.json"))
print("bundle", b["bundle_id"], "expires", b["expires_at"])
for m in b["manifests"]:
    print(m["manifest_id"], m["print_no"], m["items"])
'

say "3. 断网验号：凭清单 + 画号 + 证号"
curl -s -X POST "$BASE/api/verify" -H 'content-type: application/json' \
  -d "$(python3 -I -c 'import json; print(json.dumps({"manifest": json.load(open("/tmp/bundle.json"))["manifests"][0], "print_no":"PR-001","cert_no":"C-001-A"}))')"; echo
curl -s -X POST "$BASE/api/verify" -H 'content-type: application/json' \
  -d "$(python3 -I -c 'import json; print(json.dumps({"manifest": json.load(open("/tmp/bundle.json"))["manifests"][0], "print_no":"PR-001","cert_no":"C-002-A"}))')"; echo

say "4. 柜台按旧证号挂失"
curl -s -X POST "$BASE/api/loss-reports" -H 'content-type: application/json' \
  -d '{"cert_no":"C-001-A"}'; echo

say "5. 挂失后新清单必去掉旧证（空清单不产生条目索引，等待查询自动跳过）"
curl -s -X POST "$BASE/api/manifests" -H 'content-type: application/json' \
  -d '{"print_nos":["PR-001"],"valid_seconds":60}' \
  | python3 -I -c 'import json,sys; print([m["items"] for m in json.load(sys.stdin)["manifests"]])'

say "6. 仍有人认旧证时领取：按旧证号直查条目索引，返回全部等待清单编号与最晚到期时间"
curl -s -X POST "$BASE/api/claims" -H 'content-type: application/json' \
  -d '{"old_cert_no":"C-001-A"}' | python3 -I -m json.tool
curl -s "$BASE/api/certificates/C-001-A" | python3 -I -m json.tool

say "7. 旧清单条目索引整理进度（新库导出即已登记，pending 为 0）"
curl -s "$BASE/api/admin/backfill"; echo

say "8. 没有任何清单认旧证时，当场领取（用 PR-004 演示）；不删除任何清单"
curl -s -X POST "$BASE/api/loss-reports" -H 'content-type: application/json' \
  -d '{"cert_no":"C-004-A"}'; echo
curl -s -X POST "$BASE/api/claims" -H 'content-type: application/json' \
  -d '{"old_cert_no":"C-004-A"}'; echo
echo -n "领证后清单总数不变："
curl -s "$BASE/api/admin/backfill" | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["total_manifests"])'

say "9. 重试挂失 / 领过证再来领（原号）/ 刷新清单"
curl -s -X POST "$BASE/api/loss-reports" -H 'content-type: application/json' \
  -d '{"cert_no":"C-004-A"}'; echo
NEW=$(curl -s -X POST "$BASE/api/claims" -H 'content-type: application/json' \
  -d '{"old_cert_no":"C-004-A"}' | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["new_cert_no"])')
curl -s -X POST "$BASE/api/manifests" -H 'content-type: application/json' \
  -d '{"print_nos":["PR-004"],"valid_seconds":60}' \
  | python3 -I -c 'import json,sys; print("新清单含新证:", [m["items"] for m in json.load(sys.stdin)["manifests"]])'
echo "新证号：$NEW"

say "完成。浏览器打开 $BASE/docs 可按接口逐条演示（含 /api/admin/backfill 整理中断/续跑）。"
