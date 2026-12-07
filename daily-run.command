#!/bin/zsh
# 每日更新：抓取 manga18 新章节并翻译（配合 launchd / 手动运行）
set -eu
cd -- "${0:A:h}"
PY=/Users/fhun/Desktop/myfile/image-hanhua/runtime/venv/bin/python
SERVICE=http://127.0.0.1:17863

# 服务没在跑就先拉起来（等它就绪）
if ! curl -s -m 3 "$SERVICE/health" >/dev/null 2>&1; then
  nohup /Users/fhun/Desktop/myfile/image-hanhua/runtime/venv/bin/python \
    /Users/fhun/Desktop/myfile/image-hanhua/service/server.py \
    >> "$PWD/service.log" 2>&1 &
  for _ in {1..60}; do
    curl -s -m 3 "$SERVICE/health" >/dev/null 2>&1 && break
    sleep 2
  done
fi

"$PY" manga18_tool.py run >> "$PWD/run.log" 2>&1