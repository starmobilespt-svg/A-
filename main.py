import os
import gc
import threading
import time
import requests
import re
import math
from pymongo import MongoClient, ReturnDocument
from flask import Flask
from datetime import datetime, timezone, timedelta
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    CallbackQueryHandler,
    MessageHandler,
    filters
)

# ====================================================
# ⚙️ Configuration
# ====================================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "8939067464:AAFlW3XMzoodS5eMwJs63jXDPRPRgFAzddE")
MONGO_URI = os.environ.get("MONGO_URI", "mongodb+srv://User:310199@cluster0.oys0fgi.mongodb.net/?appName=Cluster0")

client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
db = client["shop_management_db"]

# 🇲🇲 မြန်မာစံတော်ချိန် (UTC +6:30) သတ်မှတ်ခြင်း
MM_TZ = timezone(timedelta(hours=6, minutes=30))

# ====================================================
# 🌐 Flask Health Check & Auto Ping (Bot အိပ်မသွားစေရန်)
# ====================================================
web_app = Flask(__name__)

@web_app.route('/', methods=['GET', 'HEAD'])
@web_app.route('/health', methods=['GET', 'HEAD'])
def home():
    return "Bot is running 24/7 with MongoDB!", 200

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    web_app.run(host='0.0.0.0', port=port, use_reloader=False, threaded=True)

def auto_ping():
    render_url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("APP_URL")
    if not render_url:
        print("⚠️ RENDER_EXTERNAL_URL (သို့) APP_URL မတွေ့ပါ! External pinger (UptimeRobot/cron-job) သုံးပါ။", flush=True)
        return

    ping_target = render_url.rstrip("/") + "/health"
    time.sleep(30)  # Flask server စတက်ပြီး ခဏစောင့်ပြီးမှ ပထမဆုံး ping စမည်

    while True:
        try:
            res = requests.get(ping_target, timeout=15)
            print(f"✅ Auto-ping success ({ping_target}): {res.status_code}", flush=True)
        except Exception as e:
            print(f"⚠️ Auto-ping failed: {e}", flush=True)
        time.sleep(4 * 60)  # ၄ မိနစ်တစ်ခါ Ping မည်

# ====================================================
# 🛡️ Safe Type & Date Helpers (အရင် Data များနှင့် ကိုက်ညီစေရန်)
# ====================================================
def safe_float(val, default=0.0):
    try:
        if val is None or (isinstance(val, float) and math.isnan(val)):
            return default
        return float(val)
    except (ValueError, TypeError):
        return default

def safe_int(val, default=0):
    try:
        if val is None or (isinstance(val, float) and math.isnan(val)):
            return default
        return int(float(val))
    except (ValueError, TypeError):
        return default

def safe_str(val, default=""):
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return default
    s = str(val).strip()
    return default if s.lower() == "nan" else s

def clean_phone(val):
    s = safe_str(val, "")
    if s.endswith(".0"):
        s = s[:-2]
    return s

def parse_date_safe(date_str):
    s = safe_str(date_str)
    if len(s) >= 10:
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return None

# ====================================================
# 📦 MongoDB Indexes, ID Sync & Legacy Migration
# ====================================================
COLLECTION_SEQUENCE_MAP = {
    "sales_id": "sales",
    "expenses_id": "expenses",
    "capital_id": "capital",
    "purchases_id": "purchases",
    "payments_id": "payments",
}

def get_next_sequence(sequence_name):
    """အမြဲတမ်း အမြင့်ဆုံး ID + 1 (ID အသစ်) ကိုသာ ထုတ်ပေးမည် (နေရာလွတ်ထဲ ပြန်မဝင်ပါ)"""
    counter_col = db["counters"]
    coll_name = COLLECTION_SEQUENCE_MAP.get(sequence_name)

    if coll_name:
        max_doc = db[coll_name].find_one(
            {"id": {"$type": "number"}},
            sort=[("id", -1)],
            projection={"id": 1}
        )
        max_id = safe_int(max_doc.get("id"), 0) if max_doc else 0
        counter_col.update_one(
            {"_id": sequence_name},
            {"$max": {"seq": max_id}},
            upsert=True
        )

    counter = counter_col.find_one_and_update(
        {"_id": sequence_name},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER
    )
    return int(counter["seq"])

def sync_and_clean_db():
    """အရင် Data ဟောင်းများ၊ ID Counter များနှင့် Payments မှတ်တမ်းကို အလိုအလျောက် ညှိပေးခြင်း"""
    # 1. ငွေကျေပြီးသား PENDING စာရင်းဟောင်းများကို PAID အဖြစ် အလိုအလျောက် ပြောင်းပေးခြင်း
    for sale in db.sales.find({"status": {"$in": ["PENDING", "pending", "Pending"]}}):
        total_p = safe_float(sale.get("total_price"))
        paid_a = safe_float(sale.get("paid_amount"))
        if paid_a >= total_p:
            db.sales.update_one(
                {"_id": sale["_id"]},
                {"$set": {"status": "PAID", "remaining_months": 0}}
            )
        elif sale.get("status") != "PENDING":
            db.sales.update_one(
                {"_id": sale["_id"]},
                {"$set": {"status": "PENDING"}}
            )

    # 2. Collection တစ်ခုချင်းစီ၏ အမြင့်ဆုံး ID ကို Counters နှင့် ညှိပေးခြင်း
    counter_col = db["counters"]
    for seq_name, coll_name in COLLECTION_SEQUENCE_MAP.items():
        max_id = 0
        for doc in db[coll_name].find({}, {"id": 1}):
            doc_id = safe_int(doc.get("id"), 0)
            if doc_id > max_id:
                max_id = doc_id
            if doc.get("id") is not None and not isinstance(doc.get("id"), int):
                db[coll_name].update_one({"_id": doc["_id"]}, {"$set": {"id": doc_id}})

        counter_col.update_one(
            {"_id": seq_name},
            {"$max": {"seq": max_id}},
            upsert=True
        )

    # 3. Payments collection မရှိခင်က အရင်အရောင်း Data ဟောင်းများကို Payments ထဲ အလိုအလျောက် Backfill လုပ်ခြင်း
    existing_sale_keys = set()
    for p in db.payments.find({}, {"user_id": 1, "sale_id": 1}):
        existing_sale_keys.add((p.get("user_id"), safe_int(p.get("sale_id"))))

    for sale in db.sales.find({"paid_amount": {"$gt": 0}}):
        s_uid = sale.get("user_id")
        s_id = safe_int(sale.get("id"))
        if (s_uid, s_id) in existing_sale_keys:
            continue

        paid_amt = safe_float(sale.get("paid_amount"))
        if paid_amt <= 0:
            continue

        s_type = safe_str(sale.get("sale_type"), "CASH").upper()
        p_type = "CASH" if s_type == "CASH" else "LEGACY_PAID"
        pay_date = safe_str(sale.get("date")) or datetime.now(MM_TZ).strftime("%Y-%m-%d")

        pay_id = get_next_sequence("payments_id")
        db.payments.insert_one({
            "id": pay_id,
            "user_id": s_uid,
            "sale_id": s_id,
            "customer_name": safe_str(sale.get("customer_name")),
            "amount": paid_amt,
            "payment_type": p_type,
            "date": pay_date
        })
        existing_sale_keys.add((s_uid, s_id))

def init_db():
    db.inventory.create_index([("user_id", 1), ("item_name", 1)], unique=True)
    db.sales.create_index([("user_id", 1), ("id", 1)])
    db.expenses.create_index([("user_id", 1), ("id", 1)])
    db.capital.create_index([("user_id", 1), ("id", 1)])
    db.purchases.create_index([("user_id", 1), ("id", 1)])
    db.payments.create_index([("user_id", 1), ("id", 1)])
    db.payments.create_index([("user_id", 1), ("sale_id", 1)])
    db.payments.create_index([("user_id", 1), ("date", 1)])
    sync_and_clean_db()

def record_payment(user_id, sale_id, customer_name, amount, payment_type, date_str=None):
    if amount == 0:
        return None
    pay_date = date_str or datetime.now(MM_TZ).strftime("%Y-%m-%d")
    pay_id = get_next_sequence("payments_id")
    db.payments.insert_one({
        "id": pay_id,
        "user_id": user_id,
        "sale_id": sale_id,
        "customer_name": customer_name,
        "amount": float(amount),
        "payment_type": payment_type,
        "date": pay_date
    })
    return pay_id

# ====================================================
# 🧰 Multi-Item & Gift Parser Helpers
# ====================================================
def parse_multi_items(raw_str, default_qty=1):
    items = []
    raw_str = safe_str(raw_str).replace('၊', ',').replace('：', ':')
    parts = [p.strip() for p in raw_str.split(",") if p.strip()]
    for part in parts:
        subparts = [s.strip() for s in re.split(r':|\*|\s+[xX]\s+', part) if s.strip()]
        try:
            if len(subparts) >= 3:
                name = " ".join(subparts[:-2]).strip()
                qty = int(subparts[-2])
                price = float(subparts[-1])
            elif len(subparts) == 2:
                name = subparts[0]
                val = float(subparts[1])
                if val.is_integer() and val < 500:
                    qty = int(val)
                    price = 0.0
                else:
                    qty = default_qty
                    price = val
            elif len(subparts) == 1:
                name = subparts[0]
                qty = default_qty
                price = 0.0
            else:
                continue
            items.append({'name': name, 'qty': qty, 'price': price})
        except ValueError:
            items.append({'name': part, 'qty': default_qty, 'price': 0.0})
    return items

def parse_gift_args(gift_args):
    """| ခွဲပြီး ထည့်ထားသော လက်ဆောင်အားလုံးကို တစ်ခုချင်းစီ (default 1 ခု) ခွဲထုတ်ပေးခြင်း"""
    raw_gift = ", ".join(g.strip() for g in gift_args if g.strip() and g.strip() != "-")
    if not raw_gift:
        return []
    parsed = parse_multi_items(raw_gift, default_qty=1)
    merged = {}
    for g in parsed:
        name = g["name"]
        merged[name] = merged.get(name, 0) + g["qty"]
    return [{"name": k, "qty": v, "price": 0.0} for k, v in merged.items()]

def parse_saved_items(item_str):
    """'iPhone 13 (2ခု), Cover (1ခု)' သို့မဟုတ် အရင် Format 'iPhone 13' ကို မှန်ကန်စွာ ခွဲထုတ်ပေးရန်"""
    item_str = safe_str(item_str)
    if not item_str:
        return []
    result = []
    parts = [p.strip() for p in item_str.split(",") if p.strip()]
    for part in parts:
        match = re.search(r'^(.*?)\s*\((?:(\d+)\s*ခု|\s*(\d+))\)$', part)
        if match:
            name = match.group(1).strip()
            qty = int(match.group(2) or match.group(3))
        else:
            name = part.strip()
            qty = 1
        result.append({'name': name, 'qty': qty})
    return result

def restore_sale_stock(user_id, item_str, multiplier=1):
    """multiplier=1 ဆို Stock ပြန်ပေါင်း၊ -1 ဆို Stock ပြန်နှုတ်"""
    for it in parse_saved_items(item_str):
        db.inventory.update_one(
            {"user_id": user_id, "item_name": it['name']},
            {"$inc": {"quantity": it['qty'] * multiplier}}
        )

def is_paid_debt(sale_doc):
    """ငွေကျေပြီးသား ကြွေးစာရင်း ဟုတ်/မဟုတ် စစ်ဆေးခြင်း"""
    sale_type = safe_str(sale_doc.get("sale_type")).upper()
    status = safe_str(sale_doc.get("status")).upper()
    rem = safe_float(sale_doc.get("total_price")) - safe_float(sale_doc.get("paid_amount"))
    return sale_type == "INSTALLMENT" and (status == "PAID" or (status != "BAD_DEBT" and rem <= 0))

def get_sale_cogs(sale_doc, inv_map):
    """ရောင်းချိန်က သိမ်းထားသော cost_total ကို ဦးစားပေးသုံးပြီး အရင် Data ဟောင်းဖြစ်ပါက Inventory မှ တွက်ပေးခြင်း"""
    stored_cost = sale_doc.get("cost_total")
    if stored_cost is not None and not (isinstance(stored_cost, float) and math.isnan(stored_cost)):
        return safe_float(stored_cost, 0.0)
    cogs = 0.0
    for it in parse_saved_items(sale_doc.get("item_name")):
        cogs += it['qty'] * inv_map.get(it['name'], 0.0)
    return cogs

def format_payment_type(p_type):
    labels = {
        "CASH": "လက်ငင်း",
        "DOWN_PAYMENT": "စပေါ်ငွေ",
        "INSTALLMENT": "အရစ်ကျဆပ်ငွေ",
        "UNDO_PAY": "ပြန်နှုတ်ငွေ",
        "LEGACY_PAID": "အရင်သွင်းပြီးငွေ",
    }
    return labels.get(safe_str(p_type).upper(), safe_str(p_type, "ငွေသွင်း"))

# ====================================================
# 🎛️ Keyboard Menu
# ====================================================
def get_main_keyboard():
    keyboard = [
        [KeyboardButton("📦 ဝယ်ယူမည်"), KeyboardButton("💸 အသုံးစရိတ်")],
        [KeyboardButton("💵 လက်ငင်းရောင်း"), KeyboardButton("⏳ ကြွေးရောင်း")],
        [KeyboardButton("📊 လက်ကျန် Stock"), KeyboardButton("⏳ ကြွေးကျန်သူများ")],
        [KeyboardButton("⏰ ရက်ကျော်စာရင်း"), KeyboardButton("✅ ဒီလဆပ်ပြီးစာရင်း")],
        [KeyboardButton("📅 နေ့ချုပ်စာရင်း"), KeyboardButton("📈 လချုပ်/နှစ်ချုပ်")],
        [KeyboardButton("🔍 ဝယ်သူရှာရန်"), KeyboardButton("💰 ငွေဆပ်မည်")],
        [KeyboardButton("❌ အကြွေးဆုံး"), KeyboardButton("🗑️/✏️ ဖျက်/ပြင်")],
        [KeyboardButton("📁 Excel Backup"), KeyboardButton("📥 Excel Restore")],
        [KeyboardButton("💵 ငွေလက်ကျန်"), KeyboardButton("⏳ ကြွေးလက်ကျန်")],
        [KeyboardButton("📦 Stock အဟောင်း"), KeyboardButton("📜 Command ကြည့်ရန်")]
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

# ====================================================
# 🚀 Commands & Handlers
# ====================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("မင်္ဂလာပါ! သင်၏ ကိုယ်ပိုင် စာရင်းကိုင် Bot (MongoDB) မှ ကြိုဆိုပါသည်။", reply_markup=get_main_keyboard())

async def show_commands(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "🛍️ **အသုံးပြုနိုင်သော Command များ:**\n\n"
        "📦 **၁။ ပစ္စည်း ဝယ်ယူခြင်း:**\n"
        "`/buy iPhone 13 : 2 : 1200000 , Cover : 10 : 5000 | 5000 | Screen Guard : 5`\n\n"
        "💵 **၂။ လက်ငင်း ရောင်းချခြင်း:**\n"
        "`/sell_cash AungAung | iPhone 13 : 2 : 1500000 | 091234567 | မှန်မကွဲ | Cover`\n\n"
        "⏳ **၃။ ကြွေးရောင်းချခြင်း:**\n"
        "`/sell_installment MgMg | Phone : 1 : 1500000 | 300000 | 5 | 100000 | 091234567 | မှန်မကွဲ | Cover`\n\n"
        "💰 **၄။ ငွေဆပ်ခြင်း / ပြန်နှုတ်ခြင်း / မှတ်တမ်းကြည့်ခြင်း:**\n"
        "`/pay 10 | 100000`\n`/undo_pay 10 | 50000`\n`/history 10` (သို့) `/history Mg Mg`\n"
        "`/paid_list` (ဒီလဆပ်ပြီးစာရင်း) / `/paid_list 2026-11`\n\n"
        "⏰ **၅။ ရက်ကျော် / ငွေတောင်းရန် စာရင်း:**\n"
        "`/overdue` (၃၀ ရက်ကျော်)\n`/overdue 15` (၁၅ ရက်ကျော်)\n`/overdue month` (ဒီလ မဆပ်ရသေးသူ)\n\n"
        "❌ **၆။ အကြွေးဆုံး သတ်မှတ်ခြင်း:**\n`/bad_debt 10`\n`/undo_bad_debt 10`\n\n"
        "💸 **၇။ အသုံးစရိတ်စာရင်း:**\n`/expense မီးလင်းခ | ဇူလိုင်အတွက် | 15000`\n\n"
        "🔍 **၈။ ဝယ်သူအမည်ဖြင့် ရှာရန်:**\n"
        "`/search Mg Mg` (ငွေကျေပြီးသား ကြွေးများ မပြပါ)\n"
        "`/search_all Mg Mg` (စာရင်းအားလုံး ကြည့်ရန်)\n\n"
        "📊 **၉။ စာရင်းများ စစ်ဆေးခြင်း:**\n"
        "`/daily` (သို့) `/daily 2026-12-01`\n`/stock`, `/list`, `/report`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")

def get_available_stock_info(user_id):
    rows = list(db.inventory.find({"user_id": user_id, "quantity": {"$gt": 0}}))
    if not rows:
        return "⚠️ **လက်ရှိ ရောင်းရန် Stock ပစ္စည်း လုံးဝ မရှိသေးပါ!**"
    msg = "📦 **လက်ရှိ ရောင်းရန် ရှိသော Stock ပစ္စည်းများ:**\n"
    for r in rows:
        msg += f"• `{r['item_name']}` - ကျန် `{safe_int(r.get('quantity'))}` ခု\n"
    return msg

async def add_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        amount = float(context.args[0].strip())
        if amount < 0:
            return await update.message.reply_text("❌ ဂဏန်းများသည် အပေါင်းလက္ခဏာ (Positive) သာ ဖြစ်ရပါမည်။")

        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")
        cap_id = get_next_sequence("capital_id")
        db.capital.insert_one({"id": cap_id, "user_id": user_id, "amount": amount, "date": today})

        await update.message.reply_text(
            f"💵 **ငွေလက်ကျန် ထည့်သွင်းပြီးပါပြီ!**\n🆔 ID: `{cap_id}`\n💰 ပမာဏ: `{amount:,.0f}` MMK",
            parse_mode="Markdown"
        )
    except Exception:
        await update.message.reply_text("❌ `/add_balance <ပမာဏ>` ဟုသာ ရိုက်ပါ။")

# ====================================================
# 📦 ပစ္စည်းဝယ်ယူခြင်း
# ====================================================
async def buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        args = " ".join(context.args).split("|")
        if len(args) < 1 or not args[0].strip():
            return await update.message.reply_text("❌ ဝယ်ယူမှု အချက်အလက် ထည့်သွင်းပါ။")

        raw_items_str = args[0].strip()
        items_list = []

        if len(args) >= 3 and args[1].strip().isdigit() and not (":" in raw_items_str or "," in raw_items_str):
            item_name = args[0].strip()
            qty = int(args[1].strip())
            cost_price = float(args[2].strip())
            items_list.append({'name': item_name, 'qty': qty, 'price': cost_price})

            deli_fee_str = args[3].strip() if len(args) > 3 else ""
            deli_fee = float(deli_fee_str) if deli_fee_str and deli_fee_str != '-' else 0.0
            gift_list = parse_gift_args(args[4:])
        else:
            items_list = parse_multi_items(raw_items_str)
            deli_fee_str = args[1].strip() if len(args) > 1 else ""
            deli_fee = float(deli_fee_str) if deli_fee_str and deli_fee_str != '-' else 0.0
            gift_list = parse_gift_args(args[2:])

        if not items_list:
            return await update.message.reply_text("❌ ဝယ်ယူသည့် ပစ္စည်းအချက်အလက် မှားယွင်းနေပါသည်။")

        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")

        final_gift_summary = ""
        total_gift_qty = 0
        if gift_list:
            db_gift_names = []
            for g in gift_list:
                g_name, g_qty = g['name'], g['qty']
                total_gift_qty += g_qty
                db.inventory.update_one(
                    {"user_id": user_id, "item_name": g_name},
                    {"$inc": {"quantity": g_qty}, "$setOnInsert": {"cost_price": 0.0}},
                    upsert=True
                )
                db_gift_names.append(f"{g_name} ({g_qty}ခု)")
            final_gift_summary = ", ".join(db_gift_names)

        items_summary_txt = ""
        items_total_cost = 0.0

        for idx, item in enumerate(items_list):
            i_name, i_qty, i_price = item['name'], item['qty'], item['price']
            subtotal = i_qty * i_price
            items_total_cost += subtotal
            items_summary_txt += f"• `{i_name}` - {i_qty} ခု x {i_price:,.0f} = `{subtotal:,.0f}` MMK\n"

            db.inventory.update_one(
                {"user_id": user_id, "item_name": i_name},
                {"$inc": {"quantity": i_qty}, "$set": {"cost_price": i_price}},
                upsert=True
            )

            is_last = (idx == len(items_list) - 1)
            pur_id = get_next_sequence("purchases_id")
            db.purchases.insert_one({
                "id": pur_id,
                "user_id": user_id,
                "item_name": i_name,
                "quantity": i_qty,
                "total_cost": subtotal,
                "date": today,
                "gift_item": final_gift_summary if is_last else "",
                "gift_quantity": total_gift_qty if is_last else 0
            })

        if deli_fee > 0:
            exp_id = get_next_sequence("expenses_id")
            db.expenses.insert_one({
                "id": exp_id,
                "user_id": user_id,
                "category": "ပို့ဆောင်ခ (Deli)",
                "title": "ဝယ်ယူမှု Delivery ခ",
                "amount": deli_fee,
                "date": today
            })

        grand_total = items_total_cost + deli_fee
        deli_msg = f"\n🚚 Delivery ခ: `{deli_fee:,.0f}` MMK" if deli_fee > 0 else ""
        gift_msg = f"\n🎁 လက်ဆောင်ပစ္စည်းများ: `{final_gift_summary}`" if final_gift_summary else ""

        reply_msg = (
            f"✅ **ပစ္စည်းဝယ်ယူမှု မှတ်တမ်းတင်ပြီးပါပြီ!**\n\n"
            f"📦 **ဝယ်ယူသည့် ပစ္စည်းများ:**\n{items_summary_txt}"
            f"───────────────────\n"
            f"💵 ပစ္စည်းစုစုပေါင်း တန်ဖိုး: `{items_total_cost:,.0f}` MMK"
            f"{deli_msg}{gift_msg}\n"
            f"───────────────────\n"
            f"💰 **စုစုပေါင်း ကျသင့်ငွေ (Grand Total):** `{grand_total:,.0f}` MMK"
        )
        await update.message.reply_text(reply_msg, parse_mode="Markdown")

    except Exception as e:
        await update.message.reply_text(
            f"❌ **ဝယ်ယူမှု ပုံစံ မှားယွင်းနေပါသည်။**\n`Error: {str(e)}`\n\n"
            "👉 **ပုံစံ:** `/buy ပစ္စည်း : အရေအတွက် : ဝယ်ဈေး | Deliခ | လက်ဆောင်၁ | လက်ဆောင်၂`",
            parse_mode="Markdown"
        )

async def add_expense(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        args = " ".join(context.args).split("|")
        if len(args) == 3:
            category, title, amount = args[0].strip(), args[1].strip(), float(args[2].strip())
        elif len(args) == 2:
            category, title, amount = "အထွေထွေ", args[0].strip(), float(args[1].strip())
        else:
            raise ValueError

        if amount < 0:
            return await update.message.reply_text("❌ အသုံးစရိတ်ပမာဏသည် အပေါင်းလက္ခဏာသာ ဖြစ်ရပါမည်။")

        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")
        exp_id = get_next_sequence("expenses_id")
        db.expenses.insert_one({"id": exp_id, "user_id": user_id, "category": category, "title": title, "amount": amount, "date": today})

        await update.message.reply_text(
            f"💸 **ဆိုင်အသုံးစရိတ် စာရင်းသွင်းပြီးပါပြီ!**\n🆔 ID: `{exp_id}`\n📂 အမျိုးအစား: `{category}`\n📝 အကြောင်းအရာ: `{title}`\n💰 ကျသင့်ငွေ: `{amount:,.0f}` MMK",
            parse_mode="Markdown"
        )
    except Exception:
        await update.message.reply_text("❌ မှားယွင်းနေပါသည်။\nပုံစံ - `/expense <အမျိုးအစား> | <အကြောင်းအရာ> | <ပမာဏ>`")

async def add_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        args = " ".join(context.args).split("|")
        item_name, qty, cost_price = args[0].strip(), int(args[1].strip()), float(args[2].strip())
        if qty <= 0 or cost_price < 0:
            return await update.message.reply_text("❌ အရေအတွက်နှင့် ဈေးနှုန်းသည် မှန်ကန်ရပါမည်။")

        db.inventory.update_one(
            {"user_id": user_id, "item_name": item_name},
            {"$inc": {"quantity": qty}, "$set": {"cost_price": cost_price}},
            upsert=True
        )
        await update.message.reply_text(
            f"📦 **Stock လက်ကျန် ထည့်သွင်းပြီးပါပြီ!**\n📦 ပစ္စည်း: `{item_name}`\n🔢 အရေအတွက်: `{qty}` ခု",
            parse_mode="Markdown"
        )
    except Exception:
        await update.message.reply_text("❌ `/add_stock <ပစ္စည်းအမည်> | <အရေအတွက်> | <ဝယ်ဈေး>` ဟုသာ ရိုက်ပါ။")

async def add_credit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        args = " ".join(context.args).split("|")
        customer, item_name, total_price, monthly_pay = args[0].strip(), args[1].strip(), float(args[2].strip()), float(args[3].strip())
        phone = args[4].strip() if len(args) > 4 else ""
        if phone == '-':
            phone = ""

        if total_price <= 0 or monthly_pay < 0:
            return await update.message.reply_text("❌ ငွေပမာဏသည် မှန်ကန်သော အပေါင်းလက္ခဏာ ဖြစ်ရပါမည်။")

        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")
        sale_id = get_next_sequence("sales_id")
        rem_months = math.ceil(total_price / monthly_pay) if monthly_pay > 0 else 0

        db.sales.insert_one({
            "id": sale_id,
            "user_id": user_id,
            "customer_name": customer,
            "item_name": item_name,
            "sale_type": "INSTALLMENT",
            "total_price": total_price,
            "paid_amount": 0.0,
            "cost_total": None,
            "monthly_payment": monthly_pay,
            "remaining_months": rem_months,
            "status": "PENDING",
            "date": today,
            "gift_item": "",
            "last_payment_date": "",
            "phone_number": phone
        })

        ph_text = f"\n📱 ဖုန်း: `{phone}`" if phone else ""
        await update.message.reply_text(
            f"⏳ **ကြွေးလက်ကျန် စာရင်းသွင်းပြီးပါပြီ!**\n🆔 ID: `{sale_id}`\n👤 ဝယ်သူ: `{customer}`{ph_text}\n📉 အကြွေးကျန်: `{total_price:,.0f}` MMK",
            parse_mode="Markdown"
        )
    except Exception:
        await update.message.reply_text("❌ `/add_credit <ဝယ်သူ> | <ပစ္စည်း> | <အကြွေးစုစုပေါင်း> | <တစ်လပေးရမည့်ငွေ> | <ဖုန်း>` ဟုသာ ရိုက်ပါ။")

# ====================================================
# 💵 လက်ငင်း ရောင်းချခြင်း (Cost Snapshot + Payments တွဲသိမ်းခြင်း)
# ====================================================
async def sell_cash(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        args = " ".join(context.args).split("|")
        if len(args) < 2:
            return await update.message.reply_text("❌ ရောင်းချမှု ပုံစံ မှားယွင်းနေပါသည်။ (ဝယ်သူ နှင့် ပစ္စည်း လိုအပ်ပါသည်)")

        customer = args[0].strip()
        raw_items_str = args[1].strip()

        if len(args) >= 3 and not (":" in raw_items_str or "," in raw_items_str):
            item_name = args[1].strip()
            price = float(args[2].strip())
            items_list = [{'name': item_name, 'qty': 1, 'price': price}]
            phone = args[3].strip() if len(args) > 3 else ""
            gift_list = parse_gift_args(args[4:])
        else:
            items_list = parse_multi_items(raw_items_str)
            phone = args[2].strip() if len(args) > 2 else ""
            gift_list = parse_gift_args(args[3:])

        if phone == '-':
            phone = ""

        if not items_list:
            return await update.message.reply_text("❌ ရောင်းချသည့် ပစ္စည်းအချက်အလက် မှားယွင်းနေပါသည်။")

        item_costs = {}
        for item in items_list:
            i_name, i_qty = item['name'], item['qty']
            inv = db.inventory.find_one({"user_id": user_id, "item_name": i_name})
            avail = safe_int(inv.get('quantity')) if inv else 0
            if not inv or avail < i_qty:
                return await update.message.reply_text(
                    f"❌ **Stock မလုံလောက်ပါ!**\n`{i_name}` ပစ္စည်းမှာ လက်ရှိ `{avail}` ခုသာ ရှိပါသည်။",
                    parse_mode="Markdown"
                )
            item_costs[i_name] = safe_float(inv.get('cost_price'), 0.0)

        gift_costs = {}
        for g in gift_list:
            g_name, g_qty = g['name'], g['qty']
            g_inv = db.inventory.find_one({"user_id": user_id, "item_name": g_name})
            g_avail = safe_int(g_inv.get('quantity')) if g_inv else 0
            if not g_inv or g_avail < g_qty:
                return await update.message.reply_text(
                    f"❌ **လက်ဆောင် Stock မလုံလောက်ပါ!**\nလက်ဆောင်ပစ္စည်း `{g_name}` တွင် လက်ရှိ `{g_avail}` ခုသာ ရှိပါသည်။",
                    parse_mode="Markdown"
                )
            gift_costs[g_name] = safe_float(g_inv.get('cost_price'), 0.0)

        grand_total = 0.0
        cost_total = 0.0
        items_summary_txt = ""
        db_items_names = []

        for item in items_list:
            i_name, i_qty, i_price = item['name'], item['qty'], item['price']
            subtotal = i_qty * i_price
            grand_total += subtotal
            cost_total += i_qty * item_costs.get(i_name, 0.0)
            items_summary_txt += f"• `{i_name}` - {i_qty} ခု x {i_price:,.0f} = `{subtotal:,.0f}` MMK\n"
            db_items_names.append(f"{i_name} ({i_qty}ခု)")
            db.inventory.update_one({"user_id": user_id, "item_name": i_name}, {"$inc": {"quantity": -i_qty}})

        final_gift_str = ""
        if gift_list:
            db_gift_names = []
            for g in gift_list:
                g_name, g_qty = g['name'], g['qty']
                cost_total += g_qty * gift_costs.get(g_name, 0.0)
                db.inventory.update_one({"user_id": user_id, "item_name": g_name}, {"$inc": {"quantity": -g_qty}})
                db_gift_names.append(f"{g_name} ({g_qty}ခု)")
            final_gift_str = ", ".join(db_gift_names)

        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")
        combined_item_str = ", ".join(db_items_names)
        sale_id = get_next_sequence("sales_id")

        db.sales.insert_one({
            "id": sale_id,
            "user_id": user_id,
            "customer_name": customer,
            "item_name": combined_item_str,
            "sale_type": "CASH",
            "total_price": grand_total,
            "paid_amount": grand_total,
            "cost_total": cost_total,
            "monthly_payment": 0.0,
            "remaining_months": 0,
            "status": "PAID",
            "date": today,
            "gift_item": final_gift_str,
            "last_payment_date": today,
            "phone_number": phone
        })

        record_payment(user_id, sale_id, customer, grand_total, "CASH", today)

        ph_msg = f"\n📱 ဖုန်း: `{phone}`" if phone else ""
        gift_msg = f"\n🎁 လက်ဆောင်ပစ္စည်းများ: `{final_gift_str}`" if final_gift_str else ""

        reply_msg = (
            f"💵 **လက်ငင်း ရောင်းချမှု အောင်မြင်ပါသည်။**\n"
            f"🆔 ID: `{sale_id}`\n"
            f"👤 ဝယ်သူ: `{customer}`{ph_msg}\n\n"
            f"📦 **ရောင်းချသည့် ပစ္စည်းများ:**\n{items_summary_txt}"
            f"{gift_msg}\n"
            f"───────────────────\n"
            f"💰 **စုစုပေါင်း ကျသင့်ငွေ (Grand Total):** `{grand_total:,.0f}` MMK"
        )
        await update.message.reply_text(reply_msg, parse_mode="Markdown")

    except Exception as e:
        await update.message.reply_text(
            f"❌ **ရောင်းချမှု ပုံစံ မှားယွင်းနေပါသည်။**\n`Error: {str(e)}`\n\n"
            "👉 **ပုံစံ:** `/sell_cash ဝယ်သူ | ပစ္စည်း၁ : အရေအတွက်၁ : ရောင်းဈေး၁ | ဖုန်း | လက်ဆောင်၁ | လက်ဆောင်၂`",
            parse_mode="Markdown"
        )

# ====================================================
# ⏳ ကြွေးရောင်းချခြင်း (Cost Snapshot + Down Payment တွဲသိမ်းခြင်း)
# ====================================================
async def sell_installment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        args = " ".join(context.args).split("|")
        if len(args) < 5:
            return await update.message.reply_text("❌ ကြွေးရောင်း ပုံစံ မှားယွင်းနေပါသည်။ (အနည်းဆုံး ဝယ်သူ, ပစ္စည်း, စပေါ်ငွေ, လ, ၁လပေး လိုအပ်ပါသည်)")

        customer = args[0].strip()
        raw_items_str = args[1].strip()
        down_payment = float(args[2].strip())
        months = int(args[3].strip())
        monthly_pay = float(args[4].strip())

        phone = args[5].strip() if len(args) > 5 else ""
        if phone == '-':
            phone = ""

        gift_list = parse_gift_args(args[6:])

        items_list = parse_multi_items(raw_items_str)
        if not items_list:
            return await update.message.reply_text("❌ ရောင်းချသည့် ပစ္စည်းအချက်အလက် မှားယွင်းနေပါသည်။")

        item_costs = {}
        for item in items_list:
            i_name, i_qty = item['name'], item['qty']
            inv = db.inventory.find_one({"user_id": user_id, "item_name": i_name})
            avail = safe_int(inv.get('quantity')) if inv else 0
            if not inv or avail < i_qty:
                return await update.message.reply_text(
                    f"❌ **Stock မလုံလောက်ပါ!** `{i_name}` တွင် `{avail}` ခုသာ ရှိပါသည်။",
                    parse_mode="Markdown"
                )
            item_costs[i_name] = safe_float(inv.get('cost_price'), 0.0)

        gift_costs = {}
        for g in gift_list:
            g_name, g_qty = g['name'], g['qty']
            g_inv = db.inventory.find_one({"user_id": user_id, "item_name": g_name})
            g_avail = safe_int(g_inv.get('quantity')) if g_inv else 0
            if not g_inv or g_avail < g_qty:
                return await update.message.reply_text(
                    f"❌ **လက်ဆောင် Stock မလုံလောက်ပါ!** လက်ဆောင် `{g_name}` တွင် `{g_avail}` ခုသာ ရှိပါသည်။",
                    parse_mode="Markdown"
                )
            gift_costs[g_name] = safe_float(g_inv.get('cost_price'), 0.0)

        remaining_debt = months * monthly_pay
        grand_total = down_payment + remaining_debt

        cost_total = 0.0
        db_items_names = []
        items_summary_txt = ""
        for item in items_list:
            i_name, i_qty = item['name'], item['qty']
            cost_total += i_qty * item_costs.get(i_name, 0.0)
            db_items_names.append(f"{i_name} ({i_qty}ခု)")
            items_summary_txt += f"• `{i_name}` - {i_qty} ခု\n"
            db.inventory.update_one({"user_id": user_id, "item_name": i_name}, {"$inc": {"quantity": -i_qty}})

        final_gift_str = ""
        if gift_list:
            db_gift_names = []
            for g in gift_list:
                g_name, g_qty = g['name'], g['qty']
                cost_total += g_qty * gift_costs.get(g_name, 0.0)
                db.inventory.update_one({"user_id": user_id, "item_name": g_name}, {"$inc": {"quantity": -g_qty}})
                db_gift_names.append(f"{g_name} ({g_qty}ခု)")
            final_gift_str = ", ".join(db_gift_names)

        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")
        combined_item_str = ", ".join(db_items_names)
        status = 'PAID' if down_payment >= grand_total else 'PENDING'
        rem_months = 0 if status == 'PAID' else months
        sale_id = get_next_sequence("sales_id")

        db.sales.insert_one({
            "id": sale_id,
            "user_id": user_id,
            "customer_name": customer,
            "item_name": combined_item_str,
            "sale_type": "INSTALLMENT",
            "total_price": grand_total,
            "paid_amount": down_payment,
            "cost_total": cost_total,
            "monthly_payment": monthly_pay,
            "remaining_months": rem_months,
            "status": status,
            "date": today,
            "gift_item": final_gift_str,
            "last_payment_date": "",
            "phone_number": phone
        })

        if down_payment > 0:
            record_payment(user_id, sale_id, customer, down_payment, "DOWN_PAYMENT", today)

        ph_msg = f"\n📱 ဖုန်း: `{phone}`" if phone else ""
        gift_msg = f"\n🎁 လက်ဆောင်ပစ္စည်းများ: `{final_gift_str}`" if final_gift_str else ""

        reply_msg = (
            f"⏳ **ကြွေးရောင်း မှတ်တမ်းဝင်သွားပါပြီ!**\n"
            f"🆔 ID: `{sale_id}`\n"
            f"👤 ဝယ်သူ: `{customer}`{ph_msg}\n\n"
            f"📦 **ရောင်းချသည့် ပစ္စည်းများ:**\n{items_summary_txt}"
            f"{gift_msg}\n"
            f"───────────────────\n"
            f"💰 စုစုပေါင်း တန်ဖိုး: `{grand_total:,.0f}` MMK\n"
            f"💵 စပေါ်ငွေ: `{down_payment:,.0f}` MMK\n"
            f"📉 ပေးရန်ကျန်ငွေ ({rem_months} လ x {monthly_pay:,.0f}): `{remaining_debt:,.0f}` MMK\n"
            f"📅 ကျန်ရှိသည့်လ: `{rem_months} လ` (၁လပေး: `{monthly_pay:,.0f}`)"
        )
        await update.message.reply_text(reply_msg, parse_mode="Markdown")

    except Exception as e:
        await update.message.reply_text(
            f"❌ **ကြွေးရောင်းမှု ပုံစံ မှားယွင်းနေပါသည်။**\n`Error: {str(e)}`\n\n"
            "👉 **ပုံစံ:** `/sell_installment ဝယ်သူ | ပစ္စည်း | စပေါ်ငွေ | ကျန်သောလ | ၁လပေး | ဖုန်း | လက်ဆောင်၁ | လက်ဆောင်၂`\n",
            parse_mode="Markdown"
        )

# ====================================================
# 💰 ငွေဆပ်ခြင်း၊ ပြန်နှုတ်ခြင်း နှင့် ငွေဆပ်မှတ်တမ်း (/history)
# ====================================================
async def pay(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        raw_input = " ".join(context.args).strip()
        if not raw_input:
            return await update.message.reply_text("❌ ငွေဆပ်ပမာဏ ထည့်ပါ။\n`/pay <ID> | <ပမာဏ>`")

        if "|" in raw_input:
            target_str, amount_str = [p.strip() for p in raw_input.split("|", 1)]
        else:
            parts = raw_input.rsplit(" ", 1)
            if len(parts) < 2:
                return await update.message.reply_text("❌ ငွေဆပ်ပမာဏ ထည့်ပါ။\n`/pay <ID> | <ပမာဏ>`")
            target_str, amount_str = parts[0].strip(), parts[1].strip()

        amount = float(amount_str)
        if amount <= 0:
            return await update.message.reply_text("❌ ငွေဆပ်ပမာဏသည် 0 ထက် ကြီးရပါမည်။")

        if target_str.isdigit():
            candidates = list(db.sales.find({"user_id": user_id, "id": int(target_str), "status": "PENDING"}))
        else:
            norm_target = " ".join(target_str.split()).lower()
            all_pending = list(db.sales.find({"user_id": user_id, "status": "PENDING", "sale_type": "INSTALLMENT"}))
            candidates = [r for r in all_pending if " ".join(safe_str(r.get('customer_name')).split()).lower() == norm_target]

        rows = [r for r in candidates if (safe_float(r.get('total_price')) - safe_float(r.get('paid_amount'))) > 0]

        if not rows:
            return await update.message.reply_text(f"❌ `{target_str}` အတွက် လက်ရှိ ကြွေးကျန်စာရင်း မတွေ့ပါ။", parse_mode="Markdown")

        if len(rows) > 1:
            msg = f"⚠️ **စာရင်း ({len(rows)}) ခု ရှိနေပါသည်:**\n\n"
            for r in rows:
                rem = safe_float(r.get('total_price')) - safe_float(r.get('paid_amount'))
                msg += f"🆔 ID: `{r['id']}` | {r['customer_name']} ({r['item_name']}) - ကျန်ငွေ: `{rem:,.0f}`\n👉 `/pay {r['id']} | {amount:,.0f}`\n\n"
            return await update.message.reply_text(msg, parse_mode="Markdown")

        sale = rows[0]
        sale_id = sale['id']
        customer_name = safe_str(sale.get('customer_name'))
        total_price = safe_float(sale.get('total_price'))
        current_paid = safe_float(sale.get('paid_amount'))

        remaining_debt = total_price - current_paid
        if amount > remaining_debt:
            return await update.message.reply_text(f"❌ ပေးရန်ကျန်ငွေ (`{remaining_debt:,.0f}` MMK) ထက် ပိုနေပါသည်။", parse_mode="Markdown")

        new_paid = current_paid + amount
        rem = total_price - new_paid
        new_status = 'PAID' if rem <= 0 else 'PENDING'
        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")

        monthly_payment = safe_float(sale.get('monthly_payment'))
        rem_months_str = ""

        update_fields = {"paid_amount": new_paid, "status": new_status, "last_payment_date": today}
        if new_status == 'PAID':
            update_fields["remaining_months"] = 0
            rem_months_str = "\n🎉 **အကြွေး အားလုံး ကျေသွားပါပြီ!** (ကြွေးကျန်စာရင်းမှ ဖယ်ရှားပြီးပါပြီ)"
        elif monthly_payment > 0:
            new_rem_months = math.ceil(rem / monthly_payment)
            update_fields["remaining_months"] = new_rem_months
            rem_months_str = f"\n🗓️ ကျန်သောလ: `{new_rem_months} လ` (ခန့်မှန်း)"

        db.sales.update_one({"user_id": user_id, "id": sale_id}, {"$set": update_fields})
        record_payment(user_id, sale_id, customer_name, amount, "INSTALLMENT", today)

        rem_display = "0" if rem <= 0 else f"{rem:,.0f}"
        await update.message.reply_text(
            f"💰 **ငွေဆပ်မှု အောင်မြင်ပါသည်။**\n"
            f"🆔 ID: `{sale_id}`\n"
            f"👤 ဝယ်သူ: `{customer_name}`\n"
            f"💵 ပေးသွင်းငွေ: `{amount:,.0f}` MMK\n"
            f"📉 ကျန်ငွေ: `{rem_display} MMK`{rem_months_str}",
            parse_mode="Markdown"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Command အသုံးပြုမှု မှားယွင်းနေပါသည်။\n`/pay <ID> | <ပမာဏ>`\n`Error: {str(e)}`")

async def undo_pay(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        raw_input = " ".join(context.args).strip()
        if not raw_input:
            raise ValueError
        if "|" in raw_input:
            target_str, amount_str = [p.strip() for p in raw_input.split("|", 1)]
        else:
            target_str, amount_str = [p.strip() for p in raw_input.rsplit(" ", 1)]

        amount = float(amount_str)
        if amount <= 0:
            return await update.message.reply_text("❌ ပြန်နှုတ်မည့်ပမာဏသည် 0 ထက် ကြီးရပါမည်။")

        if target_str.isdigit():
            rows = list(db.sales.find({"user_id": user_id, "id": int(target_str)}))
        else:
            norm_target = " ".join(target_str.split()).lower()
            all_sales = list(db.sales.find({"user_id": user_id, "sale_type": "INSTALLMENT"}))
            rows = [r for r in all_sales if " ".join(safe_str(r.get('customer_name')).split()).lower() == norm_target]

        if not rows:
            return await update.message.reply_text(f"❌ `{target_str}` စာရင်း မတွေ့ပါ။", parse_mode="Markdown")

        if len(rows) > 1:
            msg = f"⚠️ **စာရင်း ({len(rows)}) ခု ရှိနေပါသည်:**\n\n"
            for r in rows:
                msg += f"🆔 ID: `{r['id']}` | {r['customer_name']} - သွင်းပြီး: `{safe_float(r.get('paid_amount')):,.0f}`\n👉 `/undo_pay {r['id']} | {amount:,.0f}`\n\n"
            return await update.message.reply_text(msg, parse_mode="Markdown")

        sale = rows[0]
        sale_id = sale['id']
        customer_name = safe_str(sale.get('customer_name'))
        total_price = safe_float(sale.get('total_price'))
        current_paid = safe_float(sale.get('paid_amount'))

        if amount > current_paid:
            return await update.message.reply_text(f"❌ သွင်းပြီးငွေ (`{current_paid:,.0f}`) ထက် ပိုမနှုတ်နိုင်ပါ။", parse_mode="Markdown")

        new_paid = current_paid - amount
        rem = total_price - new_paid
        new_status = 'PAID' if rem <= 0 else 'PENDING'
        today = datetime.now(MM_TZ).strftime("%Y-%m-%d")

        same_day_payment = db.payments.find_one(
            {"user_id": user_id, "sale_id": sale_id, "date": today, "amount": amount, "payment_type": "INSTALLMENT"},
            sort=[("id", -1)]
        )
        if same_day_payment:
            db.payments.delete_one({"_id": same_day_payment["_id"]})
        else:
            record_payment(user_id, sale_id, customer_name, -amount, "UNDO_PAY", today)

        latest_inst_pay = db.payments.find_one(
            {"user_id": user_id, "sale_id": sale_id, "amount": {"$gt": 0}, "payment_type": "INSTALLMENT"},
            sort=[("date", -1), ("id", -1)]
        )
        new_last_pay_date = safe_str(latest_inst_pay.get("date")) if latest_inst_pay else ""

        monthly_payment = safe_float(sale.get('monthly_payment'))
        rem_months_str = ""

        update_fields = {"paid_amount": new_paid, "status": new_status, "last_payment_date": new_last_pay_date}
        if monthly_payment > 0 and rem > 0:
            new_rem_months = math.ceil(rem / monthly_payment)
            update_fields["remaining_months"] = new_rem_months
            rem_months_str = f"\n🗓️ ကျန်သောလ: `{new_rem_months} လ` (ခန့်မှန်း)"
        elif rem <= 0:
            update_fields["remaining_months"] = 0

        db.sales.update_one({"user_id": user_id, "id": sale_id}, {"$set": update_fields})

        await update.message.reply_text(
            f"✅ ပြန်လည်ပြင်ဆင်ပြီးပါပြီ။\n"
            f"🆔 ID: `{sale_id}`\n"
            f"⏪ ပြန်နှုတ်ငွေ: `{amount:,.0f}` MMK\n"
            f"📉 ကျန်ငွေ: `{rem:,.0f} MMK`{rem_months_str}",
            parse_mode="Markdown"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ `/undo_pay <ID> | <ပမာဏ>` ဟု ရိုက်ပါ။\n`Error: {str(e)}`")

async def payment_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    if not context.args:
        return await update.message.reply_text("❌ `/history <Sale ID>` သို့မဟုတ် `/history <ဝယ်သူအမည်>` ဟု ရိုက်ပါ။", parse_mode="Markdown")

    target = " ".join(context.args).strip()
    if target.isdigit():
        sales = list(db.sales.find({"user_id": user_id, "id": int(target)}))
    else:
        regex = re.compile(re.escape(target), re.IGNORECASE)
        sales = list(db.sales.find({"user_id": user_id, "customer_name": {"$regex": regex}}).sort("id", -1).limit(5))

    if not sales:
        return await update.message.reply_text(f"❌ `{target}` အတွက် စာရင်း မတွေ့ပါ။", parse_mode="Markdown")

    if len(sales) > 1:
        msg = f"📜 **'{target}' အတွက် စာရင်း ({len(sales)}) ခု တွေ့ရှိပါသည်:**\n\n"
        for s in sales:
            rem = max(0.0, safe_float(s.get('total_price')) - safe_float(s.get('paid_amount')))
            msg += f"🆔 ID: `{s['id']}` | {safe_str(s.get('customer_name'))} ({safe_str(s.get('item_name'))}) - ကျန်: `{rem:,.0f}`\n👉 `/history {s['id']}`\n\n"
        return await update.message.reply_text(msg, parse_mode="Markdown")

    sale = sales[0]
    sale_id = sale['id']
    t_price = safe_float(sale.get('total_price'))
    p_amt = safe_float(sale.get('paid_amount'))
    rem = max(0.0, t_price - p_amt)
    status = safe_str(sale.get('status'), 'PAID').upper()

    payments = list(db.payments.find({"user_id": user_id, "sale_id": sale_id}).sort([("date", 1), ("id", 1)]))

    msg = (
        f"📜 **ငွေဆပ်မှတ်တမ်း (Payment History)**\n"
        f"🆔 Sale ID: `{sale_id}` | 👤 `{safe_str(sale.get('customer_name'))}`\n"
        f"📦 ပစ္စည်း: `{safe_str(sale.get('item_name'))}`\n"
        f"💰 တန်ဖိုး: `{t_price:,.0f}` | သွင်းပြီး: `{p_amt:,.0f}` | ကျန်ငွေ: `{rem:,.0f}` ({status})\n"
        "───────────────────\n"
    )

    if not payments:
        msg += "ℹ️ ငွေသွင်းမှတ်တမ်း မရှိသေးပါ။"
    else:
        for idx, p in enumerate(payments, start=1):
            amt = safe_float(p.get("amount"))
            sign = "+" if amt >= 0 else ""
            p_label = format_payment_type(p.get("payment_type"))
            msg += f"{idx}. 📅 `{safe_str(p.get('date'))}` | `{sign}{amt:,.0f}` MMK ({p_label})\n"

    await update.message.reply_text(msg, parse_mode="Markdown")

# ====================================================
# ✅ လအလိုက် အကြွေးဆပ်ထားသူစာရင်း (/paid_list)
# ====================================================
async def send_paid_list_page(update, context, user_id, period=None, page=0, is_callback=False):
    if not period:
        period = datetime.now(MM_TZ).strftime("%Y-%m")

    rows = list(db.payments.find({
        "user_id": user_id,
        "date": {"$regex": f"^{re.escape(period)}"},
        "payment_type": {"$in": ["INSTALLMENT", "UNDO_PAY"]}
    }).sort([("date", -1), ("id", -1)]))

    # လပြောင်းကြည့်ရန် ခလုတ်များ (YYYY-MM ဖြစ်ပါက)
    month_row = []
    if re.fullmatch(r"\d{4}-\d{2}", period):
        y, m = int(period[:4]), int(period[5:7])
        prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
        next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
        prev_ym = f"{prev_y:04d}-{prev_m:02d}"
        next_ym = f"{next_y:04d}-{next_m:02d}"
        month_row = [
            InlineKeyboardButton(f"◀️ {prev_ym}", callback_data=f"paid_list_{prev_ym}_0"),
            InlineKeyboardButton(f"{next_ym} ▶️", callback_data=f"paid_list_{next_ym}_0"),
        ]

    if not rows:
        msg = f"ℹ️ **`{period}` အတွက် အကြွေးဆပ်မှတ်တမ်း မရှိသေးပါ။**"
        reply_markup = InlineKeyboardMarkup([month_row]) if month_row else None
        if is_callback:
            return await update.callback_query.edit_message_text(msg, parse_mode="Markdown", reply_markup=reply_markup)
        return await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=reply_markup)

    total_collected = sum(safe_float(r.get("amount")) for r in rows)
    paid_count = sum(1 for r in rows if safe_float(r.get("amount")) > 0)
    unique_accounts = len({safe_int(r.get("sale_id")) for r in rows if safe_float(r.get("amount")) > 0})

    ITEMS_PER_PAGE = 15
    total_pages = (len(rows) - 1) // ITEMS_PER_PAGE + 1
    page = max(0, min(page, total_pages - 1))
    start_idx = page * ITEMS_PER_PAGE
    page_rows = rows[start_idx : start_idx + ITEMS_PER_PAGE]

    msg = f"✅ **`{period}` အကြွေးဆပ်ပြီးစာရင်း (စာမျက်နှာ {page+1}/{total_pages}):**\n\n"
    for idx, r in enumerate(page_rows, start=start_idx + 1):
        amt = safe_float(r.get("amount"))
        sign = "+" if amt >= 0 else ""
        p_type = safe_str(r.get("payment_type")).upper()
        note = " (ပြန်နှုတ်)" if p_type == "UNDO_PAY" else ""
        msg += (
            f"{idx}. 📅 `{safe_str(r.get('date'))}` | ID `{r.get('sale_id')}`\n"
            f"   👤 `{safe_str(r.get('customer_name'))}` — `{sign}{amt:,.0f}` MMK{note}\n"
        )

    msg += "\n───────────────────\n"
    msg += f"👥 ဆပ်ပြီးသူ: `{unique_accounts}` ဦး (`{paid_count}` ကြိမ်)\n"
    msg += f"💰 **စုစုပေါင်း အကြွေးပြန်ရငွေ:** `{total_collected:,.0f}` MMK"

    kb = []
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️ ယခင်", callback_data=f"paid_list_{period}_{page-1}"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton("နောက်သို့ ➡️", callback_data=f"paid_list_{period}_{page+1}"))
    if nav_buttons:
        kb.append(nav_buttons)
    if month_row:
        kb.append(month_row)

    reply_markup = InlineKeyboardMarkup(kb) if kb else None
    if is_callback:
        await update.callback_query.edit_message_text(msg, parse_mode="Markdown", reply_markup=reply_markup)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=reply_markup)

async def paid_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    period = datetime.now(MM_TZ).strftime("%Y-%m")
    if context.args:
        arg = context.args[0].strip()
        if not re.fullmatch(r"\d{4}(-\d{2})?(-\d{2})?", arg):
            return await update.message.reply_text(
                "❌ လ/ရက်စွဲ ပုံစံ မှားနေပါသည်။\nဥပမာ - `/paid_list` (သို့) `/paid_list 2026-12`",
                parse_mode="Markdown"
            )
        period = arg
    await send_paid_list_page(update, context, update.message.from_user.id, period=period, page=0, is_callback=False)

async def mark_bad_debt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        sale_id = int(context.args[0].strip())
        sale = db.sales.find_one({"user_id": user_id, "id": sale_id, "status": "PENDING"})
        if not sale:
            return await update.message.reply_text("❌ သက်ဆိုင်ရာ ID ဖြင့် PENDING စာရင်း မတွေ့ပါ။")

        lost_amount = safe_float(sale.get('total_price')) - safe_float(sale.get('paid_amount'))
        db.sales.update_one({"user_id": user_id, "id": sale_id}, {"$set": {"status": 'BAD_DEBT'}})

        await update.message.reply_text(
            f"❌ **အကြွေးဆုံးစာရင်းသို့ ပြောင်းရွှေ့ပြီးပါပြီ!**\n🆔 ID: `{sale_id}`\n👤 ဝယ်သူ: `{sale['customer_name']}`\n💸 ဆုံးရှုံးငွေ: `{lost_amount:,.0f}` MMK",
            parse_mode="Markdown"
        )
    except Exception:
        await update.message.reply_text("❌ `/bad_debt <Sale ID>` ဟု ရိုက်ပါ။")

async def undo_bad_debt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        sale_id = int(context.args[0].strip())
        sale = db.sales.find_one({"user_id": user_id, "id": sale_id, "status": 'BAD_DEBT'})
        if not sale:
            return await update.message.reply_text("❌ သက်ဆိုင်ရာ ID ဖြင့် အကြွေးဆုံးစာရင်း မတွေ့ပါ။")

        rem = safe_float(sale.get('total_price')) - safe_float(sale.get('paid_amount'))
        restored_status = 'PAID' if rem <= 0 else 'PENDING'
        db.sales.update_one({"user_id": user_id, "id": sale_id}, {"$set": {"status": restored_status}})
        await update.message.reply_text(f"✅ ID `{sale_id}` ကို `{restored_status}` သို့ ပြန်ပြောင်းပြီးပါပြီ။", parse_mode="Markdown")
    except Exception:
        await update.message.reply_text("❌ `/undo_bad_debt <Sale ID>` ဟု ရိုက်ပါ။")

# ====================================================
# 🔍 ဝယ်သူရှာဖွေခြင်း (ငွေကျေပြီးသား ကြွေးများ ဖျောက်ထားပေးသည်)
# ====================================================
async def _run_search(update: Update, context: ContextTypes.DEFAULT_TYPE, show_all=False):
    user_id = update.message.from_user.id
    if not context.args:
        cmd_hint = "/search_all" if show_all else "/search"
        return await update.message.reply_text(f"❌ `{cmd_hint} <ဝယ်သူအမည်>`", parse_mode="Markdown")

    search_name = " ".join(context.args).strip()
    regex = re.compile(re.escape(search_name), re.IGNORECASE)
    rows = list(db.sales.find({"user_id": user_id, "customer_name": {"$regex": regex}}).sort([("date", -1), ("id", -1)]))

    if not rows:
        return await update.message.reply_text(f"🔍 `{search_name}` အမည်ဖြင့် စာရင်း မတွေ့ပါ။", parse_mode="Markdown")

    total_bought, total_debt, total_bad_debt = 0.0, 0.0, 0.0
    hidden_paid_debts = 0
    visible_rows = []

    for r in rows:
        t_price = safe_float(r.get('total_price'))
        p_amt = safe_float(r.get('paid_amount'))
        rem = max(0.0, t_price - p_amt)
        status = safe_str(r.get('status'), 'PAID').upper()

        total_bought += t_price
        if status == 'PENDING' and rem > 0:
            total_debt += rem
        elif status == 'BAD_DEBT':
            total_bad_debt += rem

        if not show_all and is_paid_debt(r):
            hidden_paid_debts += 1
            continue

        visible_rows.append(r)

    if not visible_rows:
        return await update.message.reply_text(
            f"🔍 **'{search_name}' တွင် လက်ရှိ ကြွေးကျန်စာရင်း မရှိတော့ပါ။**\n"
            f"✅ ငွေကျေပြီးသား ကြွေးစာရင်း `{hidden_paid_debts}` ခုကို ဖျောက်ထားပါသည်။\n"
            f"(အားလုံးကြည့်လိုပါက `/search_all {search_name}` ဟု ရိုက်ပါ)",
            parse_mode="Markdown"
        )

    title_suffix = " (စာရင်းအားလုံး)" if show_all else ""
    msg = f"🔍 **'{search_name}' ၏ စာရင်းများ{title_suffix}:**\n\n"

    for r in visible_rows:
        t_price = safe_float(r.get('total_price'))
        p_amt = safe_float(r.get('paid_amount'))
        rem = max(0.0, t_price - p_amt)
        status = safe_str(r.get('status'), 'PAID').upper()

        if status == 'PENDING' and rem > 0:
            status_icon = "🔴 အကြွေး"
            rem_months = safe_int(r.get('remaining_months'))
            if rem_months > 0:
                status_icon += f" ({rem_months} လကျန်)"
        elif status == 'BAD_DEBT':
            status_icon = "❌ အကြွေးဆုံး"
        else:
            status_icon = "🟢 ရှင်းပြီး"

        gift_val = safe_str(r.get('gift_item'))
        ph_val = clean_phone(r.get('phone_number'))
        gift_txt = f"\n🎁 လက်ဆောင်: `{gift_val}`" if gift_val else ""
        ph_txt = f"\n📱 ဖုန်း: `{ph_val}`" if ph_val else ""

        msg += (
            f"🆔 ID: `{r['id']}` | 📅 စရောင်းရက်: {safe_str(r.get('date'))}{ph_txt}\n"
            f"📦 ပစ္စည်း: `{safe_str(r.get('item_name'))}`{gift_txt}\n"
            f"💰 တန်ဖိုး: `{t_price:,.0f}` | ကျန်ငွေ: `{rem:,.0f}` ({status_icon})\n"
            f"📜 မှတ်တမ်း: `/history {r['id']}`\n\n"
        )

    msg += "───────────────────\n"
    msg += f"🛒 စုစုပေါင်း ဝယ်ယူမှု: `{total_bought:,.0f}` MMK\n"
    msg += f"⚠️ စုစုပေါင်း ပေးရန်ကျန်ငွေ: `{total_debt:,.0f}` MMK\n"
    if total_bad_debt > 0:
        msg += f"❌ စုစုပေါင်း အကြွေးဆုံး: `{total_bad_debt:,.0f}` MMK\n"
    if hidden_paid_debts > 0:
        msg += f"ℹ️ ငွေကျေပြီးသား ကြွေးစာရင်း `{hidden_paid_debts}` ခု ဖျောက်ထားပါသည်။\n"

    await update.message.reply_text(msg, parse_mode="Markdown")

async def search_customer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _run_search(update, context, show_all=False)

async def search_customer_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _run_search(update, context, show_all=True)

# ====================================================
# ⏰ ရက်ကျော် / ငွေတောင်းရန် စာရင်း (/overdue)
# ====================================================
async def send_overdue_page(update, context, user_id, mode="30", page=0, is_callback=False):
    today_dt = datetime.now(MM_TZ).date()
    current_ym = today_dt.strftime("%Y-%m")

    raw_rows = list(db.sales.find({"user_id": user_id, "status": "PENDING"}))
    overdue_items = []

    for r in raw_rows:
        rem = safe_float(r.get('total_price')) - safe_float(r.get('paid_amount'))
        if rem <= 0:
            db.sales.update_one({"_id": r["_id"]}, {"$set": {"status": "PAID", "remaining_months": 0}})
            continue

        last_pay_str = safe_str(r.get("last_payment_date"))
        sale_date_str = safe_str(r.get("date"))
        ref_str = last_pay_str if parse_date_safe(last_pay_str) else sale_date_str
        ref_date = parse_date_safe(ref_str)

        days_passed = (today_dt - ref_date).days if ref_date else 999

        if mode == "month":
            if last_pay_str.startswith(current_ym):
                continue
            if not last_pay_str and sale_date_str.startswith(current_ym):
                continue
        else:
            min_days = safe_int(mode, 30)
            if days_passed < min_days:
                continue

        overdue_items.append({
            "doc": r,
            "rem": rem,
            "days": days_passed,
            "ref_str": ref_str,
            "has_paid_before": bool(parse_date_safe(last_pay_str))
        })

    overdue_items.sort(key=lambda x: (-x["days"], safe_int(x["doc"].get("id"))))

    mode_label = "ဒီလ ငွေမဆပ်ရသေးသူများ" if mode == "month" else f"{safe_int(mode, 30)} ရက်ကျော် ငွေမဆပ်ရသေးသူများ"

    filter_row = [
        InlineKeyboardButton("🔴 ၃၀ ရက်ကျော်" + (" ✓" if mode == "30" else ""), callback_data="overdue_30_0"),
        InlineKeyboardButton("🟡 ဒီလ မဆပ်ရသေး" + (" ✓" if mode == "month" else ""), callback_data="overdue_month_0"),
    ]

    if not overdue_items:
        msg = f"🎉 **{mode_label} မရှိပါ!**"
        reply_markup = InlineKeyboardMarkup([filter_row])
        if is_callback:
            return await update.callback_query.edit_message_text(msg, parse_mode="Markdown", reply_markup=reply_markup)
        return await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=reply_markup)

    total_overdue_debt = sum(item["rem"] for item in overdue_items)
    total_monthly_due = sum(safe_float(item["doc"].get("monthly_payment")) for item in overdue_items)

    ITEMS_PER_PAGE = 8
    total_pages = (len(overdue_items) - 1) // ITEMS_PER_PAGE + 1
    page = max(0, min(page, total_pages - 1))
    page_items = overdue_items[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]

    msg = f"⏰ **{mode_label} ({len(overdue_items)} ဦး - စာမျက်နှာ {page+1}/{total_pages}):**\n\n"
    for item in page_items:
        r = item["doc"]
        rem = item["rem"]
        days = item["days"]
        ph_val = clean_phone(r.get("phone_number"))
        ph_txt = f" | 📱 `{ph_val}`" if ph_val else ""
        ref_label = "နောက်ဆုံးဆပ်" if item["has_paid_before"] else "စရောင်းရက်"
        day_badge = f"🔴 {days} ရက်" if days >= 30 else f"🟡 {days} ရက်"

        msg += (
            f"🆔 ID: `{r['id']}` | 👤 `{safe_str(r.get('customer_name'))}`{ph_txt}\n"
            f"📦 {safe_str(r.get('item_name'))}\n"
            f"📉 ကျန်ငွေ: `{rem:,.0f}` | ၁လပေး: `{safe_float(r.get('monthly_payment')):,.0f}`\n"
            f"📅 {ref_label}: `{item['ref_str']}` ({day_badge})\n\n"
        )

    msg += "───────────────────\n"
    msg += f"💵 **ကောက်ခံရန် (၁ လစာ စုစုပေါင်း):** `{total_monthly_due:,.0f}` MMK\n"
    msg += f"💰 **ရက်ကျော် စုစုပေါင်း ကြွေးကျန်:** `{total_overdue_debt:,.0f}` MMK"

    kb = [filter_row]
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️ ယခင်", callback_data=f"overdue_{mode}_{page-1}"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton("နောက်သို့ ➡️", callback_data=f"overdue_{mode}_{page+1}"))
    if nav_buttons:
        kb.append(nav_buttons)

    reply_markup = InlineKeyboardMarkup(kb)
    if is_callback:
        await update.callback_query.edit_message_text(msg, parse_mode="Markdown", reply_markup=reply_markup)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=reply_markup)

async def overdue_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = "30"
    if context.args:
        arg = context.args[0].strip().lower()
        if arg in ["month", "m", "လ"]:
            mode = "month"
        elif arg.isdigit():
            mode = str(max(1, int(arg)))
    await send_overdue_page(update, context, update.message.from_user.id, mode=mode, page=0, is_callback=False)

# ====================================================
# 📅 နေ့ချုပ်စာရင်း (/daily)
# ====================================================
async def daily_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        if context.args:
            target_date = context.args[0].strip()
            if not parse_date_safe(target_date):
                return await update.message.reply_text("❌ ရက်စွဲပုံစံ မှားနေပါသည်။ ဥပမာ - `/daily 2026-12-01`", parse_mode="Markdown")
            target_date = target_date[:10]
        else:
            target_date = datetime.now(MM_TZ).strftime("%Y-%m-%d")

        sales_day = list(db.sales.find({"user_id": user_id, "date": target_date}))
        payments_day = list(db.payments.find({"user_id": user_id, "date": target_date}).sort("id", 1))
        expenses_day = list(db.expenses.find({"user_id": user_id, "date": target_date}).sort("id", 1))
        purchases_day = list(db.purchases.find({"user_id": user_id, "date": target_date}).sort("id", 1))
        capital_day = list(db.capital.find({"user_id": user_id, "date": target_date}))

        cash_sales_val = sum(safe_float(s.get("total_price")) for s in sales_day if safe_str(s.get("sale_type")).upper() == "CASH")
        inst_sales_val = sum(safe_float(s.get("total_price")) for s in sales_day if safe_str(s.get("sale_type")).upper() == "INSTALLMENT")
        total_sales_val = cash_sales_val + inst_sales_val

        cash_and_down_in = sum(
            safe_float(p.get("amount")) for p in payments_day
            if safe_str(p.get("payment_type")).upper() in ["CASH", "DOWN_PAYMENT", "LEGACY_PAID"]
        )
        debt_collect_in = sum(
            safe_float(p.get("amount")) for p in payments_day
            if safe_str(p.get("payment_type")).upper() in ["INSTALLMENT", "UNDO_PAY"]
        )
        total_payment_in = cash_and_down_in + debt_collect_in
        total_capital_in = sum(safe_float(c.get("amount")) for c in capital_day)

        total_purchases_out = sum(safe_float(p.get("total_cost")) for p in purchases_day)
        total_expenses_out = sum(safe_float(e.get("amount")) for e in expenses_day)

        net_day_cash = (total_payment_in + total_capital_in) - (total_purchases_out + total_expenses_out)
        net_icon = "🟢" if net_day_cash >= 0 else "🔴"

        pay_lines = ""
        if payments_day:
            pay_lines = "\n💵 **ငွေဝင်မှတ်တမ်း:**\n"
            for p in payments_day[:10]:
                amt = safe_float(p.get("amount"))
                sign = "+" if amt >= 0 else ""
                pay_lines += f"   • ID `{p.get('sale_id')}` {safe_str(p.get('customer_name'))}: `{sign}{amt:,.0f}` ({format_payment_type(p.get('payment_type'))})\n"
            if len(payments_day) > 10:
                pay_lines += f"   ... နှင့် အခြား `{len(payments_day) - 10}` ခု\n"

        exp_lines = ""
        if expenses_day:
            exp_lines = "\n💸 **အသုံးစရိတ်:**\n"
            for e in expenses_day[:10]:
                exp_lines += f"   • {safe_str(e.get('category'))} ({safe_str(e.get('title'))}): `{safe_float(e.get('amount')):,.0f}`\n"
            if len(expenses_day) > 10:
                exp_lines += f"   ... နှင့် အခြား `{len(expenses_day) - 10}` ခု\n"

        cap_txt = f"\n📥 အရင်းထည့်ငွေ: `{total_capital_in:,.0f}` MMK" if total_capital_in > 0 else ""

        msg = (
            f"📅 **{target_date} နေ့ချုပ်စာရင်း**\n\n"
            f"🛒 **အရောင်းစုစုပေါင်း ({len(sales_day)} ခု):** `{total_sales_val:,.0f}` MMK\n"
            f"   • လက်ငင်း: `{cash_sales_val:,.0f}` | ကြွေးရောင်း: `{inst_sales_val:,.0f}`\n"
            "───────────────────\n"
            f"💵 **လက်ဝယ် ငွေဝင်စုစုပေါင်း:** `{total_payment_in:,.0f}` MMK\n"
            f"   • လက်ငင်း/စပေါ်: `{cash_and_down_in:,.0f}` MMK\n"
            f"   • အကြွေးပြန်ရငွေ: `{debt_collect_in:,.0f}` MMK"
            f"{cap_txt}\n"
            "───────────────────\n"
            f"📤 အဝယ်စရိတ်: `{total_purchases_out:,.0f}` MMK\n"
            f"💸 အသုံးစရိတ်: `{total_expenses_out:,.0f}` MMK\n"
            "───────────────────\n"
            f"{net_icon} **ယနေ့ အသားတင် ငွေဝင်/ထွက်:** `{net_day_cash:+,.0f}` MMK"
            f"{pay_lines}{exp_lines}"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {str(e)}")

# ====================================================
# 🗂️ Pagination Helpers (Stock, Pending List, Bad Debt)
# ====================================================
async def send_stock_page(update, context, user_id, page=0, is_callback=False):
    rows = list(db.inventory.find({"user_id": user_id, "quantity": {"$gt": 0}}))
    if not rows:
        msg = "📦 လက်ရှိ Stock လုံးဝ မရှိသေးပါ။"
        return await (update.callback_query.edit_message_text(msg) if is_callback else update.message.reply_text(msg))

    total_stock_value = sum(safe_int(r.get('quantity')) * safe_float(r.get('cost_price')) for r in rows)
    ITEMS_PER_PAGE = 15
    total_pages = (len(rows) - 1) // ITEMS_PER_PAGE + 1
    page = max(0, min(page, total_pages - 1))
    page_rows = rows[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]

    msg = f"📊 **လက်ကျန် Stock (စာမျက်နှာ {page+1}/{total_pages}):**\n\n"
    for r in page_rows:
        qty = safe_int(r.get('quantity'))
        val = qty * safe_float(r.get('cost_price'))
        msg += f"• `{r['item_name']}` - `{qty}` ခု (တန်ဖိုး: `{val:,.0f}` MMK)\n"

    msg += "\n───────────────────\n"
    msg += f"📦 **စုစုပေါင်း Stock တန်ဖိုး:** `{total_stock_value:,.0f}` MMK\n"

    buttons = []
    if page > 0: buttons.append(InlineKeyboardButton("⬅️ ယခင်", callback_data=f"stock_page_{page-1}"))
    if page < total_pages - 1: buttons.append(InlineKeyboardButton("နောက်သို့ ➡️", callback_data=f"stock_page_{page+1}"))
    reply_markup = InlineKeyboardMarkup([buttons]) if buttons else None

    if is_callback:
        await update.callback_query.edit_message_text(msg, parse_mode="Markdown", reply_markup=reply_markup)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=reply_markup)

async def send_list_page(update, context, user_id, page=0, is_callback=False):
    raw_rows = list(db.sales.find({"user_id": user_id, "status": "PENDING"}).sort("id", 1))
    rows = []
    for r in raw_rows:
        rem = safe_float(r.get('total_price')) - safe_float(r.get('paid_amount'))
        if rem > 0:
            rows.append(r)
        else:
            db.sales.update_one({"_id": r["_id"]}, {"$set": {"status": "PAID", "remaining_months": 0}})

    if not rows:
        msg = "🎉 အရစ်ကျ ကျန်ရှိသူ စာရင်း မရှိပါ။"
        return await (update.callback_query.edit_message_text(msg) if is_callback else update.message.reply_text(msg))

    total_pending = sum((safe_float(r.get('total_price')) - safe_float(r.get('paid_amount'))) for r in rows)
    ITEMS_PER_PAGE = 10
    total_pages = (len(rows) - 1) // ITEMS_PER_PAGE + 1
    page = max(0, min(page, total_pages - 1))
    page_rows = rows[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]

    msg = f"⏳ **ကြွေးကျန်သူများ (စာမျက်နှာ {page+1}/{total_pages}):**\n\n"
    for r in page_rows:
        rem = safe_float(r.get('total_price')) - safe_float(r.get('paid_amount'))
        rem_m = safe_int(r.get('remaining_months'))
        months_str = f" | ကျန်လ: {rem_m}လ" if rem_m > 0 else ""
        msg += (
            f"ID: {r['id']} | နာမည်: `{safe_str(r.get('customer_name'))}`\n"
            f"📦 {safe_str(r.get('item_name'))} | ကျန်ငွေ: {rem:,.0f}{months_str} | ၁လပေး: {safe_float(r.get('monthly_payment')):,.0f}\n\n"
        )

    msg += f"💰 **စုစုပေါင်း ရရန်ရှိကြွေး:** `{total_pending:,.0f}` MMK\n"

    buttons = []
    if page > 0: buttons.append(InlineKeyboardButton("⬅️ ယခင်", callback_data=f"list_page_{page-1}"))
    if page < total_pages - 1: buttons.append(InlineKeyboardButton("နောက်သို့ ➡️", callback_data=f"list_page_{page+1}"))
    reply_markup = InlineKeyboardMarkup([buttons]) if buttons else None

    if is_callback:
        await update.callback_query.edit_message_text(msg, parse_mode="Markdown", reply_markup=reply_markup)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=reply_markup)

async def send_bad_debt_page(update, context, user_id, page=0, is_callback=False):
    rows = list(db.sales.find({"user_id": user_id, "status": 'BAD_DEBT'}).sort("id", 1))
    if not rows:
        msg = "🎉 အကြွေးဆုံးစာရင်း လုံးဝ မရှိသေးပါ။"
        return await (update.callback_query.edit_message_text(msg) if is_callback else update.message.reply_text(msg))

    total_lost = sum(max(0.0, safe_float(r.get('total_price')) - safe_float(r.get('paid_amount'))) for r in rows)
    ITEMS_PER_PAGE = 10
    total_pages = (len(rows) - 1) // ITEMS_PER_PAGE + 1
    page = max(0, min(page, total_pages - 1))
    page_rows = rows[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]

    msg = f"❌ **အကြွေးဆုံးစာရင်း (စာမျက်နှာ {page+1}/{total_pages}):**\n\n"
    for r in page_rows:
        rem = max(0.0, safe_float(r.get('total_price')) - safe_float(r.get('paid_amount')))
        msg += f"ID: {r['id']} | 👤 `{safe_str(r.get('customer_name'))}`\n📦 {safe_str(r.get('item_name'))} | ဆုံးရှုံးငွေ: `{rem:,.0f}`\n\n"

    msg += f"⚠️ **စုစုပေါင်း အကြွေးဆုံးငွေ:** `{total_lost:,.0f}` MMK\n"

    buttons = []
    if page > 0: buttons.append(InlineKeyboardButton("⬅️ ယခင်", callback_data=f"bad_debt_page_{page-1}"))
    if page < total_pages - 1: buttons.append(InlineKeyboardButton("နောက်သို့ ➡️", callback_data=f"bad_debt_page_{page+1}"))
    reply_markup = InlineKeyboardMarkup([buttons]) if buttons else None

    if is_callback:
        await update.callback_query.edit_message_text(msg, parse_mode="Markdown", reply_markup=reply_markup)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=reply_markup)

async def stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_stock_page(update, context, update.message.from_user.id, page=0, is_callback=False)

async def list_pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_list_page(update, context, update.message.from_user.id, page=0, is_callback=False)

# ====================================================
# 📊 အရှုံးအမြတ် Report (Payments Cashflow + Cost Snapshot)
# ====================================================
async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    try:
        args = context.args
        if args:
            period = args[0].strip()
            period_label = f"{period} ခုနှစ်ချုပ်" if len(period) == 4 else f"{period} လချုပ်"
        else:
            period = datetime.now(MM_TZ).strftime("%Y-%m")
            period_label = f"{period} လချုပ်"

        sales_all = list(db.sales.find({"user_id": user_id}))
        payments_all = list(db.payments.find({"user_id": user_id}))
        expenses_all = list(db.expenses.find({"user_id": user_id}))
        capital_all = list(db.capital.find({"user_id": user_id}))
        purchases_all = list(db.purchases.find({"user_id": user_id}))
        inventory_all = list(db.inventory.find({"user_id": user_id, "quantity": {"$gt": 0}}))

        sales_period = [s for s in sales_all if safe_str(s.get("date")).startswith(period) and safe_str(s.get("status")).upper() != 'BAD_DEBT']
        bad_debt_period = [s for s in sales_all if safe_str(s.get("date")).startswith(period) and safe_str(s.get("status")).upper() == 'BAD_DEBT']
        bad_debt_loss = sum(max(0.0, safe_float(s.get('total_price')) - safe_float(s.get('paid_amount'))) for s in bad_debt_period)

        payments_period = [p for p in payments_all if safe_str(p.get("date")).startswith(period)]
        total_collected = sum(safe_float(p.get("amount")) for p in payments_period)
        collected_cash_down = sum(
            safe_float(p.get("amount")) for p in payments_period
            if safe_str(p.get("payment_type")).upper() in ["CASH", "DOWN_PAYMENT", "LEGACY_PAID"]
        )
        collected_debt = sum(
            safe_float(p.get("amount")) for p in payments_period
            if safe_str(p.get("payment_type")).upper() in ["INSTALLMENT", "UNDO_PAY"]
        )

        expenses_period = [e for e in expenses_all if safe_str(e.get("date")).startswith(period)]
        total_expense = sum(safe_float(e.get('amount')) for e in expenses_period)

        expense_breakdown = {}
        for e in expenses_period:
            cat = safe_str(e.get('category'), 'အထွေထွေ')
            expense_breakdown[cat] = expense_breakdown.get(cat, 0.0) + safe_float(e.get('amount'))

        added_capital = sum(safe_float(c.get('amount')) for c in capital_all if safe_str(c.get("date")).startswith(period))
        total_purchases = sum(safe_float(p.get('total_cost')) for p in purchases_all if safe_str(p.get("date")).startswith(period))

        past_collected = sum(safe_float(p.get('amount')) for p in payments_all if safe_str(p.get("date")) < period)
        past_expense = sum(safe_float(e.get('amount')) for e in expenses_all if safe_str(e.get("date")) < period)
        past_capital = sum(safe_float(c.get('amount')) for c in capital_all if safe_str(c.get("date")) < period)
        past_purchases = sum(safe_float(p.get('total_cost')) for p in purchases_all if safe_str(p.get("date")) < period)

        total_stock = sum(safe_int(i.get('quantity')) * safe_float(i.get('cost_price')) for i in inventory_all)
        total_pending_debt = sum(
            max(0.0, safe_float(s.get('total_price')) - safe_float(s.get('paid_amount')))
            for s in sales_all if safe_str(s.get("status")).upper() == 'PENDING'
        )
        total_bad_debt_all_time = sum(
            max(0.0, safe_float(s.get('total_price')) - safe_float(s.get('paid_amount')))
            for s in sales_all if safe_str(s.get("status")).upper() == 'BAD_DEBT'
        )

        inv_map = {safe_str(i.get('item_name')): safe_float(i.get('cost_price')) for i in db.inventory.find({"user_id": user_id})}
        total_cogs = sum(get_sale_cogs(s, inv_map) for s in sales_period)

        total_sales_value = sum(safe_float(s.get('total_price')) for s in sales_period)
        period_sales_unpaid = sum(max(0.0, safe_float(s.get('total_price')) - safe_float(s.get('paid_amount'))) for s in sales_period)

        net_profit = total_sales_value - total_cogs - total_expense - bad_debt_loss
        profit_status = "🟢 အမြတ်" if net_profit >= 0 else "🔴 အရှုံး"

        opening_balance = past_capital + past_collected - past_expense - past_purchases
        current_month_cashflow = added_capital + total_collected - total_expense - total_purchases
        closing_balance = opening_balance + current_month_cashflow

        exp_breakdown_str = ""
        if expense_breakdown:
            exp_breakdown_str = "\n".join([f"   • {k}: `{v:,.0f}`" for k, v in expense_breakdown.items()])
            exp_breakdown_str = f"\n📂 **အသုံးစရိတ် အသေးစိတ်:**\n{exp_breakdown_str}\n"

        bad_debt_txt = f"\n❌ အကြွေးဆုံး: `{bad_debt_loss:,.0f}` MMK" if bad_debt_loss > 0 else ""

        msg = (
            f"📊 **{period_label} အရှုံးအမြတ်နှင့် လက်ကျန် စာရင်း**\n\n"
            f"🏦 **ယခင်ကာလ လက်ကျန်ငွေ:** `{opening_balance:,.0f}` MMK\n"
            "───────────────────\n"
            f"🛒 အရောင်းပမာဏ: `{total_sales_value:,.0f}` MMK\n"
            f"💵 လက်ဝယ်ငွေဝင် စုစုပေါင်း: `{total_collected:,.0f}` MMK\n"
            f"   • လက်ငင်း/စပေါ်: `{collected_cash_down:,.0f}` | ကြွေးပြန်ရ: `{collected_debt:,.0f}`\n"
            f"📉 ယခုကာလ အရောင်းမှ ကျန်ငွေ: `{period_sales_unpaid:,.0f}` MMK\n"
            f"📦 ရောင်းရပစ္စည်း ရင်းနှီးစရိတ်: `{total_cogs:,.0f}` MMK\n"
            "───────────────────\n"
            f"📥 အရင်းထည့်ငွေ: `{added_capital:,.0f}` MMK\n"
            f"📤 အဝယ်စရိတ်: `{total_purchases:,.0f}` MMK\n"
            f"💸 အသုံးစရိတ်: `{total_expense:,.0f}` MMK\n"
            f"{exp_breakdown_str}{bad_debt_txt}\n"
            "───────────────────\n"
            f"{profit_status} (အသားတင်): `{abs(net_profit):,.0f}` MMK\n"
            f"💰 **နောက်ဆုံး ငွေလက်ကျန်**: `{closing_balance:,.0f}` MMK\n"
            "───────────────────\n"
            f"📦 **Stock တန်ဖိုး:** `{total_stock:,.0f}` MMK\n"
            f"⏳ **စုစုပေါင်း ကြွေးကျန်:** `{total_pending_debt:,.0f}` MMK\n"
            f"❌ **စုစုပေါင်း အကြွေးဆုံး:** `{total_bad_debt_all_time:,.0f}` MMK"
        )
        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {str(e)}")

# ====================================================
# 📁 Excel Export & Restore (RAM သက်သာစေရန် Lazy Import)
# ====================================================
def get_df_from_collection(collection_name, user_id):
    import pandas as pd
    data = list(db[collection_name].find({"user_id": user_id}, {"_id": 0}))
    if not data:
        return pd.DataFrame()
    return pd.DataFrame(data)

async def export_excel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import pandas as pd
    user_id = update.message.from_user.id
    await update.message.reply_text("🔄 Excel ဖိုင်ထုတ်ပေးနေပါသည် ခဏစောင့်ပါ...")
    file_path = f"Shop_Data_{user_id}.xlsx"
    try:
        sales_data = list(db.sales.find({"user_id": user_id, "status": {"$ne": "BAD_DEBT"}}))
        t_sales = sum(safe_float(s.get('total_price')) for s in sales_data)
        t_collected = sum(safe_float(p.get('amount')) for p in db.payments.find({"user_id": user_id}))
        t_pending = sum(
            max(0.0, safe_float(s.get('total_price')) - safe_float(s.get('paid_amount')))
            for s in db.sales.find({"user_id": user_id, "status": "PENDING"})
        )
        t_expense = sum(safe_float(e.get('amount')) for e in db.expenses.find({"user_id": user_id}))
        t_capital = sum(safe_float(c.get('amount')) for c in db.capital.find({"user_id": user_id}))
        t_purchases = sum(safe_float(p.get('total_cost')) for p in db.purchases.find({"user_id": user_id}))
        t_stock = sum(safe_int(i.get('quantity')) * safe_float(i.get('cost_price')) for i in db.inventory.find({"user_id": user_id, "quantity": {"$gt": 0}}))
        final_cash = t_capital + t_collected - t_expense - t_purchases

        df_summary = pd.DataFrame({
            "အကြောင်းအရာ (Description)": ["စုစုပေါင်း အရောင်း", "လက်ဝယ်ငွေဝင် စုစုပေါင်း", "ရရန်ကျန်ငွေ (ကြွေးကျန်)", "ထည့်သွင်းငွေ/အရင်း", "အဝယ်စရိတ်", "အသုံးစရိတ်", "✅ နောက်ဆုံး ငွေလက်ကျန်", "📦 ဆိုင်ရှိ Stock တန်ဖိုး"],
            "ပမာဏ (Amount MMK)": [t_sales, t_collected, t_pending, t_capital, t_purchases, t_expense, final_cash, t_stock]
        })

        sales_rename_map = {
            'id': 'ID', 'customer_name': 'ဝယ်သူအမည်', 'phone_number': 'ဖုန်းနံပါတ်',
            'item_name': 'ပစ္စည်း', 'sale_type': 'အရောင်းအမျိုးအစား', 'total_price': 'စုစုပေါင်းတန်ဖိုး',
            'paid_amount': 'ပေးသွင်းပြီးငွေ', 'cost_total': 'ရင်းနှီးစရိတ်',
            'monthly_payment': 'တစ်လပေးသွင်းငွေ', 'remaining_months': 'ကျန်သောလ',
            'status': 'အခြေအနေ', 'date': 'စရောင်းသည့်ရက်',
            'gift_item': 'လက်ဆောင်', 'last_payment_date': 'နောက်ဆုံးငွေဆပ်ရက်'
        }

        with pd.ExcelWriter(file_path, engine='openpyxl') as writer:
            df_summary.to_excel(writer, sheet_name='Summary (စာရင်းချုပ်)', index=False)
            get_df_from_collection("inventory", user_id).to_excel(writer, sheet_name='Inventory', index=False)

            df_sales_raw = get_df_from_collection("sales", user_id)
            if not df_sales_raw.empty:
                df_sales = df_sales_raw.copy()
                df_sales.rename(columns=sales_rename_map, inplace=True)
                df_sales.to_excel(writer, sheet_name='Sales', index=False)

                df_pending = df_sales_raw[
                    (df_sales_raw['status'] == 'PENDING') &
                    ((df_sales_raw['total_price'].fillna(0) - df_sales_raw['paid_amount'].fillna(0)) > 0)
                ].copy()
                if not df_pending.empty:
                    df_pending['ကျန်ငွေ'] = df_pending['total_price'].fillna(0) - df_pending['paid_amount'].fillna(0)
                    df_pending.rename(columns=sales_rename_map, inplace=True)
                    df_pending.to_excel(writer, sheet_name='Active Debts (ကြွေးကျန်များ)', index=False)

                df_bad = df_sales_raw[df_sales_raw['status'] == 'BAD_DEBT'].copy()
                if not df_bad.empty:
                    df_bad['lost_amount'] = df_bad['total_price'].fillna(0) - df_bad['paid_amount'].fillna(0)
                    df_bad.rename(columns={
                        'id': 'ID', 'customer_name': 'ဝယ်သူအမည်', 'phone_number': 'ဖုန်းနံပါတ်',
                        'item_name': 'ပစ္စည်း', 'total_price': 'စုစုပေါင်းတန်ဖိုး', 'paid_amount': 'ပေးသွင်းပြီးငွေ',
                        'lost_amount': 'ဆုံးရှုံးငွေ (အကြွေးဆုံး)', 'date': 'စရောင်းသည့်ရက်'
                    }, inplace=True)
                    df_bad.to_excel(writer, sheet_name='Bad Debts (အကြွေးဆုံး)', index=False)

            df_payments = get_df_from_collection("payments", user_id)
            if not df_payments.empty:
                df_payments.rename(columns={
                    'id': 'ID', 'sale_id': 'Sale ID', 'customer_name': 'ဝယ်သူအမည်',
                    'amount': 'ပမာဏ', 'payment_type': 'အမျိုးအစား', 'date': 'ရက်စွဲ'
                }, inplace=True)
                df_payments.to_excel(writer, sheet_name='Payments', index=False)

            df_expenses = get_df_from_collection("expenses", user_id)
            if not df_expenses.empty:
                df_expenses.rename(columns={'id': 'ID', 'category': 'အမျိုးအစား', 'title': 'အကြောင်းအရာ', 'amount': 'ပမာဏ', 'date': 'ရက်စွဲ'}, inplace=True)
                df_expenses.to_excel(writer, sheet_name='Expenses', index=False)

            get_df_from_collection("capital", user_id).to_excel(writer, sheet_name='Capital', index=False)

            df_purchases = get_df_from_collection("purchases", user_id)
            if not df_purchases.empty:
                df_purchases.rename(columns={
                    'id': 'ID', 'item_name': 'ပစ္စည်း', 'quantity': 'အရေအတွက်',
                    'total_cost': 'စုစုပေါင်းကျသင့်ငွေ', 'date': 'ရက်စွဲ', 'gift_item': 'လက်ဆောင်ပစ္စည်း', 'gift_quantity': 'လက်ဆောင်အရေအတွက်'
                }, inplace=True)
                df_purchases.to_excel(writer, sheet_name='Purchases', index=False)

        with open(file_path, 'rb') as f:
            await update.message.reply_document(document=f, caption="📊 သင့်စာရင်းများ၊ ငွေဆပ်မှတ်တမ်းနှင့် နောက်ဆုံးငွေလက်ကျန် အချုပ်ပါဝင်သော Excel ဖိုင်ဖြစ်ပါသည်။")
    except Exception as e:
        await update.message.reply_text(f"❌ Excel export Error: {str(e)}")
    finally:
        if os.path.exists(file_path):
            os.remove(file_path)
        gc.collect()

async def handle_excel_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import pandas as pd
    user_id = update.message.from_user.id
    document = update.message.document
    if not document.file_name.endswith('.xlsx'):
        return await update.message.reply_text("❌ `.xlsx` Excel File ကိုသာ ပို့ပေးပါ။")

    status_msg = await update.message.reply_text("🔄 MongoDB သို့ Restore လုပ်နေပါသည်...")
    temp_path = f"temp_restore_{user_id}.xlsx"
    try:
        file = await context.bot.get_file(document.file_id)
        await file.download_to_drive(temp_path)
        xls = pd.ExcelFile(temp_path)

        tables = {
            'Inventory': 'inventory',
            'Sales': 'sales',
            'Payments': 'payments',
            'Expenses': 'expenses',
            'Capital': 'capital',
            'Purchases': 'purchases'
        }

        if 'Sales' in xls.sheet_names and 'Payments' not in xls.sheet_names:
            db.payments.delete_many({"user_id": user_id})

        for sheet_name, coll_name in tables.items():
            if sheet_name not in xls.sheet_names:
                continue
            df = pd.read_excel(xls, sheet_name=sheet_name)
            if df.empty:
                continue

            if "_id" in df.columns:
                df.drop(columns=["_id"], inplace=True)

            if coll_name == 'sales':
                reverse_rename = {
                    'ID': 'id', 'ဝယ်သူအမည်': 'customer_name', 'ဖုန်းနံပါတ်': 'phone_number',
                    'ပစ္စည်း': 'item_name', 'အရောင်းအမျိုးအစား': 'sale_type', 'စုစုပေါင်းတန်ဖိုး': 'total_price',
                    'ပေးသွင်းပြီးငွေ': 'paid_amount', 'ရင်းနှီးစရိတ်': 'cost_total',
                    'တစ်လပေးသွင်းငွေ': 'monthly_payment', 'ကျန်သောလ': 'remaining_months',
                    'အခြေအနေ': 'status', 'စရောင်းသည့်ရက်': 'date',
                    'လက်ဆောင်': 'gift_item', 'နောက်ဆုံးငွေဆပ်ရက်': 'last_payment_date'
                }
                df.rename(columns={k: v for k, v in reverse_rename.items() if k in df.columns}, inplace=True)

            elif coll_name == 'payments':
                reverse_rename_pay = {
                    'ID': 'id', 'Sale ID': 'sale_id', 'ဝယ်သူအမည်': 'customer_name',
                    'ပမာဏ': 'amount', 'အမျိုးအစား': 'payment_type', 'ရက်စွဲ': 'date'
                }
                df.rename(columns={k: v for k, v in reverse_rename_pay.items() if k in df.columns}, inplace=True)

            elif coll_name == 'expenses':
                reverse_rename_exp = {'ID': 'id', 'အမျိုးအစား': 'category', 'အကြောင်းအရာ': 'title', 'ပမာဏ': 'amount', 'ရက်စွဲ': 'date'}
                df.rename(columns={k: v for k, v in reverse_rename_exp.items() if k in df.columns}, inplace=True)

            elif coll_name == 'purchases':
                reverse_rename_pur = {
                    'ID': 'id', 'ပစ္စည်း': 'item_name', 'အရေအတွက်': 'quantity',
                    'စုစုပေါင်းကျသင့်ငွေ': 'total_cost', 'ရက်စွဲ': 'date',
                    'လက်ဆောင်ပစ္စည်း': 'gift_item', 'လက်ဆောင်အရေအတွက်': 'gift_quantity'
                }
                df.rename(columns={k: v for k, v in reverse_rename_pur.items() if k in df.columns}, inplace=True)

            records = df.to_dict(orient='records')
            cleaned_records = []

            for idx, rec in enumerate(records, start=1):
                if coll_name == 'inventory':
                    item_name = safe_str(rec.get('item_name'))
                    if not item_name:
                        continue
                    cleaned_records.append({
                        "user_id": user_id,
                        "item_name": item_name,
                        "quantity": safe_int(rec.get('quantity'), 0),
                        "cost_price": safe_float(rec.get('cost_price'), 0.0)
                    })
                elif coll_name == 'sales':
                    total_p = safe_float(rec.get('total_price'), 0.0)
                    paid_a = safe_float(rec.get('paid_amount'), 0.0)
                    st = safe_str(rec.get('status'), 'PAID').upper()
                    if st != 'BAD_DEBT' and paid_a >= total_p:
                        st = 'PAID'
                    rem_m = 0 if st == 'PAID' else safe_int(rec.get('remaining_months'), 0)
                    raw_cost = rec.get('cost_total')
                    cost_val = None if (raw_cost is None or (isinstance(raw_cost, float) and math.isnan(raw_cost))) else safe_float(raw_cost, 0.0)
                    cleaned_records.append({
                        "id": safe_int(rec.get('id'), idx),
                        "user_id": user_id,
                        "customer_name": safe_str(rec.get('customer_name')),
                        "item_name": safe_str(rec.get('item_name')),
                        "sale_type": safe_str(rec.get('sale_type'), 'CASH').upper(),
                        "total_price": total_p,
                        "paid_amount": paid_a,
                        "cost_total": cost_val,
                        "monthly_payment": safe_float(rec.get('monthly_payment'), 0.0),
                        "remaining_months": rem_m,
                        "status": st,
                        "date": safe_str(rec.get('date')),
                        "gift_item": safe_str(rec.get('gift_item')),
                        "last_payment_date": safe_str(rec.get('last_payment_date')),
                        "phone_number": clean_phone(rec.get('phone_number'))
                    })
                elif coll_name == 'payments':
                    cleaned_records.append({
                        "id": safe_int(rec.get('id'), idx),
                        "user_id": user_id,
                        "sale_id": safe_int(rec.get('sale_id'), 0),
                        "customer_name": safe_str(rec.get('customer_name')),
                        "amount": safe_float(rec.get('amount'), 0.0),
                        "payment_type": safe_str(rec.get('payment_type'), 'INSTALLMENT').upper(),
                        "date": safe_str(rec.get('date'))
                    })
                elif coll_name == 'expenses':
                    cleaned_records.append({
                        "id": safe_int(rec.get('id'), idx),
                        "user_id": user_id,
                        "category": safe_str(rec.get('category'), 'အထွေထွေ'),
                        "title": safe_str(rec.get('title')),
                        "amount": safe_float(rec.get('amount'), 0.0),
                        "date": safe_str(rec.get('date'))
                    })
                elif coll_name == 'capital':
                    cleaned_records.append({
                        "id": safe_int(rec.get('id'), idx),
                        "user_id": user_id,
                        "amount": safe_float(rec.get('amount'), 0.0),
                        "date": safe_str(rec.get('date'))
                    })
                elif coll_name == 'purchases':
                    cleaned_records.append({
                        "id": safe_int(rec.get('id'), idx),
                        "user_id": user_id,
                        "item_name": safe_str(rec.get('item_name')),
                        "quantity": safe_int(rec.get('quantity'), 0),
                        "total_cost": safe_float(rec.get('total_cost'), 0.0),
                        "date": safe_str(rec.get('date')),
                        "gift_item": safe_str(rec.get('gift_item')),
                        "gift_quantity": safe_int(rec.get('gift_quantity'), 0)
                    })

            db[coll_name].delete_many({"user_id": user_id})
            if cleaned_records:
                db[coll_name].insert_many(cleaned_records)

        sync_and_clean_db()

        await status_msg.edit_text("✅ **Excel File မှ စာရင်းများကို MongoDB သို့ အောင်မြင်စွာ Restore လုပ်ပြီး ID Counter နှင့် Payments များကို ညှိပြီးပါပြီ!**", parse_mode="Markdown")
    except Exception as e:
        await status_msg.edit_text(f"❌ Error: {str(e)}")
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        gc.collect()

# ====================================================
# 🔄 Delete Helpers & Callbacks
# ====================================================
async def refresh_del_sale_menu(update, user_id, msg=""):
    query = update.callback_query
    rows = list(db.sales.find({"user_id": user_id}).sort("id", -1).limit(10))
    prefix = f"{msg}\n\n" if msg else ""
    if not rows:
        keyboard = [[InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")]]
        return await query.edit_message_text(f"{prefix}🎉 ဖျက်စရာ အရောင်းစာရင်း မရှိတော့ပါ။", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")
    keyboard = [[InlineKeyboardButton(f"ID:{r['id']} | {r['customer_name']} ({r['item_name']})", callback_data=f"do_del_sale_{r['id']}")] for r in rows]
    keyboard.append([InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")])
    await query.edit_message_text(f"{prefix}🗑️ **ဖျက်လိုသော အရောင်းစာရင်းကို ရွေးပါ:**", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")

async def refresh_del_pur_menu(update, user_id, msg=""):
    query = update.callback_query
    rows = list(db.purchases.find({"user_id": user_id}).sort("id", -1).limit(10))
    prefix = f"{msg}\n\n" if msg else ""
    if not rows:
        keyboard = [[InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")]]
        return await query.edit_message_text(f"{prefix}🎉 ဖျက်စရာ အဝယ်စာရင်း မရှိတော့ပါ။", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")
    keyboard = [[InlineKeyboardButton(f"ID:{r['id']} | {r['item_name']} ({r['quantity']}ခု)", callback_data=f"do_del_pur_{r['id']}")] for r in rows]
    keyboard.append([InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")])
    await query.edit_message_text(f"{prefix}🗑️ **နောက်ဆုံး အဝယ်စာရင်းများ:**", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")

async def refresh_del_exp_menu(update, user_id, msg=""):
    query = update.callback_query
    rows = list(db.expenses.find({"user_id": user_id}).sort("id", -1).limit(10))
    prefix = f"{msg}\n\n" if msg else ""
    if not rows:
        keyboard = [[InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")]]
        return await query.edit_message_text(f"{prefix}🎉 ဖျက်စရာ အသုံးစရိတ်စာရင်း မရှိတော့ပါ။", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")
    keyboard = [[InlineKeyboardButton(f"ID:{r['id']} | {r['category']} ({r['title']}) - {safe_float(r.get('amount')):,.0f}", callback_data=f"do_del_exp_{r['id']}")] for r in rows]
    keyboard.append([InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")])
    await query.edit_message_text(f"{prefix}🗑️ **နောက်ဆုံး အသုံးစရိတ်စာရင်းများ:**", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")

async def refresh_del_stock_menu(update, user_id, msg=""):
    query = update.callback_query
    rows = list(db.inventory.find({"user_id": user_id}))
    prefix = f"{msg}\n\n" if msg else ""
    if not rows:
        keyboard = [[InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")]]
        return await query.edit_message_text(f"{prefix}🎉 ဖျက်စရာ Stock ပစ္စည်း မရှိတော့ပါ။", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")
    keyboard = [[InlineKeyboardButton(f"📦 {r['item_name']}", callback_data=f"do_del_stock_{r['item_name']}")] for r in rows]
    keyboard.append([InlineKeyboardButton("🔙 နောက်သို့", callback_data="cancel_action")])
    await query.edit_message_text(f"{prefix}🗑️ **ဖျက်လိုသော Stock ပစ္စည်းကို ရွေးပါ:**", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")

async def main_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    await query.answer()
    data = query.data

    if data.startswith("stock_page_"):
        await send_stock_page(update, context, user_id, page=int(data.split("_")[2]), is_callback=True)
    elif data.startswith("list_page_"):
        await send_list_page(update, context, user_id, page=int(data.split("_")[2]), is_callback=True)
    elif data.startswith("bad_debt_page_"):
        await send_bad_debt_page(update, context, user_id, page=int(data.split("_")[3]), is_callback=True)
    elif data.startswith("overdue_"):
        parts = data.split("_")
        await send_overdue_page(update, context, user_id, mode=parts[1], page=int(parts[2]), is_callback=True)
    elif data.startswith("paid_list_"):
        parts = data.split("_")
        await send_paid_list_page(update, context, user_id, period=parts[2], page=int(parts[3]), is_callback=True)

    elif data == "confirm_reset_all":
        for collection in ["inventory", "sales", "payments", "expenses", "capital", "purchases"]:
            db[collection].delete_many({"user_id": user_id})
        await query.edit_message_text("💥 **စာရင်း အားလုံးကို ဖျက်ပစ်ပြီးပါပြီ!**", parse_mode="Markdown")
    elif data == "cancel_action":
        await query.edit_message_text("❌ လုပ်ဆောင်ချက်ကို ပယ်ဖျက်လိုက်ပါပြီ။")
    elif data == "guide_edit":
        await query.edit_message_text("✏️ **စာရင်းပြင်ရန်:** မှားယွင်းသော စာရင်းကို ဖျက်ပြီးအသစ်ပြန်သွင်းပါ သို့မဟုတ် Excel ဖြင့် ပြင်ဆင် Restore လုပ်ပါ။", parse_mode="Markdown")
    elif data == "guide_undo_pay":
        await query.edit_message_text("⏪ **ငွေသွင်းမှားတာ ပြန်နှုတ်ရန်:**\n`/undo_pay <ID> | <ပမာဏ>` ဟု ရိုက်ပါ။", parse_mode="Markdown")

    elif data == "menu_del_sale": await refresh_del_sale_menu(update, user_id)
    elif data == "menu_del_purchase": await refresh_del_pur_menu(update, user_id)
    elif data == "menu_del_expense": await refresh_del_exp_menu(update, user_id)
    elif data == "menu_del_stock": await refresh_del_stock_menu(update, user_id)

    elif data.startswith("do_del_sale_"):
        sale_id = int(data.split("_")[3])
        sale = db.sales.find_one({"user_id": user_id, "id": sale_id})
        if sale:
            db.sales.delete_one({"user_id": user_id, "id": sale_id})
            db.payments.delete_many({"user_id": user_id, "sale_id": sale_id})
            restore_sale_stock(user_id, sale.get('item_name'), multiplier=1)
            if sale.get('gift_item'):
                restore_sale_stock(user_id, sale.get('gift_item'), multiplier=1)
            await refresh_del_sale_menu(update, user_id, msg=f"✅ ID `{sale_id}` အရောင်းစာရင်းနှင့် ငွေဆပ်မှတ်တမ်း ဖျက်ပြီး Stock ပြန်ပေါင်းပြီးပါပြီ။")
        else:
            await refresh_del_sale_menu(update, user_id, msg="❌ စာရင်းရှာမတွေ့ပါ။")

    elif data.startswith("do_del_pur_"):
        pur_id = int(data.split("_")[3])
        pur = db.purchases.find_one({"user_id": user_id, "id": pur_id})
        if pur:
            db.purchases.delete_one({"user_id": user_id, "id": pur_id})
            db.inventory.update_one({"user_id": user_id, "item_name": pur['item_name']}, {"$inc": {"quantity": -safe_int(pur.get('quantity'))}})
            gift_item_val = safe_str(pur.get('gift_item'))
            if gift_item_val:
                if "(" in gift_item_val and ")" in gift_item_val:
                    restore_sale_stock(user_id, gift_item_val, multiplier=-1)
                elif ":" in gift_item_val:
                    for g in parse_multi_items(gift_item_val):
                        db.inventory.update_one({"user_id": user_id, "item_name": g['name']}, {"$inc": {"quantity": -g['qty']}})
                elif safe_int(pur.get('gift_quantity')) > 0:
                    db.inventory.update_one({"user_id": user_id, "item_name": gift_item_val}, {"$inc": {"quantity": -safe_int(pur.get('gift_quantity'))}})
            await refresh_del_pur_menu(update, user_id, msg=f"✅ ID `{pur_id}` အဝယ်စာရင်း ဖျက်ပြီး Stock မှ ပြန်နှုတ်ပြီးပါပြီ။")
        else:
            await refresh_del_pur_menu(update, user_id, msg="❌ စာရင်းရှာမတွေ့ပါ။")

    elif data.startswith("do_del_exp_"):
        exp_id = int(data.split("_")[3])
        db.expenses.delete_one({"user_id": user_id, "id": exp_id})
        await refresh_del_exp_menu(update, user_id, msg="✅ အသုံးစရိတ် ဖျက်ပြီးပါပြီ။")

    elif data.startswith("do_del_stock_"):
        item_name = data.replace("do_del_stock_", "")
        db.inventory.delete_one({"user_id": user_id, "item_name": item_name})
        await refresh_del_stock_menu(update, user_id, msg=f"✅ Stock ပစ္စည်း `{item_name}` ကို ဖျက်လိုက်ပါပြီ။")

# ====================================================
# 🎛️ Message Handling (Button Clicks / Fallbacks)
# ====================================================
async def handle_button_clicks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    user_id = update.message.from_user.id

    match = re.search(r'(/[\w_]+)\s*(.*)', text)
    if match and not text.startswith("/"):
        cmd = match.group(1)
        args_text = match.group(2)
        context.args = args_text.split()

        if cmd == "/pay": return await pay(update, context)
        elif cmd == "/undo_pay": return await undo_pay(update, context)
        elif cmd == "/history": return await payment_history(update, context)
        elif cmd == "/paid_list": return await paid_list(update, context)
        elif cmd == "/daily": return await daily_report(update, context)
        elif cmd == "/overdue": return await overdue_list(update, context)
        elif cmd == "/buy": return await buy(update, context)
        elif cmd == "/sell_cash": return await sell_cash(update, context)
        elif cmd == "/sell_installment": return await sell_installment(update, context)
        elif cmd == "/expense": return await add_expense(update, context)
        elif cmd == "/add_stock": return await add_stock(update, context)
        elif cmd == "/add_credit": return await add_credit(update, context)
        elif cmd == "/bad_debt": return await mark_bad_debt(update, context)
        elif cmd == "/undo_bad_debt": return await undo_bad_debt(update, context)
        elif cmd == "/search": return await search_customer(update, context)
        elif cmd == "/search_all": return await search_customer_all(update, context)

    if text == "📦 ဝယ်ယူမည်":
        await update.message.reply_text("💡 **အောက်ပါအတိုင်း ရိုက်ပါ -**\n\n`/buy ပစ္စည်း : အရေအတွက် : ဝယ်ဈေး | Deliခ | လက်ဆောင်၁ | လက်ဆောင်၂`", parse_mode="Markdown")
    elif text == "💸 အသုံးစရိတ်":
        await update.message.reply_text("💡 **အောက်ပါအတိုင်း ရိုက်ပါ -**\n\n`/expense အမျိုးအစား | အကြောင်းအရာ | ပမာဏ`", parse_mode="Markdown")
    elif text == "💵 လက်ငင်းရောင်း":
        await update.message.reply_text(f"{get_available_stock_info(user_id)}\n\n💡 **အောက်ပါအတိုင်း ရိုက်ပါ -**\n\n`/sell_cash ဝယ်သူ | ပစ္စည်း : အရေအတွက် : ရောင်းဈေး | ဖုန်း | လက်ဆောင်၁ | လက်ဆောင်၂`", parse_mode="Markdown")
    elif text == "⏳ ကြွေးရောင်း":
        await update.message.reply_text(f"{get_available_stock_info(user_id)}\n\n💡 **အောက်ပါအတိုင်း ရိုက်ပါ -**\n\n`/sell_installment ဝယ်သူ | ပစ္စည်း | စပေါ်ငွေ | ကျန်သောလ | ၁လပေး | ဖုန်း | လက်ဆောင်၁ | လက်ဆောင်၂`", parse_mode="Markdown")
    elif text == "🔍 ဝယ်သူရှာရန်":
        await update.message.reply_text("🔍 **ရှာရန် -**\n`/search ဝယ်သူနာမည်` (ကြွေးကျန်များသာ)\n`/search_all ဝယ်သူနာမည်` (ငွေကျေပြီးသားပါ)\n`/history ID` (ငွေဆပ်မှတ်တမ်း)", parse_mode="Markdown")
    elif text == "📈 လချုပ်/နှစ်ချုပ်":
        await update.message.reply_text("📈 **စာရင်းကြည့်ရန် -**\n`/report` သို့မဟုတ် `/report 2026-12`", parse_mode="Markdown")
    elif text == "📅 နေ့ချုပ်စာရင်း":
        context.args = []
        await daily_report(update, context)
    elif text == "⏰ ရက်ကျော်စာရင်း":
        await send_overdue_page(update, context, user_id, mode="30", page=0, is_callback=False)
    elif text == "✅ ဒီလဆပ်ပြီးစာရင်း":
        await send_paid_list_page(update, context, user_id, period=None, page=0, is_callback=False)
    elif text == "📊 လက်ကျန် Stock": await stock(update, context)
    elif text == "⏳ ကြွေးကျန်သူများ": await list_pending(update, context)
    elif text == "❌ အကြွေးဆုံး":
        await send_bad_debt_page(update, context, user_id, page=0, is_callback=False)
        await update.message.reply_text("💡 **အကြွေးဆုံးသတ်မှတ်ရန် -**\n`/bad_debt Sale_ID`", parse_mode="Markdown")
    elif text == "📁 Excel Backup": await export_excel(update, context)
    elif text == "📥 Excel Restore":
        await update.message.reply_text("📥 Excel ဖိုင် (ဖိုင်ဟောင်း/ဖိုင်သစ်) ကို ဤ Chat ထဲသို့ တိုက်ရိုက် ပို့ပေးပါ။")
    elif text in ["🗑️ စာရင်းဖျက်", "🗑️/✏️ ဖျက်/ပြင်"]:
        keyboard = [
            [InlineKeyboardButton("📝 အရောင်းစာရင်း ဖျက်မည်", callback_data="menu_del_sale")],
            [InlineKeyboardButton("🛒 အဝယ်စာရင်း ဖျက်မည်", callback_data="menu_del_purchase")],
            [InlineKeyboardButton("💸 အသုံးစရိတ် ဖျက်မည်", callback_data="menu_del_expense")],
            [InlineKeyboardButton("📦 Stock ပစ္စည်း ဖျက်မည်", callback_data="menu_del_stock")],
            [InlineKeyboardButton("⏪ ငွေသွင်းမှားတာ ပြန်နှုတ်မည်", callback_data="guide_undo_pay")],
            [InlineKeyboardButton("💥 စာရင်းအားလုံး ဖျက်မည်", callback_data="confirm_reset_all")]
        ]
        await update.message.reply_text("🗑️/✏️ **ဖျက်လိုသည့် အမျိုးအစားကို ရွေးပါ:**", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")
    elif text == "💰 ငွေဆပ်မည်":
        await update.message.reply_text("💡 **ငွေဆပ်ရန် အောက်ပါအတိုင်း ရိုက်ထည့်ပါ -**\n\n`/pay ID | ပမာဏ`\n(ဥပမာ - `/pay 10 | 50000`)\n\n📜 ငွေဆပ်မှတ်တမ်းကြည့်ရန် - `/history 10`\n✅ ဒီလဆပ်ပြီးစာရင်း - `/paid_list`", parse_mode="Markdown")
    elif text == "📜 Command ကြည့်ရန်": await show_commands(update, context)
    elif text == "💵 ငွေလက်ကျန်": await update.message.reply_text("💵 **ထည့်ရန် -**\n`/add_balance ပမာဏ`", parse_mode="Markdown")
    elif text == "⏳ ကြွေးလက်ကျန်": await update.message.reply_text("⏳ **စာရင်းသွင်းရန် -**\n`/add_credit ဝယ်သူ | ပစ္စည်း | အကြွေးစုစုပေါင်း | တစ်လပေး | ဖုန်း`", parse_mode="Markdown")
    elif text == "📦 Stock အဟောင်း": await update.message.reply_text("📦 **ထည့်ရန် -**\n`/add_stock ပစ္စည်း | အရေအတွက် | ဝယ်ဈေး`", parse_mode="Markdown")


def main():
    # 1. Render Port bind မြန်စေရန် Flask နှင့် Auto-Ping ကို အရင်စမည်
    threading.Thread(target=run_flask, daemon=True).start()
    threading.Thread(target=auto_ping, daemon=True).start()

    # 2. DB Index & Sync လုပ်မည်
    init_db()

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("command", show_commands))
    app.add_handler(CommandHandler("search", search_customer))
    app.add_handler(CommandHandler("search_all", search_customer_all))
    app.add_handler(CommandHandler("history", payment_history))
    app.add_handler(CommandHandler("paid_list", paid_list))
    app.add_handler(CommandHandler("daily", daily_report))
    app.add_handler(CommandHandler("overdue", overdue_list))
    app.add_handler(CommandHandler("add_balance", add_balance))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("expense", add_expense))
    app.add_handler(CommandHandler("add_stock", add_stock))
    app.add_handler(CommandHandler("add_credit", add_credit))
    app.add_handler(CommandHandler("sell_cash", sell_cash))
    app.add_handler(CommandHandler("sell_installment", sell_installment))
    app.add_handler(CommandHandler("pay", pay))
    app.add_handler(CommandHandler("undo_pay", undo_pay))
    app.add_handler(CommandHandler("bad_debt", mark_bad_debt))
    app.add_handler(CommandHandler("undo_bad_debt", undo_bad_debt))
    app.add_handler(CommandHandler("stock", stock))
    app.add_handler(CommandHandler("list", list_pending))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("monthly_report", report))
    app.add_handler(CommandHandler("export", export_excel))

    app.add_handler(CallbackQueryHandler(main_callback_handler))
    app.add_handler(MessageHandler(filters.Document.MimeType("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"), handle_excel_upload))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_button_clicks))

    print("Bot is running with MongoDB...", flush=True)
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()
