#!/usr/bin/env bash
# 城院生活助手公告后台安装脚本（幂等，可重复执行）。
# 用法：curl -fsSL https://cdn.jsdelivr.net/gh/tm3699/chengyuan-deploy@main/install.sh | bash
set -uo pipefail

BASE="https://cdn.jsdelivr.net/gh/tm3699/chengyuan-deploy@main"
TS="$(date +%s)"
HOME_DIR=/opt/chengyuan
WWW_DIR="$HOME_DIR/www"
mkdir -p "$WWW_DIR"

fetch() { # fetch <repo-path> <dest>
  if curl -fsSL "$BASE/$1?t=$TS" -o "$2.tmp"; then
    mv "$2.tmp" "$2"
    echo "已更新 $1"
    return 0
  fi
  rm -f "$2.tmp"
  echo "警告：$1 拉取失败，保留已有文件（如有）" >&2
  return 1
}

# 1) 后台程序与版本信息
fetch server.py "$HOME_DIR/server.py" || true
chmod 644 "$HOME_DIR/server.py" 2>/dev/null || true
fetch version.json "$WWW_DIR/version.json" || true

# 2) 更新包：仓库里存 base64 分片（GitHub 文本推送装不下二进制），下载后拼回 APK
B64_TMP="$(mktemp)"
CHUNK_TMP="$(mktemp)"
i=0
while [ "$i" -lt 100 ]; do
  printf -v NN "%02d" "$i"
  if curl -fsSL "$BASE/apk-b64-$NN.txt?t=$TS" -o "$CHUNK_TMP"; then
    cat "$CHUNK_TMP" >> "$B64_TMP"
    i=$((i + 1))
  else
    break
  fi
done
if [ "$i" -gt 0 ] && base64 -d "$B64_TMP" > "$WWW_DIR/chengyuan-assistant.apk.tmp" 2>/dev/null; then
  mv "$WWW_DIR/chengyuan-assistant.apk.tmp" "$WWW_DIR/chengyuan-assistant.apk"
  echo "已更新 chengyuan-assistant.apk（$i 个分片）"
else
  rm -f "$WWW_DIR/chengyuan-assistant.apk.tmp"
  echo "警告：更新包拼装失败，保留已有文件（如有）" >&2
fi
rm -f "$B64_TMP" "$CHUNK_TMP"

# 3) 管理员 token：只在不存在时随机生成，重复安装不覆盖
if [ ! -s "$HOME_DIR/admin-token.txt" ]; then
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24 > "$HOME_DIR/admin-token.txt"
  else
    head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$HOME_DIR/admin-token.txt"
    echo >> "$HOME_DIR/admin-token.txt"
  fi
fi
chmod 600 "$HOME_DIR/admin-token.txt"

# 4) OCR 依赖（课表截图识别）；装不上不影响公告服务
if ! command -v tesseract >/dev/null 2>&1 \
   || ! tesseract --list-langs 2>/dev/null | grep -qx chi_sim \
   || ! python3 -c "import PIL" >/dev/null 2>&1; then
  echo "安装 OCR 依赖 tesseract-ocr + 中文包（可能要几分钟）…"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y -qq tesseract-ocr tesseract-ocr-chi-sim python3-pil \
    || echo "警告：OCR 依赖安装失败，公告服务不受影响" >&2
fi

# 5) systemd 服务：80 端口、开机自启、崩溃自动重启
cat > /etc/systemd/system/chengyuan.service <<'UNIT'
[Unit]
Description=Chengyuan campus assistant announcement server
After=network.target

[Service]
Type=simple
Environment=CHENGYUAN_HOME=/opt/chengyuan
Environment=PORT=80
ExecStart=/usr/bin/python3 /opt/chengyuan/server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable chengyuan.service >/dev/null 2>&1 || true
systemctl restart chengyuan.service

# 6) 防火墙放行 80（如装了 ufw）
if command -v ufw >/dev/null 2>&1; then
  ufw allow 80/tcp >/dev/null 2>&1 || true
fi

# 6.5) 每小时自动同步最新部署文件（新版 App 发布后服务器自己更新，不用手动重装）
cat > /etc/cron.d/chengyuan-update <<'CRON'
17 * * * * root curl -fsSL https://cdn.jsdelivr.net/gh/tm3699/chengyuan-deploy@main/install.sh | bash >> /opt/chengyuan/update.log 2>&1
CRON
chmod 644 /etc/cron.d/chengyuan-update

# 7) 自检
sleep 2
if curl -fsS http://127.0.0.1/health; then
  echo
  echo "安装完成。管理员 token 在 $HOME_DIR/admin-token.txt（不要外传）。"
else
  echo "警告：服务自检失败，看日志：journalctl -u chengyuan -n 50" >&2
  exit 1
fi
