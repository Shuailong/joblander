#!/usr/bin/env bash
# 发布官网：把 origin/main 的 site/ 同步到官网存储桶（网关按域名从桶里提供 ailayoff.me / www）。
# 只发已推到 main 的版本——本地没提交、没推的改动不会上线。
#   deploy/gcp/publish-site.sh            # 先列出要改的文件，确认后同步
#   YES=1 deploy/gcp/publish-site.sh      # 不问直接同步
set -euo pipefail
PROJECT="${PROJECT:-joblander-prod}"
BUCKET="${BUCKET:-${PROJECT}-site}"
SITE="${SITE:-ailayoff.me}"

cd "$(git rev-parse --show-toplevel)"
git fetch -q origin main
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
git archive origin/main site | tar -x -C "$tmp"
echo "发布 origin/main $(git rev-parse --short origin/main) 的 site/ → gs://$BUCKET"

args=(--recursive --delete-unmatched-destination-objects --exclude '(^|/)\.DS_Store$' --project "$PROJECT")
gcloud storage rsync "$tmp/site" "gs://$BUCKET" "${args[@]}" --dry-run 2>&1 | grep -E '^Would' || { echo "没有变化"; exit 0; }
if [ "${YES:-}" != 1 ]; then
  read -r -p "同步？[y/N] " ok; [ "$ok" = y ] || exit 1
fi
gcloud storage rsync "$tmp/site" "gs://$BUCKET" "${args[@]}"
gcloud storage objects update "gs://$BUCKET/**" --cache-control='public, max-age=60' --project "$PROJECT" >/dev/null
curl -fsS -o /dev/null "https://$SITE/" && echo "完成；网关缓存 60 秒，Google 边缘对旧对象最多再缓存 1 小时"
