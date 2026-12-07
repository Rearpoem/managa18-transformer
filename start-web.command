#!/bin/zsh
# 启动 manga18 本地网页端（http://127.0.0.1:17864）
set -eu
cd -- "${0:A:h}"
PY=/Users/fhun/Desktop/myfile/image-hanhua/runtime/venv/bin/python
SERVICE=http://127.0.0.1:17863
WEB_URL=http://127.0.0.1:17864

if [ ! -x "$PY" ]; then
  PY=$(command -v python3)
fi

# 若 image-hanhua 服务未启动则自动拉起
if [ -f /Users/fhun/Desktop/myfile/image-hanhua/service/server.py ]; then
  if ! curl -s -m 2 "$SERVICE/health" >/dev/null 2>&1; then
    nohup "$PY" /Users/fhun/Desktop/myfile/image-hanhua/service/server.py >> "$PWD/service.log" 2>&1 &
    for _ in {1..30}; do
      curl -s -m 2 "$SERVICE/health" >/dev/null 2>&1 && break
      sleep 1
    done
  fi
fi

# 延迟 1 秒自动在默认浏览器打开页面
(sleep 1 && open "$WEB_URL" >/dev/null 2>&1) &

exec "$PY" webapp.py --lan
