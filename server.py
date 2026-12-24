#!/usr/bin/env python3
"""城院生活助手公告后台：Python 标准库单文件服务。

接口：
  GET    /health                          健康检查
  GET    /api/posts                       已审核公告（倒序，最多 100 条）
  POST   /api/posts                       提交公告（待审核）；JSON: nickname/title/content/contact?
  GET    /api/admin/pending               待审核列表（需 X-Admin-Token）
  POST   /api/admin/approve               审核通过，JSON: {"id": 1}（也支持 /api/admin/approve/1）
  POST   /api/admin/reject                审核拒绝，JSON: {"id": 1}（也支持 /api/admin/reject/1）
  DELETE /api/admin/posts/<id>            删除公告（也支持 POST /api/admin/delete {"id": 1}）
  POST   /api/ocr                         课表截图 OCR，JSON: {"image": "<base64>"}，返回识别出的课程列表
  GET    /api/weather?lat=&lon=           天气代理（服务器请求 Open-Meteo，缓存 30 分钟）
  GET    /version.json                    更新信息（/opt/chengyuan/www/version.json）
  GET    /chengyuan-assistant.apk         更新包（/opt/chengyuan/www/chengyuan-assistant.apk）

环境变量：CHENGYUAN_HOME（默认 /opt/chengyuan）、PORT（默认 80）。
管理员 token 读 $CHENGYUAN_HOME/admin-token.txt（安装时随机生成，权限 600）。
"""
import base64
import binascii
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOME = os.environ.get("CHENGYUAN_HOME", "/opt/chengyuan")
PORT = int(os.environ.get("PORT", "80"))
DB_PATH = os.path.join(HOME, "posts.db")
WWW = os.path.join(HOME, "www")
TOKEN_PATH = os.path.join(HOME, "admin-token.txt")

LIMITS = {"nickname": 20, "title": 60, "content": 1000, "contact": 60}
RATE_WINDOW = 600        # 10 分钟
RATE_MAX = 5             # 每 IP 每窗口最多提交 5 条
RATE_DAY_MAX = 30        # 每 IP 每天最多 30 条
MAX_BODY = 16 * 1024
MAX_OCR_BODY = 9 * 1024 * 1024      # base64 后约 6.7MB 原图
OCR_RATE_MAX = 6                    # 每 IP 10 分钟最多识别 6 次
OCR_RATE_DAY_MAX = 30

_lock = threading.Lock()
_hits = {}  # ip -> [timestamps]
_ocr_hits = {}
_weather_hits = {}
WEATHER_CACHE_TTL = 1800   # 天气缓存 30 分钟
WEATHER_RATE_MAX = 120     # 每 IP 10 分钟最多 120 次（校园网多人共用出口 IP，放宽）
WEATHER_RATE_DAY_MAX = 2000
_weather_cache = {}        # (lat1, lon1) -> (fetched_at, payload)
_weather_fetch_lock = threading.Lock()


def db():
    os.makedirs(HOME, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS posts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nickname TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            contact TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            ip TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            reviewed_at INTEGER
        )"""
    )
    return conn


def admin_token():
    try:
        with open(TOKEN_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def rate_limited(ip, store=None, window_max=None, day_max=None):
    store = _hits if store is None else store
    window_max = RATE_MAX if window_max is None else window_max
    day_max = RATE_DAY_MAX if day_max is None else day_max
    now = time.time()
    with _lock:
        hits = [t for t in store.get(ip, []) if now - t < 86400]
        recent = [t for t in hits if now - t < RATE_WINDOW]
        if len(recent) >= window_max or len(hits) >= day_max:
            store[ip] = hits
            return True
        hits.append(now)
        store[ip] = hits
        return False


def row_to_post(r, admin=False):
    post = {
        "id": r["id"],
        "nickname": r["nickname"],
        "title": r["title"],
        "content": r["content"],
        "contact": r["contact"],
        "created_at": r["created_at"],
    }
    if admin:
        post["status"] = r["status"]
        post["ip"] = r["ip"]
    return post


# ---------- 课表 OCR ----------
_WEEKDAY_RE = re.compile(r"(?:周|星期|礼拜)([一二三四五六日天])")
_TIME_RANGE_RE = re.compile(r"(\d{1,2})[:：](\d{2})\s*[-~—–至]\s*(\d{1,2})[:：](\d{2})")
_PERIOD_RE = re.compile(r"第\s*(\d{1,2})\s*[-~—–至]\s*(\d{1,2})\s*节")
_WEEKS_RE = re.compile(r"第\s*(\d{1,2})\s*[-~—–至]\s*(\d{1,2})\s*周")
_ROOM_RE = re.compile(r"([东南西北]教\s*\d{2,4}|[A-Za-z]\s*\d{3,4}(?:教室)?|\d{3,4}\s*教室|实验楼\s*\d{0,4}|教学楼\s*\d{0,4})")
# 常见节次时间（仅作预览默认值，用户可在导入前改）
_PERIOD_TIMES = {
    1: ("08:00", "08:45"), 2: ("08:55", "09:40"), 3: ("10:00", "10:45"),
    4: ("10:55", "11:40"), 5: ("14:00", "14:45"), 6: ("14:55", "15:40"),
    7: ("16:00", "16:45"), 8: ("16:55", "17:40"), 9: ("19:00", "19:45"),
    10: ("19:55", "20:40"), 11: ("20:50", "21:35"), 12: ("21:45", "22:30"),
}
_SKIP_WORDS = ("课表", "星期", "节次", "时间", "教室", "教师", "周次", "课程名称", "学年", "学期", "班级", "学号", "姓名")


def parse_courses_from_text(text):
    """从 OCR 文本里启发式提取课程。解析不出的字段留空，交给用户在预览里补。"""
    courses = []
    seen = set()
    current_weekday = ""
    for raw in (text or "").splitlines():
        line = re.sub(r"\s+", " ", raw).strip(" |｜·•-")
        if len(line) < 2:
            continue
        wd = _WEEKDAY_RE.search(line)
        if wd:
            current_weekday = "周" + ("日" if wd.group(1) == "天" else wd.group(1))
        time_m = _TIME_RANGE_RE.search(line)
        period_m = _PERIOD_RE.search(line)
        weeks_m = _WEEKS_RE.search(line)
        room_m = _ROOM_RE.search(line)
        title = line
        for m in (wd, time_m, period_m, weeks_m, room_m):
            if m:
                title = title.replace(m.group(0), " ")
        title = re.sub(r"第\s*\d+\s*周", " ", title)
        title = re.sub(r"[()（）\[\]【】{}<>《》:：;；,，.。/\\|]+", " ", title)
        title = re.sub(r"\s+", " ", title).strip()
        # 去掉残留的纯数字/符号词
        title = " ".join(w for w in title.split(" ") if not re.fullmatch(r"[\d\-~—–.]+", w)).strip()
        if len(title) < 2 or not re.search(r"[\u4e00-\u9fffA-Za-z]", title):
            continue
        if any(w == title or (w in title and len(title) <= len(w) + 2) for w in _SKIP_WORDS):
            continue
        if not (time_m or period_m or wd or room_m):
            # 没有任何课程特征的行，多半是表头/杂讯，跳过
            continue
        start = end = ""
        if time_m:
            start = "%02d:%s" % (int(time_m.group(1)), time_m.group(2))
            end = "%02d:%s" % (int(time_m.group(3)), time_m.group(4))
        elif period_m:
            a, b = int(period_m.group(1)), int(period_m.group(2))
            if a in _PERIOD_TIMES and b in _PERIOD_TIMES:
                start, end = _PERIOD_TIMES[a][0], _PERIOD_TIMES[b][1]
        course = {
            "title": title[:40],
            "weekday": current_weekday,
            "startTime": start,
            "endTime": end,
            "room": re.sub(r"\s+", "", room_m.group(1)) if room_m else "",
            "startWeek": int(weeks_m.group(1)) if weeks_m else None,
            "endWeek": int(weeks_m.group(2)) if weeks_m else None,
        }
        key = (course["title"], course["weekday"], course["startTime"], course["room"])
        if key in seen:
            continue
        seen.add(key)
        courses.append(course)
        if len(courses) >= 60:
            break
    return courses


# --- inserted into server.py ---
import collections
import csv
import io

_SCHOOL_PERIODS = {
    1: ("08:30", "09:15"), 2: ("09:20", "10:05"), 3: ("10:15", "11:00"),
    4: ("11:05", "11:50"), 5: ("13:20", "14:05"), 6: ("14:10", "14:55"),
    7: ("15:05", "15:50"), 8: ("15:55", "16:40"), 9: ("18:40", "19:25"),
    10: ("19:30", "20:15"), 11: ("20:20", "21:05"), 12: ("21:10", "21:55"),
}
_WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _tsv_words(tsv_text):
    words = []
    try:
        rows = list(csv.DictReader(io.StringIO(tsv_text), delimiter="\t", quoting=csv.QUOTE_NONE))
    except Exception:
        return words
    for r in rows:
        try:
            text = (r.get("text") or "").strip()
            conf = float(r.get("conf") or -1)
            if not text or conf < 30:
                continue
            words.append({
                "text": text, "x": int(r["left"]), "y": int(r["top"]),
                "w": int(r["width"]), "h": int(r["height"]), "conf": conf,
            })
        except (TypeError, ValueError):
            continue
    return words


def _weekday_headers(words):
    """找顶部星期表头（周一..周日，可能被拆成两个词），返回 [(name, center_x, y)]。"""
    found = {}
    for i, w in enumerate(words):
        m = re.fullmatch(r"周([一二三四五六日天])", w["text"])
        name = None
        cx = w["x"] + w["w"] / 2
        if m:
            name = "周" + ("日" if m.group(1) == "天" else m.group(1))
        elif w["text"] == "周" and i + 1 < len(words):
            nxt = words[i + 1]
            if re.fullmatch(r"[一二三四五六日天]", nxt["text"]) and abs(nxt["y"] - w["y"]) < 20:
                name = "周" + ("日" if nxt["text"] == "天" else nxt["text"])
                cx = (w["x"] + nxt["x"] + nxt["w"]) / 2
        if name and (name not in found or w["y"] < found[name][1]):
            found[name] = (cx, w["y"])
    headers = [(n, found[n][0], found[n][1]) for n in _WEEKDAY_NAMES if n in found]
    if len(headers) < 3:
        return []
    # 只保留 y 接近最上面一排的
    top_y = min(h[2] for h in headers)
    return [h for h in headers if h[2] - top_y < 60]


def _period_centers(words, header_y, img_w):
    """用左侧节次时间标签推每节的中心 y。"""
    scale = img_w / 1080.0
    start_of = {v[0]: k for k, v in _SCHOOL_PERIODS.items()}
    end_of = {v[1]: k for k, v in _SCHOOL_PERIODS.items()}
    centers = {}
    for w in words:
        if w["x"] > 110 * scale or w["y"] <= header_y:
            continue
        m = re.fullmatch(r"(\d{1,2})[:：](\d{2})", w["text"])
        if not m:
            continue
        t = "%02d:%s" % (int(m.group(1)), m.group(2))
        cy = w["y"] + w["h"] / 2
        if t in start_of:
            centers.setdefault(start_of[t], []).append(cy + 16 * scale)
        elif t in end_of:
            centers.setdefault(end_of[t], []).append(cy - 16 * scale)
    centers = {k: sum(v) / len(v) for k, v in centers.items()}
    if len(centers) < 3:
        return {}
    # 缺的节次用相邻节次线性插值/外推
    known = sorted(centers)
    for p in range(1, 13):
        if p in centers:
            continue
        before = [k for k in known if k < p]
        after = [k for k in known if k > p]
        if before and after:
            a, b = before[-1], after[0]
            centers[p] = centers[a] + (centers[b] - centers[a]) * (p - a) / (b - a)
        elif before:
            a = before[-1]
            step = (centers[known[-1]] - centers[known[0]]) / max(1, known[-1] - known[0])
            centers[p] = centers[a] + step * (p - a)
        elif after:
            b = after[0]
            step = (centers[known[-1]] - centers[known[0]]) / max(1, known[-1] - known[0])
            centers[p] = centers[b] - step * (b - p)
    return centers


def _color_blocks(image_bytes):
    """PIL 分割彩色课程块，返回 [(x0,y0,x1,y1)]；PIL 不可用返回 None。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return None
    W, H = im.size
    factor = 3 if W >= 900 else 2 if W >= 600 else 1
    small = im.resize((max(1, W // factor), max(1, H // factor)))
    sw, sh = small.size
    px = small.load()

    def is_block(c):
        return max(c) - min(c) > 11 and min(c) > 160

    mask = [[is_block(px[x, y]) for x in range(sw)] for y in range(sh)]
    seen = [[False] * sw for _ in range(sh)]
    boxes = []
    for y in range(sh):
        for x in range(sw):
            if not mask[y][x] or seen[y][x]:
                continue
            q = collections.deque([(x, y)])
            seen[y][x] = True
            pts = []
            while q:
                cx, cy = q.popleft()
                pts.append((cx, cy))
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (2, 0), (-2, 0), (0, 2), (0, -2)):
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < sw and 0 <= ny < sh and mask[ny][nx] and not seen[ny][nx]:
                        seen[ny][nx] = True
                        q.append((nx, ny))
            if len(pts) > 250:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                box = (min(xs) * factor, min(ys) * factor, max(xs) * factor, max(ys) * factor)
                if box[2] - box[0] > W * 0.08 and box[3] - box[1] > H * 0.03:
                    boxes.append(box)
    return boxes


def parse_courses_grid(image_bytes, tsv_text):
    """网格课表截图：星期列定星期、彩色块跨度定节次时间。失败返回 []。"""
    words = _tsv_words(tsv_text)
    headers = _weekday_headers(words)
    if not headers:
        return []
    try:
        from PIL import Image
        img_w = Image.open(io.BytesIO(image_bytes)).size[0]
    except Exception:
        return []
    header_y = headers[0][2]
    centers = _period_centers(words, header_y, img_w)
    boxes = _color_blocks(image_bytes)
    if not centers or not boxes:
        return []
    scale = img_w / 1080.0
    courses = []
    for (x0, y0, x1, y1) in boxes:
        if y0 <= header_y:
            continue
        cx = (x0 + x1) / 2
        weekday = min(headers, key=lambda h: abs(h[1] - cx))[0]
        start_p = min(centers, key=lambda p: abs(centers[p] - (y0 + 92 * scale)))
        end_p = min(centers, key=lambda p: abs(centers[p] - (y1 - 36 * scale)))
        if end_p < start_p:
            end_p = start_p
        inside = [w for w in words
                  if x0 - 6 <= w["x"] + w["w"] / 2 <= x1 + 6
                  and y0 - 6 <= w["y"] + w["h"] / 2 <= y1 + 6]
        if not inside:
            continue
        # 按词中心 y 分行（同一行词的 top 可能差很多），行内按 x 排序
        inside = [w for w in inside if not (len(w["text"]) <= 3 and re.search(r"[A-Za-z]", w["text"]) and w.get("conf", 99) < 45)]
        inside.sort(key=lambda w: (w["y"] + w["h"] / 2, w["x"]))
        lines = []
        for w in inside:
            cy = w["y"] + w["h"] / 2
            if lines and abs(cy - lines[-1][0]) < 24 * scale:
                lines[-1][1].append(w)
                lines[-1][0] = sum(x["y"] + x["h"] / 2 for x in lines[-1][1]) / len(lines[-1][1])
            else:
                lines.append([cy, [w]])
        line_texts = ["".join(w["text"] for w in sorted(ws, key=lambda w: w["x"]))
                      for _, ws in lines]
        room = ""
        title_parts = []
        for lt in line_texts:
            m = _ROOM_RE.search(lt)
            if m and not room:
                room = re.sub(r"\s+", "", m.group(1))
                break  # 教室行之后是老师名，忽略
            title_parts.append(lt)
        title = "".join(title_parts)
        title = re.sub(r"[“”\"'，。·•|｜@]+", "", title).strip()
        if len(title) < 2:
            continue
        courses.append({
            "title": title[:40],
            "weekday": weekday,
            "startTime": _SCHOOL_PERIODS[start_p][0],
            "endTime": _SCHOOL_PERIODS[end_p][1],
            "room": room,
            "startWeek": None,
            "endWeek": None,
            "_sort": (_WEEKDAY_NAMES.index(weekday), start_p),
        })
    courses.sort(key=lambda c: c.pop("_sort"))
    return courses[:60]


# ---------- 天气代理 ----------
def fetch_weather_upstream(lat, lon):
    """请求 Open-Meteo，返回解析后的 dict；失败抛异常。"""
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
           "&current=temperature_2m,weather_code,precipitation"
           "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
           "&timezone=Asia%%2FShanghai&forecast_days=1" % (lat, lon))
    req = urllib.request.Request(url, headers={"User-Agent": "chengyuan-assistant/1.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or "current" not in data or "daily" not in data:
        raise ValueError("upstream weather payload invalid")
    return data


def get_weather(lat, lon, fetcher=None):
    """带 30 分钟缓存取天气。返回 (payload, cached)；上游失败有旧缓存返回旧的，
    没有缓存抛异常。fetcher 可注入便于测试。"""
    fetcher = fetcher or fetch_weather_upstream
    key = (round(lat, 1), round(lon, 1))
    now = time.time()
    with _lock:
        hit = _weather_cache.get(key)
    if hit and now - hit[0] < WEATHER_CACHE_TTL:
        return hit[1], True
    with _weather_fetch_lock:
        # 等锁期间可能已被别的请求刷新
        now = time.time()
        with _lock:
            hit = _weather_cache.get(key)
        if hit and now - hit[0] < WEATHER_CACHE_TTL:
            return hit[1], True
        try:
            data = fetcher(key[0], key[1])
        except Exception:
            if hit:
                return hit[1], True
            raise
        with _lock:
            _weather_cache[key] = (time.time(), data)
        return data, False


class Handler(BaseHTTPRequestHandler):
    server_version = "Chengyuan/1.0"
    protocol_version = "HTTP/1.1"

    # ---------- 工具 ----------
    def address_string(self):
        # 直接返回 IP，禁用默认反向 DNS 解析（无 PTR 时每请求拖数秒）
        return self.client_address[0]

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def is_admin(self):
        token = admin_token()
        return bool(token) and self.headers.get("X-Admin-Token", "") == token

    def client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        if fwd:
            return fwd.split(",")[0].strip()
        return self.client_address[0]

    # ---------- 路由 ----------
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Token")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self.send_json(200, {"ok": True, "time": int(time.time()), "ocr": bool(shutil.which("tesseract"))})
        if path == "/api/weather":
            return self.weather()
        if path == "/api/posts":
            conn = db()
            rows = conn.execute(
                "SELECT * FROM posts WHERE status='approved' ORDER BY id DESC LIMIT 100"
            ).fetchall()
            conn.close()
            return self.send_json(200, {"posts": [row_to_post(r) for r in rows]})
        if path == "/api/admin/pending":
            if not self.is_admin():
                return self.send_json(401, {"error": "unauthorized"})
            conn = db()
            rows = conn.execute(
                "SELECT * FROM posts WHERE status='pending' ORDER BY id ASC LIMIT 200"
            ).fetchall()
            conn.close()
            return self.send_json(200, {"posts": [row_to_post(r, admin=True) for r in rows]})
        if path in ("/version.json", "/chengyuan-assistant.apk"):
            return self.serve_static(path.lstrip("/"))
        return self.send_json(404, {"error": "not found"})

    def do_HEAD(self):
        path = urlparse(self.path).path
        if path in ("/version.json", "/chengyuan-assistant.apk"):
            return self.serve_static(path.lstrip("/"))
        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/posts":
            return self.create_post()
        if path == "/api/ocr":
            return self.ocr_courses()
        m = re.fullmatch(r"/api/admin/(approve|reject|delete)(?:/(\d+))?", path)
        if m:
            return self.admin_action(m.group(1), m.group(2))
        return self.send_json(404, {"error": "not found"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/api/admin/(?:posts/)?(\d+)", path)
        if m:
            return self.admin_action("delete", m.group(1))
        return self.send_json(404, {"error": "not found"})

    # ---------- 业务 ----------
    def weather(self):
        qs = parse_qs(urlparse(self.path).query)
        try:
            lat = float((qs.get("lat") or [""])[0])
            lon = float((qs.get("lon") or [""])[0])
        except ValueError:
            return self.send_json(400, {"error": "经纬度不对"})
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return self.send_json(400, {"error": "经纬度不对"})
        if rate_limited(self.client_ip(), _weather_hits, WEATHER_RATE_MAX, WEATHER_RATE_DAY_MAX):
            return self.send_json(429, {"error": "天气查得太频繁了，歇一会儿再试"})
        try:
            data, cached = get_weather(lat, lon)
        except Exception:
            return self.send_json(502, {"error": "天气暂时拿不到，稍后再试"})
        out = dict(data)
        out["_cached"] = cached
        return self.send_json(200, out)

    def create_post(self):
        data = self.read_json()
        if not isinstance(data, dict):
            return self.send_json(400, {"error": "请求格式不对"})
        fields = {}
        for key, limit in LIMITS.items():
            value = str(data.get(key) or "").strip()
            if len(value) > limit:
                return self.send_json(400, {"error": "%s 太长了（最多 %d 字）" % (key, limit)})
            fields[key] = value
        if not fields["nickname"] or not fields["title"] or not fields["content"]:
            return self.send_json(400, {"error": "昵称、标题、内容都要填"})
        ip = self.client_ip()
        if rate_limited(ip):
            return self.send_json(429, {"error": "发得太频繁了，歇一会儿再发"})
        conn = db()
        cur = conn.execute(
            "INSERT INTO posts(nickname,title,content,contact,status,ip,created_at) VALUES(?,?,?,?, 'pending', ?, ?)",
            (fields["nickname"], fields["title"], fields["content"], fields["contact"], ip, int(time.time())),
        )
        conn.commit()
        post_id = cur.lastrowid
        conn.close()
        return self.send_json(201, {"ok": True, "id": post_id, "status": "pending",
                                    "message": "已提交，审核通过后显示"})


    def ocr_courses(self):
        if not shutil.which("tesseract"):
            return self.send_json(503, {"error": "识别服务还没准备好，稍后再试，或先手动添加课程"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_OCR_BODY:
            return self.send_json(413, {"error": "图片太大了，换一张小一点的截图"})
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self.send_json(400, {"error": "请求格式不对"})
        image_b64 = str((data or {}).get("image") or "")
        if "," in image_b64[:64]:  # data URL 前缀
            image_b64 = image_b64.split(",", 1)[1]
        try:
            image = base64.b64decode(image_b64, validate=True)
        except (binascii.Error, ValueError):
            return self.send_json(400, {"error": "图片数据不对，重新选一张"})
        if len(image) < 100 or len(image) > 7 * 1024 * 1024:
            return self.send_json(413, {"error": "图片太大了，换一张小一点的截图"})
        if rate_limited(self.client_ip(), _ocr_hits, OCR_RATE_MAX, OCR_RATE_DAY_MAX):
            return self.send_json(429, {"error": "识别太频繁了，歇一会儿再试"})
        try:
            proc = subprocess.run(
                ["tesseract", "stdin", "stdout", "-l", "chi_sim+eng", "--psm", "6", "tsv"],
                input=image, capture_output=True, timeout=40,
            )
        except subprocess.TimeoutExpired:
            return self.send_json(504, {"error": "识别超时，换一张更清晰的截图试试"})
        if proc.returncode != 0:
            return self.send_json(422, {"error": "这张图没识别出来，换一张清晰的课表截图"})
        tsv_text = proc.stdout.decode("utf-8", "ignore")
        courses = parse_courses_grid(image, tsv_text)
        text = ""
        if not courses:
            # 网格解析不适用时退回纯文本解析
            try:
                proc2 = subprocess.run(
                    ["tesseract", "stdin", "stdout", "-l", "chi_sim+eng", "--psm", "6"],
                    input=image, capture_output=True, timeout=40,
                )
                text = proc2.stdout.decode("utf-8", "ignore")
                courses = parse_courses_from_text(text)
            except subprocess.TimeoutExpired:
                pass
        return self.send_json(200, {"courses": courses, "text": text[:4000]})

    def admin_action(self, action, path_id):
        if not self.is_admin():
            return self.send_json(401, {"error": "unauthorized"})
        post_id = path_id
        if post_id is None:
            data = self.read_json()
            if isinstance(data, dict):
                post_id = data.get("id")
        try:
            post_id = int(post_id)
        except (TypeError, ValueError):
            return self.send_json(400, {"error": "缺少公告 id"})
        conn = db()
        if action == "delete":
            cur = conn.execute("DELETE FROM posts WHERE id=?", (post_id,))
        else:
            status = "approved" if action == "approve" else "rejected"
            cur = conn.execute(
                "UPDATE posts SET status=?, reviewed_at=? WHERE id=?",
                (status, int(time.time()), post_id),
            )
        conn.commit()
        changed = cur.rowcount
        conn.close()
        if not changed:
            return self.send_json(404, {"error": "公告不存在"})
        return self.send_json(200, {"ok": True, "id": post_id, "action": action})

    def serve_static(self, name):
        full = os.path.join(WWW, name)
        if not os.path.isfile(full):
            return self.send_json(404, {"error": "文件还没准备好"})
        size = os.path.getsize(full)
        ctype = "application/json; charset=utf-8" if name.endswith(".json") \
            else "application/vnd.android.package-archive"
        start, end = 0, size - 1
        range_header = self.headers.get("Range", "")
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        partial = False
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            partial = True
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Access-Control-Allow-Origin", "*")
        if name.endswith(".json"):
            # version.json 绝不缓存，否则 App 会一直看到旧版本号、查不到新版
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        if name.endswith(".apk"):
            self.send_header("Content-Disposition", 'attachment; filename="chengyuan-assistant.apk"')
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(full, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


def main():
    os.makedirs(WWW, exist_ok=True)
    db().close()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("chengyuan server listening on :%d (home=%s)" % (PORT, HOME), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
