#!/usr/bin/env bash
# 飞牛 NAS 真机一键部署脚本（需 sudo 执行）
set -euo pipefail
# AI 等系统账号可能没有 home 目录，指定临时 HOME 避免 buildkit 报错
export HOME="${HOME:-/tmp}"
if [ ! -d "$HOME" ]; then export HOME=/tmp; fi
cd "$(dirname "$0")"

echo "[1/4] 检查宿主 115 挂载..."
if ! grep -qE '^[^ ]+ /vol02/1000-1-e79f45f7 fuse\.(rclone|dav)' /proc/mounts; then
  echo "错误：115 远程挂载未就绪，请先在飞牛「远程挂载」中确认 115 已连接" >&2
  exit 1
fi
grep -E ' /vol02/1000-1-e79f45f7 ' /proc/mounts

echo "[2/4] 构建镜像..."
docker compose build --no-cache

echo "[3/4] 启动容器..."
docker compose up -d

echo "[4/4] 等待服务就绪并自检..."
READY=0
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8379/api/state >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 1
done
docker compose ps
if [ "$READY" != "1" ]; then
  echo "错误：服务未在 30 秒内就绪，查看日志：" >&2
  docker compose logs --tail=50 >&2
  exit 1
fi
curl -fsS http://127.0.0.1:8379/api/state | python3 -c '
import json,sys
s=json.load(sys.stdin)
m=s["mount"]
print("挂载检测:", "OK" if m["ok"] else "FAIL", m.get("fs") or "-", m.get("reason") or "")
print("同步内核: 内容寻址增量（115 WebDAV 适配）")
print("允许源目录:", ", ".join(s["allowed_roots"]))
print("默认目标:", s["config"]["dst_root"])
print("当前清单:", s["manifest"]["files"], "个文件")
'
echo "部署完成：http://$(hostname -I | awk '{print $1}'):8379"
