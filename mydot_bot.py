import datetime
import http.cookiejar
import json
import os
import random
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request

# ======================= ۱. تنظیمات از متغیرهای محیطی =======================
MY_USER = os.getenv("MYDOT_USER", "").strip()
MY_PASS = os.getenv("MYDOT_PASS", "").strip()
TARGET_USERNAME = os.getenv("MYDOT_TARGET", "").strip().lstrip("@")

TARGET_LISTS = ["followers", "following"]  # ابتدا دنبال‌کنندگان، سپس دنبال‌شوندگان
ACTION_CYCLE = ["follow", "like"]          # ترتیب چرخشی فعالیت‌ها (فقط فالو و لایک)

BASE_API = "https://api.mydot.one/mydot/api/v1"

# تنظیمات رفتار انسانی‌گونه (دقیقاً مطابق کد اصلی)
MIN_FOLLOW_DELAY = float(os.getenv("MIN_FOLLOW_DELAY", "5.0"))
MAX_FOLLOW_DELAY = float(os.getenv("MAX_FOLLOW_DELAY", "12.0"))
MIN_SKIP_DELAY = float(os.getenv("MIN_SKIP_DELAY", "1.2"))
MAX_SKIP_DELAY = float(os.getenv("MAX_SKIP_DELAY", "3.0"))
BREAK_EVERY_MIN = int(os.getenv("BREAK_EVERY_MIN", "12"))
BREAK_EVERY_MAX = int(os.getenv("BREAK_EVERY_MAX", "18"))
BREAK_DURATION_MIN = float(os.getenv("BREAK_DURATION_MIN", "25"))
BREAK_DURATION_MAX = float(os.getenv("BREAK_DURATION_MAX", "60"))
PROFILE_VIEW_CHANCE = float(os.getenv("PROFILE_VIEW_CHANCE", "0.30"))

# تنظیمات مدیریت زمان اجرا برای GitHub Actions
MAX_RUN_MINUTES = float(os.getenv("MAX_RUN_MINUTES", "20"))  # زمان اجرای هر نوبت (دقیقه)
MAX_ACTIONS_PER_RUN = int(os.getenv("MAX_ACTIONS_PER_RUN", "0"))  # 0 = فقط محدود به زمان
NET_CHECK_INTERVAL = 10

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(BASE_DIR, "followed_users.txt")
LIKED_FILE = os.path.join(BASE_DIR, "liked_dots.txt")
STATS_FILE = os.path.join(BASE_DIR, "follow_stats.json")
STATE_FILE = os.path.join(BASE_DIR, "bot_state.json")

# فایل کوکی در مسیر موقت تا هرگز در گیت‌هاب کامیت نشود
COOKIE_FILE = os.path.join(tempfile.gettempdir(), "mydot_cookie_runner.txt")

SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE

RUN_START_MONO = time.monotonic()
RUN_DEADLINE_MONO = RUN_START_MONO + (MAX_RUN_MINUTES * 60.0)


def remaining_run_seconds() -> float:
    return RUN_DEADLINE_MONO - time.monotonic()


def is_time_up(buffer_sec: float = 0.0) -> bool:
    return remaining_run_seconds() <= buffer_sec


def log_out(text: str) -> None:
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3, minutes=30)
    line = f"[{now.strftime('%Y-%m-%d %H:%M:%S')} IRST] {text}"
    print(line, flush=True)


# ======================= ۲. مدیریت تاریخچه، وضعیت صفحه و آمار =======================

def load_id_file(filepath: str) -> set:
    if not os.path.exists(filepath):
        return set()
    with open(filepath, "r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def save_id_file(filepath: str, item_id: str, target_set: set) -> None:
    if item_id and item_id not in target_set:
        target_set.add(item_id)
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(item_id + "\n")


def load_history() -> set:
    return load_id_file(HISTORY_FILE)


def save_to_history(uid: str, history_set: set) -> None:
    save_id_file(HISTORY_FILE, uid, history_set)


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_follow_timestamps() -> list:
    if not os.path.exists(STATS_FILE):
        return []
    try:
        with open(STATS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def record_successful_follow() -> int:
    now_ts = time.time()
    cutoff_24h = now_ts - 86400

    timestamps = load_follow_timestamps()
    timestamps.append(now_ts)
    timestamps = [ts for ts in timestamps if ts >= (now_ts - 7 * 86400)]

    with open(STATS_FILE, "w", encoding="utf-8") as f:
        json.dump(timestamps, f)

    return sum(1 for ts in timestamps if ts >= cutoff_24h)


def get_24h_count() -> int:
    cutoff_24h = time.time() - 86400
    return sum(1 for ts in load_follow_timestamps() if ts >= cutoff_24h)


# ======================= ۳. بررسی اتصال اینترنت و نشست =======================

def is_internet_connected() -> bool:
    try:
        with socket.create_connection(("8.8.8.8", 53), timeout=4):
            return True
    except OSError:
        return False


def wait_for_internet() -> bool:
    if is_internet_connected():
        return True
    log_out("[NET] اینترنت قطع شد! در حال انتظار برای اتصال مجدد...")
    while not is_internet_connected():
        if is_time_up(buffer_sec=5):
            log_out("[STOP] زمان این نوبت در حین انتظار برای اینترنت تمام شد.")
            return False
        time.sleep(min(NET_CHECK_INTERVAL, max(1.0, remaining_run_seconds())))
    log_out("[NET] اینترنت دوباره وصل شد! ادامه عملیات...")
    time.sleep(random.uniform(1.5, 3.5))
    return True


class MyDotSession:
    def __init__(self, cookie_path: str):
        self.cookie_path = cookie_path
        self.active_username = MY_USER.strip().lower()
        self.cj = http.cookiejar.MozillaCookieJar(cookie_path)
        if os.path.exists(cookie_path):
            try:
                self.cj.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
        https_handler = urllib.request.HTTPSHandler(context=SSL_CONTEXT)
        cookie_handler = urllib.request.HTTPCookieProcessor(self.cj)
        self.opener = urllib.request.build_opener(https_handler, cookie_handler)

    def reset_cookies(self) -> None:
        self.cj.clear()
        if os.path.exists(self.cookie_path):
            try:
                os.remove(self.cookie_path)
            except Exception:
                pass

    def _get_csrf_token(self) -> str:
        for cookie in self.cj:
            if cookie.name in ("csrftoken", "csrf_token"):
                return cookie.value
        return ""

    def save_cookies(self) -> None:
        try:
            self.cj.save(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass

    def call_api(self, endpoint: str, method: str = "GET", body: dict = None) -> dict:
        url = endpoint if endpoint.startswith("http") else (BASE_API + endpoint)

        for _ in range(5):
            if is_time_up():
                return {"code": 0, "data": None, "raw": "RUN_TIME_UP"}

            headers = {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
                "Origin": "https://mydot.one",
                "Referer": f"https://mydot.one/@{TARGET_USERNAME}",
            }
            csrf = self._get_csrf_token()
            if csrf:
                headers["X-CSRFToken"] = csrf

            data_bytes = None
            if method.upper() == "POST":
                headers["Content-Type"] = "application/json"
                data_bytes = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")

            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())

            try:
                with self.opener.open(req, timeout=25) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    self.save_cookies()
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = None
                    return {"code": resp.getcode(), "data": parsed, "raw": raw}

            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                self.save_cookies()
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
                return {"code": e.code, "data": parsed, "raw": raw}

            except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as net_err:
                log_out(f"[WARN] اختلال شبکه هنگام ارتباط با سرور ({net_err})")
                if not wait_for_internet():
                    return {"code": 0, "data": None, "raw": "NET_TIMEOUT"}

        return {"code": 0, "data": None, "raw": "MAX_NET_RETRIES"}

    def _matches_target_account(self, user_obj: dict) -> bool:
        target = MY_USER.strip().lower()
        candidates = [
            str(user_obj.get("username") or "").strip().lower(),
            str(user_obj.get("email") or "").strip().lower(),
            str(user_obj.get("phone") or "").strip().lower(),
            str(user_obj.get("phone_number") or "").strip().lower(),
            str(user_obj.get("mobile") or "").strip().lower(),
        ]
        return target in [c for c in candidates if c]

    def ensure_login(self, force: bool = False) -> bool:
        if force:
            self.reset_cookies()
        elif os.path.exists(self.cookie_path):
            if (time.time() - os.path.getmtime(self.cookie_path)) < 43200:
                test = self.call_api("/auth/profile/", "GET")
                if test["code"] == 200 and isinstance(test.get("data"), dict):
                    pdata = test["data"]
                    uobj = pdata.get("user") if isinstance(pdata.get("user"), dict) else pdata
                    active_user = uobj.get("username") or ""
                    if self._matches_target_account(uobj):
                        if active_user:
                            self.active_username = active_user.strip().lower()
                        log_out(f"[AUTH] نشست قبلی فعال و معتبر است (@{active_user or '?'}).")
                        return True
                    self.reset_cookies()

        log_out("[AUTH] در حال لاگین به مای‌دات...")
        login_res = self.call_api("/auth/login/", "POST", {
            "identifier": MY_USER,
            "password": MY_PASS,
        })

        if login_res["code"] == 200:
            prof = self.call_api("/auth/profile/", "GET")
            if prof["code"] == 200 and isinstance(prof.get("data"), dict):
                pdata = prof["data"]
                uobj = pdata.get("user") if isinstance(pdata.get("user"), dict) else pdata
                if uobj.get("username"):
                    self.active_username = str(uobj["username"]).strip().lower()
            log_out("[OK] ورود با موفقیت انجام شد.")
            return True

        log_out(f"[ERR] خطا در لاگین: کد {login_res['code']} | پاسخ: {str(login_res['raw'])[:200]}")
        return False


# ======================= ۴. خواندن لیست کاربران و پست‌های فید =======================

def extract_user_obj(row: dict) -> dict:
    if not isinstance(row, dict):
        return {}
    for key in ("follower", "following", "user", "target", "profile"):
        nested = row.get(key)
        if isinstance(nested, dict) and nested.get("id") and nested.get("username"):
            return nested
    if row.get("id") and row.get("username"):
        return row
    return {}


def is_throttled_response(res: dict) -> bool:
    raw = (res.get("raw") or "").lower()
    return res.get("code") == 429 or "throttled" in raw or "expected available in" in raw


def extract_throttle_seconds(res: dict) -> int:
    jitter = random.randint(2, 5)
    data = res.get("data")
    if isinstance(data, dict) and data.get("retry_after") is not None:
        try:
            return int(float(data["retry_after"])) + jitter
        except (ValueError, TypeError):
            pass

    raw_text = res.get("raw") or ""
    match = re.search(r"Expected available in\s+(\d+(?:\.\d+)?)\s+seconds?", raw_text, re.IGNORECASE)
    if match:
        return int(float(match.group(1))) + jitter
    return 30 + jitter


def human_sleep(min_sec: float, max_sec: float, label: str = "") -> bool:
    delay = round(random.uniform(min_sec, max_sec), 1)
    if delay >= remaining_run_seconds():
        log_out("[STOP] زمان باقی‌مانده این نوبت کافی نیست؛ پایان تمیز برای ذخیره وضعیت.")
        return False
    if label:
        log_out(f"[WAIT] {label} ({delay} ثانیه)...")
    time.sleep(delay)
    return True


def sleep_with_countdown(total_seconds: int, reason: str = "محدودیت نرخ سرور") -> bool:
    """
    اگر زمان انتظار از زمان باقی‌مانده این نوبت بیشتر باشد، بلافاصله False برمی‌گرداند
    تا فایل‌های وضعیت ذخیره شوند و نوبت بعدی گیت‌هاب اکشنز ادامه کار را انجام دهد.
    """
    if total_seconds + 10 >= remaining_run_seconds():
        log_out(
            f"[PAUSE-EXIT] {reason} ({total_seconds} ثانیه) از زمان باقی‌مانده این نوبت "
            f"({int(max(0, remaining_run_seconds()))} ثانیه) بیشتر است؛ ذخیره وضعیت و خروج..."
        )
        return False

    resume_time = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=3, minutes=30, seconds=total_seconds)
    )
    log_out(
        f"[PAUSE] {reason} | توقف به مدت {total_seconds} ثانیه "
        f"(شروع مجدد در ساعت {resume_time.strftime('%H:%M:%S')} IRST)"
    )

    remaining = total_seconds
    while remaining > 0:
        if is_time_up(buffer_sec=5):
            return False
        step = min(60, remaining)
        time.sleep(step)
        remaining -= step
        if remaining > 0:
            mins = remaining // 60
            secs = remaining % 60
            log_out(f"[WAIT] زمان باقی‌مانده تا ادامه عملیات: {mins} دقیقه و {secs} ثانیه...")
    return True


def fetch_target_list_page(
    session: MyDotSession,
    target_username: str,
    list_type: str,
    state: dict,
    history: set,
) -> tuple:
    """خروجی: (users, has_more, should_stop)"""
    if state.get("target_username") != target_username:
        state.clear()
        state["target_username"] = target_username
        save_state(state)

    state_url_key = f"next_url_{list_type}"
    next_url = state.get(state_url_key)
    endpoint = next_url if next_url else f"/auth/{target_username}/{list_type}/?page_size=50"

    res = session.call_api(endpoint, "GET")
    if res["code"] == 401:
        session.ensure_login(force=True)
        res = session.call_api(endpoint, "GET")

    if is_throttled_response(res):
        wait_sec = extract_throttle_seconds(res)
        if not sleep_with_countdown(wait_sec, reason="محدودیت نرخ هنگام دریافت لیست کاربران"):
            return [], True, True
        res = session.call_api(endpoint, "GET")

    if res["code"] != 200 or res["data"] is None:
        log_out(f"[WARN] خطا در دریافت لیست {list_type} (کد {res['code']}): {str(res['raw'])[:180]}")
        return [], False, False

    data = res["data"]
    if isinstance(data, dict):
        rows = data.get("results") or []
        new_next = data.get("next")
    elif isinstance(data, list):
        rows = data
        new_next = None
    else:
        rows = []
        new_next = None

    my_names = {MY_USER.strip().lower(), session.active_username}
    users = []
    seen = set()
    for row in rows:
        u = extract_user_obj(row)
        if not u:
            continue
        uid = str(u["id"])
        uname = u.get("username") or "User"

        if u.get("is_following") is True:
            save_to_history(uid, history)
            continue

        if uname.lower() not in my_names and uid not in history and uid not in seen:
            seen.add(uid)
            users.append((uid, uname))

    if new_next:
        state[state_url_key] = new_next
        has_more = True
    else:
        state[state_url_key] = None
        has_more = False

    save_state(state)
    return users, has_more, False


def fetch_feed_posts(session: MyDotSession) -> tuple:
    """خروجی: (posts, should_stop)"""
    endpoints = [
        "/dots/media/trending/?limit=30",
        "/feed/following/?limit=30",
    ]
    random.shuffle(endpoints)

    posts = []
    seen_ids = set()
    my_names = {MY_USER.strip().lower(), session.active_username}

    for ep in endpoints:
        if is_time_up():
            return posts, True

        res = session.call_api(ep, "GET")
        if res["code"] == 401:
            session.ensure_login(force=True)
            res = session.call_api(ep, "GET")
        if is_throttled_response(res):
            wait_sec = extract_throttle_seconds(res)
            if not sleep_with_countdown(wait_sec, reason="محدودیت نرخ هنگام دریافت پست‌ها"):
                return posts, True
            res = session.call_api(ep, "GET")

        if res["code"] != 200 or not isinstance(res["data"], dict):
            continue

        for item in res["data"].get("results") or []:
            if not isinstance(item, dict):
                continue

            repost_obj = item.get("repost_of")
            if isinstance(repost_obj, dict):
                target_dot_id = str(repost_obj.get("id") or "").strip()
                target_item = repost_obj
            elif isinstance(repost_obj, str) and repost_obj.strip() and not repost_obj.strip().startswith("{"):
                target_dot_id = repost_obj.strip()
                target_item = item
            else:
                target_dot_id = str(item.get("id") or "").strip()
                target_item = item

            if not target_dot_id or target_dot_id.startswith("{") or target_dot_id in seen_ids:
                continue
            if target_item.get("is_sensitive") or item.get("is_sensitive"):
                continue

            author = target_item.get("author") or target_item.get("user") or item.get("author") or item.get("user") or {}
            author_uname = str(author.get("username") or "User")
            if author_uname.lower() in my_names:
                continue

            seen_ids.add(target_dot_id)
            posts.append({
                "id": target_dot_id,
                "author_username": author_uname,
                "viewer_context": target_item.get("viewer_context") or item.get("viewer_context") or {},
            })

    random.shuffle(posts)
    return posts, False


# ======================= ۵. اجرای لایک پست =======================

def perform_like_post(session: MyDotSession, post: dict, liked_set: set) -> str:
    """خروجی: 'ok' | 'skip' | 'stop'"""
    dot_id = post["id"]
    uname = post["author_username"]
    vc = post.get("viewer_context") or {}

    if dot_id in liked_set or vc.get("is_liked"):
        save_id_file(LIKED_FILE, dot_id, liked_set)
        return "skip"

    while True:
        if is_time_up():
            return "stop"
        res = session.call_api(f"/dots/{dot_id}/like/", "POST", {})
        if is_throttled_response(res):
            wait_sec = extract_throttle_seconds(res)
            log_out(f"[THROTTLE] پیام سرور: {(res.get('raw') or '').strip()}")
            if not sleep_with_countdown(wait_sec, reason="محدودیت نرخ سرور (Throttled)"):
                return "stop"
            continue
        if res["code"] == 401:
            log_out("[AUTH] سشن منقضی شد. در حال تمدید لاگین...")
            if not session.ensure_login(force=True):
                return "stop"
            continue
        break

    if res["code"] in (200, 201, 204):
        save_id_file(LIKED_FILE, dot_id, liked_set)
        log_out(f"[LIKE] پست @{uname} (ID: {dot_id[:8]}...) با موفقیت لایک شد!")
        return "ok"

    save_id_file(LIKED_FILE, dot_id, liked_set)
    return "skip"


# ======================= ۶. حلقه اصلی اجرا برای GitHub Actions =======================

def main() -> None:
    if not MY_USER or not MY_PASS or not TARGET_USERNAME:
        log_out("[ERR] متغیرهای MYDOT_USER و MYDOT_PASS و MYDOT_TARGET باید در Secrets گیت‌هاب تنظیم شوند.")
        sys.exit(1)

    history = load_history()
    liked_set = load_id_file(LIKED_FILE)
    state = load_state()

    session_follows = 0
    session_likes = 0
    session_skipped = 0

    actions_since_break = 0
    next_break_target = random.randint(BREAK_EVERY_MIN, BREAK_EVERY_MAX)
    start_time = (
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3, minutes=30)
    ).strftime("%Y-%m-%d %H:%M:%S IRST")

    log_out(
        f"[START] شروع ربات چرخشی مای‌دات (فالو + لایک) از پیج @{TARGET_USERNAME} "
        f"| سقف زمان نوبت: {MAX_RUN_MINUTES} دقیقه"
    )
    log_out(f"[STATS] وضعیت اولیه -> فالوهای ۲۴ ساعت اخیر: {get_24h_count()} | کل فالوها: {len(history)}")

    if not wait_for_internet():
        return

    session = MyDotSession(COOKIE_FILE)

    logged_in = False
    for attempt in range(1, 4):
        if session.ensure_login():
            logged_in = True
            break
        if attempt < 3:
            log_out(f"[RETRY] تلاش مجدد برای لاگین ({attempt}/3) تا ۱۵ ثانیه دیگر...")
            time.sleep(15)

    if not logged_in:
        log_out("[ERR] ورود پس از ۳ تلاش ناموفق بود. خروج.")
        sys.exit(1)

    list_idx = int(state.get("list_idx", 0))
    cycle_idx = int(state.get("cycle_idx", 0))
    user_queue = []
    post_queue = []
    should_stop = False

    while not is_time_up() and not should_stop:
        total_actions = session_follows + session_likes
        if MAX_ACTIONS_PER_RUN > 0 and total_actions >= MAX_ACTIONS_PER_RUN:
            log_out(f"[DONE] سقف فعالیت این نوبت ({MAX_ACTIONS_PER_RUN}) تکمیل شد.")
            break

        try:
            current_action = ACTION_CYCLE[cycle_idx % len(ACTION_CYCLE)]
            action_succeeded = False

            # -------------------- ۱. نوبت فالو --------------------
            if current_action == "follow":
                empty_list_switches = 0
                while not user_queue and not is_time_up():
                    current_list = TARGET_LISTS[list_idx % len(TARGET_LISTS)]
                    list_label = "دنبال‌کنندگان (Followers)" if current_list == "followers" else "دنبال‌شوندگان (Following)"
                    log_out(f"[FETCH] در حال دریافت صفحه بعدی از {list_label} پیج @{TARGET_USERNAME}...")
                    user_queue, has_more, stop_req = fetch_target_list_page(
                        session, TARGET_USERNAME, current_list, state, history
                    )
                    if stop_req:
                        should_stop = True
                        break
                    if not user_queue:
                        if not has_more:
                            log_out(f"[SWITCH] انتهای لیست {current_list}؛ جابه‌جایی به لیست بعدی...")
                            list_idx = (list_idx + 1) % len(TARGET_LISTS)
                            state["list_idx"] = list_idx
                            save_state(state)
                            empty_list_switches += 1
                            if empty_list_switches >= len(TARGET_LISTS):
                                log_out("[INFO] کاربر جدیدی در لیست‌های پیج هدف باقی نمانده است.")
                                break
                            time.sleep(random.uniform(3, 6))
                        else:
                            time.sleep(random.uniform(1.0, 2.0))

                while user_queue and not is_time_up() and not should_stop:
                    uid, uname = user_queue.pop(0)
                    if uid in history:
                        continue

                    if random.random() < PROFILE_VIEW_CHANCE:
                        session.call_api(f"/dots/user/{uid}/?limit=5", "GET")
                        time.sleep(random.uniform(0.9, 2.3))

                    log_out(f"[FOLLOW] [چرخه: فالو] در حال فالو کردن @{uname} (ID: {uid})...")
                    res = session.call_api("/auth/follow/", "POST", {"target_id": uid})
                    code = res["code"]
                    raw = res["raw"] or ""

                    if code in (200, 201):
                        session_follows += 1
                        save_to_history(uid, history)
                        record_successful_follow()
                        log_out(f"[OK] @{uname} با موفقیت فالو شد!")
                        action_succeeded = True
                        break

                    elif is_throttled_response(res):
                        user_queue.insert(0, (uid, uname))
                        wait_sec = extract_throttle_seconds(res)
                        log_out(f"[THROTTLE] پیام سرور: {raw.strip()}")
                        if not sleep_with_countdown(wait_sec, reason="محدودیت نرخ سرور (Throttled)"):
                            should_stop = True
                            break

                    elif code == 401:
                        user_queue.insert(0, (uid, uname))
                        log_out("[AUTH] سشن منقضی شد. در حال تمدید لاگین...")
                        if not session.ensure_login(force=True):
                            should_stop = True
                            break

                    elif code in (400, 403):
                        session_skipped += 1
                        save_to_history(uid, history)
                        log_out(f"[SKIP] کاربر @{uname} غیرقابل فالو یا از قبل فالو بود و رد شد (کد: {code})")
                        time.sleep(random.uniform(MIN_SKIP_DELAY, MAX_SKIP_DELAY))

                    else:
                        log_out(f"[ERR] خطای موقت سرور (کد {code}): {raw[:150]} | صبر ۱۵ ثانیه...")
                        if not human_sleep(15, 15):
                            should_stop = True
                            break

            # -------------------- ۲. نوبت لایک --------------------
            elif current_action == "like":
                if not post_queue:
                    post_queue, stop_req = fetch_feed_posts(session)
                    if stop_req:
                        should_stop = True

                while post_queue and not is_time_up() and not should_stop:
                    post = post_queue.pop(0)
                    if post["id"] in liked_set:
                        continue
                    log_out(f"[LIKE] [چرخه: لایک] بررسی پست @{post['author_username']}...")
                    status = perform_like_post(session, post, liked_set)
                    if status == "ok":
                        session_likes += 1
                        action_succeeded = True
                        break
                    if status == "stop":
                        should_stop = True
                        break
                    time.sleep(random.uniform(MIN_SKIP_DELAY, MAX_SKIP_DELAY))

            if should_stop or is_time_up():
                break

            # حرکت به مرحله بعدی چرخه و ذخیره در state
            cycle_idx = (cycle_idx + 1) % len(ACTION_CYCLE)
            state["cycle_idx"] = cycle_idx
            state["list_idx"] = list_idx
            save_state(state)

            if action_succeeded:
                actions_since_break += 1
                log_out(
                    f"[STATS] گزارش چرخه | فالو: {session_follows} (۲۴س: {get_24h_count()}) | "
                    f"لایک: {session_likes}"
                )

                if actions_since_break >= next_break_target:
                    actions_since_break = 0
                    next_break_target = random.randint(BREAK_EVERY_MIN, BREAK_EVERY_MAX)
                    if not human_sleep(
                        BREAK_DURATION_MIN,
                        BREAK_DURATION_MAX,
                        label="استراحت طبیعی بین دسته‌ها (رفتار انسانی)",
                    ):
                        break
                else:
                    if not human_sleep(MIN_FOLLOW_DELAY, MAX_FOLLOW_DELAY, label="مکث طبیعی تا حرکت بعدی چرخه"):
                        break
            else:
                if not human_sleep(1.5, 3.0):
                    break

        except Exception as e:
            log_out(f"[WARN] خطای غیرمنتظره: {e} | ادامه عملیات پس از ۱۰ ثانیه...")
            if not human_sleep(10, 10):
                break

    save_state(state)
    log_out(
        f"[REPORT] پایان نوبت (شروع از {start_time}):\n"
        f"   • فالوهای موفق این نوبت: {session_follows} (۲۴ ساعت گذشته: {get_24h_count()})\n"
        f"   • لایک‌های موفق این نوبت: {session_likes}\n"
        f"   • کاربران رد شده: {session_skipped}\n"
        f"   • مجموع کل تاریخچه فالو: {len(history)}"
    )


if __name__ == "__main__":
    main()

