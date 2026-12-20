# -*- coding: utf-8 -*-
"""نظام HR المتكامل - Cloud ERP v3.0 (نسخة مدمجة كاملة)"""
import streamlit as st
import psycopg2
import pandas as pd
import hashlib
import hmac
import io
import os
import re
import math
import time as _time
import warnings
from contextlib import contextmanager
from datetime import datetime, date, timedelta, time
from zoneinfo import ZoneInfo
from fpdf import FPDF
import arabic_reshaper
from bidi.algorithm import get_display
import plotly.express as px
import plotly.graph_objects as go
from streamlit_js_eval import get_geolocation
import requests
import json

warnings.filterwarnings("ignore", category=UserWarning)

# ==================== الثوابت ====================
CAIRO_TZ = ZoneInfo("Africa/Cairo")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
BALANCE_LEAVES = ("إجازة اعتيادية", "إجازة عارضة")
LEAVE_TYPES = ["إجازة اعتيادية", "إجازة عارضة", "إجازة مرضية", "إجازة بدون أجر"]
DEPARTMENTS = ["تكنولوجيا المعلومات", "المبيعات", "المالية", "الموارد البشرية", "العمليات"]
MAX_LOGIN_ATTEMPTS = 5
LOCK_SECONDS = 300
MAX_LOAN_RATIO = 0.5

DEFAULT_CHART_OF_ACCOUNTS = {
    "salary_expense": {"code": "5100", "name": "مصروفات الرواتب"},
    "salary_payable": {"code": "2100", "name": "رواتب مستحقة الدفع"},
    "insurance_expense": {"code": "5110", "name": "مصروفات التأمينات"},
    "insurance_payable": {"code": "2110", "name": "تأمينات مستحقة"},
    "tax_payable": {"code": "2120", "name": "ضرائب مستحقة"},
    "loan_receivable": {"code": "1300", "name": "سلف موظفين"},
    "bonus_expense": {"code": "5120", "name": "مصروفات المكافآت"},
    "overtime_expense": {"code": "5130", "name": "مصروفات الإضافي"},
    "deductions_income": {"code": "4100", "name": "إيرادات الخصومات"},
}

# ==================== دوال مساعدة ====================
def now_cairo():
    return datetime.now(CAIRO_TZ).replace(tzinfo=None)

def today_cairo():
    return now_cairo().date()

def hash_password(password):
    salt = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"pbkdf2${salt.hex()}${h.hex()}"

def verify_password(password, stored):
    if stored.startswith("pbkdf2$"):
        try:
            _, salt, h = stored.split("$")
            calc = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
            return hmac.compare_digest(calc, h)
        except Exception:
            return False
    return hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)

def is_legacy_hash(stored):
    return not stored.startswith("pbkdf2$")

def format_ar(text):
    return get_display(arabic_reshaper.reshape(str(text)))

def calculate_distance_meters(lat1, lon1, lat2, lon2):
    R = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return round(R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a)), 1)

def get_shift_duration_hours(start_str, end_str):
    t1 = datetime.strptime(start_str, "%H:%M")
    t2 = datetime.strptime(end_str, "%H:%M")
    if t2 <= t1:
        t2 += timedelta(days=1)
    return round((t2 - t1).total_seconds() / 3600.0, 2)

def flash(msg, kind="success"):
    st.session_state["_flash"] = (kind, msg)

def show_flash():
    f = st.session_state.pop("_flash", None)
    if f:
        getattr(st, f[0])(f[1])

def audit_log(conn, user_id, action, details=""):
    try:
        with tx(conn) as c:
            c.execute("INSERT INTO audit_logs (user_id, action, details, created_at) VALUES (%s,%s,%s,%s)",
                      (user_id, action, details, str(now_cairo())))
    except Exception:
        pass

# ==================== قاعدة البيانات ====================
def get_connection():
    return psycopg2.connect(st.secrets["DATABASE_URL"])

@contextmanager
def tx(conn):
    cur = conn.cursor()
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()

def q(conn, sql, params=None):
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)
    finally:
        cur.close()

def scalar(conn, sql, params=None, default=0):
    df = q(conn, sql, params)
    if df.empty or pd.isna(df.iloc[0, 0]):
        return default
    return df.iloc[0, 0]

def init_db():
    conn = get_connection()
    try:
        with tx(conn) as c:
            # الجداول الأساسية
            c.execute('''CREATE TABLE IF NOT EXISTS shifts (
                id SERIAL PRIMARY KEY, shift_name TEXT NOT NULL,
                start_time TEXT NOT NULL, end_time TEXT NOT NULL,
                grace_minutes INTEGER DEFAULT 15, is_overnight INTEGER DEFAULT 0)''')
            c.execute('''CREATE TABLE IF NOT EXISTS employees (
                id SERIAL PRIMARY KEY, name TEXT NOT NULL, department TEXT NOT NULL,
                position TEXT NOT NULL, base_salary DOUBLE PRECISION NOT NULL,
                hire_date TEXT NOT NULL, leave_balance INTEGER DEFAULT 21,
                shift_id INTEGER DEFAULT 1 REFERENCES shifts(id),
                status TEXT DEFAULT 'نشط',
                fingerprint_code TEXT UNIQUE,
                phone TEXT, telegram_id TEXT, email TEXT)''')
            c.execute('''CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL, role TEXT NOT NULL,
                emp_id INTEGER REFERENCES employees(id))''')
            c.execute('''CREATE TABLE IF NOT EXISTS attendance (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id),
                shift_date TEXT NOT NULL, check_in_ts TEXT, check_out_ts TEXT,
                late_minutes INTEGER DEFAULT 0, worked_hours DOUBLE PRECISION DEFAULT 0.0,
                overtime_hours DOUBLE PRECISION DEFAULT 0.0, status TEXT NOT NULL,
                latitude DOUBLE PRECISION, longitude DOUBLE PRECISION,
                distance_meters DOUBLE PRECISION, source TEXT DEFAULT 'web')''')
            c.execute('''CREATE TABLE IF NOT EXISTS company_settings (
                id INTEGER PRIMARY KEY, office_lat DOUBLE PRECISION NOT NULL,
                office_lon DOUBLE PRECISION NOT NULL,
                allowed_radius_meters DOUBLE PRECISION NOT NULL,
                overtime_multiplier DOUBLE PRECISION DEFAULT 1.5,
                api_token TEXT, fingerprint_sync_enabled INTEGER DEFAULT 0)''')
            c.execute('''CREATE TABLE IF NOT EXISTS leave_requests (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id),
                leave_type TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
                days_count INTEGER NOT NULL, reason TEXT,
                status TEXT DEFAULT 'قيد المراجعة', created_at TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS loans (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id),
                total_amount DOUBLE PRECISION NOT NULL, installments INTEGER NOT NULL,
                monthly_installment DOUBLE PRECISION NOT NULL,
                remaining_amount DOUBLE PRECISION NOT NULL, reason TEXT,
                status TEXT DEFAULT 'قيد المراجعة', created_at TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS payroll (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id),
                month_year TEXT NOT NULL, base_salary DOUBLE PRECISION,
                bonus DOUBLE PRECISION DEFAULT 0, overtime_hours DOUBLE PRECISION DEFAULT 0,
                overtime_pay DOUBLE PRECISION DEFAULT 0, late_minutes INTEGER DEFAULT 0,
                late_deduction DOUBLE PRECISION DEFAULT 0, unpaid_days INTEGER DEFAULT 0,
                absence_deduction DOUBLE PRECISION DEFAULT 0,
                loan_deduction DOUBLE PRECISION DEFAULT 0,
                manual_deductions DOUBLE PRECISION DEFAULT 0,
                insurance DOUBLE PRECISION DEFAULT 0, tax DOUBLE PRECISION DEFAULT 0,
                net_salary DOUBLE PRECISION)''')
            c.execute('''CREATE TABLE IF NOT EXISTS performance_reviews (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id),
                review_year INTEGER NOT NULL, kpi_score INTEGER NOT NULL,
                quality_score INTEGER NOT NULL, attendance_score INTEGER NOT NULL,
                teamwork_score INTEGER NOT NULL, total_score INTEGER NOT NULL,
                rating TEXT NOT NULL, salary_increase_pct DOUBLE PRECISION DEFAULT 0,
                comments TEXT, review_date TEXT NOT NULL)''')

            # جداول البصمة
            c.execute('''CREATE TABLE IF NOT EXISTS fingerprint_logs (
                id SERIAL PRIMARY KEY, device_sn TEXT NOT NULL,
                employee_code TEXT, emp_id INTEGER REFERENCES employees(id),
                punch_time TEXT NOT NULL, punch_type INTEGER,
                raw_data TEXT, synced_at TEXT NOT NULL, processed INTEGER DEFAULT 0)''')
            c.execute('''CREATE TABLE IF NOT EXISTS fingerprint_devices (
                id SERIAL PRIMARY KEY, device_name TEXT NOT NULL,
                device_sn TEXT UNIQUE NOT NULL, device_ip TEXT,
                location TEXT, status TEXT DEFAULT 'نشط',
                last_seen TEXT, created_at TEXT NOT NULL)''')

            # جداول الإشعارات
            c.execute('''CREATE TABLE IF NOT EXISTS notification_logs (
                id SERIAL PRIMARY KEY, channel TEXT NOT NULL,
                recipient TEXT NOT NULL, subject TEXT,
                status TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS notification_settings (
                id INTEGER PRIMARY KEY, whatsapp_enabled INTEGER DEFAULT 0,
                telegram_enabled INTEGER DEFAULT 0, email_enabled INTEGER DEFAULT 0,
                admin_phone TEXT, admin_telegram_id TEXT, admin_email TEXT)''')

            # جداول Webhooks
            c.execute('''CREATE TABLE IF NOT EXISTS webhooks (
                id SERIAL PRIMARY KEY, event_type TEXT NOT NULL,
                url TEXT NOT NULL, secret TEXT,
                is_active INTEGER DEFAULT 1, created_at TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS webhook_logs (
                id SERIAL PRIMARY KEY, event_type TEXT NOT NULL,
                url TEXT NOT NULL, status_code INTEGER,
                error TEXT, created_at TEXT NOT NULL)''')

            # سجل التدقيق
            c.execute('''CREATE TABLE IF NOT EXISTS audit_logs (
                id SERIAL PRIMARY KEY, user_id INTEGER,
                action TEXT NOT NULL, details TEXT, created_at TEXT NOT NULL)''')

            # فهارس
            c.execute("CREATE INDEX IF NOT EXISTS idx_att_emp_date ON attendance(emp_id, shift_date)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_pay_emp_month ON payroll(emp_id, month_year)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_fp_emp ON fingerprint_logs(emp_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_fp_device ON fingerprint_logs(device_sn)")

            # بيانات أولية
            c.execute("SELECT id FROM shifts LIMIT 1")
            if not c.fetchone():
                c.execute("INSERT INTO shifts VALUES (DEFAULT,'الوردية الصباحية','09:00','17:00',15,0)")
                c.execute("INSERT INTO shifts VALUES (DEFAULT,'الوردية المسائية','15:00','23:00',15,0)")
                c.execute("INSERT INTO shifts VALUES (DEFAULT,'الوردية الليلية','22:00','06:00',15,1)")

            c.execute("SELECT id FROM users WHERE username='admin'")
            if not c.fetchone():
                init_pw = st.secrets.get("ADMIN_PASSWORD", "admin123")
                c.execute("INSERT INTO users VALUES (DEFAULT,%s,%s,%s,%s)",
                          ("admin", hash_password(init_pw), "مدير", None))

            c.execute("SELECT id FROM company_settings WHERE id=1")
            if not c.fetchone():
                token = os.urandom(24).hex()
                c.execute("INSERT INTO company_settings VALUES (1,30.0444,31.2357,100.0,1.5,%s,0)", (token,))

            c.execute("SELECT id FROM notification_settings WHERE id=1")
            if not c.fetchone():
                c.execute("INSERT INTO notification_settings VALUES (1,0,0,0,NULL,NULL,NULL)")
    finally:
        conn.close()

    conn = get_connection()
    try:
        with tx(conn) as c:
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_payroll_emp_month ON payroll(emp_id, month_year)")
    except Exception:
        pass
    finally:
        conn.close()

if "db_initialized" not in st.session_state:
    try:
        init_db()
        st.session_state.db_initialized = True
    except Exception as e:
        st.error(f"خطأ في الاتصال بقاعدة البيانات: {e}")
        st.stop()

# ==================== حسابات الرواتب ====================
def valid_month(m):
    return bool(MONTH_RE.match(m or ""))

def get_monthly_attendance_metrics(conn, emp_id, month_year):
    unpaid = int(scalar(conn,
        "SELECT COUNT(*) FROM attendance WHERE emp_id=%s AND LEFT(shift_date,7)=%s AND status IN ('غائب','إجازة بدون أجر')",
        (emp_id, month_year)))
    r = q(conn, "SELECT COALESCE(SUM(late_minutes),0) AS lm, COALESCE(SUM(overtime_hours),0) AS ot FROM attendance WHERE emp_id=%s AND LEFT(shift_date,7)=%s",
          (emp_id, month_year)).iloc[0]
    return unpaid, int(r["lm"]), float(r["ot"])

def get_active_loan_installment(conn, emp_id):
    res = q(conn, "SELECT id, monthly_installment, remaining_amount FROM loans WHERE emp_id=%s AND status='نشط' AND remaining_amount>0", (emp_id,))
    total, updates = 0.0, []
    for _, r in res.iterrows():
        ded = min(float(r["monthly_installment"]), float(r["remaining_amount"]))
        total += ded
        updates.append((int(r["id"]), ded))
    return round(total, 2), updates

def calculate_payroll_deductions(base_salary, total_additions, total_time_deductions):
    insurance = round(base_salary * 0.11, 2)
    taxable = max(0.0, (base_salary + total_additions) - insurance - total_time_deductions)
    if taxable <= 3333:
        tax = 0.0
    elif taxable <= 5000:
        tax = (taxable - 3333) * 0.10
    elif taxable <= 10000:
        tax = 1667 * 0.10 + (taxable - 5000) * 0.15
    else:
        tax = 1667 * 0.10 + 5000 * 0.15 + (taxable - 10000) * 0.20
    return insurance, round(tax, 2)

def compute_payroll(conn, emp, month, bonus=0.0, manual=0.0, ot_mult=1.5):
    base = float(emp["base_salary"])
    sid = emp["shift_id"]
    shift_hrs = 8.0
    if sid is not None and not pd.isna(sid):
        sh = q(conn, "SELECT start_time, end_time FROM shifts WHERE id=%s", (int(sid),))
        if not sh.empty:
            shift_hrs = get_shift_duration_hours(sh.iloc[0]["start_time"], sh.iloc[0]["end_time"])
    hourly = base / (30.0 * shift_hrs)
    e_id = int(emp["id"])
    unpaid, late_m, ot_h = get_monthly_attendance_metrics(conn, e_id, month)
    abs_ded = round(unpaid * (base / 30.0), 2)
    late_ded = round(late_m * hourly / 60.0, 2)
    ot_pay = round(ot_h * hourly * ot_mult, 2)
    loan_ded, loan_updates = get_active_loan_installment(conn, e_id)
    ins, tax = calculate_payroll_deductions(base, bonus + ot_pay, abs_ded + late_ded)
    net = round(max(0.0, base + bonus + ot_pay - (abs_ded + late_ded + loan_ded + manual + ins + tax)), 2)
    return dict(emp_id=e_id, month=month, base=base, bonus=bonus, ot_hrs=ot_h, ot_pay=ot_pay,
                late_mins=late_m, late_ded=late_ded, unpaid_days=unpaid, abs_ded=abs_ded,
                loan_ded=loan_ded, man_ded=manual, insurance=ins, tax=tax, net=net,
                loan_updates=loan_updates)

def save_payroll(cur, rec):
    cur.execute("""INSERT INTO payroll (emp_id, month_year, base_salary, bonus, overtime_hours, overtime_pay,
        late_minutes, late_deduction, unpaid_days, absence_deduction, loan_deduction, manual_deductions,
        insurance, tax, net_salary) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (rec["emp_id"], rec["month"], rec["base"], rec["bonus"], rec["ot_hrs"], rec["ot_pay"],
         rec["late_mins"], rec["late_ded"], rec["unpaid_days"], rec["abs_ded"], rec["loan_ded"],
         rec["man_ded"], rec["insurance"], rec["tax"], rec["net"]))
    for l_id, amt in rec["loan_updates"]:
        cur.execute("UPDATE loans SET remaining_amount = GREATEST(remaining_amount - %s, 0) WHERE id=%s", (amt, l_id))
        cur.execute("UPDATE loans SET status='مسددة بالكامل' WHERE id=%s AND remaining_amount<=0", (l_id,))

def get_rating_label(score):
    if score >= 90: return "ممتاز"
    if score >= 80: return "جيد جداً"
    if score >= 70: return "جيد"
    if score >= 60: return "يحتاج إلى تطوير"
    return "ضعيف"

# ==================== الإشعارات ====================
def send_whatsapp(phone, message):
    token = os.environ.get("WHATSAPP_TOKEN", "")
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
    if not token or not phone_id:
        return {"success": False, "error": "WhatsApp غير مُعدّ"}
    try:
        resp = requests.post(f"https://graph.facebook.com/v18.0/{phone_id}/messages",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"messaging_product": "whatsapp", "to": phone, "type": "text", "text": {"body": message}},
            timeout=10)
        return {"success": resp.status_code == 200}
    except Exception as e:
        return {"success": False, "error": str(e)}

def send_telegram(chat_id, message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        return {"success": False, "error": "Telegram غير مُعدّ"}
    try:
        resp = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"}, timeout=10)
        return {"success": resp.status_code == 200}
    except Exception as e:
        return {"success": False, "error": str(e)}

def send_email(to_email, subject, body):
    import smtplib
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    host = os.environ.get("SMTP_HOST", "")
    port = int(os.environ.get("SMTP_PORT", 587))
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASS", "")
    if not host or not user:
        return {"success": False, "error": "Email غير مُعدّ"}
    try:
        msg = MIMEMultipart()
        msg["Subject"] = subject
        msg["From"] = user
        msg["To"] = to_email
        msg.attach(MIMEText(body, "html", "utf-8"))
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}

def notify_employee(conn, emp_id, subject, message):
    emp = q(conn, "SELECT phone, telegram_id, email FROM employees WHERE id=%s", (emp_id,))
    if emp.empty:
        return
    emp = emp.iloc[0]
    results = []
    if emp.get("phone"):
        r = send_whatsapp(emp["phone"], f"{subject}\n\n{message}")
        results.append(("whatsapp", emp["phone"], r))
    if emp.get("telegram_id"):
        r = send_telegram(emp["telegram_id"], f"<b>{subject}</b>\n\n{message}")
        results.append(("telegram", emp["telegram_id"], r))
    if emp.get("email"):
        r = send_email(emp["email"], subject, f"<h2>{subject}</h2><p>{message}</p>")
        results.append(("email", emp["email"], r))
    
    for channel, recipient, res in results:
        try:
            with tx(conn) as c:
                c.execute("INSERT INTO notification_logs (channel, recipient, subject, status, error, created_at) VALUES (%s,%s,%s,%s,%s,%s)",
                          (channel, recipient, subject, "sent" if res.get("success") else "failed",
                           res.get("error"), str(now_cairo())))
        except Exception:
            pass

# ==================== التكامل المحاسبي ====================
def get_payroll_journal(conn, month_year):
    rows = q(conn, """
        SELECT e.name, p.base_salary, p.bonus, p.overtime_pay, p.absence_deduction,
               p.late_deduction, p.loan_deduction, p.manual_deductions, p.insurance, p.tax, p.net_salary
        FROM payroll p JOIN employees e ON p.emp_id = e.id WHERE p.month_year = %s
    """, (month_year,))
    
    journal = []
    for _, r in rows.iterrows():
        name = r["name"]
        base = float(r["base_salary"] or 0)
        bonus = float(r["bonus"] or 0)
        ot = float(r["overtime_pay"] or 0)
        insurance = float(r["insurance"] or 0)
        tax = float(r["tax"] or 0)
        loan = float(r["loan_deduction"] or 0)
        net = float(r["net_salary"] or 0)
        employer_ins = round(base * 0.1875, 2)
        total_ded = float(r["absence_deduction"] or 0) + float(r["late_deduction"] or 0) + float(r["manual_deductions"] or 0)
        
        if base > 0:
            journal.append({"date": f"{month_year}-28", "account": "5100", "desc": f"راتب - {name}", "debit": base, "credit": 0})
        if bonus > 0:
            journal.append({"date": f"{month_year}-28", "account": "5120", "desc": f"مكافآت - {name}", "debit": bonus, "credit": 0})
        if ot > 0:
            journal.append({"date": f"{month_year}-28", "account": "5130", "desc": f"إضافي - {name}", "debit": ot, "credit": 0})
        if employer_ins > 0:
            journal.append({"date": f"{month_year}-28", "account": "5110", "desc": f"تأمينات منشأة - {name}", "debit": employer_ins, "credit": 0})
        if net > 0:
            journal.append({"date": f"{month_year}-28", "account": "2100", "desc": f"صافي - {name}", "debit": 0, "credit": net})
        if insurance > 0:
            journal.append({"date": f"{month_year}-28", "account": "2110", "desc": f"تأمينات موظف - {name}", "debit": 0, "credit": insurance})
        if tax > 0:
            journal.append({"date": f"{month_year}-28", "account": "2120", "desc": f"ضرائب - {name}", "debit": 0, "credit": tax})
        if loan > 0:
            journal.append({"date": f"{month_year}-28", "account": "1300", "desc": f"قسط سلفة - {name}", "debit": 0, "credit": loan})
        if total_ded > 0:
            journal.append({"date": f"{month_year}-28", "account": "4100", "desc": f"خصومات - {name}", "debit": 0, "credit": total_ded})
    
    return pd.DataFrame(journal)

# ==================== التصدير ====================
def to_excel(df):
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as w:
        df.to_excel(w, index=False, sheet_name="Report")
    return out.getvalue()

FONT_CANDIDATES = [
    "arial.ttf", "Amiri-Regular.ttf", "NotoNaskhArabic-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
    "C:/Windows/Fonts/arial.ttf",
]

def generate_payslip_pdf(emp_name, dept, position, rec):
    font_path = next((p for p in FONT_CANDIDATES if os.path.exists(p)), None)
    pdf = FPDF()
    pdf.add_page()
    if font_path:
        pdf.add_font("ArabicFont", "", font_path)
        pdf.set_font("ArabicFont", size=13)
        txt = lambda t: format_ar(t)
        ar = True
    else:
        pdf.set_font("Helvetica", size=11)
        txt = lambda t: str(t).encode("latin-1", "replace").decode("latin-1")
        ar = False
    L = (lambda a, e: a if ar else e)
    nl = dict(new_x="LMARGIN", new_y="NEXT")
    pdf.set_font_size(18)
    pdf.cell(0, 12, txt(L("مفردات مرتب موظف", "Payslip")), align="C", **nl)
    pdf.set_font_size(12)
    pdf.cell(0, 8, txt(L(f"عن شهر: {rec['month']}", f"Month: {rec['month']}")), align="C", **nl)
    pdf.ln(5)
    pdf.cell(0, 8, txt(L(f"الموظف: {emp_name} | {dept} ({position})",
                         f"Employee: {emp_name} | {dept} ({position})")), align="R", **nl)
    pdf.ln(3)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(5)
    items = [
        (L("الراتب الأساسي:", "Base:"), rec["base"]),
        (L("الحوافز (+):", "Bonus (+):"), rec["bonus"]),
        (L(f"إضافي ({rec['ot_hrs']} س) (+):", f"OT ({rec['ot_hrs']}h) (+):"), rec["ot_pay"]),
        (L(f"غياب ({rec['unpaid_days']} يوم) (-):", f"Absence ({rec['unpaid_days']}d) (-):"), rec["abs_ded"]),
        (L(f"تأخير ({rec['late_mins']} د) (-):", f"Late ({rec['late_mins']}m) (-):"), rec["late_ded"]),
        (L("قسط السلفة (-):", "Loan (-):"), rec["loan_ded"]),
        (L("جزاءات (-):", "Other (-):"), rec["man_ded"]),
        (L("تأمينات 11% (-):", "Insurance (-):"), rec["insurance"]),
        (L("ضريبة (-):", "Tax (-):"), rec["tax"]),
    ]
    for label, val in items:
        pdf.cell(85, 9, f"{float(val):,.2f}", border=1, align="L")
        pdf.cell(105, 9, txt(label), border=1, align="R", **nl)
    pdf.ln(5)
    pdf.set_font_size(14)
    pdf.cell(85, 11, f"{float(rec['net']):,.2f}", border=1, align="L")
    pdf.cell(105, 11, txt(L("الصافي:", "Net:")), border=1, align="R", **nl)
    return bytes(pdf.output())

def pay_row_to_rec(r):
    return dict(month=r["month_year"], base=r["base_salary"], bonus=r["bonus"],
                ot_hrs=r["overtime_hours"], ot_pay=r["overtime_pay"],
                unpaid_days=r["unpaid_days"], abs_ded=r["absence_deduction"],
                late_mins=r["late_minutes"], late_ded=r["late_deduction"],
                loan_ded=r["loan_deduction"], man_ded=r["manual_deductions"],
                insurance=r["insurance"], tax=r["tax"], net=r["net_salary"])

# ==================== تسجيل الدخول ====================
def login_screen():
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.title("🔐 تسجيل الدخول")
        locked_until = st.session_state.get("lock_until", 0)
        if _time.time() < locked_until:
            st.error(f"تم الإيقاف مؤقتاً. حاول بعد {int(locked_until - _time.time())} ثانية.")
            return
        with st.form("login_form"):
            username = st.text_input("اسم المستخدم")
            password = st.text_input("كلمة المرور", type="password")
            if st.form_submit_button("دخول", use_container_width=True):
                conn = get_connection()
                try:
                    df = q(conn, "SELECT u.id, u.username, u.password, u.role, u.emp_id, e.status AS emp_status "
                                 "FROM users u LEFT JOIN employees e ON u.emp_id=e.id WHERE u.username=%s",
                           (username.strip(),))
                    if not df.empty:
                        u = df.iloc[0]
                        ok = verify_password(password, u["password"])
                        if ok and u["emp_id"] is not None and not pd.isna(u["emp_id"]) and u["emp_status"] != "نشط":
                            st.error("هذا الحساب موقوف.")
                            return
                        if ok:
                            if is_legacy_hash(u["password"]):
                                with tx(conn) as c:
                                    c.execute("UPDATE users SET password=%s WHERE id=%s",
                                              (hash_password(password), int(u["id"])))
                            eid = None if (u["emp_id"] is None or pd.isna(u["emp_id"])) else int(u["emp_id"])
                            st.session_state.logged_in = True
                            st.session_state.must_change = password in ("admin123", username.strip())
                            st.session_state.user_info = {"id": int(u["id"]), "username": u["username"],
                                                          "role": u["role"], "emp_id": eid}
                            st.session_state.attempts = 0
                            st.rerun()
                        else:
                            st.session_state.attempts = st.session_state.get("attempts", 0) + 1
                            if st.session_state.attempts >= MAX_LOGIN_ATTEMPTS:
                                st.session_state.lock_until = _time.time() + LOCK_SECONDS
                                st.session_state.attempts = 0
                            st.error("بيانات الدخول غير صحيحة!")
                finally:
                    conn.close()

def change_password_page(conn, forced=False):
    st.title("🔑 تغيير كلمة المرور")
    if forced:
        st.warning("يجب تغيير كلمة المرور الافتراضية.")
    uid = st.session_state.user_info["id"]
    with st.form("chg_pw"):
        old = st.text_input("كلمة المرور الحالية", type="password")
        new = st.text_input("كلمة المرور الجديدة (8+ أحرف)", type="password")
        new2 = st.text_input("تأكيد كلمة المرور", type="password")
        if st.form_submit_button("تغيير", type="primary"):
            stored = scalar(conn, "SELECT password FROM users WHERE id=%s", (uid,), default="")
            if not verify_password(old, stored):
                st.error("كلمة المرور الحالية غير صحيحة.")
            elif len(new) < 8:
                st.error("كلمة المرور قصيرة.")
            elif new != new2:
                st.error("كلمتا المرور غير متطابقتين.")
            else:
                with tx(conn) as c:
                    c.execute("UPDATE users SET password=%s WHERE id=%s", (hash_password(new), uid))
                st.session_state.must_change = False
                flash("تم تغيير كلمة المرور.")
                st.rerun()

# ==================== صفحات المدير ====================
def page_dashboard(conn, pending_leaves, pending_loans):
    st.title("📊 لوحة التحكم")
    emp_df = q(conn, "SELECT * FROM employees")
    loans_df = q(conn, "SELECT * FROM loans WHERE status='نشط'")
    total_ot = float(scalar(conn, "SELECT COALESCE(SUM(overtime_hours),0) FROM attendance", default=0.0))
    pay_df = q(conn, "SELECT * FROM payroll")
    active = emp_df[emp_df["status"] == "نشط"] if not emp_df.empty else pd.DataFrame()

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("الموظفون النشطون", f"{len(active)}")
    c2.metric("طلبات معلقة", f"{pending_leaves + pending_loans}")
    c3.metric("السلف القائمة", f"{loans_df['remaining_amount'].sum():,.0f}" if not loans_df.empty else "0")
    c4.metric("إجمالي الإضافي", f"{total_ot:.1f} س")

    fp_stats = q(conn, """
        SELECT COUNT(*) AS total, COUNT(DISTINCT device_sn) AS devices
        FROM fingerprint_logs
    """)
    if not fp_stats.empty:
        a1, a2 = st.columns(2)
        a1.metric("🔑 قراءات البصمة", f"{int(fp_stats.iloc[0]['total']):,}")
        a2.metric("📡 الأجهزة", f"{int(fp_stats.iloc[0]['devices'])}")

    st.divider()
    if active.empty:
        st.info("لا يوجد موظفون نشطون.")
        return
    a, b = st.columns(2)
    with a:
        st.subheader("👥 توزيع الموظفين")
        d = active["department"].value_counts().reset_index()
        d.columns = ["القسم", "العدد"]
        st.plotly_chart(px.pie(d, values="العدد", names="القسم", hole=0.45), use_container_width=True)
    with b:
        st.subheader("🕒 توزيع الورديات")
        sd = q(conn, 'SELECT s.shift_name AS "الوردية", COUNT(e.id) AS "العدد" FROM employees e '
                     'JOIN shifts s ON e.shift_id=s.id WHERE e.status=\'نشط\' GROUP BY s.shift_name')
        if not sd.empty:
            st.plotly_chart(px.bar(sd, x="الوردية", y="العدد", text_auto=True, color="الوردية"), use_container_width=True)

    if not pay_df.empty:
        st.divider()
        st.subheader("📈 التحليل المالي")
        mp = pay_df.groupby("month_year").agg({
            "net_salary": "sum", "tax": "sum", "insurance": "sum",
            "absence_deduction": "sum", "late_deduction": "sum", "loan_deduction": "sum"
        }).reset_index().sort_values("month_year")
        mp["ded"] = mp[["tax", "insurance", "absence_deduction", "late_deduction", "loan_deduction"]].sum(axis=1)
        fig = go.Figure()
        fig.add_trace(go.Bar(x=mp["month_year"], y=mp["net_salary"], name="صافي الرواتب", marker_color="#2E86C1"))
        fig.add_trace(go.Bar(x=mp["month_year"], y=mp["ded"], name="الخصومات", marker_color="#E74C3C"))
        fig.update_layout(barmode="group", xaxis_title="الشهر", yaxis_title="القيمة")
        st.plotly_chart(fig, use_container_width=True)

def page_shifts(conn):
    st.title("🕒 إدارة الورديات")
    t_list, t_add, t_edit, t_assign = st.tabs(["📋 الورديات", "➕ إنشاء", "✏️ تعديل/حذف", "🔄 تسكين"])
    with t_list:
        df = q(conn, 'SELECT id AS "الكود", shift_name AS "الاسم", start_time AS "البداية", '
                     'end_time AS "النهاية", grace_minutes AS "السماح", is_overnight AS "ممتدة" FROM shifts ORDER BY id')
        df["ممتدة"] = df["ممتدة"].apply(lambda x: "نعم 🌙" if x == 1 else "لا ☀️")
        df["ساعات العمل"] = df.apply(lambda r: f"{get_shift_duration_hours(r['البداية'], r['النهاية'])} س", axis=1)
        st.dataframe(df, use_container_width=True)
    with t_add:
        with st.form("add_shift", clear_on_submit=True):
            name = st.text_input("اسم الوردية*")
            c1, c2, c3 = st.columns(3)
            s = c1.time_input("البداية:", value=time(9, 0))
            e = c2.time_input("النهاية:", value=time(17, 0))
            g = c3.number_input("سماح التأخير (دقيقة):", 0, 120, 15)
            if st.form_submit_button("حفظ"):
                if not name.strip():
                    st.error("الاسم مطلوب.")
                else:
                    with tx(conn) as c:
                        c.execute("INSERT INTO shifts (shift_name,start_time,end_time,grace_minutes,is_overnight) VALUES (%s,%s,%s,%s,%s)",
                                  (name.strip(), s.strftime("%H:%M"), e.strftime("%H:%M"), g, 1 if e <= s else 0))
                    flash(f"تمت إضافة ({name}).")
                    st.rerun()
    with t_edit:
        sh = q(conn, "SELECT * FROM shifts ORDER BY id")
        if not sh.empty:
            pick = st.selectbox("اختر الوردية:", sh["id"].tolist(),
                                format_func=lambda i: sh[sh["id"] == i]["shift_name"].values[0])
            r = sh[sh["id"] == pick].iloc[0]
            with st.form("edit_shift"):
                nm = st.text_input("الاسم", value=r["shift_name"])
                c1, c2, c3 = st.columns(3)
                s = c1.time_input("البداية", value=datetime.strptime(r["start_time"], "%H:%M").time())
                e = c2.time_input("النهاية", value=datetime.strptime(r["end_time"], "%H:%M").time())
                g = c3.number_input("السماح", 0, 120, int(r["grace_minutes"]))
                if st.form_submit_button("حفظ", type="primary"):
                    with tx(conn) as c:
                        c.execute("UPDATE shifts SET shift_name=%s,start_time=%s,end_time=%s,grace_minutes=%s,is_overnight=%s WHERE id=%s",
                                  (nm.strip(), s.strftime("%H:%M"), e.strftime("%H:%M"), g, 1 if e <= s else 0, int(pick)))
                    flash("تم التعديل.")
                    st.rerun()
            used = int(scalar(conn, "SELECT COUNT(*) FROM employees WHERE shift_id=%s", (int(pick),)))
            if used:
                st.caption(f"لا يمكن الحذف: مرتبطة بـ {used} موظف.")
            elif st.button("🗑️ حذف", key="del_shift"):
                with tx(conn) as c:
                    c.execute("DELETE FROM shifts WHERE id=%s", (int(pick),))
                flash("تم الحذف.")
                st.rerun()
    with t_assign:
        emps = q(conn, 'SELECT e.id, e.name AS "الموظف", e.department AS "القسم", s.shift_name AS "الوردية" '
                       'FROM employees e LEFT JOIN shifts s ON e.shift_id=s.id WHERE e.status=\'نشط\'')
        shifts = q(conn, "SELECT id, shift_name FROM shifts")
        if emps.empty or shifts.empty:
            st.info("لا يوجد موظفون أو ورديات.")
        else:
            st.dataframe(emps.drop(columns=["id"]), use_container_width=True)
            with st.form("assign_shift"):
                c1, c2 = st.columns(2)
                eid = c1.selectbox("الموظف:", emps["id"].tolist(),
                                   format_func=lambda i: emps[emps["id"] == i]["الموظف"].values[0])
                sid = c2.selectbox("الوردية:", shifts["id"].tolist(),
                                   format_func=lambda i: shifts[shifts["id"] == i]["shift_name"].values[0])
                if st.form_submit_button("تحديث", type="primary"):
                    with tx(conn) as c:
                        c.execute("UPDATE employees SET shift_id=%s WHERE id=%s", (int(sid), int(eid)))
                    flash("تم النقل.")
                    st.rerun()

def page_employees(conn):
    st.title("👥 إدارة الموظفين")
    t1, t2, t3, t4, t5 = st.tabs(["القائمة", "➕ إضافة", "✏️ تعديل", "🔐 حسابات", "👤 إدارة"])
    shifts = q(conn, "SELECT id, shift_name FROM shifts")
    with t1:
        df = q(conn, 'SELECT e.id AS "الكود", e.name AS "الاسم", e.department AS "القسم", '
                     'e.position AS "المسمى", s.shift_name AS "الوردية", e.base_salary AS "الأساسي", '
                     'e.leave_balance AS "الرصيد", e.fingerprint_code AS "كود البصمة", e.status AS "الحالة" '
                     'FROM employees e LEFT JOIN shifts s ON e.shift_id=s.id ORDER BY e.id')
        st.dataframe(df, use_container_width=True)
        if not df.empty:
            st.download_button("📥 تصدير Excel", to_excel(df), "employees.xlsx", key="dl_emps")
    with t2:
        with st.form("add_emp", clear_on_submit=True):
            name = st.text_input("الاسم*")
            c1, c2 = st.columns(2)
            dept = c1.selectbox("القسم*", DEPARTMENTS)
            salary = c1.number_input("الراتب*", min_value=0.0, step=500.0)
            pos = c2.text_input("المسمى*")
            sh = c2.selectbox("الوردية*", shifts["id"].tolist(),
                              format_func=lambda i: shifts[shifts["id"] == i]["shift_name"].values[0])
            c3, c4, c5 = st.columns(3)
            fp_code = c3.text_input("كود البصمة", help="الرقم في جهاز البصمة")
            phone = c4.text_input("الهاتف (WhatsApp)", help="بصيغة دولية: 201012345678")
            email = c5.text_input("Email")
            telegram_id = st.text_input("Telegram ID (اختياري)")
            bal = st.number_input("رصيد الإجازات", min_value=0, value=21)
            hd = st.date_input("تاريخ التعيين", value=today_cairo())
            if st.form_submit_button("حفظ"):
                if name.strip() and pos.strip() and salary > 0:
                    try:
                        with tx(conn) as c:
                            c.execute("""INSERT INTO employees (name,department,position,base_salary,hire_date,
                                leave_balance,shift_id,fingerprint_code,phone,email,telegram_id) 
                                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                (name.strip(), dept, pos.strip(), salary, str(hd), bal, int(sh),
                                 fp_code.strip() or None, phone.strip() or None, email.strip() or None,
                                 telegram_id.strip() or None))
                        flash("تمت الإضافة.")
                        st.rerun()
                    except psycopg2.IntegrityError:
                        st.error("كود البصمة مستخدم مسبقاً.")
                else:
                    st.error("البيانات الأساسية مطلوبة.")
    with t3:
        emps = q(conn, "SELECT * FROM employees ORDER BY id")
        if emps.empty:
            st.info("لا يوجد موظفون.")
        else:
            eid = st.selectbox("اختر الموظف:", emps["id"].tolist(),
                               format_func=lambda i: emps[emps["id"] == i]["name"].values[0], key="edit_emp_sel")
            r = emps[emps["id"] == eid].iloc[0]
            sh_ids = shifts["id"].tolist()
            with st.form("edit_emp"):
                name = st.text_input("الاسم", value=r["name"])
                c1, c2 = st.columns(2)
                dept = c1.selectbox("القسم", DEPARTMENTS,
                                    index=DEPARTMENTS.index(r["department"]) if r["department"] in DEPARTMENTS else 0)
                pos = c2.text_input("المسمى", value=r["position"])
                sal = c1.number_input("الأساسي", min_value=0.0, value=float(r["base_salary"]), step=100.0)
                bal = c2.number_input("الرصيد", min_value=0, value=int(r["leave_balance"]))
                cur_sh = int(r["shift_id"]) if not pd.isna(r["shift_id"]) and int(r["shift_id"]) in sh_ids else sh_ids[0]
                sh = c1.selectbox("الوردية", sh_ids, index=sh_ids.index(cur_sh),
                                  format_func=lambda i: shifts[shifts["id"] == i]["shift_name"].values[0])
                c3, c4, c5 = st.columns(3)
                fp_code = c3.text_input("كود البصمة", value=r["fingerprint_code"] or "")
                phone = c4.text_input("الهاتف", value=r["phone"] or "")
                email = c5.text_input("Email", value=r["email"] or "")
                telegram_id = st.text_input("Telegram ID", value=r["telegram_id"] or "")
                stat = st.selectbox("الحالة", ["نشط", "موقوف"], index=0 if r["status"] == "نشط" else 1)
                if st.form_submit_button("حفظ", type="primary"):
                    try:
                        with tx(conn) as c:
                            c.execute("""UPDATE employees SET name=%s,department=%s,position=%s,base_salary=%s,
                                leave_balance=%s,shift_id=%s,status=%s,fingerprint_code=%s,phone=%s,email=%s,telegram_id=%s WHERE id=%s""",
                                (name.strip(), dept, pos.strip(), sal, bal, int(sh), stat,
                                 fp_code.strip() or None, phone.strip() or None, email.strip() or None,
                                 telegram_id.strip() or None, int(eid)))
                        flash("تم التحديث.")
                        st.rerun()
                    except psycopg2.IntegrityError:
                        st.error("كود البصمة مستخدم.")
    with t4:
        emps = q(conn, "SELECT id, name FROM employees WHERE status='نشط'")
        if emps.empty:
            st.info("لا يوجد موظفون.")
        else:
            with st.form("create_user", clear_on_submit=True):
                eid = st.selectbox("الموظف:", emps["id"].tolist(),
                                   format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
                un = st.text_input("اسم المستخدم (إنجليزي)")
                pw = st.text_input("كلمة المرور (8+ أحرف)", type="password")
                role_sel = st.selectbox("الصلاحية:", ["موظف", "مدير"])
                if st.form_submit_button("إنشاء"):
                    if not un.strip() or len(pw) < 8:
                        st.error("بيانات ناقصة.")
                    else:
                        try:
                            with tx(conn) as c:
                                c.execute("INSERT INTO users (username,password,role,emp_id) VALUES (%s,%s,%s,%s)",
                                          (un.strip(), hash_password(pw), role_sel, int(eid)))
                            flash(f"تم إنشاء ({un}).")
                            st.rerun()
                        except psycopg2.IntegrityError:
                            st.error("اسم المستخدم موجود.")
    with t5:
        users = q(conn, 'SELECT u.id, u.username AS "المستخدم", u.role AS "الصلاحية", e.name AS "الموظف" '
                        'FROM users u LEFT JOIN employees e ON u.emp_id=e.id ORDER BY u.id')
        st.dataframe(users.drop(columns=["id"]), use_container_width=True)
        uid = st.selectbox("اختر حساباً:", users["id"].tolist(),
                           format_func=lambda i: users[users["id"] == i]["المستخدم"].values[0])
        with st.form("reset_pw", clear_on_submit=True):
            npw = st.text_input("كلمة مرور جديدة", type="password")
            if st.form_submit_button("إعادة تعيين"):
                if len(npw) < 8:
                    st.error("قصيرة.")
                else:
                    with tx(conn) as c:
                        c.execute("UPDATE users SET password=%s WHERE id=%s", (hash_password(npw), int(uid)))
                    st.success("تم.")
        if int(uid) == st.session_state.user_info["id"]:
            st.caption("لا يمكنك حذف حسابك.")
        elif st.button("🗑️ حذف الحساب", key="del_user"):
            with tx(conn) as c:
                c.execute("DELETE FROM users WHERE id=%s", (int(uid),))
            flash("تم الحذف.")
            st.rerun()

def page_attendance(conn):
    st.title("📍 الحضور والانصراف")
    t_log, t_open, t_geo = st.tabs(["📋 السجل", "⏱️ وردات مفتوحة", "⚙️ الإعدادات"])
    with t_geo:
        cs = q(conn, "SELECT * FROM company_settings WHERE id=1").iloc[0]
        g1, g2 = st.columns(2)
        with g1:
            with st.form("geo_form"):
                lat = st.number_input("خط العرض:", value=float(cs["office_lat"]), format="%.6f")
                lon = st.number_input("خط الطول:", value=float(cs["office_lon"]), format="%.6f")
                rad = st.number_input("نصف القطر (متر):", 10.0, 10000.0, float(cs["allowed_radius_meters"]), 10.0)
                otm = st.number_input("معامل الإضافي:", 1.0, 3.0, float(cs["overtime_multiplier"]), 0.25)
                if st.form_submit_button("💾 حفظ", type="primary"):
                    with tx(conn) as c:
                        c.execute("UPDATE company_settings SET office_lat=%s,office_lon=%s,allowed_radius_meters=%s,overtime_multiplier=%s WHERE id=1",
                                  (lat, lon, rad, otm))
                    flash("تم الحفظ.")
                    st.rerun()
        with g2:
            st.map(pd.DataFrame({"lat": [float(cs["office_lat"])], "lon": [float(cs["office_lon"])]}), zoom=15)
    with t_open:
        op = q(conn, 'SELECT a.id, e.name AS "الموظف", a.shift_date AS "التاريخ", a.check_in_ts AS "الحضور" '
                     'FROM attendance a JOIN employees e ON a.emp_id=e.id '
                     "WHERE a.check_in_ts IS NOT NULL AND a.check_out_ts IS NULL AND a.check_in_ts<>'يدوي' "
                     "ORDER BY a.id DESC")
        if op.empty:
            st.success("لا توجد ورديات مفتوحة.")
        else:
            st.dataframe(op.drop(columns=["id"]), use_container_width=True)
            rid = st.selectbox("إغلاق وردية:", op["id"].tolist(),
                               format_func=lambda i: f"{op[op['id']==i]['الموظف'].values[0]} - {op[op['id']==i]['التاريخ'].values[0]}")
            hrs = st.number_input("ساعات العمل:", 0.0, 24.0, 8.0, 0.5)
            otx = st.number_input("ساعات إضافية:", 0.0, 12.0, 0.0, 0.5)
            if st.button("إغلاق"):
                with tx(conn) as c:
                    c.execute("UPDATE attendance SET check_out_ts=%s, worked_hours=%s, overtime_hours=%s WHERE id=%s",
                              ("أغلقها المدير", hrs, otx, int(rid)))
                flash("تم الإغلاق.")
                st.rerun()
    with t_log:
        emps = q(conn, "SELECT id, name FROM employees WHERE status='نشط'")
        if emps.empty:
            st.info("لا يوجد موظفون.")
            return
        c1, c2 = st.columns([1, 2])
        with c1:
            st.subheader("تسجيل يدوي")
            with st.form("att_form"):
                eid = st.selectbox("الموظف:", emps["id"].tolist(),
                                   format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
                d = st.date_input("التاريخ:", value=today_cairo())
                stat = st.selectbox("الحالة:", ["حاضر", "تأخير", "غائب", "إجازة بدون أجر",
                                                "إجازة اعتيادية", "إجازة عارضة", "إجازة مرضية"])
                wh = st.number_input("ساعات العمل:", 0.0, 24.0, 8.0, 0.5)
                lm = st.number_input("دقائق التأخير:", 0, 600, 0)
                ot = st.number_input("ساعات إضافية:", 0.0, 12.0, 0.0, 0.5)
                if st.form_submit_button("تسجيل"):
                    present = stat in ("حاضر", "تأخير")
                    with tx(conn) as c:
                        c.execute("DELETE FROM attendance WHERE emp_id=%s AND shift_date=%s", (int(eid), str(d)))
                        c.execute("INSERT INTO attendance (emp_id,shift_date,check_in_ts,check_out_ts,worked_hours,"
                                  "overtime_hours,late_minutes,status,source) VALUES (%s,%s,'يدوي','يدوي',%s,%s,%s,%s,'manual')",
                                  (int(eid), str(d), wh if present else 0.0, ot if present else 0.0,
                                   lm if stat == "تأخير" else 0, stat))
                    audit_log(conn, st.session_state.user_info["id"], "manual_attendance",
                              f"emp={eid}, date={d}, status={stat}")
                    flash("تم التسجيل.")
                    st.rerun()
        with c2:
            fm = st.text_input("فلترة (YYYY-MM):", value="")
            sql = ('SELECT e.name AS "الموظف", a.shift_date AS "التاريخ", a.check_in_ts AS "الحضور", '
                   'a.check_out_ts AS "الانصراف", a.late_minutes AS "التأخير", a.worked_hours AS "العمل", '
                   'a.overtime_hours AS "الإضافي", a.status AS "الحالة", a.source AS "المصدر" '
                   'FROM attendance a JOIN employees e ON a.emp_id=e.id')
            if valid_month(fm):
                df = q(conn, sql + " WHERE LEFT(a.shift_date,7)=%s ORDER BY a.id DESC", (fm,))
            else:
                df = q(conn, sql + " ORDER BY a.id DESC LIMIT 500")
            st.dataframe(df, use_container_width=True)
            if not df.empty:
                st.download_button("📥 تصدير", to_excel(df), "attendance.xlsx", key="dl_att")

def page_fingerprint_devices(conn):
    st.title("🔑 إدارة أجهزة البصمة")
    t_dev, t_logs, t_sync, t_manual = st.tabs(["📡 الأجهزة", "📋 سجل البصمة", "🔄 المزامنة", "📤 استيراد"])
    
    with t_dev:
        st.info("أضف أجهزة البصمة (ZKTeco, Hikvision, Suprema) هنا. الأجهزة ترسل البيانات تلقائياً عبر ADMS/Push Protocol.")
        devices = q(conn, 'SELECT * FROM fingerprint_devices ORDER BY id DESC')
        if not devices.empty:
            st.dataframe(devices.drop(columns=["id"]), use_container_width=True)
        with st.form("add_device"):
            c1, c2 = st.columns(2)
            dn = c1.text_input("اسم الجهاز*")
            dsn = c2.text_input("الرقم التسلسلي (SN)*")
            c3, c4 = st.columns(2)
            dip = c3.text_input("عنوان IP")
            dloc = c4.text_input("الموقع")
            if st.form_submit_button("➕ إضافة جهاز"):
                if dn.strip() and dsn.strip():
                    try:
                        with tx(conn) as c:
                            c.execute("INSERT INTO fingerprint_devices (device_name,device_sn,device_ip,location,created_at) "
                                      "VALUES (%s,%s,%s,%s,%s)",
                                      (dn.strip(), dsn.strip(), dip.strip() or None, dloc.strip(), str(now_cairo())))
                        flash("تمت إضافة الجهاز.")
                        st.rerun()
                    except psycopg2.IntegrityError:
                        st.error("الرقم التسلسلي موجود.")
    
    with t_logs:
        fm = st.text_input("فلترة بالشهر (YYYY-MM):", value="")
        sql = ('SELECT fl.id, d.device_name AS "الجهاز", e.name AS "الموظف", fl.employee_code AS "الكود", '
               'fl.punch_time AS "وقت البصمة", fl.punch_type AS "النوع", fl.processed AS "تمت المعالجة" '
               'FROM fingerprint_logs fl '
               'LEFT JOIN fingerprint_devices d ON fl.device_sn=d.device_sn '
               'LEFT JOIN employees e ON fl.emp_id=e.id')
        if valid_month(fm):
            logs = q(conn, sql + " WHERE LEFT(fl.punch_time,7)=%s ORDER BY fl.id DESC LIMIT 1000", (fm,))
        else:
            logs = q(conn, sql + " ORDER BY fl.id DESC LIMIT 500")
        st.dataframe(logs, use_container_width=True)
    
    with t_sync:
        cs = q(conn, "SELECT * FROM company_settings WHERE id=1").iloc[0]
        api_token = cs["api_token"] or os.urandom(24).hex()
        st.code(f"🔑 Token: {api_token}\n\n📡 Endpoint: /iclock/cdata", language="text")
        with st.form("sync_settings"):
            enabled = st.checkbox("تفعيل استقبال البصمة", value=bool(cs["fingerprint_sync_enabled"]))
            new_token = st.text_input("Token مخصص", value=api_token)
            if st.form_submit_button("💾 حفظ", type="primary"):
                with tx(conn) as c:
                    c.execute("UPDATE company_settings SET fingerprint_sync_enabled=%s, api_token=%s WHERE id=1",
                              (1 if enabled else 0, new_token.strip()))
                flash("تم الحفظ.")
                st.rerun()
    
    with t_manual:
        st.info("استورد بصمات من CSV/Excel. الأعمدة: employee_code, punch_time, punch_type")
        uploaded = st.file_uploader("اختر ملف", type=["csv", "xlsx"])
        if uploaded:
            try:
                if uploaded.name.endswith(".csv"):
                    df = pd.read_csv(uploaded)
                else:
                    df = pd.read_excel(uploaded)
                st.dataframe(df.head(20), use_container_width=True)
                if st.button("🚀 استيراد", type="primary"):
                    imported = 0
                    with tx(conn) as c:
                        for _, row in df.iterrows():
                            code = str(row.get("employee_code", "")).strip()
                            ptime = str(row.get("punch_time", "")).strip()
                            ptype = int(row.get("punch_type", 0))
                            if not code or not ptime:
                                continue
                            emp_row = q(conn, "SELECT id FROM employees WHERE fingerprint_code=%s", (code,))
                            emp_id = int(emp_row.iloc[0]["id"]) if not emp_row.empty else None
                            c.execute("INSERT INTO fingerprint_logs (device_sn,employee_code,emp_id,punch_time,"
                                      "punch_type,raw_data,synced_at,processed) VALUES (%s,%s,%s,%s,%s,%s,%s,0)",
                                      ("manual_import", code, emp_id, ptime, ptype,
                                       str(row.to_dict()), str(now_cairo())))
                            imported += 1
                    flash(f"تم استيراد {imported} قراءة.")
                    st.rerun()
            except Exception as e:
                st.error(f"خطأ: {e}")

def page_fingerprint_processing(conn):
    st.title("⚙️ معالجة بصمات الحضور")
    pending = q(conn, """
        SELECT fl.id, fl.employee_code, e.name, e.id AS emp_id, fl.punch_time, fl.punch_type, d.device_name
        FROM fingerprint_logs fl
        LEFT JOIN employees e ON fl.emp_id=e.id
        LEFT JOIN fingerprint_devices d ON fl.device_sn=d.device_sn
        WHERE fl.processed=0 AND fl.emp_id IS NOT NULL
        ORDER BY fl.punch_time
    """)
    if pending.empty:
        st.success("✅ لا توجد بصمات بانتظار المعالجة.")
        return
    st.dataframe(pending.drop(columns=["id", "emp_id"]), use_container_width=True)
    if st.button("🚀 معالجة الكل تلقائياً", type="primary"):
        processed = 0
        with tx(conn) as c:
            for _, row in pending.iterrows():
                emp_id = int(row["emp_id"])
                ptime = row["punch_time"][:19]
                punch_date = ptime[:10]
                ptype = int(row["punch_type"])
                existing = q(conn, "SELECT * FROM attendance WHERE emp_id=%s AND shift_date=%s", (emp_id, punch_date))
                if existing.empty:
                    if ptype == 0:
                        c.execute("INSERT INTO attendance (emp_id,shift_date,check_in_ts,status,source) VALUES (%s,%s,%s,'حاضر','fingerprint')",
                                  (emp_id, punch_date, ptime))
                    else:
                        c.execute("INSERT INTO attendance (emp_id,shift_date,check_out_ts,status,source) VALUES (%s,%s,%s,'حاضر','fingerprint')",
                                  (emp_id, punch_date, ptime))
                else:
                    rec = existing.iloc[0]
                    if ptype == 0 and (rec["check_in_ts"] is None or rec["check_in_ts"] == ""):
                        c.execute("UPDATE attendance SET check_in_ts=%s, source='fingerprint' WHERE id=%s", (ptime, int(rec["id"])))
                    elif ptype == 1 and (rec["check_out_ts"] is None or rec["check_out_ts"] == ""):
                        c.execute("UPDATE attendance SET check_out_ts=%s WHERE id=%s", (ptime, int(rec["id"])))
                c.execute("UPDATE fingerprint_logs SET processed=1 WHERE id=%s", (int(row["id"]),))
                processed += 1
        flash(f"تمت معالجة {processed} بصمة.")
        st.rerun()

def page_leaves(conn):
    st.title("🏖️ طلبات الإجازات")
    pend = q(conn, 'SELECT lr.id, e.id AS emp_id, e.name AS "الموظف", e.department AS "القسم", '
                   'e.leave_balance AS "الرصيد", lr.leave_type AS "النوع", lr.start_date AS "من", '
                   'lr.end_date AS "إلى", lr.days_count AS "الأيام", lr.reason AS "السبب" '
                   "FROM leave_requests lr JOIN employees e ON lr.emp_id=e.id "
                   "WHERE lr.status='قيد المراجعة' ORDER BY lr.id")
    if pend.empty:
        st.success("لا توجد طلبات معلقة.")
    for _, row in pend.iterrows():
        with st.container(border=True):
            c1, c2, c3 = st.columns([4, 1, 1])
            c1.write(f"**{row['الموظف']}** ({row['القسم']}) | {row['النوع']} ({row['الأيام']} يوم) | الرصيد: {row['الرصيد']}")
            if row["السبب"]:
                c1.caption(f"السبب: {row['السبب']}")
            if c2.button("✅ موافقة", key=f"app_l_{row['id']}"):
                days = int(row["الأيام"])
                if row["النوع"] in BALANCE_LEAVES and int(row["الرصيد"]) < days:
                    st.error("الرصيد غير كافٍ.")
                    continue
                with tx(conn) as c:
                    c.execute("SELECT status FROM leave_requests WHERE id=%s FOR UPDATE", (int(row["id"]),))
                    if c.fetchone()[0] != "قيد المراجعة":
                        continue
                    c.execute("UPDATE leave_requests SET status='مقبولة' WHERE id=%s", (int(row["id"]),))
                    if row["النوع"] in BALANCE_LEAVES:
                        c.execute("UPDATE employees SET leave_balance=leave_balance-%s WHERE id=%s", (days, int(row["emp_id"])))
                    sd = datetime.strptime(row["من"], "%Y-%m-%d").date()
                    for k in range(days):
                        dd = str(sd + timedelta(days=k))
                        c.execute("DELETE FROM attendance WHERE emp_id=%s AND shift_date=%s", (int(row["emp_id"]), dd))
                        c.execute("INSERT INTO attendance (emp_id,shift_date,status,source) VALUES (%s,%s,%s,'leave')",
                                  (int(row["emp_id"]), dd, row["النوع"]))
                notify_employee(conn, int(row["emp_id"]), "✅ تمت الموافقة على إجازتك",
                               f"تمت الموافقة على إجازتك ({row['النوع']}) لمدة {days} يوم.")
                audit_log(conn, st.session_state.user_info["id"], "approve_leave", f"req={row['id']}")
                flash("تمت الموافقة.")
                st.rerun()
            if c3.button("❌ رفض", key=f"rej_l_{row['id']}"):
                with tx(conn) as c:
                    c.execute("UPDATE leave_requests SET status='مرفوضة' WHERE id=%s", (int(row["id"]),))
                st.rerun()
    st.divider()
    st.subheader("السجل")
    hist = q(conn, 'SELECT e.name AS "الموظف", lr.leave_type AS "النوع", lr.start_date AS "من", '
                   'lr.end_date AS "إلى", lr.days_count AS "الأيام", lr.status AS "الحالة" '
                   "FROM leave_requests lr JOIN employees e ON lr.emp_id=e.id ORDER BY lr.id DESC LIMIT 200")
    st.dataframe(hist, use_container_width=True)

def page_loans(conn):
    st.title("💸 السُلف والقروض")
    pl = q(conn, 'SELECT l.id, e.name AS "الموظف", l.total_amount AS "المبلغ", l.installments AS "الأشهر", '
                 'l.monthly_installment AS "القسط", l.reason AS "السبب" FROM loans l JOIN employees e ON l.emp_id=e.id '
                 "WHERE l.status='قيد المراجعة' ORDER BY l.id")
    if pl.empty:
        st.success("لا توجد طلبات معلقة.")
    for _, row in pl.iterrows():
        with st.container(border=True):
            c1, c2, c3 = st.columns([4, 1, 1])
            c1.write(f"**{row['الموظف']}** | {row['المبلغ']:,.0f} على {row['الأشهر']} شهر (قسط {row['القسط']:,.0f})")
            if row["السبب"]:
                c1.caption(f"السبب: {row['السبب']}")
            if c2.button("✅ اعتماد", key=f"app_ln_{row['id']}"):
                with tx(conn) as c:
                    c.execute("UPDATE loans SET status='نشط' WHERE id=%s AND status='قيد المراجعة'", (int(row["id"]),))
                notify_employee(conn, int(q(conn, "SELECT emp_id FROM loans WHERE id=%s", (int(row["id"],)).iloc[0]["emp_id"])),
                               "💸 تم اعتماد السلفة", f"تم اعتماد سلفة بقيمة {row['المبلغ']:,.0f} ج.م.")
                st.rerun()
            if c3.button("❌ رفض", key=f"rej_ln_{row['id']}"):
                with tx(conn) as c:
                    c.execute("UPDATE loans SET status='مرفوضة' WHERE id=%s AND status='قيد المراجعة'", (int(row["id"]),))
                st.rerun()
    st.divider()
    st.subheader("كل السلف")
    al = q(conn, 'SELECT e.name AS "الموظف", l.total_amount AS "المبلغ", l.monthly_installment AS "القسط", '
                 'l.remaining_amount AS "المتبقي", l.status AS "الحالة", l.created_at AS "التاريخ" '
                 "FROM loans l JOIN employees e ON l.emp_id=e.id ORDER BY l.id DESC")
    st.dataframe(al, use_container_width=True)

def page_payroll(conn):
    st.title("💰 الرواتب")
    emps = q(conn, "SELECT id, name, department, position, base_salary, shift_id FROM employees WHERE status='نشط'")
    ot_mult = float(scalar(conn, "SELECT overtime_multiplier FROM company_settings WHERE id=1", default=1.5))
    if emps.empty:
        st.info("لا يوجد موظفون.")
        return
    t_mass, t_single = st.tabs(["🚀 إصدار جماعي", "👤 إصدار فردي"])
    with t_mass:
        month = st.text_input("الشهر (YYYY-MM):", value=now_cairo().strftime("%Y-%m"), key="mass_m")
        if st.button("🚀 تشغيل", type="primary"):
            if not valid_month(month):
                st.error("صيغة غير صحيحة.")
            else:
                issued = skipped = 0
                try:
                    with tx(conn) as c:
                        for _, emp in emps.iterrows():
                            c.execute("SELECT 1 FROM payroll WHERE emp_id=%s AND month_year=%s", (int(emp["id"]), month))
                            if c.fetchone():
                                skipped += 1
                                continue
                            rec = compute_payroll(conn, emp, month, ot_mult=ot_mult)
                            save_payroll(c, rec)
                            issued += 1
                    audit_log(conn, st.session_state.user_info["id"], "mass_payroll", f"month={month}, issued={issued}")
                    st.success(f"تم إصدار {issued} راتب. (تخطي {skipped})")
                except Exception as e:
                    st.error(f"فشل: {e}")
    with t_single:
        c1, c2, c3, c4 = st.columns(4)
        eid = c1.selectbox("الموظف:", emps["id"].tolist(),
                           format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
        month = c2.text_input("الشهر:", value=now_cairo().strftime("%Y-%m"), key="single_m")
        bonus = c3.number_input("مكافآت:", min_value=0.0, step=100.0)
        manual = c4.number_input("جزاءات:", min_value=0.0, step=100.0)
        if valid_month(month):
            emp = emps[emps["id"] == eid].iloc[0]
            rec = compute_payroll(conn, emp, month, bonus, manual, ot_mult)
            st.info(f"الأساسي {rec['base']:,.0f} | إضافي +{rec['ot_pay']:,.0f} | "
                    f"غياب -{rec['abs_ded']:,.0f} | تأخير -{rec['late_ded']:,.0f} | "
                    f"سلفة -{rec['loan_ded']:,.0f} | تأمينات -{rec['insurance']:,.0f} | "
                    f"ضريبة -{rec['tax']:,.0f} | الصافي {rec['net']:,.2f}")
            if st.button("اعتماد"):
                if scalar(conn, "SELECT COUNT(*) FROM payroll WHERE emp_id=%s AND month_year=%s", (int(eid), month)):
                    st.error("تم الإصدار مسبقاً.")
                else:
                    with tx(conn) as c:
                        save_payroll(c, rec)
                    notify_employee(conn, int(eid), f"💰 راتب شهر {month}",
                                   f"تم إصدار راتبك. الصافي: {rec['net']:,.2f} ج.م")
                    flash("تم.")
                    st.rerun()
        else:
            st.warning("أدخل الشهر بصيغة YYYY-MM.")
    st.divider()
    pay = q(conn, 'SELECT p.id, p.month_year AS "الشهر", e.name AS "الموظف", e.department AS "القسم", '
                  'e.position AS "المسمى", p.base_salary AS "الأساسي", p.bonus AS "المكافآت", '
                  'p.overtime_hours AS "إضافي س", p.overtime_pay AS "بدل", p.unpaid_days AS "غياب ي", '
                  'p.absence_deduction AS "خصم", p.late_minutes AS "تأخير د", p.late_deduction AS "خصم تأخير", '
                  'p.loan_deduction AS "سلفة", p.manual_deductions AS "جزاءات", p.insurance AS "تأمينات", '
                  'p.tax AS "ضرائب", p.net_salary AS "الصافي" '
                  "FROM payroll p JOIN employees e ON p.emp_id=e.id ORDER BY p.id DESC")
    if pay.empty:
        return
    st.dataframe(pay.drop(columns=["id"]), use_container_width=True)
    ca, cb = st.columns(2)
    with ca:
        st.download_button("📊 تصدير Excel", to_excel(pay.drop(columns=["id"])), "payroll.xlsx", key="dl_pay")
    with cb:
        pid = st.selectbox("PDF:", pay["id"].tolist(),
                           format_func=lambda i: f"{pay[pay['id']==i]['الموظف'].values[0]} - {pay[pay['id']==i]['الشهر'].values[0]}")
        r = pay[pay["id"] == pid].iloc[0]
        rec = dict(month=r["الشهر"], base=r["الأساسي"], bonus=r["المكافآت"],
                   ot_hrs=r["إضافي س"], ot_pay=r["بدل"], unpaid_days=r["غياب ي"],
                   abs_ded=r["خصم"], late_mins=r["تأخير د"], late_ded=r["خصم تأخير"],
                   loan_ded=r["سلفة"], man_ded=r["جزاءات"], insurance=r["تأمينات"],
                   tax=r["ضرائب"], net=r["الصافي"])
        st.download_button("📄 PDF", generate_payslip_pdf(r["الموظف"], r["القسم"], r["المسمى"], rec),
                           f"Payslip_{pid}.pdf", mime="application/pdf", key="dl_pdf")

def page_kpi(conn):
    st.title("⭐ تقييم الأداء")
    emps = q(conn, "SELECT id, name, base_salary FROM employees WHERE status='نشط'")
    if emps.empty:
        st.info("لا يوجد موظفون.")
        return
    with st.form("kpi_form"):
        eid = st.selectbox("الموظف:", emps["id"].tolist(),
                           format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
        yr = st.number_input("السنة:", value=now_cairo().year, step=1)
        k = st.slider("الأهداف (40):", 0, 40, 32)
        ql = st.slider("الجودة (20):", 0, 20, 16)
        at = st.slider("الالتزام (20):", 0, 20, 18)
        tm = st.slider("التعاون (20):", 0, 20, 16)
        inc = st.number_input("الزيادة %:", 0.0, 100.0, 0.0)
        cm = st.text_area("ملاحظات:")
        if st.form_submit_button("اعتماد"):
            if scalar(conn, "SELECT COUNT(*) FROM performance_reviews WHERE emp_id=%s AND review_year=%s", (int(eid), int(yr))):
                st.error("يوجد تقييم لهذه السنة.")
            else:
                tot = k + ql + at + tm
                base = float(emps[emps["id"] == eid]["base_salary"].values[0])
                with tx(conn) as c:
                    c.execute("INSERT INTO performance_reviews (emp_id,review_year,kpi_score,quality_score,"
                              "attendance_score,teamwork_score,total_score,rating,salary_increase_pct,comments,review_date) "
                              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                              (int(eid), int(yr), k, ql, at, tm, tot, get_rating_label(tot), inc, cm, str(today_cairo())))
                    if inc > 0:
                        c.execute("UPDATE employees SET base_salary=%s WHERE id=%s",
                                  (round(base * (1 + inc / 100), 2), int(eid)))
                flash(f"تم ({tot}/100 - {get_rating_label(tot)}).")
                st.rerun()
    st.divider()
    rv = q(conn, 'SELECT e.name AS "الموظف", p.review_year AS "السنة", p.total_score AS "النتيجة", '
                 'p.rating AS "التقدير", p.salary_increase_pct AS "الزيادة %", p.comments AS "ملاحظات" '
                 "FROM performance_reviews p JOIN employees e ON p.emp_id=e.id ORDER BY p.id DESC")
    st.dataframe(rv, use_container_width=True)

def page_reports(conn):
    st.title("📈 التقارير المتقدمة")
    t_att, t_pay, t_ot, t_perf = st.tabs(["📍 الحضور", "💰 الرواتب", "⏰ الإضافي", "⭐ الأداء"])
    
    with t_att:
        month = st.text_input("الشهر (YYYY-MM):", value=now_cairo().strftime("%Y-%m"), key="rep_att")
        if valid_month(month):
            data = q(conn, """
                SELECT e.name, e.department,
                    COUNT(CASE WHEN a.status='حاضر' THEN 1 END) AS present,
                    COUNT(CASE WHEN a.status='تأخير' THEN 1 END) AS late,
                    COUNT(CASE WHEN a.status='غائب' THEN 1 END) AS absent,
                    SUM(a.late_minutes) AS total_late,
                    SUM(a.overtime_hours) AS total_ot
                FROM employees e
                LEFT JOIN attendance a ON e.id=a.emp_id AND LEFT(a.shift_date,7)=%s
                WHERE e.status='نشط'
                GROUP BY e.id, e.name, e.department
                ORDER BY e.department, e.name
            """, (month,))
            st.dataframe(data, use_container_width=True)
            if not data.empty:
                st.download_button("📥 تصدير", to_excel(data), f"attendance_report_{month}.xlsx")
    
    with t_pay:
        month = st.text_input("الشهر (YYYY-MM):", value=now_cairo().strftime("%Y-%m"), key="rep_pay")
        if valid_month(month):
            data = q(conn, """
                SELECT e.department,
                    COUNT(DISTINCT p.emp_id) AS emp_count,
                    SUM(p.base_salary) AS total_base,
                    SUM(p.bonus) AS total_bonus,
                    SUM(p.overtime_pay) AS total_ot,
                    SUM(p.net_salary) AS total_net,
                    SUM(p.tax) AS total_tax,
                    SUM(p.insurance) AS total_ins
                FROM payroll p
                JOIN employees e ON p.emp_id=e.id
                WHERE p.month_year=%s
                GROUP BY e.department
            """, (month,))
            st.dataframe(data, use_container_width=True)
            if not data.empty:
                fig = px.bar(data, x="department", y=["total_base", "total_bonus", "total_ot"],
                            barmode="group", title="توزيع الرواتب حسب القسم")
                st.plotly_chart(fig, use_container_width=True)
    
    with t_ot:
        month = st.text_input("الشهر (YYYY-MM):", value=now_cairo().strftime("%Y-%m"), key="rep_ot")
        if valid_month(month):
            data = q(conn, """
                SELECT e.name, e.department,
                    SUM(a.overtime_hours) AS ot_hours,
                    COUNT(DISTINCT a.shift_date) AS ot_days
                FROM employees e
                JOIN attendance a ON e.id=a.emp_id
                WHERE LEFT(a.shift_date,7)=%s AND a.overtime_hours>0
                GROUP BY e.id, e.name, e.department
                ORDER BY ot_hours DESC
            """, (month,))
            st.dataframe(data, use_container_width=True)
            if not data.empty:
                fig = px.bar(data.head(10), x="name", y="ot_hours", color="department",
                            title="أعلى 10 موظفين في الساعات الإضافية")
                st.plotly_chart(fig, use_container_width=True)
    
    with t_perf:
        year = st.number_input("السنة:", value=now_cairo().year, key="rep_perf")
        data = q(conn, """
            SELECT e.name, e.department, pr.total_score, pr.rating, pr.salary_increase_pct
            FROM employees e
            JOIN performance_reviews pr ON e.id=pr.emp_id
            WHERE pr.review_year=%s
            ORDER BY pr.total_score DESC
        """, (int(year),))
        st.dataframe(data, use_container_width=True)
        if not data.empty:
            fig = px.bar(data, x="name", y="total_score", color="department",
                        title=f"تقييم الأداء - {year}")
            st.plotly_chart(fig, use_container_width=True)

def page_notifications(conn):
    st.title("📢 إدارة الإشعارات")
    t_settings, t_logs, t_test = st.tabs(["⚙️ الإعدادات", "📋 السجل", "🧪 اختبار"])
    
    with t_settings:
        st.info("📱 WhatsApp (Meta Cloud API) | 💬 Telegram | 📧 Email")
        settings = q(conn, "SELECT * FROM notification_settings WHERE id=1").iloc[0]
        with st.form("notif_settings"):
            st.subheader("📱 WhatsApp")
            wa_enabled = st.checkbox("تفعيل WhatsApp", value=bool(settings["whatsapp_enabled"]))
            wa_token = st.text_input("Access Token", type="password", value=os.environ.get("WHATSAPP_TOKEN", ""))
            wa_phone_id = st.text_input("Phone Number ID", value=os.environ.get("WHATSAPP_PHONE_NUMBER_ID", ""))
            
            st.divider()
            st.subheader("💬 Telegram")
            tg_enabled = st.checkbox("تفعيل Telegram", value=bool(settings["telegram_enabled"]))
            tg_token = st.text_input("Bot Token", type="password", value=os.environ.get("TELEGRAM_BOT_TOKEN", ""))
            
            st.divider()
            st.subheader("📧 Email")
            em_enabled = st.checkbox("تفعيل Email", value=bool(settings["email_enabled"]))
            em_host = st.text_input("SMTP Host", value=os.environ.get("SMTP_HOST", ""))
            em_port = st.number_input("SMTP Port", value=int(os.environ.get("SMTP_PORT", 587)))
            em_user = st.text_input("Username", value=os.environ.get("SMTP_USER", ""))
            em_pass = st.text_input("Password", type="password", value=os.environ.get("SMTP_PASS", ""))
            
            st.divider()
            admin_phone = st.text_input("هاتف الإدارة", value=settings["admin_phone"] or "")
            admin_tg = st.text_input("Telegram ID للإدارة", value=settings["admin_telegram_id"] or "")
            admin_email = st.text_input("Email الإدارة", value=settings["admin_email"] or "")
            
            if st.form_submit_button("💾 حفظ", type="primary"):
                with tx(conn) as c:
                    c.execute("""UPDATE notification_settings SET 
                        whatsapp_enabled=%s, telegram_enabled=%s, email_enabled=%s,
                        admin_phone=%s, admin_telegram_id=%s, admin_email=%s WHERE id=1""",
                        (1 if wa_enabled else 0, 1 if tg_enabled else 0, 1 if em_enabled else 0,
                         admin_phone, admin_tg, admin_email))
                if wa_token: os.environ["WHATSAPP_TOKEN"] = wa_token
                if wa_phone_id: os.environ["WHATSAPP_PHONE_NUMBER_ID"] = wa_phone_id
                if tg_token: os.environ["TELEGRAM_BOT_TOKEN"] = tg_token
                if em_host:
                    os.environ["SMTP_HOST"] = em_host
                    os.environ["SMTP_PORT"] = str(em_port)
                    os.environ["SMTP_USER"] = em_user
                    os.environ["SMTP_PASS"] = em_pass
                flash("تم الحفظ.")
                st.rerun()
    
    with t_logs:
        logs = q(conn, """
            SELECT channel AS "القناة", recipient AS "المستلم", subject AS "الموضوع",
                   status AS "الحالة", error AS "الخطأ", created_at AS "الوقت"
            FROM notification_logs ORDER BY id DESC LIMIT 200
        """)
        st.dataframe(logs, use_container_width=True)
        if not logs.empty:
            st.download_button("📥 تصدير", to_excel(logs), "notification_logs.xlsx")
    
    with t_test:
        with st.form("test_notif"):
            channel = st.selectbox("القناة:", ["whatsapp", "telegram", "email"])
            recipient = st.text_input("المستلم:")
            subject = st.text_input("الموضوع:", value="اختبار")
            message = st.text_area("الرسالة:", value="رسالة اختبار")
            if st.form_submit_button("🚀 إرسال", type="primary"):
                if channel == "whatsapp":
                    r = send_whatsapp(recipient, f"{subject}\n\n{message}")
                elif channel == "telegram":
                    r = send_telegram(recipient, f"<b>{subject}</b>\n\n{message}")
                elif channel == "email":
                    r = send_email(recipient, subject, f"<h2>{subject}</h2><p>{message}</p>")
                if r.get("success"):
                    st.success("✅ تم الإرسال!")
                else:
                    st.error(f"❌ فشل: {r.get('error')}")

def page_accounting(conn):
    st.title("🧮 التكامل المحاسبي")
    t_export, t_chart = st.tabs(["📤 تصدير القيود", "📊 خريطة الحسابات"])
    
    with t_export:
        month = st.text_input("الشهر (YYYY-MM):", value=now_cairo().strftime("%Y-%m"))
        if valid_month(month):
            journal = get_payroll_journal(conn, month)
            if not journal.empty:
                total_debit = journal["debit"].sum()
                total_credit = journal["credit"].sum()
                c1, c2, c3 = st.columns(3)
                c1.metric("عدد القيود", f"{len(journal)}")
                c2.metric("إجمالي المدين", f"{total_debit:,.2f}")
                c3.metric("إجمالي الدائن", f"{total_credit:,.2f}")
                st.dataframe(journal, use_container_width=True)
                st.download_button("📊 CSV", journal.to_csv(index=False).encode("utf-8-sig"),
                                  f"journal_{month}.csv", mime="text/csv")
            else:
                st.warning("لا توجد رواتب لهذا الشهر.")
    
    with t_chart:
        chart_df = pd.DataFrame([
            {"الكود": v["code"], "الاسم": v["name"], "النوع": k}
            for k, v in DEFAULT_CHART_OF_ACCOUNTS.items()
        ])
        st.dataframe(chart_df, use_container_width=True)

def page_webhooks(conn):
    st.title("🔗 Webhooks")
    st.info("Webhooks ترسل إشعارات للأنظمة الخارجية عند حدوث أحداث معينة.")
    
    t_list, t_add = st.tabs(["📋 القائمة", "➕ إضافة"])
    with t_list:
        hooks = q(conn, "SELECT * FROM webhooks ORDER BY id DESC")
        if not hooks.empty:
            st.dataframe(hooks.drop(columns=["id"]), use_container_width=True)
            hid = st.selectbox("اختر Webhook:", hooks["id"].tolist(),
                              format_func=lambda i: hooks[hooks["id"]==i]["event_type"].values[0])
            if st.button("🗑️ حذف"):
                with tx(conn) as c:
                    c.execute("DELETE FROM webhooks WHERE id=%s", (int(hid),))
                flash("تم الحذف.")
                st.rerun()
        else:
            st.info("لا توجد Webhooks.")
    
    with t_add:
        with st.form("add_hook"):
            event = st.selectbox("الحدث:", [
                "attendance.created", "payroll.created", "leave.approved",
                "leave.rejected", "loan.approved", "employee.created"
            ])
            url = st.text_input("URL:")
            secret = st.text_input("Secret (اختياري):", type="password")
            if st.form_submit_button("➕ إضافة"):
                if url.strip():
                    with tx(conn) as c:
                        c.execute("INSERT INTO webhooks (event_type, url, secret, is_active, created_at) VALUES (%s,%s,%s,1,%s)",
                                  (event, url.strip(), secret.strip(), str(now_cairo())))
                    flash("تمت الإضافة.")
                    st.rerun()

def page_audit(conn):
    st.title("📜 سجل التدقيق")
    logs = q(conn, """
        SELECT l.id, u.username AS "المستخدم", l.action AS "العملية",
               l.details AS "التفاصيل", l.created_at AS "الوقت"
        FROM audit_logs l LEFT JOIN users u ON l.user_id=u.id
        ORDER BY l.id DESC LIMIT 500
    """)
    st.dataframe(logs.drop(columns=["id"]), use_container_width=True)
    if not logs.empty:
        st.download_button("📥 تصدير", to_excel(logs.drop(columns=["id"])), "audit_log.xlsx")

# ==================== بوابة الموظف ====================
def employee_portal(conn, emp_id):
    st.title("👤 بوابتي")
    ei = q(conn, "SELECT * FROM employees WHERE id=%s", (emp_id,))
    if ei.empty:
        st.warning("ملفك غير موجود.")
        return
    ei = ei.iloc[0]
    sh = q(conn, "SELECT * FROM shifts WHERE id=%s", (int(ei["shift_id"]),))
    if sh.empty:
        st.warning("لم تُحدد وردية.")
        return
    sh = sh.iloc[0]
    c1, c2, c3, c4 = st.columns(4)
    c1.info(f"الموظف: {ei['name']}")
    c2.info(f"الوردية: {sh['shift_name']}")
    c3.success(f"المواعيد: {sh['start_time']} - {sh['end_time']}")
    c4.warning(f"الرصيد: {ei['leave_balance']} يوم")

    t_gps, t1, t2, t3, t4 = st.tabs(["📍 الحضور", "🏖️ الإجازات", "💸 السُلف", "💰 رواتبي", "⭐ تقييماتي"])
    with t_gps:
        gs = q(conn, "SELECT * FROM company_settings WHERE id=1").iloc[0]
        off_lat, off_lon, max_rad = float(gs["office_lat"]), float(gs["office_lon"]), float(gs["allowed_radius_meters"])
        loc = get_geolocation(component_key="emp_checkin_loc")
        in_range, dist, lat, lon = False, None, None, None
        if loc and "coords" in loc:
            lat, lon = loc["coords"]["latitude"], loc["coords"]["longitude"]
            dist = calculate_distance_meters(lat, lon, off_lat, off_lon)
            in_range = dist <= max_rad
            st.write(f"📡 **المسافة:** `{dist:,.1f} م` (المسموح: `{max_rad:,.0f} م`)")
        else:
            st.warning("⏳ جاري تحديد الموقع...")
        st.divider()
        open_att = q(conn, "SELECT * FROM attendance WHERE emp_id=%s AND check_in_ts IS NOT NULL "
                           "AND check_out_ts IS NULL AND check_in_ts<>'يدوي' ORDER BY id DESC LIMIT 1", (emp_id,))
        if open_att.empty:
            if lat is not None:
                if in_range:
                    st.success(f"🟢 داخل النطاق. ورديتك: **{sh['shift_name']}**")
                    if st.button("🟢 تسجيل الحضور", type="primary", use_container_width=True):
                        now = now_cairo()
                        s_t = datetime.strptime(sh["start_time"], "%H:%M").time()
                        e_t = datetime.strptime(sh["end_time"], "%H:%M").time()
                        base_date = now.date() - timedelta(days=1) if (int(sh["is_overnight"]) == 1 and now.time() <= e_t) else now.date()
                        if scalar(conn, "SELECT COUNT(*) FROM attendance WHERE emp_id=%s AND shift_date=%s", (emp_id, str(base_date))):
                            st.error("يوجد تسجيل لهذا اليوم.")
                        else:
                            start_dt = datetime.combine(base_date, s_t)
                            late = 0
                            status = "حاضر"
                            if now > start_dt + timedelta(minutes=int(sh["grace_minutes"])):
                                late = int((now - start_dt).total_seconds() // 60)
                                status = "تأخير"
                            with tx(conn) as c:
                                c.execute("INSERT INTO attendance (emp_id,shift_date,check_in_ts,late_minutes,status,"
                                          "latitude,longitude,distance_meters,source) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'gps')",
                                          (emp_id, str(base_date), now.strftime("%Y-%m-%d %H:%M:%S"),
                                           late, status, lat, lon, dist))
                            st.rerun()
                else:
                    st.error(f"🔴 خارج النطاق بـ **{dist - max_rad:,.1f} م**.")
        else:
            rec = open_att.iloc[0]
            in_dt = datetime.strptime(rec["check_in_ts"], "%Y-%m-%d %H:%M:%S")
            st.info(f"🕒 وردية نشطة: بدأت `{rec['shift_date']}` الساعة `{in_dt.strftime('%H:%M:%S')}`")
            if lat is not None and in_range:
                if st.button("🔴 تسجيل الانصراف", type="primary", use_container_width=True):
                    now = now_cairo()
                    wh = round(max(0.0, (now - in_dt).total_seconds() / 3600.0), 2)
                    sched = get_shift_duration_hours(sh["start_time"], sh["end_time"])
                    ot = round(max(0.0, wh - sched), 2)
                    with tx(conn) as c:
                        c.execute("UPDATE attendance SET check_out_ts=%s, worked_hours=%s, overtime_hours=%s WHERE id=%s",
                                  (now.strftime("%Y-%m-%d %H:%M:%S"), wh, ot, int(rec["id"])))
                    st.balloons()
                    st.rerun()
        st.divider()
        my = q(conn, 'SELECT shift_date AS "التاريخ", check_in_ts AS "الحضور", check_out_ts AS "الانصراف", '
                     'late_minutes AS "التأخير", worked_hours AS "العمل", overtime_hours AS "الإضافي", '
                     'status AS "الحالة", source AS "المصدر" FROM attendance WHERE emp_id=%s ORDER BY id DESC LIMIT 100',
               (emp_id,))
        st.dataframe(my, use_container_width=True)
    with t1:
        with st.form("leave_req", clear_on_submit=True):
            lt = st.selectbox("النوع:", LEAVE_TYPES)
            sd = st.date_input("من:", value=today_cairo())
            ed = st.date_input("إلى:", value=today_cairo())
            rs = st.text_area("السبب:")
            if st.form_submit_button("إرسال"):
                days = (ed - sd).days + 1
                overlap = scalar(conn, "SELECT COUNT(*) FROM leave_requests WHERE emp_id=%s "
                                       "AND status IN ('قيد المراجعة','مقبولة') AND start_date<=%s AND end_date>=%s",
                                 (emp_id, str(ed), str(sd)))
                if days < 1:
                    st.error("تاريخ النهاية قبل البداية.")
                elif days > 60:
                    st.error("أقصى مدة 60 يوماً.")
                elif overlap:
                    st.error("يوجد طلب متداخل.")
                elif lt in BALANCE_LEAVES and days > int(ei["leave_balance"]):
                    st.error(f"رصيدك ({ei['leave_balance']}) لا يكفي.")
                else:
                    with tx(conn) as c:
                        c.execute("INSERT INTO leave_requests (emp_id,leave_type,start_date,end_date,days_count,reason,created_at) "
                                  "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                  (emp_id, lt, str(sd), str(ed), days, rs, str(today_cairo())))
                    flash("تم الإرسال.")
                    st.rerun()
        st.dataframe(q(conn, 'SELECT leave_type AS "النوع", start_date AS "من", end_date AS "إلى", '
                             'days_count AS "الأيام", status AS "الحالة" FROM leave_requests '
                             "WHERE emp_id=%s ORDER BY id DESC", (emp_id,)), use_container_width=True)
    with t2:
        with st.form("loan_req", clear_on_submit=True):
            amt = st.number_input("المبلغ:", min_value=100.0, step=500.0)
            inst = st.number_input("الأشهر:", min_value=1, max_value=24, value=3)
            rs = st.text_area("السبب:")
            if st.form_submit_button("إرسال"):
                monthly = round(amt / inst, 2)
                existing = float(scalar(conn, "SELECT COALESCE(SUM(monthly_installment),0) FROM loans "
                                              "WHERE emp_id=%s AND status IN ('نشط','قيد المراجعة')",
                                        (emp_id,), default=0.0))
                if monthly + existing > float(ei["base_salary"]) * MAX_LOAN_RATIO:
                    st.error(f"الأقساط تتجاوز {int(MAX_LOAN_RATIO*100)}% من الراتب.")
                else:
                    with tx(conn) as c:
                        c.execute("INSERT INTO loans (emp_id,total_amount,installments,monthly_installment,"
                                  "remaining_amount,reason,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                  (emp_id, amt, int(inst), monthly, amt, rs, str(today_cairo())))
                    flash("تم الإرسال.")
                    st.rerun()
        st.dataframe(q(conn, 'SELECT total_amount AS "المبلغ", installments AS "الأشهر", '
                             'monthly_installment AS "القسط", remaining_amount AS "المتبقي", status AS "الحالة" '
                             "FROM loans WHERE emp_id=%s ORDER BY id DESC", (emp_id,)), use_container_width=True)
    with t3:
        mp = q(conn, "SELECT * FROM payroll WHERE emp_id=%s ORDER BY id DESC", (emp_id,))
        if mp.empty:
            st.info("لا توجد رواتب.")
        else:
            st.dataframe(mp[["month_year", "base_salary", "overtime_pay", "absence_deduction",
                             "late_deduction", "loan_deduction", "net_salary"]], use_container_width=True)
            m = st.selectbox("الشهر:", mp["month_year"].tolist())
            r = mp[mp["month_year"] == m].iloc[0]
            st.download_button("📄 PDF",
                               generate_payslip_pdf(ei["name"], ei["department"], ei["position"], pay_row_to_rec(r)),
                               f"My_Payslip_{m}.pdf", mime="application/pdf", key="my_pdf")
    with t4:
        rv = q(conn, 'SELECT review_year AS "السنة", total_score AS "النتيجة", rating AS "التقدير", '
                     'comments AS "ملاحظات" FROM performance_reviews WHERE emp_id=%s ORDER BY review_year DESC',
               (emp_id,))
        if rv.empty:
            st.info("لا توجد تقييمات.")
        else:
            st.dataframe(rv, use_container_width=True)

# ==================== التشغيل ====================
def main():
    if not st.session_state.get("logged_in"):
        login_screen()
        st.stop()
    conn = get_connection()
    try:
        info = st.session_state.user_info
        role, emp_id = info["role"], info["emp_id"]
        st.sidebar.title(f"مرحباً، {info['username']}")
        st.sidebar.caption(f"الصلاحية: {role} | 🇪🇬 القاهرة")
        if st.sidebar.button("🚪 خروج"):
            for k in ("logged_in", "user_info", "must_change"):
                st.session_state.pop(k, None)
            st.rerun()
        st.sidebar.divider()
        show_flash()
        if st.session_state.get("must_change"):
            change_password_page(conn, forced=True)
            return
        if role == "مدير":
            pl = int(scalar(conn, "SELECT COUNT(*) FROM leave_requests WHERE status='قيد المراجعة'"))
            pn = int(scalar(conn, "SELECT COUNT(*) FROM loans WHERE status='قيد المراجعة'"))
            fp_pending = int(scalar(conn, "SELECT COUNT(*) FROM fingerprint_logs WHERE processed=0 AND emp_id IS NOT NULL"))
            pages = {
                "dash": "📊 لوحة التحكم",
                "shifts": "🕒 الورديات",
                "emps": "👥 الموظفون",
                "att": "📍 الحضور",
                "fp_devices": "🔑 أجهزة البصمة",
                "fp_process": f"⚙️ معالجة البصمة ({fp_pending})" if fp_pending else "⚙️ معالجة البصمة",
                "leaves": f"🏖️ الإجازات ({pl})" if pl else "🏖️ الإجازات",
                "loans": f"💸 السلف ({pn})" if pn else "💸 السلف",
                "pay": "💰 الرواتب",
                "kpi": "⭐ التقييم",
                "reports": "📈 التقارير",
                "notifications": "📢 الإشعارات",
                "accounting": "🧮 المحاسبة",
                "webhooks": "🔗 Webhooks",
                "audit": "📜 التدقيق",
                "pw": "🔑 كلمة المرور",
            }
            key = st.sidebar.radio("القائمة:", list(pages), format_func=lambda k: pages[k])
            if key == "dash": page_dashboard(conn, pl, pn)
            elif key == "shifts": page_shifts(conn)
            elif key == "emps": page_employees(conn)
            elif key == "att": page_attendance(conn)
            elif key == "fp_devices": page_fingerprint_devices(conn)
            elif key == "fp_process": page_fingerprint_processing(conn)
            elif key == "leaves": page_leaves(conn)
            elif key == "loans": page_loans(conn)
            elif key == "pay": page_payroll(conn)
            elif key == "kpi": page_kpi(conn)
            elif key == "reports": page_reports(conn)
            elif key == "notifications": page_notifications(conn)
            elif key == "accounting": page_accounting(conn)
            elif key == "webhooks": page_webhooks(conn)
            elif key == "audit": page_audit(conn)
            elif key == "pw": change_password_page(conn)
        elif role == "موظف":
            if not emp_id:
                st.warning("حسابك غير مربوط.")
            else:
                menu = st.sidebar.radio("القائمة:", ["portal", "pw"],
                                        format_func=lambda k: "👤 بوابتي" if k == "portal" else "🔑 كلمة المرور")
                if menu == "portal":
                    employee_portal(conn, int(emp_id))
                else:
                    change_password_page(conn)
        else:
            st.error("صلاحية غير معروفة.")
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        st.error(f"خطأ: {e}")
    finally:
        conn.close()

st.set_page_config(page_title="نظام HR المتكامل - Cloud ERP v3.0", page_icon="🏢", layout="wide")
st.markdown("""
<style>
.main, .stSidebar { direction: rtl; text-align: right; }
div[data-testid="stMetricValue"] { text-align: right; }
.stTextInput input, .stTextArea textarea, .stNumberInput input { text-align: right; }
</style>
""", unsafe_allow_html=True)

main()