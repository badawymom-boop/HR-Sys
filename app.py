# -*- coding: utf-8 -*-
"""نظام HR المتكامل - Cloud ERP (نسخة محسّنة)"""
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

warnings.filterwarnings("ignore", category=UserWarning)
CAIRO_TZ = ZoneInfo("Africa/Cairo")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
BALANCE_LEAVES = ("إجازة اعتيادية", "إجازة عارضة")
LEAVE_TYPES = ["إجازة اعتيادية", "إجازة عارضة", "إجازة مرضية", "إجازة بدون أجر"]
DEPARTMENTS = ["تكنولوجيا المعلومات", "المبيعات", "المالية", "الموارد البشرية", "العمليات"]
MAX_LOGIN_ATTEMPTS = 5
LOCK_SECONDS = 300
MAX_LOAN_RATIO = 0.5  # أقصى نسبة أقساط من الراتب الأساسي


def now_cairo():
    return datetime.now(CAIRO_TZ).replace(tzinfo=None)


def today_cairo():
    return now_cairo().date()


st.set_page_config(page_title="نظام HR المتكامل - Cloud ERP", page_icon="🏢", layout="wide")
st.markdown("""
<style>
.main, .stSidebar { direction: rtl; text-align: right; }
div[data-testid="stMetricValue"] { text-align: right; }
.stTextInput input, .stTextArea textarea, .stNumberInput input { text-align: right; }
</style>
""", unsafe_allow_html=True)


# ============ دوال مساعدة ============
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
    # توافق مع الحسابات القديمة (SHA-256 بدون salt) - تُرقّى تلقائياً عند الدخول
    return hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)


def is_legacy_hash(stored):
    return not stored.startswith("pbkdf2$")


def format_ar(text):
    return get_display(arabic_reshaper.reshape(str(text)))


def calculate_distance_meters(lat1, lon1, lat2, lon2):
    R = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)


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


# ============ قاعدة البيانات ============
def get_connection():
    return psycopg2.connect(st.secrets["DATABASE_URL"])


@contextmanager
def tx(conn):
    """معاملة آمنة: commit عند النجاح و rollback عند أي خطأ"""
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
    """تنفيذ استعلام قراءة وإرجاع DataFrame"""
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
            c.execute('''CREATE TABLE IF NOT EXISTS shifts (
                id SERIAL PRIMARY KEY, shift_name TEXT NOT NULL, start_time TEXT NOT NULL,
                end_time TEXT NOT NULL, grace_minutes INTEGER DEFAULT 15, is_overnight INTEGER DEFAULT 0)''')
            c.execute('''CREATE TABLE IF NOT EXISTS employees (
                id SERIAL PRIMARY KEY, name TEXT NOT NULL, department TEXT NOT NULL, position TEXT NOT NULL,
                base_salary DOUBLE PRECISION NOT NULL, hire_date TEXT NOT NULL, leave_balance INTEGER DEFAULT 21,
                shift_id INTEGER DEFAULT 1 REFERENCES shifts(id), status TEXT DEFAULT 'نشط')''')
            c.execute('''CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
                role TEXT NOT NULL, emp_id INTEGER REFERENCES employees(id))''')
            c.execute('''CREATE TABLE IF NOT EXISTS attendance (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id), shift_date TEXT NOT NULL,
                check_in_ts TEXT, check_out_ts TEXT, late_minutes INTEGER DEFAULT 0,
                worked_hours DOUBLE PRECISION DEFAULT 0.0, overtime_hours DOUBLE PRECISION DEFAULT 0.0,
                status TEXT NOT NULL, latitude DOUBLE PRECISION, longitude DOUBLE PRECISION,
                distance_meters DOUBLE PRECISION)''')
            c.execute('''CREATE TABLE IF NOT EXISTS company_settings (
                id INTEGER PRIMARY KEY, office_lat DOUBLE PRECISION NOT NULL, office_lon DOUBLE PRECISION NOT NULL,
                allowed_radius_meters DOUBLE PRECISION NOT NULL, overtime_multiplier DOUBLE PRECISION DEFAULT 1.5)''')
            c.execute('''CREATE TABLE IF NOT EXISTS leave_requests (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id), leave_type TEXT NOT NULL,
                start_date TEXT NOT NULL, end_date TEXT NOT NULL, days_count INTEGER NOT NULL, reason TEXT,
                status TEXT DEFAULT 'قيد المراجعة', created_at TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS loans (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id), total_amount DOUBLE PRECISION NOT NULL,
                installments INTEGER NOT NULL, monthly_installment DOUBLE PRECISION NOT NULL,
                remaining_amount DOUBLE PRECISION NOT NULL, reason TEXT, status TEXT DEFAULT 'قيد المراجعة',
                created_at TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS payroll (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id), month_year TEXT NOT NULL,
                base_salary DOUBLE PRECISION, bonus DOUBLE PRECISION DEFAULT 0, overtime_hours DOUBLE PRECISION DEFAULT 0,
                overtime_pay DOUBLE PRECISION DEFAULT 0, late_minutes INTEGER DEFAULT 0,
                late_deduction DOUBLE PRECISION DEFAULT 0, unpaid_days INTEGER DEFAULT 0,
                absence_deduction DOUBLE PRECISION DEFAULT 0, loan_deduction DOUBLE PRECISION DEFAULT 0,
                manual_deductions DOUBLE PRECISION DEFAULT 0, insurance DOUBLE PRECISION DEFAULT 0,
                tax DOUBLE PRECISION DEFAULT 0, net_salary DOUBLE PRECISION)''')
            c.execute('''CREATE TABLE IF NOT EXISTS performance_reviews (
                id SERIAL PRIMARY KEY, emp_id INTEGER REFERENCES employees(id), review_year INTEGER NOT NULL,
                kpi_score INTEGER NOT NULL, quality_score INTEGER NOT NULL, attendance_score INTEGER NOT NULL,
                teamwork_score INTEGER NOT NULL, total_score INTEGER NOT NULL, rating TEXT NOT NULL,
                salary_increase_pct DOUBLE PRECISION DEFAULT 0, comments TEXT, review_date TEXT NOT NULL)''')
            c.execute("CREATE INDEX IF NOT EXISTS idx_att_emp_date ON attendance(emp_id, shift_date)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_pay_emp_month ON payroll(emp_id, month_year)")

            c.execute("SELECT id FROM shifts LIMIT 1")
            if not c.fetchone():
                c.execute("INSERT INTO shifts (shift_name,start_time,end_time,grace_minutes,is_overnight) VALUES ('الوردية الصباحية','09:00','17:00',15,0)")
                c.execute("INSERT INTO shifts (shift_name,start_time,end_time,grace_minutes,is_overnight) VALUES ('الوردية المسائية','15:00','23:00',15,0)")
                c.execute("INSERT INTO shifts (shift_name,start_time,end_time,grace_minutes,is_overnight) VALUES ('الوردية الليلية (ممتدة)','22:00','06:00',15,1)")
            c.execute("SELECT id FROM users WHERE username = 'admin'")
            if not c.fetchone():
                init_pw = st.secrets.get("ADMIN_PASSWORD", "admin123")
                c.execute("INSERT INTO users (username,password,role,emp_id) VALUES (%s,%s,%s,%s)",
                          ("admin", hash_password(init_pw), "مدير", None))
            c.execute("SELECT id FROM company_settings WHERE id = 1")
            if not c.fetchone():
                c.execute("INSERT INTO company_settings VALUES (1, 30.0444, 31.2357, 100.0, 1.5)")
    finally:
        conn.close()
    # فهرس فريد لمنع تكرار راتب نفس الموظف في نفس الشهر (يتم تخطيه إن وُجدت بيانات مكررة قديمة)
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
        st.error(f"خطأ في الاتصال بقاعدة البيانات. تأكد من إضافة DATABASE_URL في Secrets. التفاصيل: {e}")
        st.stop()


# ============ حسابات الرواتب ============
def valid_month(m):
    return bool(MONTH_RE.match(m or ""))


def get_monthly_attendance_metrics(conn, emp_id, month_year):
    unpaid = int(scalar(conn, "SELECT COUNT(*) FROM attendance WHERE emp_id=%s AND LEFT(shift_date,7)=%s "
                              "AND status IN ('غائب','إجازة بدون أجر')", (emp_id, month_year)))
    r = q(conn, "SELECT COALESCE(SUM(late_minutes),0) AS lm, COALESCE(SUM(overtime_hours),0) AS ot "
                "FROM attendance WHERE emp_id=%s AND LEFT(shift_date,7)=%s", (emp_id, month_year)).iloc[0]
    return unpaid, int(r["lm"]), float(r["ot"])


def get_active_loan_installment(conn, emp_id):
    res = q(conn, "SELECT id, monthly_installment, remaining_amount FROM loans "
                  "WHERE emp_id=%s AND status='نشط' AND remaining_amount>0", (emp_id,))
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
    """حساب كامل للراتب (دالة موحّدة للإصدار الفردي والجماعي)"""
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


# ============ التصدير ============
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
    else:  # لا يوجد خط عربي: نستخدم تسميات إنجليزية لتفادي الانهيار
        pdf.set_font("Helvetica", size=11)
        txt = lambda t: str(t).encode("latin-1", "replace").decode("latin-1")

    ar = font_path is not None
    L = (lambda a, e: a if ar else e)
    nl = dict(new_x="LMARGIN", new_y="NEXT")
    pdf.set_font_size(18)
    pdf.cell(0, 12, txt(L("مفردات مرتب موظف (Payslip)", "Payslip")), align="C", **nl)
    pdf.set_font_size(12)
    pdf.cell(0, 8, txt(L(f"عن شهر: {rec['month']}", f"Month: {rec['month']}")), align="C", **nl)
    pdf.ln(5)
    pdf.cell(0, 8, txt(L(f"اسم الموظف: {emp_name}   |   القسم: {dept} ({position})",
                         f"Employee: {emp_name} | {dept} ({position})")), align="R", **nl)
    pdf.ln(3)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(5)
    items = [
        (L("الراتب الأساسي:", "Base salary:"), rec["base"]),
        (L("الحوافز والمكافآت (+):", "Bonus (+):"), rec["bonus"]),
        (L(f"بدل ساعات إضافية ({rec['ot_hrs']} ساعة) (+):", f"Overtime ({rec['ot_hrs']} h) (+):"), rec["ot_pay"]),
        (L(f"خصم غياب ({rec['unpaid_days']} يوم) (-):", f"Absence ({rec['unpaid_days']} d) (-):"), rec["abs_ded"]),
        (L(f"خصم تأخير ({rec['late_mins']} دقيقة) (-):", f"Late ({rec['late_mins']} min) (-):"), rec["late_ded"]),
        (L("قسط السلف والقروض (-):", "Loan installment (-):"), rec["loan_ded"]),
        (L("خصومات وجزاءات إضافية (-):", "Other deductions (-):"), rec["man_ded"]),
        (L("التأمينات الاجتماعية 11% (-):", "Social insurance 11% (-):"), rec["insurance"]),
        (L("ضريبة كسب العمل (-):", "Income tax (-):"), rec["tax"]),
    ]
    for label, val in items:
        pdf.cell(85, 9, f"{float(val):,.2f}", border=1, align="L")
        pdf.cell(105, 9, txt(label), border=1, align="R", **nl)
    pdf.ln(5)
    pdf.set_font_size(14)
    pdf.cell(85, 11, f"{float(rec['net']):,.2f}", border=1, align="L")
    pdf.cell(105, 11, txt(L("صافي الراتب المستحق:", "Net salary:")), border=1, align="R", **nl)
    return bytes(pdf.output())


def pay_row_to_rec(r):
    return dict(month=r["month_year"], base=r["base_salary"], bonus=r["bonus"], ot_hrs=r["overtime_hours"],
                ot_pay=r["overtime_pay"], unpaid_days=r["unpaid_days"], abs_ded=r["absence_deduction"],
                late_mins=r["late_minutes"], late_ded=r["late_deduction"], loan_ded=r["loan_deduction"],
                man_ded=r["manual_deductions"], insurance=r["insurance"], tax=r["tax"], net=r["net_salary"])


# ============ تسجيل الدخول ============
def login_screen():
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.title("🔐 تسجيل الدخول لنظام الموارد البشرية")
        locked_until = st.session_state.get("lock_until", 0)
        if _time.time() < locked_until:
            st.error(f"تم إيقاف المحاولات مؤقتاً. حاول بعد {int(locked_until - _time.time())} ثانية.")
            return
        with st.form("login_form"):
            username = st.text_input("اسم المستخدم")
            password = st.text_input("كلمة المرور", type="password")
            if st.form_submit_button("دخول", use_container_width=True):
                conn = get_connection()
                try:
                    df = q(conn, "SELECT u.id, u.username, u.password, u.role, u.emp_id, e.status AS emp_status "
                                 "FROM users u LEFT JOIN employees e ON u.emp_id = e.id WHERE u.username=%s",
                           (username.strip(),))
                    ok = False
                    if not df.empty:
                        u = df.iloc[0]
                        ok = verify_password(password, u["password"])
                        if ok and u["emp_id"] is not None and not pd.isna(u["emp_id"]) and u["emp_status"] != "نشط":
                            st.error("هذا الحساب موقوف. راجع إدارة الموارد البشرية.")
                            return
                    if ok:
                        if is_legacy_hash(u["password"]):
                            with tx(conn) as c:
                                c.execute("UPDATE users SET password=%s WHERE id=%s", (hash_password(password), int(u["id"])))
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
                        st.error("اسم المستخدم أو كلمة المرور غير صحيحة!")
                finally:
                    conn.close()


def change_password_page(conn, forced=False):
    st.title("🔑 تغيير كلمة المرور")
    if forced:
        st.warning("كلمة مرورك الحالية ضعيفة/افتراضية. يجب تغييرها قبل المتابعة.")
    uid = st.session_state.user_info["id"]
    with st.form("chg_pw"):
        old = st.text_input("كلمة المرور الحالية", type="password")
        new = st.text_input("كلمة المرور الجديدة (8 أحرف على الأقل)", type="password")
        new2 = st.text_input("تأكيد كلمة المرور الجديدة", type="password")
        if st.form_submit_button("تغيير", type="primary"):
            stored = scalar(conn, "SELECT password FROM users WHERE id=%s", (uid,), default="")
            if not verify_password(old, stored):
                st.error("كلمة المرور الحالية غير صحيحة.")
            elif len(new) < 8:
                st.error("كلمة المرور الجديدة قصيرة (8 أحرف على الأقل).")
            elif new != new2:
                st.error("كلمتا المرور غير متطابقتين.")
            elif new in ("admin123", st.session_state.user_info["username"]):
                st.error("كلمة المرور سهلة التخمين، اختر غيرها.")
            else:
                with tx(conn) as c:
                    c.execute("UPDATE users SET password=%s WHERE id=%s", (hash_password(new), uid))
                st.session_state.must_change = False
                flash("تم تغيير كلمة المرور بنجاح.")
                st.rerun()


# ============ صفحات المدير ============
def page_dashboard(conn, pending_leaves, pending_loans):
    st.title("📊 لوحة التحكم التحليلية والرسوم البيانية")
    emp_df = q(conn, "SELECT * FROM employees")
    loans_df = q(conn, "SELECT * FROM loans WHERE status='نشط'")
    total_ot = float(scalar(conn, "SELECT COALESCE(SUM(overtime_hours),0) FROM attendance", default=0.0))
    pay_df = q(conn, "SELECT * FROM payroll")
    active = emp_df[emp_df["status"] == "نشط"] if not emp_df.empty else pd.DataFrame()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("الموظفون النشطون", f"{len(active)} موظف")
    c2.metric("طلبات معلقة (إجازات/سلف)", f"{pending_leaves + pending_loans} طلب")
    c3.metric("إجمالي السلف القائمة", f"{loans_df['remaining_amount'].sum():,.0f}" if not loans_df.empty else "0")
    c4.metric("إجمالي الساعات الإضافية", f"{total_ot:.1f} ساعة")
    st.divider()
    if active.empty:
        st.info("لا يوجد موظفون نشطون بعد. ابدأ بإضافة موظفين من قائمة الموظفين.")
        return
    a, b = st.columns(2)
    with a:
        st.subheader("👥 توزيع الموظفين حسب الأقسام")
        d = active["department"].value_counts().reset_index()
        d.columns = ["القسم", "العدد"]
        st.plotly_chart(px.pie(d, values="العدد", names="القسم", hole=0.45), use_container_width=True)
    with b:
        st.subheader("🕒 توزيع الموظفين على الورديات")
        sd = q(conn, 'SELECT s.shift_name AS "الوردية", COUNT(e.id) AS "العدد" FROM employees e '
                     'JOIN shifts s ON e.shift_id=s.id WHERE e.status=\'نشط\' GROUP BY s.shift_name')
        if not sd.empty:
            st.plotly_chart(px.bar(sd, x="الوردية", y="العدد", text_auto=True, color="الوردية"), use_container_width=True)
    if not pay_df.empty:
        st.divider()
        st.subheader("📈 التحليل المالي لمسيرات الرواتب الشهرية")
        mp = pay_df.groupby("month_year").agg({"net_salary": "sum", "tax": "sum", "insurance": "sum",
                                               "absence_deduction": "sum", "late_deduction": "sum",
                                               "loan_deduction": "sum"}).reset_index().sort_values("month_year")
        mp["ded"] = mp[["tax", "insurance", "absence_deduction", "late_deduction", "loan_deduction"]].sum(axis=1)
        fig = go.Figure()
        fig.add_trace(go.Bar(x=mp["month_year"], y=mp["net_salary"], name="صافي الرواتب", marker_color="#2E86C1"))
        fig.add_trace(go.Bar(x=mp["month_year"], y=mp["ded"], name="الضرائب والتأمينات والخصومات", marker_color="#E74C3C"))
        fig.update_layout(barmode="group", xaxis_title="الشهر", yaxis_title="القيمة المالية")
        st.plotly_chart(fig, use_container_width=True)


def page_shifts(conn):
    st.title("🕒 إدارة الورديات وتسكين الموظفين")
    t_list, t_add, t_edit, t_assign = st.tabs(["📋 الورديات الحالية", "➕ إنشاء وردية", "✏️ تعديل/حذف وردية", "🔄 تغيير وردية موظف"])
    with t_list:
        df = q(conn, 'SELECT id AS "الكود", shift_name AS "اسم الوردية", start_time AS "وقت البداية", '
                     'end_time AS "وقت النهاية", grace_minutes AS "سماح التأخير (دقيقة)", is_overnight AS "ممتدة" FROM shifts ORDER BY id')
        df["ممتدة"] = df["ممتدة"].apply(lambda x: "نعم 🌙" if x == 1 else "لا ☀️")
        df["ساعات العمل"] = df.apply(lambda r: f"{get_shift_duration_hours(r['وقت البداية'], r['وقت النهاية'])} ساعة", axis=1)
        st.dataframe(df, use_container_width=True)
    with t_add:
        st.info("إذا كان وقت النهاية أصغر من أو يساوي البداية (مثل 22:00 → 06:00) تُعتبر الوردية ممتدة لليوم التالي تلقائياً.")
        with st.form("add_shift", clear_on_submit=True):
            name = st.text_input("اسم الوردية*")
            c1, c2, c3 = st.columns(3)
            s = c1.time_input("البداية:", value=time(9, 0))
            e = c2.time_input("النهاية:", value=time(17, 0))
            g = c3.number_input("سماح التأخير (دقيقة):", 0, 120, 15)
            if st.form_submit_button("حفظ الوردية"):
                if not name.strip():
                    st.error("اسم الوردية مطلوب.")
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
                g = c3.number_input("سماح التأخير", 0, 120, int(r["grace_minutes"]))
                if st.form_submit_button("حفظ التعديلات", type="primary"):
                    with tx(conn) as c:
                        c.execute("UPDATE shifts SET shift_name=%s,start_time=%s,end_time=%s,grace_minutes=%s,is_overnight=%s WHERE id=%s",
                                  (nm.strip(), s.strftime("%H:%M"), e.strftime("%H:%M"), g, 1 if e <= s else 0, int(pick)))
                    flash("تم تعديل الوردية.")
                    st.rerun()
            used = int(scalar(conn, "SELECT COUNT(*) FROM employees WHERE shift_id=%s", (int(pick),)))
            if used:
                st.caption(f"لا يمكن حذف هذه الوردية: مرتبطة بـ {used} موظف.")
            elif st.button("🗑️ حذف الوردية", key="del_shift"):
                with tx(conn) as c:
                    c.execute("DELETE FROM shifts WHERE id=%s", (int(pick),))
                flash("تم حذف الوردية.")
                st.rerun()
    with t_assign:
        emps = q(conn, 'SELECT e.id, e.name AS "الموظف", e.department AS "القسم", s.shift_name AS "الوردية الحالية" '
                       "FROM employees e LEFT JOIN shifts s ON e.shift_id=s.id WHERE e.status='نشط'")
        shifts = q(conn, "SELECT id, shift_name FROM shifts")
        if emps.empty or shifts.empty:
            st.info("لا يوجد موظفون نشطون.")
        else:
            st.dataframe(emps.drop(columns=["id"]), use_container_width=True)
            with st.form("assign_shift"):
                c1, c2 = st.columns(2)
                eid = c1.selectbox("الموظف:", emps["id"].tolist(), format_func=lambda i: emps[emps["id"] == i]["الموظف"].values[0])
                sid = c2.selectbox("الوردية الجديدة:", shifts["id"].tolist(), format_func=lambda i: shifts[shifts["id"] == i]["shift_name"].values[0])
                if st.form_submit_button("تحديث", type="primary"):
                    with tx(conn) as c:
                        c.execute("UPDATE employees SET shift_id=%s WHERE id=%s", (int(sid), int(eid)))
                    flash("تم نقل الموظف.")
                    st.rerun()


def page_employees(conn):
    st.title("👥 إدارة الموظفين وصلاحيات الدخول")
    t1, t2, t3, t4, t5 = st.tabs(["قائمة الموظفين", "➕ إضافة موظف", "✏️ تعديل موظف", "🔐 إنشاء حساب دخول", "👤 إدارة الحسابات"])
    shifts = q(conn, "SELECT id, shift_name FROM shifts")
    with t1:
        df = q(conn, 'SELECT e.id AS "الكود", e.name AS "الاسم", e.department AS "القسم", e.position AS "المسمى", '
                     's.shift_name AS "الوردية", e.base_salary AS "الأساسي", e.leave_balance AS "رصيد الإجازات", '
                     'e.status AS "الحالة" FROM employees e LEFT JOIN shifts s ON e.shift_id=s.id ORDER BY e.id')
        st.dataframe(df, use_container_width=True)
        if not df.empty:
            st.download_button("📥 تصدير (Excel)", to_excel(df), "employees_list.xlsx", key="dl_emps")
    with t2:
        with st.form("add_emp", clear_on_submit=True):
            name = st.text_input("اسم الموظف بالكامل*")
            c1, c2 = st.columns(2)
            dept = c1.selectbox("القسم*", DEPARTMENTS)
            salary = c1.number_input("الراتب الأساسي*", min_value=0.0, step=500.0)
            pos = c2.text_input("المسمى الوظيفي*")
            sh = c2.selectbox("الوردية*", shifts["id"].tolist(), format_func=lambda i: shifts[shifts["id"] == i]["shift_name"].values[0])
            bal = st.number_input("رصيد الإجازات السنوي", min_value=0, value=21)
            hd = st.date_input("تاريخ التعيين", value=today_cairo())
            if st.form_submit_button("حفظ الموظف"):
                if name.strip() and pos.strip() and salary > 0:
                    with tx(conn) as c:
                        c.execute("INSERT INTO employees (name,department,position,base_salary,hire_date,leave_balance,shift_id) "
                                  "VALUES (%s,%s,%s,%s,%s,%s,%s)", (name.strip(), dept, pos.strip(), salary, str(hd), bal, int(sh)))
                    flash("تمت إضافة الموظف.")
                    st.rerun()
                else:
                    st.error("الاسم والمسمى والراتب مطلوبة.")
    with t3:
        emps = q(conn, "SELECT * FROM employees ORDER BY id")
        if emps.empty:
            st.info("لا يوجد موظفون.")
        else:
            eid = st.selectbox("اختر الموظف:", emps["id"].tolist(), format_func=lambda i: emps[emps["id"] == i]["name"].values[0], key="edit_emp_sel")
            r = emps[emps["id"] == eid].iloc[0]
            sh_ids = shifts["id"].tolist()
            with st.form("edit_emp"):
                name = st.text_input("الاسم", value=r["name"])
                c1, c2 = st.columns(2)
                dept = c1.selectbox("القسم", DEPARTMENTS, index=DEPARTMENTS.index(r["department"]) if r["department"] in DEPARTMENTS else 0)
                pos = c2.text_input("المسمى", value=r["position"])
                sal = c1.number_input("الراتب الأساسي", min_value=0.0, value=float(r["base_salary"]), step=100.0)
                bal = c2.number_input("رصيد الإجازات", min_value=0, value=int(r["leave_balance"]))
                cur_sh = int(r["shift_id"]) if not pd.isna(r["shift_id"]) and int(r["shift_id"]) in sh_ids else sh_ids[0]
                sh = c1.selectbox("الوردية", sh_ids, index=sh_ids.index(cur_sh), format_func=lambda i: shifts[shifts["id"] == i]["shift_name"].values[0])
                stat = c2.selectbox("الحالة", ["نشط", "موقوف"], index=0 if r["status"] == "نشط" else 1)
                if st.form_submit_button("حفظ التعديلات", type="primary"):
                    with tx(conn) as c:
                        c.execute("UPDATE employees SET name=%s,department=%s,position=%s,base_salary=%s,leave_balance=%s,shift_id=%s,status=%s WHERE id=%s",
                                  (name.strip(), dept, pos.strip(), sal, bal, int(sh), stat, int(eid)))
                    flash("تم تحديث بيانات الموظف.")
                    st.rerun()
    with t4:
        emps = q(conn, "SELECT id, name FROM employees WHERE status='نشط'")
        if emps.empty:
            st.info("لا يوجد موظفون نشطون.")
        else:
            with st.form("create_user", clear_on_submit=True):
                eid = st.selectbox("الموظف:", emps["id"].tolist(), format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
                un = st.text_input("اسم المستخدم (إنجليزي)")
                pw = st.text_input("كلمة المرور (8 أحرف على الأقل)", type="password")
                role_sel = st.selectbox("الصلاحية:", ["موظف", "مدير"])
                if st.form_submit_button("إنشاء الحساب"):
                    if not un.strip() or len(pw) < 8:
                        st.error("اسم المستخدم مطلوب وكلمة المرور 8 أحرف على الأقل.")
                    else:
                        try:
                            with tx(conn) as c:
                                c.execute("INSERT INTO users (username,password,role,emp_id) VALUES (%s,%s,%s,%s)",
                                          (un.strip(), hash_password(pw), role_sel, int(eid)))
                            flash(f"تم إنشاء حساب ({un}).")
                            st.rerun()
                        except psycopg2.IntegrityError:
                            st.error("اسم المستخدم موجود مسبقاً.")
    with t5:
        users = q(conn, 'SELECT u.id, u.username AS "المستخدم", u.role AS "الصلاحية", e.name AS "الموظف" '
                        "FROM users u LEFT JOIN employees e ON u.emp_id=e.id ORDER BY u.id")
        st.dataframe(users.drop(columns=["id"]), use_container_width=True)
        uid = st.selectbox("اختر حساباً:", users["id"].tolist(), format_func=lambda i: users[users["id"] == i]["المستخدم"].values[0])
        with st.form("reset_pw", clear_on_submit=True):
            npw = st.text_input("كلمة مرور جديدة (8 أحرف على الأقل)", type="password")
            if st.form_submit_button("إعادة تعيين كلمة المرور"):
                if len(npw) < 8:
                    st.error("كلمة المرور قصيرة.")
                else:
                    with tx(conn) as c:
                        c.execute("UPDATE users SET password=%s WHERE id=%s", (hash_password(npw), int(uid)))
                    st.success("تمت إعادة التعيين.")
        if int(uid) == st.session_state.user_info["id"]:
            st.caption("لا يمكنك حذف حسابك الحالي.")
        elif st.button("🗑️ حذف الحساب", key="del_user"):
            with tx(conn) as c:
                c.execute("DELETE FROM users WHERE id=%s", (int(uid),))
            flash("تم حذف الحساب.")
            st.rerun()


def page_attendance(conn):
    st.title("📍 إدارة الحضور والانصراف والنطاق الجغرافي")
    t_log, t_open, t_geo = st.tabs(["📋 السجل والتسجيل اليدوي", "⏱️ وردات مفتوحة (نسيان انصراف)", "⚙️ إعدادات النطاق ومعامل الإضافي"])
    with t_geo:
        cs = q(conn, "SELECT * FROM company_settings WHERE id=1").iloc[0]
        g1, g2 = st.columns(2)
        with g1:
            with st.form("geo_form"):
                lat = st.number_input("خط العرض:", value=float(cs["office_lat"]), format="%.6f")
                lon = st.number_input("خط الطول:", value=float(cs["office_lon"]), format="%.6f")
                rad = st.number_input("نصف القطر المسموح (متر):", 10.0, 10000.0, float(cs["allowed_radius_meters"]), 10.0)
                otm = st.number_input("معامل الساعة الإضافية:", 1.0, 3.0, float(cs["overtime_multiplier"]), 0.25)
                if st.form_submit_button("💾 حفظ", type="primary"):
                    with tx(conn) as c:
                        c.execute("UPDATE company_settings SET office_lat=%s,office_lon=%s,allowed_radius_meters=%s,overtime_multiplier=%s WHERE id=1",
                                  (lat, lon, rad, otm))
                    flash("تم حفظ الإعدادات.")
                    st.rerun()
            loc = get_geolocation(component_key="admin_get_loc")
            if loc and "coords" in loc:
                st.success(f"إحداثياتك الحالية: `{loc['coords']['latitude']:.6f}, {loc['coords']['longitude']:.6f}`")
        with g2:
            st.map(pd.DataFrame({"lat": [float(cs["office_lat"])], "lon": [float(cs["office_lon"])]}), zoom=15)
    with t_open:
        op = q(conn, 'SELECT a.id, e.name AS "الموظف", a.shift_date AS "تاريخ الوردية", a.check_in_ts AS "الحضور" '
                     "FROM attendance a JOIN employees e ON a.emp_id=e.id "
                     "WHERE a.check_in_ts IS NOT NULL AND a.check_out_ts IS NULL AND a.check_in_ts<>'يدوي' ORDER BY a.id DESC")
        if op.empty:
            st.success("لا توجد ورديات مفتوحة.")
        else:
            st.dataframe(op.drop(columns=["id"]), use_container_width=True)
            rid = st.selectbox("إغلاق وردية:", op["id"].tolist(),
                               format_func=lambda i: f"{op[op['id']==i]['الموظف'].values[0]} - {op[op['id']==i]['تاريخ الوردية'].values[0]}")
            hrs = st.number_input("ساعات العمل الفعلية:", 0.0, 24.0, 8.0, 0.5)
            otx = st.number_input("ساعات إضافية:", 0.0, 12.0, 0.0, 0.5)
            if st.button("إغلاق الوردية يدوياً"):
                with tx(conn) as c:
                    c.execute("UPDATE attendance SET check_out_ts=%s, worked_hours=%s, overtime_hours=%s WHERE id=%s",
                              ("أغلقها المدير", hrs, otx, int(rid)))
                flash("تم إغلاق الوردية.")
                st.rerun()
    with t_log:
        emps = q(conn, "SELECT id, name FROM employees WHERE status='نشط'")
        if emps.empty:
            st.info("لا يوجد موظفون نشطون.")
            return
        c1, c2 = st.columns([1, 2])
        with c1:
            st.subheader("تسجيل يدوي")
            with st.form("att_form"):
                eid = st.selectbox("الموظف:", emps["id"].tolist(), format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
                d = st.date_input("تاريخ الوردية:", value=today_cairo())
                stat = st.selectbox("الحالة:", ["حاضر", "تأخير", "غائب", "إجازة بدون أجر", "إجازة اعتيادية", "إجازة عارضة", "إجازة مرضية"])
                wh = st.number_input("ساعات العمل:", 0.0, 24.0, 8.0, 0.5)
                lm = st.number_input("دقائق التأخير (للحالة تأخير):", 0, 600, 0)
                ot = st.number_input("ساعات إضافية:", 0.0, 12.0, 0.0, 0.5)
                if st.form_submit_button("تسجيل"):
                    present = stat in ("حاضر", "تأخير")
                    with tx(conn) as c:
                        c.execute("DELETE FROM attendance WHERE emp_id=%s AND shift_date=%s", (int(eid), str(d)))
                        c.execute("INSERT INTO attendance (emp_id,shift_date,check_in_ts,check_out_ts,worked_hours,overtime_hours,late_minutes,status) "
                                  "VALUES (%s,%s,'يدوي','يدوي',%s,%s,%s,%s)",
                                  (int(eid), str(d), wh if present else 0.0, ot if present else 0.0, lm if stat == "تأخير" else 0, stat))
                    flash("تم التسجيل.")
                    st.rerun()
        with c2:
            fm = st.text_input("فلترة بالشهر (YYYY-MM) أو اتركه فارغاً:", value="")
            sql = ('SELECT e.name AS "الموظف", a.shift_date AS "تاريخ الوردية", a.check_in_ts AS "الحضور", '
                   'a.check_out_ts AS "الانصراف", a.late_minutes AS "التأخير (د)", a.worked_hours AS "ساعات العمل", '
                   'a.overtime_hours AS "الإضافي (س)", a.status AS "الحالة" FROM attendance a JOIN employees e ON a.emp_id=e.id')
            if valid_month(fm):
                df = q(conn, sql + " WHERE LEFT(a.shift_date,7)=%s ORDER BY a.id DESC", (fm,))
            else:
                df = q(conn, sql + " ORDER BY a.id DESC LIMIT 500")
            st.dataframe(df, use_container_width=True)
            if not df.empty:
                st.download_button("📥 تصدير (Excel)", to_excel(df), "attendance_cairo.xlsx", key="dl_att")


def page_leaves(conn):
    st.title("🏖️ إدارة ومراجعة طلبات الإجازات")
    pend = q(conn, 'SELECT lr.id, e.id AS emp_id, e.name AS "الموظف", e.department AS "القسم", e.leave_balance AS "الرصيد", '
                   'lr.leave_type AS "النوع", lr.start_date AS "من", lr.end_date AS "إلى", lr.days_count AS "الأيام", lr.reason AS "السبب" '
                   "FROM leave_requests lr JOIN employees e ON lr.emp_id=e.id WHERE lr.status='قيد المراجعة' ORDER BY lr.id")
    if pend.empty:
        st.success("لا توجد طلبات إجازة معلقة.")
    for _, row in pend.iterrows():
        with st.container(border=True):
            c1, c2, c3 = st.columns([4, 1, 1])
            c1.write(f"**{row['الموظف']}** ({row['القسم']}) | {row['النوع']} ({row['الأيام']} يوم: `{row['من']}` → `{row['إلى']}`) | الرصيد: {row['الرصيد']}"
                     + (f"\n\nالسبب: {row['السبب']}" if row["السبب"] else ""))
            if c2.button("✅ موافقة", key=f"app_l_{row['id']}"):
                days = int(row["الأيام"])
                if row["النوع"] in BALANCE_LEAVES and int(row["الرصيد"]) < days:
                    st.error("الرصيد غير كافٍ لهذه الإجازة.")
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
                        c.execute("INSERT INTO attendance (emp_id,shift_date,status) VALUES (%s,%s,%s)", (int(row["emp_id"]), dd, row["النوع"]))
                flash("تمت الموافقة على الإجازة.")
                st.rerun()
            if c3.button("❌ رفض", key=f"rej_l_{row['id']}"):
                with tx(conn) as c:
                    c.execute("UPDATE leave_requests SET status='مرفوضة' WHERE id=%s", (int(row["id"]),))
                st.rerun()
    st.divider()
    st.subheader("سجل الطلبات")
    hist = q(conn, 'SELECT e.name AS "الموظف", lr.leave_type AS "النوع", lr.start_date AS "من", lr.end_date AS "إلى", '
                   'lr.days_count AS "الأيام", lr.status AS "الحالة" FROM leave_requests lr JOIN employees e ON lr.emp_id=e.id ORDER BY lr.id DESC LIMIT 200')
    st.dataframe(hist, use_container_width=True)


def page_loans(conn):
    st.title("💸 إدارة السُلف والقروض")
    pl = q(conn, 'SELECT l.id, e.name AS "الموظف", l.total_amount AS "المبلغ", l.installments AS "الأشهر", '
                 'l.monthly_installment AS "القسط", l.reason AS "السبب" FROM loans l JOIN employees e ON l.emp_id=e.id '
                 "WHERE l.status='قيد المراجعة' ORDER BY l.id")
    if pl.empty:
        st.success("لا توجد طلبات سُلف معلقة.")
    for _, row in pl.iterrows():
        with st.container(border=True):
            c1, c2, c3 = st.columns([4, 1, 1])
            c1.write(f"**{row['الموظف']}** | المبلغ: `{row['المبلغ']:,.0f}` على {row['الأشهر']} أشهر (قسط `{row['القسط']:,.0f}`)"
                     + (f"\n\nالسبب: {row['السبب']}" if row["السبب"] else ""))
            if c2.button("✅ اعتماد", key=f"app_ln_{row['id']}"):
                with tx(conn) as c:
                    c.execute("UPDATE loans SET status='نشط' WHERE id=%s AND status='قيد المراجعة'", (int(row["id"]),))
                st.rerun()
            if c3.button("❌ رفض", key=f"rej_ln_{row['id']}"):
                with tx(conn) as c:
                    c.execute("UPDATE loans SET status='مرفوضة' WHERE id=%s AND status='قيد المراجعة'", (int(row["id"]),))
                st.rerun()
    st.divider()
    st.subheader("كل السلف")
    al = q(conn, 'SELECT e.name AS "الموظف", l.total_amount AS "المبلغ", l.monthly_installment AS "القسط", '
                 'l.remaining_amount AS "المتبقي", l.status AS "الحالة", l.created_at AS "التاريخ" FROM loans l JOIN employees e ON l.emp_id=e.id ORDER BY l.id DESC')
    st.dataframe(al, use_container_width=True)


def page_payroll(conn):
    st.title("💰 مسيرات الرواتب")
    emps = q(conn, "SELECT id, name, department, position, base_salary, shift_id FROM employees WHERE status='نشط'")
    ot_mult = float(scalar(conn, "SELECT overtime_multiplier FROM company_settings WHERE id=1", default=1.5))
    if emps.empty:
        st.info("لا يوجد موظفون نشطون.")
        return
    t_mass, t_single = st.tabs(["🚀 الإصدار الجماعي", "👤 إصدار فردي"])
    with t_mass:
        month = st.text_input("الشهر والسنة (YYYY-MM):", value=now_cairo().strftime("%Y-%m"), key="mass_m")
        if st.button("🚀 تشغيل الإصدار الجماعي", type="primary"):
            if not valid_month(month):
                st.error("صيغة الشهر غير صحيحة. مثال: 2026-12")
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
                    st.success(f"تم إصدار {issued} راتب لشهر {month}. (تم تخطي {skipped} صدرت سابقاً)")
                except Exception as e:
                    st.error(f"فشل الإصدار وتم التراجع عن كل العمليات: {e}")
    with t_single:
        c1, c2, c3, c4 = st.columns(4)
        eid = c1.selectbox("الموظف:", emps["id"].tolist(), format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
        month = c2.text_input("الشهر والسنة:", value=now_cairo().strftime("%Y-%m"), key="single_m")
        bonus = c3.number_input("مكافآت (+):", min_value=0.0, step=100.0)
        manual = c4.number_input("جزاءات (-):", min_value=0.0, step=100.0)
        if valid_month(month):
            emp = emps[emps["id"] == eid].iloc[0]
            rec = compute_payroll(conn, emp, month, bonus, manual, ot_mult)
            st.info(f"**معاينة:** الأساسي `{rec['base']:,.0f}` | إضافي ({rec['ot_hrs']} س) `+{rec['ot_pay']:,.0f}` | "
                    f"غياب ({rec['unpaid_days']} ي) `-{rec['abs_ded']:,.0f}` | تأخير ({rec['late_mins']} د) `-{rec['late_ded']:,.0f}` | "
                    f"سلفة `-{rec['loan_ded']:,.0f}` | تأمينات `-{rec['insurance']:,.0f}` | ضريبة `-{rec['tax']:,.0f}` | **الصافي `{rec['net']:,.2f}`**")
            if st.button("اعتماد الراتب الفردي"):
                if scalar(conn, "SELECT COUNT(*) FROM payroll WHERE emp_id=%s AND month_year=%s", (int(eid), month)):
                    st.error("تم إصدار راتب هذا الموظف لهذا الشهر مسبقاً.")
                else:
                    with tx(conn) as c:
                        save_payroll(c, rec)
                    flash("تم اعتماد الراتب.")
                    st.rerun()
        else:
            st.warning("أدخل الشهر بصيغة YYYY-MM.")
    st.divider()
    pay = q(conn, 'SELECT p.id, p.month_year AS "الشهر", e.name AS "الموظف", e.department AS "القسم", e.position AS "المسمى", '
                  'p.base_salary AS "الأساسي", p.bonus AS "المكافآت", p.overtime_hours AS "ساعات إضافية", p.overtime_pay AS "بدل الإضافي", '
                  'p.unpaid_days AS "أيام الغياب", p.absence_deduction AS "خصم الغياب", p.late_minutes AS "دقائق التأخير", '
                  'p.late_deduction AS "خصم التأخير", p.loan_deduction AS "قسط السلفة", p.manual_deductions AS "جزاءات أخرى", '
                  'p.insurance AS "التأمينات", p.tax AS "الضرائب", p.net_salary AS "الصافي" '
                  "FROM payroll p JOIN employees e ON p.emp_id=e.id ORDER BY p.id DESC")
    if pay.empty:
        return
    st.dataframe(pay.drop(columns=["id"]), use_container_width=True)
    ca, cb = st.columns(2)
    with ca:
        st.download_button("📊 تصدير كشف الرواتب (Excel)", to_excel(pay.drop(columns=["id"])), "payroll_erp.xlsx", key="dl_pay")
    with cb:
        pid = st.selectbox("راتب لتحميل PDF:", pay["id"].tolist(),
                           format_func=lambda i: f"{pay[pay['id']==i]['الموظف'].values[0]} - {pay[pay['id']==i]['الشهر'].values[0]}")
        r = pay[pay["id"] == pid].iloc[0]
        rec = dict(month=r["الشهر"], base=r["الأساسي"], bonus=r["المكافآت"], ot_hrs=r["ساعات إضافية"], ot_pay=r["بدل الإضافي"],
                   unpaid_days=r["أيام الغياب"], abs_ded=r["خصم الغياب"], late_mins=r["دقائق التأخير"], late_ded=r["خصم التأخير"],
                   loan_ded=r["قسط السلفة"], man_ded=r["جزاءات أخرى"], insurance=r["التأمينات"], tax=r["الضرائب"], net=r["الصافي"])
        st.download_button("📄 تحميل مفردات المرتب (PDF)", generate_payslip_pdf(r["الموظف"], r["القسم"], r["المسمى"], rec),
                           f"Payslip_{pid}.pdf", mime="application/pdf", key="dl_pdf")


def page_kpi(conn):
    st.title("⭐ نظام تقييم الأداء السنوي")
    emps = q(conn, "SELECT id, name, base_salary FROM employees WHERE status='نشط'")
    if emps.empty:
        st.info("لا يوجد موظفون نشطون.")
        return
    with st.form("kpi_form"):
        eid = st.selectbox("الموظف:", emps["id"].tolist(), format_func=lambda i: emps[emps["id"] == i]["name"].values[0])
        yr = st.number_input("سنة التقييم:", value=now_cairo().year, step=1)
        k = st.slider("تحقيق الأهداف (40):", 0, 40, 32)
        ql = st.slider("جودة العمل (20):", 0, 20, 16)
        at = st.slider("الالتزام (20):", 0, 20, 18)
        tm = st.slider("التعاون (20):", 0, 20, 16)
        inc = st.number_input("نسبة الزيادة (%):", 0.0, 100.0, 0.0)
        cm = st.text_area("ملاحظات:")
        if st.form_submit_button("اعتماد التقييم"):
            if scalar(conn, "SELECT COUNT(*) FROM performance_reviews WHERE emp_id=%s AND review_year=%s", (int(eid), int(yr))):
                st.error("يوجد تقييم لهذا الموظف في نفس السنة.")
            else:
                tot = k + ql + at + tm
                base = float(emps[emps["id"] == eid]["base_salary"].values[0])
                with tx(conn) as c:
                    c.execute("INSERT INTO performance_reviews (emp_id,review_year,kpi_score,quality_score,attendance_score,teamwork_score,"
                              "total_score,rating,salary_increase_pct,comments,review_date) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                              (int(eid), int(yr), k, ql, at, tm, tot, get_rating_label(tot), inc, cm, str(today_cairo())))
                    if inc > 0:
                        c.execute("UPDATE employees SET base_salary=%s WHERE id=%s", (round(base * (1 + inc / 100), 2), int(eid)))
                flash(f"تم اعتماد التقييم ({tot}/100 - {get_rating_label(tot)}).")
                st.rerun()
    st.divider()
    rv = q(conn, 'SELECT e.name AS "الموظف", p.review_year AS "السنة", p.total_score AS "النتيجة", p.rating AS "التقدير", '
                 'p.salary_increase_pct AS "الزيادة %", p.comments AS "ملاحظات" FROM performance_reviews p JOIN employees e ON p.emp_id=e.id ORDER BY p.id DESC')
    st.dataframe(rv, use_container_width=True)


# ============ بوابة الموظف ============
def employee_portal(conn, emp_id):
    st.title("👤 بوابة الخدمة الذاتية للموظف")
    ei = q(conn, "SELECT * FROM employees WHERE id=%s", (emp_id,))
    if ei.empty:
        st.warning("ملف الموظف غير موجود. راجع الموارد البشرية.")
        return
    ei = ei.iloc[0]
    sh = q(conn, "SELECT * FROM shifts WHERE id=%s", (int(ei["shift_id"]),))
    if sh.empty:
        st.warning("لم يتم تحديد وردية لك. راجع الموارد البشرية.")
        return
    sh = sh.iloc[0]
    c1, c2, c3, c4 = st.columns(4)
    c1.info(f"**الموظف:** {ei['name']}")
    c2.info(f"**الوردية:** {sh['shift_name']}")
    c3.success(f"**المواعيد:** {sh['start_time']} - {sh['end_time']}")
    c4.warning(f"**رصيد الإجازات:** {ei['leave_balance']} يوم")
    t_gps, t1, t2, t3, t4 = st.tabs(["📍 الحضور والانصراف", "🏖️ الإجازات", "💸 السُلف", "💰 رواتبي", "⭐ تقييماتي"])

    with t_gps:
        gs = q(conn, "SELECT * FROM company_settings WHERE id=1").iloc[0]
        off_lat, off_lon, max_rad = float(gs["office_lat"]), float(gs["office_lon"]), float(gs["allowed_radius_meters"])
        loc = get_geolocation(component_key="emp_checkin_loc")
        in_range, dist, lat, lon = False, None, None, None
        if loc and "coords" in loc:
            lat, lon = loc["coords"]["latitude"], loc["coords"]["longitude"]
            dist = calculate_distance_meters(lat, lon, off_lat, off_lon)
            in_range = dist <= max_rad
            st.write(f"📡 **المسافة عن الشركة:** `{dist:,.1f} متر` (المسموح: `{max_rad:,.0f} متر`)")
        else:
            st.warning("⏳ جاري تحديد موقعك... يرجى السماح للمتصفح بالوصول للموقع.")
        st.divider()
        open_att = q(conn, "SELECT * FROM attendance WHERE emp_id=%s AND check_in_ts IS NOT NULL AND check_out_ts IS NULL "
                           "AND check_in_ts<>'يدوي' ORDER BY id DESC LIMIT 1", (emp_id,))
        if open_att.empty:
            if lat is not None:
                if in_range:
                    st.success(f"🟢 داخل نطاق الشركة. ورديتك: **{sh['shift_name']}**")
                    if st.button("🟢 تسجيل الحضور (Check-In)", type="primary", use_container_width=True):
                        now = now_cairo()
                        s_t = datetime.strptime(sh["start_time"], "%H:%M").time()
                        e_t = datetime.strptime(sh["end_time"], "%H:%M").time()
                        base_date = now.date() - timedelta(days=1) if (int(sh["is_overnight"]) == 1 and now.time() <= e_t) else now.date()
                        if scalar(conn, "SELECT COUNT(*) FROM attendance WHERE emp_id=%s AND shift_date=%s", (emp_id, str(base_date))):
                            st.error("يوجد تسجيل لهذا اليوم بالفعل (حضور/إجازة).")
                        else:
                            start_dt = datetime.combine(base_date, s_t)
                            late = 0
                            status = "حاضر"
                            if now > start_dt + timedelta(minutes=int(sh["grace_minutes"])):
                                late = int((now - start_dt).total_seconds() // 60)
                                status = "تأخير"
                            with tx(conn) as c:
                                c.execute("INSERT INTO attendance (emp_id,shift_date,check_in_ts,late_minutes,status,latitude,longitude,distance_meters) "
                                          "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                          (emp_id, str(base_date), now.strftime("%Y-%m-%d %H:%M:%S"), late, status, lat, lon, dist))
                            st.rerun()
                else:
                    st.error(f"🔴 أنت خارج النطاق بمقدار **{dist - max_rad:,.1f} متر**.")
        else:
            rec = open_att.iloc[0]
            in_dt = datetime.strptime(rec["check_in_ts"], "%Y-%m-%d %H:%M:%S")
            st.info(f"🕒 **وردية نشطة:** بدأت `{rec['shift_date']}` الساعة `{in_dt.strftime('%H:%M:%S')}`")
            if lat is not None:
                if in_range:
                    if st.button("🔴 تسجيل الانصراف (Check-Out)", type="primary", use_container_width=True):
                        now = now_cairo()
                        wh = round(max(0.0, (now - in_dt).total_seconds() / 3600.0), 2)
                        sched = get_shift_duration_hours(sh["start_time"], sh["end_time"])
                        ot = round(max(0.0, wh - sched), 2)
                        with tx(conn) as c:
                            c.execute("UPDATE attendance SET check_out_ts=%s, worked_hours=%s, overtime_hours=%s WHERE id=%s",
                                      (now.strftime("%Y-%m-%d %H:%M:%S"), wh, ot, int(rec["id"])))
                        st.balloons()
                        st.rerun()
                else:
                    st.error("🔴 يجب التواجد داخل نطاق الشركة لتسجيل الانصراف.")
        st.divider()
        my = q(conn, 'SELECT shift_date AS "تاريخ الوردية", check_in_ts AS "الحضور", check_out_ts AS "الانصراف", late_minutes AS "التأخير (د)", '
                     'worked_hours AS "ساعات العمل", overtime_hours AS "الإضافي (س)", status AS "الحالة" FROM attendance WHERE emp_id=%s ORDER BY id DESC LIMIT 100', (emp_id,))
        st.dataframe(my, use_container_width=True)

    with t1:
        with st.form("leave_req", clear_on_submit=True):
            lt = st.selectbox("نوع الإجازة:", LEAVE_TYPES)
            sd = st.date_input("من:", value=today_cairo())
            ed = st.date_input("إلى:", value=today_cairo())
            rs = st.text_area("السبب:")
            if st.form_submit_button("إرسال الطلب"):
                days = (ed - sd).days + 1
                overlap = scalar(conn, "SELECT COUNT(*) FROM leave_requests WHERE emp_id=%s AND status IN ('قيد المراجعة','مقبولة') "
                                       "AND start_date<=%s AND end_date>=%s", (emp_id, str(ed), str(sd)))
                if days < 1:
                    st.error("تاريخ النهاية قبل البداية.")
                elif days > 60:
                    st.error("أقصى مدة للطلب 60 يوماً.")
                elif overlap:
                    st.error("يوجد طلب إجازة آخر متداخل مع هذه الفترة.")
                elif lt in BALANCE_LEAVES and days > int(ei["leave_balance"]):
                    st.error(f"رصيدك ({ei['leave_balance']}) لا يكفي لـ {days} يوم.")
                else:
                    with tx(conn) as c:
                        c.execute("INSERT INTO leave_requests (emp_id,leave_type,start_date,end_date,days_count,reason,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                  (emp_id, lt, str(sd), str(ed), days, rs, str(today_cairo())))
                    flash("تم إرسال الطلب.")
                    st.rerun()
        st.dataframe(q(conn, 'SELECT leave_type AS "النوع", start_date AS "من", end_date AS "إلى", days_count AS "الأيام", status AS "الحالة" '
                             "FROM leave_requests WHERE emp_id=%s ORDER BY id DESC", (emp_id,)), use_container_width=True)

    with t2:
        with st.form("loan_req", clear_on_submit=True):
            amt = st.number_input("المبلغ المطلوب:", min_value=100.0, step=500.0)
            inst = st.number_input("عدد الأشهر:", min_value=1, max_value=24, value=3)
            rs = st.text_area("السبب:")
            if st.form_submit_button("إرسال طلب السلفة"):
                monthly = round(amt / inst, 2)
                existing = float(scalar(conn, "SELECT COALESCE(SUM(monthly_installment),0) FROM loans WHERE emp_id=%s AND status IN ('نشط','قيد المراجعة')",
                                        (emp_id,), default=0.0))
                if monthly + existing > float(ei["base_salary"]) * MAX_LOAN_RATIO:
                    st.error(f"إجمالي الأقساط يتجاوز {int(MAX_LOAN_RATIO*100)}% من راتبك الأساسي. زد عدد الأشهر أو قلل المبلغ.")
                else:
                    with tx(conn) as c:
                        c.execute("INSERT INTO loans (emp_id,total_amount,installments,monthly_installment,remaining_amount,reason,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                  (emp_id, amt, int(inst), monthly, amt, rs, str(today_cairo())))
                    flash("تم إرسال الطلب.")
                    st.rerun()
        st.dataframe(q(conn, 'SELECT total_amount AS "المبلغ", installments AS "الأشهر", monthly_installment AS "القسط", remaining_amount AS "المتبقي", status AS "الحالة" '
                             "FROM loans WHERE emp_id=%s ORDER BY id DESC", (emp_id,)), use_container_width=True)

    with t3:
        mp = q(conn, "SELECT * FROM payroll WHERE emp_id=%s ORDER BY id DESC", (emp_id,))
        if mp.empty:
            st.info("لا توجد رواتب صادرة بعد.")
        else:
            st.dataframe(mp[["month_year", "base_salary", "overtime_pay", "absence_deduction", "late_deduction", "loan_deduction", "net_salary"]],
                         use_container_width=True)
            m = st.selectbox("الشهر لتحميل PDF:", mp["month_year"].tolist())
            r = mp[mp["month_year"] == m].iloc[0]
            st.download_button("📄 تحميل مفردات المرتب (PDF)",
                               generate_payslip_pdf(ei["name"], ei["department"], ei["position"], pay_row_to_rec(r)),
                               f"My_Payslip_{m}.pdf", mime="application/pdf", key="my_pdf")

    with t4:
        rv = q(conn, 'SELECT review_year AS "السنة", total_score AS "النتيجة (100)", rating AS "التقدير", comments AS "ملاحظات الإدارة" '
                     "FROM performance_reviews WHERE emp_id=%s ORDER BY review_year DESC", (emp_id,))
        if rv.empty:
            st.info("لا توجد تقييمات حتى الآن.")
        else:
            st.dataframe(rv, use_container_width=True)


# ============ التشغيل الرئيسي ============
def main():
    if not st.session_state.get("logged_in"):
        login_screen()
        st.stop()
    conn = get_connection()
    try:
        info = st.session_state.user_info
        role, emp_id = info["role"], info["emp_id"]
        st.sidebar.title(f"مرحباً، {info['username']}")
        st.sidebar.caption(f"الصلاحية: **{role}** | التوقيت: القاهرة 🇪🇬")
        if st.sidebar.button("🚪 تسجيل الخروج"):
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
            pages = {
                "dash": "📊 لوحة التحكم والرسوم البيانية",
                "shifts": "🕒 الورديات وتسكين الموظفين",
                "emps": "👥 الموظفون والحسابات",
                "att": "📍 الحضور والانصراف (GPS)",
                "leaves": f"🏖️ طلبات الإجازات ({pl})" if pl else "🏖️ طلبات الإجازات",
                "loans": f"💸 السلف والقروض ({pn})" if pn else "💸 السلف والقروض",
                "pay": "💰 الرواتب والإصدار الجماعي",
                "kpi": "⭐ تقييم الأداء السنوي",
                "pw": "🔑 تغيير كلمة المرور",
            }
            key = st.sidebar.radio("القائمة الرئيسية:", list(pages), format_func=lambda k: pages[k])
            if key == "dash": page_dashboard(conn, pl, pn)
            elif key == "shifts": page_shifts(conn)
            elif key == "emps": page_employees(conn)
            elif key == "att": page_attendance(conn)
            elif key == "leaves": page_leaves(conn)
            elif key == "loans": page_loans(conn)
            elif key == "pay": page_payroll(conn)
            elif key == "kpi": page_kpi(conn)
            elif key == "pw": change_password_page(conn)
        elif role == "موظف":
            if not emp_id:
                st.warning("حسابك غير مربوط بملف موظف. راجع إدارة الموارد البشرية.")
            else:
                menu = st.sidebar.radio("القائمة:", ["portal", "pw"], format_func=lambda k: "👤 بوابتي" if k == "portal" else "🔑 تغيير كلمة المرور")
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
        st.error(f"حدث خطأ غير متوقع: {e}")
    finally:
        conn.close()


main()
