"""EMAM cj - سرور محلی. اجرا:  python server.py
سپس باز کن:  http://localhost:8000
کلید API در فایل config.env است و هرگز به مرورگر فرستاده نمی‌شود.
چت و سایت فقط به پایتون ساده نیاز دارند؛ «جستجو در اسناد (RAG)» پکیج‌های requirements-rag.txt را می‌خواهد."""
import base64, hashlib, hmac, json, os, re, secrets, threading, time
import urllib.request, urllib.error
from urllib.parse import urlparse, unquote
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

import rag

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)

# OCR فارسی: پردازش تصویر فقط روی سرور انجام می‌شود.
OCR_LIMIT = 17 * 1024 * 1024  # base64 برای تصویر حداکثر ۱۲ مگابایتی
OCR_MAX_IMAGE_BYTES = 12 * 1024 * 1024
_OCR_MODEL = None
_OCR_LOCK = threading.Lock()
OCR_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

# ---------- فقط این‌ها از مرورگر قابل دریافت‌اند ----------
BLOCKED = {"config.env", "server.py", "rag.py", "site_logger.py", ".env", "_env",
           "rag_data", "data", "logs", "__pycache__", "venv", ".git"}
ALLOWED_EXT = {".html", ".css", ".js", ".png", ".jpg", ".jpeg", ".webp", ".svg",
               ".ico", ".woff", ".woff2", ".ttf", ".webmanifest"}
ALLOWED_FILES = {"robots.txt", "sitemap.xml"}

CHAT_LIMIT = 60 * 1024 * 1024
AUTH_LIMIT = 16 * 1024
UPLOAD_LIMIT = int(rag.MAX_FILE_MB * 1024 * 1024 * 1.4) + 4096  # base64 حدود ۳۳٪ بزرگ‌تر است
MAX_MESSAGES = 80
RAG_EXT = {".pdf", ".docx", ".txt", ".md", ".csv", ".json"}
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

SEC_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(self), microphone=(self), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; "
        "media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'"),
}


def load_env():
    path = os.path.join(ROOT, "config.env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
API_KEY = os.environ.get("EMAMCJ_API_KEY", "")
API_BASE = os.environ.get("EMAMCJ_API_BASE", "https://platform.doona.ai/v1").rstrip("/")
TRUST_PROXY = os.environ.get("EMAMCJ_TRUST_PROXY", "") == "1"  # فقط پشت reverse proxy
ALLOWED_MODELS = {m.strip() for m in os.environ.get(
    "EMAMCJ_MODELS", "grok-4.6,gpt-4o,gpt-4o-mini,claude-3.5-sonnet,gemini-1.5-pro").split(",") if m.strip()}


# ---------- کلید امضا ----------
def _load_secret():
    path = os.path.join(DATA_DIR, "secret.key")
    if os.path.exists(path):
        return open(path, "rb").read()
    key = secrets.token_bytes(32)
    with open(path, "wb") as f:
        f.write(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


SECRET = _load_secret()


def _b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(email, ttl):
    payload = _b64e(json.dumps({"e": email, "exp": int(time.time()) + ttl}).encode())
    sig = _b64e(hmac.new(SECRET, payload.encode(), hashlib.sha256).digest())
    return payload + "." + sig


def verify_token(token):
    try:
        payload, sig = token.split(".", 1)
        good = _b64e(hmac.new(SECRET, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(_b64d(payload))
        return data if data.get("exp", 0) > time.time() else None
    except Exception:
        return None


# ---------- کاربران (فایل JSON با رمز هش‌شده) ----------
ITER = 200_000


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, ITER)
    return "pbkdf2$%d$%s$%s" % (ITER, salt.hex(), h.hex())


def check_pw(pw, stored):
    try:
        _, it, salt, h = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


DUMMY_HASH = hash_pw("dummy-password")  # برای یکسان‌سازی زمان پاسخ وقتی کاربر وجود ندارد


class Users:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        try:
            self.d = json.load(open(path, encoding="utf-8"))
        except Exception:
            self.d = {}

    def get(self, email):
        return self.d.get(email)

    def create(self, email, name, pw):
        with self.lock:
            if email in self.d:
                return False
            self.d[email] = {"name": name, "pw": hash_pw(pw), "created": int(time.time())}
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            return True


users = Users(os.path.join(DATA_DIR, "users.json"))


# ---------- محدودیت تعداد درخواست ----------
class RateLimiter:
    def __init__(self):
        self.h, self.lock = {}, threading.Lock()

    def hit(self, key, limit, window):
        """۰ یعنی مجاز؛ در غیر این صورت ثانیه‌های باقی‌مانده تا آزاد شدن."""
        now = time.monotonic()
        with self.lock:
            q = self.h.setdefault(key, [])
            while q and q[0] <= now - window:
                q.pop(0)
            if len(q) >= limit:
                return max(1, int(q[0] + window - now))
            q.append(now)
            if len(self.h) > 5000:
                for k in [k for k, v in self.h.items() if not v or v[-1] < now - 3600]:
                    del self.h[k]
            return 0


limiter = RateLimiter()


class TooBig(Exception):
    pass


def clean_messages(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_MESSAGES:
        raise ValueError
    out = []
    for i, m in enumerate(raw):
        if not isinstance(m, dict):
            raise ValueError
        role, content = m.get("role"), m.get("content")
        if role not in ("user", "assistant") and not (role == "system" and i == 0):
            raise ValueError
        if not isinstance(content, (str, list)):
            raise ValueError
        out.append({"role": role, "content": content})
    return out


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    # ---------- امنیت ----------
    def end_headers(self):
        for k, v in SEC_HEADERS.items():
            self.send_header(k, v)
        super().end_headers()

    def list_directory(self, path):
        self.send_error(404)
        return None

    def _static_ok(self):
        raw = unquote(self.path.split("?")[0].split("#")[0]).replace("\\", "/")
        if "\x00" in raw:
            return False
        parts = [p for p in raw.split("/") if p]
        for p in parts:
            pl = p.lower()
            if pl in BLOCKED or pl.startswith(".") or pl.startswith("requirements"):
                return False
        if not parts or raw.endswith("/"):
            return True
        name = parts[-1].lower()
        return name in ALLOWED_FILES or os.path.splitext(name)[1] in ALLOWED_EXT

    def _ip(self):
        ip = self.client_address[0]
        if TRUST_PROXY:
            ip = self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or ip
        return ip

    def _limited(self, key, limit, window):
        wait = limiter.hit(key, limit, window)
        if wait:
            self._json(429, {"error": "تعداد درخواست‌ها زیاد است؛ %d ثانیه دیگر دوباره تلاش کن." % wait},
                       {"Retry-After": str(wait)})
        return bool(wait)

    def _auth(self):
        h = self.headers.get("Authorization", "")
        if h.startswith("Bearer "):
            p = verify_token(h[7:].strip())
            if p and users.get(p.get("e", "")):
                return p["e"]
        self._json(401, {"error": "ابتدا وارد حساب شو."})
        return None

    # ---------- ابزارها ----------
    def _json(self, status, obj, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self, limit):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError
        if n <= 0:
            raise ValueError
        if n > limit:
            raise TooBig()
        return json.loads(self.rfile.read(n))

    # ---------- GET / HEAD ----------
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/auth/me":
            email = self._auth()
            if email:
                self._json(200, {"email": email, "name": users.get(email)["name"]})
            return
        if url.path == "/api/rag/status":
            email = self._auth()
            if email:
                self._json(200, rag.status(email))
            return
        if url.path.startswith("/api/") or not self._static_ok():
            return self.send_error(404)
        super().do_GET()

    def do_HEAD(self):
        if not self._static_ok():
            return self.send_error(404)
        super().do_HEAD()

    # ---------- حساب کاربری ----------
    def _auth_register(self):
        if self._limited("reg:" + self._ip(), 5, 3600):
            return
        try:
            b = self._read_json(AUTH_LIMIT)
            name = str(b.get("name", "")).strip()[:60]
            email = str(b.get("email", "")).strip().lower()[:120]
            pw = str(b.get("password", ""))
        except Exception:
            return self._json(400, {"error": "درخواست نامعتبر است."})
        if len(name) < 2:
            return self._json(400, {"error": "نام خود را وارد کنید."})
        if not EMAIL_RE.match(email):
            return self._json(400, {"error": "ایمیل واردشده معتبر نیست."})
        if not 8 <= len(pw) <= 128:
            return self._json(400, {"error": "رمز عبور باید بین ۸ تا ۱۲۸ کاراکتر باشد."})
        if not users.create(email, name, pw):
            return self._json(409, {"error": "با این ایمیل قبلاً ثبت‌نام شده است. وارد شوید."})
        self._json(200, {"token": make_token(email, 30 * 86400), "name": name, "email": email})

    def _auth_login(self):
        if self._limited("login-ip:" + self._ip(), 15, 300):
            return
        try:
            b = self._read_json(AUTH_LIMIT)
            email = str(b.get("email", "")).strip().lower()[:120]
            pw = str(b.get("password", ""))[:128]
            remember = bool(b.get("remember", True))
        except Exception:
            return self._json(400, {"error": "درخواست نامعتبر است."})
        if self._limited("login-user:" + email, 8, 900):
            return
        u = users.get(email)
        ok = check_pw(pw, u["pw"] if u else DUMMY_HASH) and u is not None
        if not ok:
            return self._json(401, {"error": "ایمیل یا رمز عبور اشتباه است."})
        ttl = 30 * 86400 if remember else 12 * 3600
        self._json(200, {"token": make_token(email, ttl), "name": u["name"], "email": email})

    # ---------- مسیرهای RAG ----------
    def _rag_upload(self):
        email = self._auth()
        if not email or self._limited("up:" + email, 10, 600):
            return
        try:
            body = self._read_json(UPLOAD_LIMIT)
            data = base64.b64decode(body["data"], validate=False)
            name = os.path.basename(str(body["name"]).replace("\\", "/"))[:150]
            if os.path.splitext(name)[1].lower() not in RAG_EXT:
                return self._json(400, {"error": "فرمت فایل پشتیبانی نمی‌شود."})
        except TooBig:
            return self._json(413, {"error": "حجم فایل بیشتر از %d مگابایت است." % rag.MAX_FILE_MB})
        except Exception:
            return self._json(400, {"error": "درخواست نامعتبر است."})
        try:
            self._json(200, rag.add_document(rag.uid_of(email), name, data))
        except rag.RagError as e:
            self._json(400, {"error": str(e)})
        except Exception as e:
            print("[RAG] خطا در افزودن سند:", repr(e))
            self._json(500, {"error": "پردازش سند ناموفق بود."})

    def _rag_delete(self):
        email = self._auth()
        if not email or self._limited("del:" + email, 30, 600):
            return
        try:
            body = self._read_json(1024 * 64)
        except Exception:
            return self._json(400, {"error": "درخواست نامعتبر است."})
        try:
            rag.delete_document(rag.uid_of(email), None if body.get("all") else str(body.get("name", "")))
            self._json(200, {"ok": True})
        except rag.RagError as e:
            self._json(400, {"error": str(e)})
        except Exception as e:
            print("[RAG] خطا در حذف:", repr(e))
            self._json(500, {"error": "حذف ناموفق بود."})

    # ---------- OCR فارسی ----------
    def _ocr(self):
        if self._limited("ocr:" + self._ip(), 10, 60):
            return
        try:
            body = self._read_json(OCR_LIMIT)
            raw = base64.b64decode(body.get("data", ""), validate=True)
            name = os.path.basename(str(body.get("name", "image.png")).replace("\\", "/"))[:150]
            if not raw or len(raw) > OCR_MAX_IMAGE_BYTES:
                return self._json(413, {"error": "حجم تصویر باید حداکثر ۱۲ مگابایت باشد."})
            if os.path.splitext(name)[1].lower() not in OCR_EXT:
                return self._json(400, {"error": "فرمت تصویر پشتیبانی نمی‌شود."})
        except TooBig:
            return self._json(413, {"error": "حجم درخواست بیش از حد مجاز است."})
        except Exception:
            return self._json(400, {"error": "تصویر یا درخواست نامعتبر است."})

        try:
            from PIL import Image
            import io
            # بررسی واقعی محتوای فایل، نه فقط پسوند ارسالی
            with Image.open(io.BytesIO(raw)) as im:
                if im.format not in {"PNG", "JPEG", "WEBP", "BMP", "TIFF"}:
                    return self._json(400, {"error": "این نوع تصویر پشتیبانی نمی‌شود."})
                im.verify()
        except Exception:
            return self._json(400, {"error": "فایل تصویر معتبر نیست یا قابل خواندن نیست."})

        try:
            from paddleocr import PaddleOCR
            import arabic_reshaper
            from bidi.algorithm import get_display
            global _OCR_MODEL
            if _OCR_MODEL is None:
                with _OCR_LOCK:
                    if _OCR_MODEL is None:
                        print("[OCR] در حال آماده‌سازی مدل فارسی...")
                        _OCR_MODEL = PaddleOCR(
                            lang="fa",
                            use_textline_orientation=True,
                            enable_mkldnn=False,
                            text_det_limit_side_len=960,
                            text_det_limit_type="max"
                        )
            import tempfile
            started = time.time()
            suffix = os.path.splitext(name)[1].lower() or ".png"
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(prefix="emam_ocr_", suffix=suffix, delete=False) as f:
                    f.write(raw)
                    temp_path = f.name
                result = _OCR_MODEL.predict(temp_path)
            finally:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)
            all_texts, all_scores = [], []
            if result:
                for res in result:
                    if hasattr(res, "get"):
                        all_texts.extend(res.get("rec_texts", []) or [])
                        all_scores.extend(res.get("rec_scores", []) or [])
            out = []
            for text, confidence in zip(all_texts, all_scores):
                shaped = get_display(arabic_reshaper.reshape(str(text)))
                out.append({"text": shaped, "confidence": float(confidence)})
            self._json(200, {"lines": out, "elapsed_seconds": round(time.time() - started, 3)})
        except ImportError as e:
            print("[OCR] پکیج نصب نیست:", repr(e))
            self._json(503, {"error": "پکیج‌های OCR نصب نیستند؛ requirements-ocr.txt را نصب کن."})
        except Exception as e:
            print("[OCR] خطای پردازش:", repr(e))
            self._json(500, {"error": "پردازش OCR ناموفق بود. گزارش خطا در کنسول سرور ثبت شد."})

    # ---------- چت ----------
    def _chat(self):
        if not API_KEY:
            return self._json(500, {"error": "کلید API در config.env تنظیم نشده است."})
        email = self._auth()
        if not email or self._limited("chat:" + email, 20, 60) or self._limited("chat-ip:" + self._ip(), 60, 60):
            return
        try:
            body = self._read_json(CHAT_LIMIT)
            messages = clean_messages(body["messages"])
            model = body["model"]
            if model not in ALLOWED_MODELS:
                raise ValueError
        except TooBig:
            return self._json(413, {"error": "حجم درخواست بیش از حد مجاز است."})
        except Exception:
            return self._json(400, {"error": "درخواست یا نام مدل نامعتبر است."})

        # اگر کاربر «جستجو در اسناد» را روشن کرده باشد، متن‌های مرتبط به پرامپت سیستمی اضافه می‌شود
        rag_meta = None
        if body.get("rag"):
            rag_meta = {"used": False}
            uid = rag.uid_of(email)
            question = str(body.get("rag_query") or "").strip()[:1000]
            try:
                res = rag.retrieve(uid, question) if (uid and question) else None
                if res:
                    block = rag.system_block(res["context"])
                    first = messages[0] if messages else None
                    if first and first.get("role") == "system" and isinstance(first.get("content"), str):
                        messages[0] = {**first, "content": first["content"] + "\n\n" + block}
                    else:
                        messages.insert(0, {"role": "system", "content": block})
                    rag_meta = {"used": True, "sources": res["sources"]}
                elif uid and question:
                    rag_meta["reason"] = "جستجو در اسناد روشن است ولی سندی پیدا نشد؛ از دانش عمومی پاسخ داده شد."
            except rag.RagError as e:
                rag_meta["reason"] = "جستجو در اسناد انجام نشد: %s" % e
            except Exception as e:
                print("[RAG] خطا در بازیابی:", repr(e))
                rag_meta["reason"] = "جستجو در اسناد با خطا روبه‌رو شد؛ بدون اسناد پاسخ داده شد."

        payload = json.dumps({"model": model, "messages": messages}).encode("utf-8")
        req = urllib.request.Request(
            API_BASE + "/chat/completions", data=payload, method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + API_KEY,
                     "User-Agent": "Mozilla/5.0 EMAMcj"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                out = json.loads(r.read())
                if rag_meta is not None and isinstance(out, dict):
                    out["rag"] = rag_meta
                self._json(r.status, out)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "ignore")
            try:
                err = json.loads(raw).get("error", raw)
                detail = err.get("message", raw) if isinstance(err, dict) else str(err)
            except Exception:
                detail = raw[:300]
            hints = {400: "درخواست یا نام مدل پذیرفته نشد.", 401: "کلید API نامعتبر است یا باطل شده.",
                     403: "دسترسی با این کلید یا از این شبکه مجاز نیست.",
                     404: "مدل یا آدرس API پیدا نشد؛ مدل دیگری را از بالای چت انتخاب کن.",
                     405: "آدرس API اشتباه است؛ مقدار EMAMCJ_API_BASE در config.env را بررسی کن.",
                     429: "تعداد درخواست‌ها زیاد است یا اعتبار حساب تمام شده."}
            hint = hints.get(e.code, "سرویس هوش مصنوعی خطا داد." if e.code >= 500 else "خطای ناشناخته.")
            print("[API] وضعیت %d | مدل: %s | %s" % (e.code, model, detail[:300]))  # جزئیات فقط در کنسول سرور
            status = 502 if e.code in (401, 403) else e.code  # 401 اینجا یعنی کلید سرور، نه نشست کاربر
            self._json(status, {"error": "%s (کد %d)" % (hint, e.code)})
        except Exception as e:
            print("[API] خطای اتصال:", e)
            self._json(502, {"error": "اتصال به سرویس هوش مصنوعی برقرار نشد. اینترنت یا فیلترشکن را بررسی کن."})

    def do_POST(self):
        path = urlparse(self.path).path
        routes = {"/api/auth/register": self._auth_register, "/api/auth/login": self._auth_login,
                  "/api/rag/upload": self._rag_upload, "/api/rag/delete": self._rag_delete,
                  "/api/chat": self._chat, "/api/ocr": self._ocr}
        fn = routes.get(path)
        if not fn:
            return self.send_error(404)
        fn()


# لاگر باید «قبل از» اجرای سرور وصل شود (در نسخه‌ی قبلی بعد از serve_forever بود و هرگز اجرا نمی‌شد)
try:
    import site_logger
    site_logger.attach(Handler)  # Handler = کلاسی که از BaseHTTPRequestHandler ارث می‌برد
except Exception as e:
    print("[LOG] site_logger وصل نشد:", repr(e))

if __name__ == "__main__":
    miss = rag.missing_packages()
    print("EMAM cj روی http://localhost:8000 اجرا شد (برای توقف: Ctrl+C)")
    print("جستجو در اسناد (RAG):", "آماده" if not miss else "غیرفعال - نصب نیست: " + ", ".join(miss))
    ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
