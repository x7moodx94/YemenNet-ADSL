import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("YemenNetMultiBot")

BASE_URL = "https://adsl.yemen.net.ye"
LOGIN_URL = f"{BASE_URL}/login"
ACCT_URL = f"{BASE_URL}/acct"

DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)
USERS_FILE = DATA_DIR / "users.json"

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHECK_INTERVAL_HOURS = float(os.getenv("CHECK_INTERVAL_HOURS", "4"))
DEFAULT_LOW_GB = float(os.getenv("LOW_BALANCE_GB", "10"))
DEFAULT_LOW_PCT = float(os.getenv("LOW_BALANCE_PERCENT", "15"))
DEFAULT_EXPIRY_DAYS = int(os.getenv("EXPIRY_WARN_DAYS", "3"))
DAILY_REPORT_TIME = os.getenv("DAILY_REPORT_TIME", "09:00").strip()
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Aden"))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# كلمة المرور تُحتفظ في الذاكرة المؤقتة (RAM) أثناء خطوة الدخول فقط ولا تُكتب في أي ملف نهائياً
TRANSIENT_CREDS: dict[int, dict] = {}
TRANSIENT_TTL_SECONDS = 600  # 10 دقائق كحد أقصى قبل مسحها تلقائياً من الذاكرة


def set_transient_password(chat_id: int, password: str) -> None:
    TRANSIENT_CREDS[chat_id] = {"password": password, "ts": time.time()}


def get_transient_password(chat_id: int) -> Optional[str]:
    entry = TRANSIENT_CREDS.get(chat_id)
    if not entry:
        return None
    if time.time() - entry["ts"] > TRANSIENT_TTL_SECONDS:
        TRANSIENT_CREDS.pop(chat_id, None)
        return None
    return entry["password"]


def clear_transient_password(chat_id: int) -> None:
    TRANSIENT_CREDS.pop(chat_id, None)


def load_all_users() -> dict:
    if USERS_FILE.exists():
        try:
            return json.loads(USERS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_all_users(users: dict) -> None:
    USERS_FILE.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")


def get_user(chat_id: int) -> dict:
    users = load_all_users()
    key = str(chat_id)
    if key not in users:
        users[key] = {
            "username": "",
            "device_uid": uuid.uuid4().hex,
            "cookies": {},
            "step": None,  # None | "await_user" | "await_pass" | "await_captcha"
            "pending_login": None,
            "last_data": None,
            "last_low_alert_date": "",
            "last_expiry_alert_date": "",
            "last_session_alert_at": 0,
            "daily_report": True,
        }
        save_all_users(users)
    return users[key]


def update_user(chat_id: int, **kwargs) -> dict:
    kwargs.pop("password", None)  # ضمان عدم حفظ كلمة المرور في الملف تحت أي ظرف
    users = load_all_users()
    key = str(chat_id)
    if key not in users:
        get_user(chat_id)
        users = load_all_users()
    users[key].update(kwargs)
    users[key].pop("password", None)
    save_all_users(users)
    return users[key]


def delete_user(chat_id: int) -> None:
    clear_transient_password(chat_id)
    users = load_all_users()
    key = str(chat_id)
    if key in users:
        del users[key]
        save_all_users(users)


def session_for_user(user_data: dict) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    if user_data.get("cookies"):
        s.cookies.update(user_data["cookies"])
    return s


def is_login_html(html: str) -> bool:
    return bool(
        re.search(
            r"CapatchInput|Verification Code|Login to your account|تسجيل الدخول|رمز التحقق",
            html or "",
            re.IGNORECASE,
        )
    )


def normalize_unit_to_gb(raw_text: str) -> Optional[float]:
    if not raw_text:
        return None
    cleaned = raw_text.replace(",", "")
    m = re.search(r"[\d.]+", cleaned)
    if not m:
        return None
    val = float(m.group(0))
    if re.search(r"Kilobyte|KB|كيلو", raw_text, re.IGNORECASE):
        return round(val / (1024 * 1024), 2)
    if re.search(r"Megabyte|MB|ميجا", raw_text, re.IGNORECASE):
        return round(val / 1024, 2)
    if re.search(r"Terabyte|TB|تيرا", raw_text, re.IGNORECASE):
        return round(val * 1024, 2)
    return round(val, 2)


def extract_package_gb(raw_plan: str) -> Optional[int]:
    if not raw_plan:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*[\)\]]*\s*(?:جيجـ*ا|GB|Gigabyte)", raw_plan, re.IGNORECASE)
    if m:
        return round(float(m.group(1)))
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", raw_plan)]
    return round(max(nums)) if nums else None


def parse_expiry_date(raw_exp: str) -> tuple[str, Optional[int]]:
    if not raw_exp:
        return "--", None
    m = re.search(r"(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})", raw_exp)
    if not m:
        m_iso = re.search(r"(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})", raw_exp)
        if not m_iso:
            return raw_exp.strip(), None
        year, month, day = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
    else:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        exp_dt = datetime(year, month, day, tzinfo=TZ).date()
        today = datetime.now(TZ).date()
        days_left = (exp_dt - today).days
        return f"{day:02d}/{month:02d}/{year}", days_left
    except ValueError:
        return raw_exp.strip(), None


def parse_account_html(html: str) -> Optional[dict]:
    if not html or is_login_html(html):
        return None

    soup = BeautifulSoup(html, "html.parser")
    pairs = []
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c]
        if len(cells) >= 2:
            pairs.append((cells[0], cells[1]))

    def find_value(pattern: str) -> str:
        rx = re.compile(pattern, re.IGNORECASE)
        for label, val in pairs:
            if rx.search(label):
                return val
        return ""

    raw_rem = find_value(r"Current Credit|الرصيد الحالي|الرصيد المتاح|الرصيد المتبقي|رصيد الباقة|Remaining|Available")
    raw_plan = find_value(r"Subscription Package|نوع الباقة|اسم الباقة|الباقة|Package|Plan")
    raw_exp = find_value(r"Expiry Date|تاريخ الانتهاء|تاريخ الإنتهاء|صالح لغاية|نهاية الاشتراك|Valid Until")
    raw_status = find_value(r"Subscription Status|حالة الاشتراك|الحالة|Status")

    remaining_gb = normalize_unit_to_gb(raw_rem)
    if remaining_gb is None:
        return None

    total_gb = extract_package_gb(raw_plan)
    percent = (
        max(0, min(100, round((remaining_gb / total_gb) * 100)))
        if total_gb and total_gb > 0
        else None
    )
    expiry_date, days_left = parse_expiry_date(raw_exp)

    return {
        "remaining_gb": remaining_gb,
        "total_gb": total_gb,
        "plan_name": raw_plan or "--",
        "percent": percent,
        "expiry": expiry_date,
        "days_left": days_left,
        "status": raw_status or "--",
        "updated_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
    }


def parse_login_form(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    token_el = soup.find("input", {"name": "__RequestVerificationToken"})
    token = token_el["value"] if token_el and token_el.has_attr("value") else ""
    capti_el = soup.find("img", {"id": "capti"})
    captcha_src = capti_el["src"] if capti_el and capti_el.has_attr("src") else "/captcha"
    return {"token": token, "captcha_url": urljoin(LOGIN_URL, captcha_src)}


def fetch_account_for_user(chat_id: int) -> tuple[Optional[dict], str]:
    user_data = get_user(chat_id)
    if not user_data.get("cookies"):
        return None, "no_session"

    session = session_for_user(user_data)
    try:
        resp = session.get(ACCT_URL, timeout=20, allow_redirects=True)
        resp.raise_for_status()
        if is_login_html(resp.text) or "/login" in resp.url.lower():
            return None, "session_expired"
        data = parse_account_html(resp.text)
        if data:
            update_user(
                chat_id,
                cookies=requests.utils.dict_from_cookiejar(session.cookies),
                last_data=data,
            )
            return data, "ok"
        return None, "parse_error"
    except requests.RequestException as e:
        return None, f"network_error: {e}"


def start_captcha_for_user(chat_id: int) -> tuple[Optional[bytes], Optional[str]]:
    user_data = get_user(chat_id)
    session = session_for_user(user_data)
    try:
        resp = session.get(LOGIN_URL, timeout=20)
        resp.raise_for_status()
        form_info = parse_login_form(resp.text)
        cap_resp = session.get(form_info["captcha_url"], timeout=20)
        cap_resp.raise_for_status()

        update_user(
            chat_id,
            cookies=requests.utils.dict_from_cookiejar(session.cookies),
            step="await_captcha",
            pending_login={"token": form_info["token"], "login_url": resp.url or LOGIN_URL},
        )
        return cap_resp.content, None
    except requests.RequestException as e:
        return None, str(e)


def submit_captcha_for_user(chat_id: int, captcha_code: str) -> tuple[Optional[dict], str]:
    user_data = get_user(chat_id)
    pending = user_data.get("pending_login") or {}
    password = get_transient_password(chat_id)
    if not pending.get("token") or not user_data.get("username") or not password:
        clear_transient_password(chat_id)
        return None, "credentials_expired"

    session = session_for_user(user_data)
    payload = {
        "UId": user_data.get("device_uid") or uuid.uuid4().hex,
        "Username": user_data["username"],
        "Password": password,
        "CapatchInput": captcha_code.strip(),
        "Remember": "true",
        "__RequestVerificationToken": pending["token"],
    }
    try:
        post_resp = session.post(
            pending.get("login_url", LOGIN_URL),
            data=payload,
            timeout=20,
            allow_redirects=True,
        )
        post_resp.raise_for_status()

        acct_resp = session.get(ACCT_URL, timeout=20, allow_redirects=True)
        acct_resp.raise_for_status()
        if is_login_html(acct_resp.text) or "/login" in acct_resp.url.lower():
            return None, "invalid_credentials_or_captcha"

        data = parse_account_html(acct_resp.text)
        if data:
            # حذف كلمة المرور من الذاكرة المؤقتة فور نجاح الدخول والإبقاء على كوكيز الجلسة فقط
            clear_transient_password(chat_id)
            update_user(
                chat_id,
                cookies=requests.utils.dict_from_cookiejar(session.cookies),
                step=None,
                pending_login=None,
                last_data=data,
            )
            return data, "ok"
        return None, "parse_error"
    except requests.RequestException as e:
        return None, f"network_error: {e}"


def format_balance_message(data: dict, header: str = "📊 *رصيد يمن نت ADSL*") -> str:
    pct = f" ({data['percent']}%)" if data.get("percent") is not None else ""
    pkg = f"{data['total_gb']} GB" if data.get("total_gb") else data.get("plan_name", "--")
    days_txt = f" (متبقي {data['days_left']} يوم)" if data.get("days_left") is not None else ""
    return (
        f"{header}\n\n"
        f"• *الرصيد المتبقي:* `{data['remaining_gb']} GB`{pct}\n"
        f"• *الباقة:* {pkg}\n"
        f"• *حالة الحساب:* {data.get('status', '--')}\n"
        f"• *تاريخ الانتهاء:* {data.get('expiry', '--')}{days_txt}\n"
        f"• *آخر تحديث:* {data.get('updated_at', '--')}"
    )


def main_keyboard(has_session: bool) -> InlineKeyboardMarkup:
    if not has_session:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("➕ تسجيل الدخول / ربط الحساب", callback_data="setup_account")]]
        )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 فحص الرصيد الآن", callback_data="check_balance"),
                InlineKeyboardButton("🔐 تجديد الجلسة", callback_data="renew_session"),
            ],
            [
                InlineKeyboardButton("🔄 تغيير الحساب", callback_data="setup_account"),
                InlineKeyboardButton("🗑 حذف بياناتي", callback_data="delete_account"),
            ],
        ]
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    user_data = get_user(chat_id)
    has_sess = bool(user_data.get("cookies"))
    text = (
        "مرحباً بك في *بوت متابعة رصيد يمن نت*.\n\n"
        "• لا يتم حفظ كلمة المرور في أي ملف؛ تُستخدم لحظة الدخول فقط ثم تُحذف تلقائياً وتبقى الجلسة (Cookies).\n"
        "• يمكنك حذف جلستك وبياناتك في أي وقت عبر زر **حذف بياناتي** أو الأمر /logout."
    )
    await update.message.reply_text(
        text,
        parse_mode="Markdown",
        reply_markup=main_keyboard(has_sess),
    )


async def begin_account_setup(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    clear_transient_password(chat_id)
    update_user(chat_id, step="await_user", pending_login=None, cookies={})
    await context.bot.send_message(
        chat_id=chat_id,
        text="👤 أرسل *اسم المستخدم* الخاص بحساب يمن نت (Username):",
        parse_mode="Markdown",
    )


async def begin_session_renewal(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_data = get_user(chat_id)
    if not user_data.get("username"):
        await begin_account_setup(chat_id, context)
        return
    clear_transient_password(chat_id)
    update_user(chat_id, step="await_pass", pending_login=None)
    await context.bot.send_message(
        chat_id=chat_id,
        text=f"🔑 أرسل *كلمة المرور* لحساب `{user_data['username']}` (تُحذف من المحادثة فوراً وتُمسح من الذاكرة بعد تسجيل الدخول):",
        parse_mode="Markdown",
    )


async def send_captcha_prompt(chat_id: int, context: ContextTypes.DEFAULT_TYPE, reason: str = "") -> None:
    img_bytes, err = start_captcha_for_user(chat_id)
    if err or not img_bytes:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ تعذر جلب صورة رمز التحقق من بوابة يمن نت:\n`{err}`",
            parse_mode="Markdown",
        )
        return
    caption = (f"{reason}\n\n" if reason else "") + "🔐 أرسل أرقام رمز التحقق الظاهر في الصورة:"
    await context.bot.send_photo(chat_id=chat_id, photo=img_bytes, caption=caption)


async def handle_balance_check(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    data, status = fetch_account_for_user(chat_id)
    if status == "ok" and data:
        await context.bot.send_message(
            chat_id=chat_id,
            text=format_balance_message(data),
            parse_mode="Markdown",
            reply_markup=main_keyboard(True),
        )
    elif status in ("no_session", "session_expired"):
        await begin_session_renewal(chat_id, context)
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ تعذر جلب الرصيد حالياً (`{status}`).",
            parse_mode="Markdown",
            reply_markup=main_keyboard(True),
        )


async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_balance_check(update.effective_chat.id, context)


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await begin_session_renewal(update.effective_chat.id, context)


async def cmd_logout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    delete_user(update.effective_chat.id)
    await update.message.reply_text(
        "✅ تم حذف بيانات حسابك وجلسة الدخول بالكامل.",
        reply_markup=main_keyboard(False),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    if query.data == "setup_account":
        await begin_account_setup(chat_id, context)
    elif query.data == "check_balance":
        await handle_balance_check(chat_id, context)
    elif query.data == "renew_session":
        await begin_session_renewal(chat_id, context)
    elif query.data == "delete_account":
        delete_user(chat_id)
        await context.bot.send_message(
            chat_id=chat_id,
            text="✅ تم حذف بياناتك وجلستك بالكامل.",
            reply_markup=main_keyboard(False),
        )


async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    chat_id = update.effective_chat.id
    user_data = get_user(chat_id)
    step = user_data.get("step")
    text = (update.message.text or "").strip()

    if step == "await_user":
        update_user(chat_id, username=text, step="await_pass")
        await update.message.reply_text(
            "🔑 أرسل *كلمة المرور* (تُحذف رسالتك فوراً، وتُستخدم للدخول فقط دون حفظها في أي ملف):",
            parse_mode="Markdown",
        )
        return

    if step == "await_pass":
        set_transient_password(chat_id, text)
        update_user(chat_id, step=None)
        try:
            await update.message.delete()
        except Exception:
            pass
        await send_captcha_prompt(chat_id, context, "✅ تم استلام كلمة المرور مؤقتاً لإتمام الدخول.")
        return

    if step == "await_captcha":
        if not re.fullmatch(r"\d{3,10}", text):
            await update.message.reply_text("أرسل أرقام رمز التحقق فقط (أو أرسل /login لإعادة المحاولة).")
            return
        data, status = submit_captcha_for_user(chat_id, text)
        if status == "ok" and data:
            await update.message.reply_text(
                format_balance_message(data, "✅ *تم الدخول بنجاح وحُذفت كلمة المرور تلقائياً!*"),
                parse_mode="Markdown",
                reply_markup=main_keyboard(True),
            )
        elif status == "invalid_credentials_or_captcha":
            await send_captcha_prompt(
                chat_id,
                context,
                "❌ رمز التحقق أو بيانات الدخول غير صحيحة. تم جلب صورة جديدة (أو اختر تغيير الحساب):",
            )
        elif status == "credentials_expired":
            await begin_session_renewal(chat_id, context)
        else:
            clear_transient_password(chat_id)
            await update.message.reply_text(
                f"⚠️ تعذر تسجيل الدخول (`{status}`).",
                parse_mode="Markdown",
                reply_markup=main_keyboard(bool(user_data.get("cookies"))),
            )


async def scheduled_check_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    users = load_all_users()
    today_str = datetime.now(TZ).strftime("%Y-%m-%d")
    now_ts = datetime.now(TZ).timestamp()

    for key, u in list(users.items()):
        if not u.get("cookies"):
            continue
        chat_id = int(key)
        data, status = fetch_account_for_user(chat_id)

        if status == "ok" and data:
            alerts = []
            low_gb = data["remaining_gb"] <= DEFAULT_LOW_GB
            low_pct = data.get("percent") is not None and data["percent"] <= DEFAULT_LOW_PCT
            if (low_gb or low_pct) and u.get("last_low_alert_date") != today_str:
                alerts.append("⚠️ *تنبيه انخفاض الرصيد!*")
                update_user(chat_id, last_low_alert_date=today_str)

            if data.get("days_left") is not None and data["days_left"] <= DEFAULT_EXPIRY_DAYS:
                if u.get("last_expiry_alert_date") != today_str:
                    alerts.append(f"⏳ *تنبيه:* باقي {data['days_left']} يوم على انتهاء الباقة!")
                    update_user(chat_id, last_expiry_alert_date=today_str)

            if alerts:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=format_balance_message(data, "\n".join(alerts)),
                    parse_mode="Markdown",
                    reply_markup=main_keyboard(True),
                )

        elif status == "session_expired":
            if u.get("step") is None and (now_ts - u.get("last_session_alert_at", 0) > 12 * 3600):
                update_user(chat_id, last_session_alert_at=now_ts, cookies={})
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="🔔 انتهت جلسة يمن نت. اضغط *تجديد الجلسة* لإعادة الدخول ومتابعة التنبيهات.",
                    parse_mode="Markdown",
                    reply_markup=main_keyboard(False),
                )


async def daily_report_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    users = load_all_users()
    for key, u in list(users.items()):
        if not u.get("cookies") or not u.get("daily_report", True):
            continue
        chat_id = int(key)
        data, status = fetch_account_for_user(chat_id)
        if status == "ok" and data:
            await context.bot.send_message(
                chat_id=chat_id,
                text=format_balance_message(data, "☀️ *التقرير اليومي لرصيد يمن نت*"),
                parse_mode="Markdown",
                reply_markup=main_keyboard(True),
            )


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in .env")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("balance", cmd_balance))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("logout", cmd_logout))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))

    if app.job_queue:
        app.job_queue.run_repeating(
            scheduled_check_job,
            interval=max(1800, int(CHECK_INTERVAL_HOURS * 3600)),
            first=30,
        )
        if DAILY_REPORT_TIME and re.fullmatch(r"\d{1,2}:\d{2}", DAILY_REPORT_TIME):
            hh, mm = map(int, DAILY_REPORT_TIME.split(":"))
            app.job_queue.run_daily(
                daily_report_job,
                time=dt_time(hour=hh, minute=mm, tzinfo=TZ),
            )

    logger.info("YemenNet Multi-User Telegram Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
