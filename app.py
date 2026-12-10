#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Machine OEE Panel  (CONTEC DIO-0808LY-USB + Flask + SQLite)

รัน:   python app.py                (ต่อ CONTEC จริง, Windows + ติดตั้ง API-DIO(WDM) แล้ว)
ทดสอบ: python app.py --sim         (โหมดจำลอง ไม่ต้องมีฮาร์ดแวร์)
เปิดเบราว์เซอร์: http://localhost:5000     (ผู้ใช้เริ่มต้น รหัส 9999 / PIN 1234)

การต่อสาย (แก้ได้ที่ค่าคงที่ด้านล่าง)
  Input  IN0 = Proximity sensor (นับชิ้นงาน)
  Input  IN1 = ปุ่มพัก (กดครั้งแรก = พัก, กดอีกครั้ง = เลิกพัก)   [ไม่ใช้ก็ได้]
  Output OUT0 = ไฟเขียว (กำลังผลิต)  OUT1 = ไฟเหลือง (พัก)  OUT2 = ไฟแดง (หยุด/Downtime)
"""
import argparse, csv, io, os, re, secrets, sqlite3, threading, time
from functools import wraps
from flask import Flask, Response, jsonify, redirect, request, session
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
def load_env(path):
    """อ่านไฟล์ .env (KEY=VALUE) โดยไม่ต้องติดตั้งไลบรารีเพิ่ม; ค่าที่ตั้งใน environment จริงมีสิทธิ์เหนือกว่า"""
    if not os.path.exists(path): return
    for ln in open(path, encoding="utf-8"):
        ln = ln.strip()
        if ln and not ln.startswith("#") and "=" in ln:
            k, v = ln.split("=", 1); v = v.strip()
            if v[:1] in ("'", '"'): v = v.strip("\"'")          # ใส่เครื่องหมายคำพูดเมื่อรหัสผ่านมี # หรือช่องว่าง
            else: v = re.split(r"\s+#", v)[0].strip()           # ตัดคอมเมนต์ท้ายบรรทัด
            os.environ.setdefault(k.strip(), v)
load_env(os.path.join(BASE, ".env"))
DB_PATH = os.path.join(BASE, os.environ.get("DB_PATH", "machine.db"))
PG = os.environ.get("DB_TYPE", "sqlite").lower().startswith("postgres")      # DB_TYPE=postgres | sqlite
PG_KW = dict(host=os.environ.get("DB_HOST", "localhost"), port=int(os.environ.get("DB_PORT", "5432")),
             dbname=os.environ.get("DB_NAME", "machine_oee"), user=os.environ.get("DB_USER", "postgres"),
             password=os.environ.get("DB_PASSWORD", ""))
if PG:
    import psycopg2, psycopg2.extras, psycopg2.pool, psycopg2.sql
LOCK = threading.RLock()

BIT_SENSOR, BIT_BREAK_BTN = 0, 1
OUT_GREEN, OUT_AMBER, OUT_RED = 0, 1, 2

# ---------------------------------------------------------------- database
_POOL = None

class _Con:
    """ตัวห่อให้ SQLite และ PostgreSQL ใช้โค้ดชุดเดียวกัน (placeholder ? ใช้ได้ทั้งคู่)"""
    def __init__(self):
        global _POOL
        if PG:
            if _POOL is None: _POOL = psycopg2.pool.ThreadedConnectionPool(1, 10, **PG_KW)
            self.c = _POOL.getconn()
        else:
            self.c = sqlite3.connect(DB_PATH, timeout=10); self.c.row_factory = sqlite3.Row
    def execute(self, sql, args=()):
        if PG:
            cur = self.c.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(sql.replace("%", "%%").replace("?", "%s"), tuple(args)); return cur
        return self.c.execute(sql, args)
    def executescript(self, sql):
        if PG: self.c.cursor().execute(sql)
        else: self.c.executescript(sql)
    def commit(self): self.c.commit()
    def close(self):
        if PG: self.c.rollback(); _POOL.putconn(self.c)
        else: self.c.close()

def db(): return _Con()

def run(sql, args=(), ret_id=False):
    con = db()
    try:
        cur = con.execute(sql + (" RETURNING id" if (PG and ret_id) else ""), args)
        lid = (cur.fetchone()["id"] if PG else cur.lastrowid) if ret_id else None
        con.commit(); return lid
    finally: con.close()

def rows(sql, args=()):
    con = db()
    try: return [dict(x) for x in con.execute(sql, args).fetchall()]
    finally: con.close()

def one(sql, args=()):
    r = rows(sql, args); return r[0] if r else None

def set_setting(k, v):
    run("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=EXCLUDED.v", (k, str(v)))

def ensure_pg_database():
    """สร้างฐานข้อมูล DB_NAME ให้อัตโนมัติถ้ายังไม่มี (ต้องมีสิทธิ์ CREATEDB)"""
    try:
        psycopg2.connect(**PG_KW).close(); return
    except psycopg2.OperationalError as e:
        if "does not exist" not in str(e): raise
    c = psycopg2.connect(**dict(PG_KW, dbname="postgres")); c.autocommit = True
    c.cursor().execute(psycopg2.sql.SQL("CREATE DATABASE {}").format(psycopg2.sql.Identifier(PG_KW["dbname"]))); c.close()

def setting(k, default=None):
    r = one("SELECT v FROM settings WHERE k=?", (k,))
    return r["v"] if r else default

# รหัสตามแบบฟอร์มของโรงงาน (อ่านจากภาพ อาจคลาดเคลื่อนเล็กน้อย — แก้ชื่อได้ในหน้า ตั้งค่า)
NG_NAMES = ["ชิ้นงานเป็นแผล", "ชิ้นงานไม่เต็ม", "ชิ้นงานฉีกขาด", "ชิ้นงานไม่สุก", "ชิ้นงานบวม", "ชิ้นงานเสียรูป",
            "ชิ้นงานเบี้ยว", "เศษยาง/เขม่า/เม็ดพิมพ์", "สกปรก/ขี้กลาก", "ชิ้นงานแตก", "ชิ้นงานเป็นฟองอากาศ", "ชิ้นงานรูด",
            "พลาสติกยุบ / เหล็กยุบ", "ขูดขีด/ ถลอก/ เข้าเนื้อ", "ยางติด Mold", "ยางขาด", "ชิ้นงานสั้น", "ชิ้นงานยาว"] + \
           [f"NG แบบที่ {i}" for i in range(19, 26)]
_DT = ["รอ 4M1P", "แก้ไขแม่พิมพ์", "เครื่องเสีย/ไฟฟ้าขัดข้อง", "ไฟฟ้าดับ", "รอยางจาก Prod.1 / รอยางคงคลัง", "รอยางมีปัญหาคุณภาพ",
       "แก้ไขปัญหาคุณภาพ NG>2%", "เวลาทดลอง R&D/NPD", "ทำ 5S / TPM", "รอตรวจสอบคุณภาพโดย QC/QA", "ใช้ยางอัดล้าง Mold",
       "ซ่อมบำรุงประจำเครื่อง", "รอทำความสะอาดแม่พิมพ์", "รอเหล็ก / ทากาวเหล็ก", "ไล่ฟองอากาศยาง/ยาง NON PRO", "เปลี่ยนแม่พิมพ์",
       "เตรียมเครื่อง/เตรียมพนักงาน", "Prod.2 จัดทำแผนการผลิต", "เดิน 2 เครื่อง", "แก้ไขแผนจาก Planing", "รอล้างยาง",
       "รอเนื้อยาง", "รอประกอบ", "รอเปิดกาว", "รองานทำสี", "สลับเบรค"]
CODE_NAMES = ([(f"D{i}", n) for i, n in enumerate(_DT, 1)] +
              [("B1", "พักเบรค"), ("B2", "5ส"), ("B3", "เปลี่ยน"), ("B4", "กลับเบรค"),
               ("I1", "เติมยอดที่ตกหล่น"), ("L1", "TEST / SCRAP"), ("L2", "ลบยอด (ชิ้นงานเสีย)"), ("L3", "ลบยอด (ขอคืน OPS)")])

SCHEMA_SQLITE = """
    CREATE TABLE IF NOT EXISTS users(emp_id TEXT PRIMARY KEY, name TEXT, pw_hash TEXT, role TEXT);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT, inventory_id TEXT, ct_cycle REAL, pcs_cycle INTEGER, pcs_pulse INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS ng_types(idx INTEGER PRIMARY KEY, code TEXT, name TEXT);
    CREATE TABLE IF NOT EXISTS dt_codes(code TEXT PRIMARY KEY, name TEXT);
    CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, line TEXT, inventory_id TEXT,
        order_job TEXT, shift_plan_min REAL, shift_qty INTEGER, ct_cycle REAL, pcs_cycle INTEGER,
        pcs_pulse INTEGER, emp_id TEXT, start_ts REAL, end_ts REAL, status TEXT,
        accum_sec REAL DEFAULT 0, last_ts REAL, pulses INTEGER DEFAULT 0, manual_adj INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS dt(id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, code TEXT,
        start_ts REAL, end_ts REAL, emp_id TEXT);
    CREATE TABLE IF NOT EXISTS ng_log(id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, code TEXT,
        qty INTEGER, emp_id TEXT, ts REAL);
    CREATE TABLE IF NOT EXISTS temp_log(id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, ts REAL,
        emp_id TEXT, t1 REAL, t2 REAL, note TEXT);
    CREATE TABLE IF NOT EXISTS hr_count(job_id INTEGER, hr INTEGER, n INTEGER DEFAULT 0, PRIMARY KEY(job_id, hr));
    CREATE INDEX IF NOT EXISTS ix_dt_job ON dt(job_id);
    CREATE INDEX IF NOT EXISTS ix_ng_job ON ng_log(job_id, ts);
    CREATE INDEX IF NOT EXISTS ix_temp_job ON temp_log(job_id, ts);
    DROP VIEW IF EXISTS v_job_summary;
    CREATE VIEW v_job_summary AS SELECT j.id AS job_id, j.line, j.inventory_id, j.order_job,
        datetime(j.start_ts,'unixepoch','localtime') AS start_time, datetime(j.end_ts,'unixepoch','localtime') AS end_time,
        j.status, j.shift_plan_min, j.shift_qty, j.ct_cycle, j.pcs_cycle,
        MAX(0, j.pulses*j.pcs_pulse+j.manual_adj) AS total_pcs,
        COALESCE((SELECT SUM(qty) FROM ng_log g WHERE g.job_id=j.id),0) AS ng_pcs,
        MAX(0, MAX(0, j.pulses*j.pcs_pulse+j.manual_adj)-COALESCE((SELECT SUM(qty) FROM ng_log g WHERE g.job_id=j.id),0)) AS ok_pcs,
        COALESCE((SELECT SUM(COALESCE(d.end_ts,strftime('%s','now'))-d.start_ts) FROM dt d WHERE d.job_id=j.id AND d.code LIKE 'D%'),0)/60.0 AS downtime_min,
        COALESCE((SELECT SUM(COALESCE(d.end_ts,strftime('%s','now'))-d.start_ts) FROM dt d WHERE d.job_id=j.id AND d.code LIKE 'B%'),0)/60.0 AS break_min
        FROM jobs j;
    CREATE VIEW IF NOT EXISTS v_hourly AS SELECT h.job_id, datetime(h.hr*3600,'unixepoch','localtime') AS hour_start,
        h.n*j.pcs_pulse AS produced_pcs,
        COALESCE((SELECT SUM(qty) FROM ng_log g WHERE g.job_id=h.job_id AND CAST(g.ts/3600 AS INTEGER)=h.hr),0) AS ng_pcs
        FROM hr_count h JOIN jobs j ON j.id=h.job_id;
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, ts REAL,
        kind TEXT, emp_id TEXT, info TEXT);
    """

SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS users(emp_id TEXT PRIMARY KEY, name TEXT, pw_hash TEXT, role TEXT);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS products(id SERIAL PRIMARY KEY, inventory_id TEXT, ct_cycle DOUBLE PRECISION, pcs_cycle INTEGER, pcs_pulse INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS ng_types(idx INTEGER PRIMARY KEY, code TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS dt_codes(code TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS jobs(id SERIAL PRIMARY KEY, line TEXT, inventory_id TEXT, order_job TEXT,
    shift_plan_min DOUBLE PRECISION, shift_qty INTEGER, ct_cycle DOUBLE PRECISION, pcs_cycle INTEGER, pcs_pulse INTEGER,
    emp_id TEXT, start_ts DOUBLE PRECISION, end_ts DOUBLE PRECISION, status TEXT,
    accum_sec DOUBLE PRECISION DEFAULT 0, last_ts DOUBLE PRECISION, pulses INTEGER DEFAULT 0, manual_adj INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS dt(id SERIAL PRIMARY KEY, job_id INTEGER REFERENCES jobs(id), code TEXT,
    start_ts DOUBLE PRECISION, end_ts DOUBLE PRECISION, emp_id TEXT);
CREATE TABLE IF NOT EXISTS ng_log(id SERIAL PRIMARY KEY, job_id INTEGER REFERENCES jobs(id), code TEXT,
    qty INTEGER, emp_id TEXT, ts DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS temp_log(id SERIAL PRIMARY KEY, job_id INTEGER REFERENCES jobs(id), ts DOUBLE PRECISION,
    emp_id TEXT, t1 DOUBLE PRECISION, t2 DOUBLE PRECISION, note TEXT);
CREATE TABLE IF NOT EXISTS hr_count(job_id INTEGER REFERENCES jobs(id), hr BIGINT, n INTEGER DEFAULT 0, PRIMARY KEY(job_id, hr));
CREATE TABLE IF NOT EXISTS events(id SERIAL PRIMARY KEY, job_id INTEGER REFERENCES jobs(id), ts DOUBLE PRECISION,
    kind TEXT, emp_id TEXT, info TEXT);
CREATE INDEX IF NOT EXISTS ix_dt_job ON dt(job_id);
CREATE INDEX IF NOT EXISTS ix_ng_job ON ng_log(job_id, ts);
CREATE INDEX IF NOT EXISTS ix_temp_job ON temp_log(job_id, ts);
CREATE OR REPLACE VIEW v_job_summary AS SELECT j.id AS job_id, j.line, j.inventory_id, j.order_job,
    to_timestamp(j.start_ts) AS start_time, to_timestamp(j.end_ts) AS end_time,
    j.status, j.shift_plan_min, j.shift_qty, j.ct_cycle, j.pcs_cycle,
    GREATEST(0, j.pulses*j.pcs_pulse+j.manual_adj) AS total_pcs,
    COALESCE((SELECT SUM(qty) FROM ng_log g WHERE g.job_id=j.id),0) AS ng_pcs,
    GREATEST(0, GREATEST(0, j.pulses*j.pcs_pulse+j.manual_adj)-COALESCE((SELECT SUM(qty) FROM ng_log g WHERE g.job_id=j.id),0)) AS ok_pcs,
    COALESCE((SELECT SUM(COALESCE(d.end_ts,EXTRACT(EPOCH FROM now()))-d.start_ts) FROM dt d WHERE d.job_id=j.id AND d.code LIKE 'D%'),0)/60.0 AS downtime_min,
    COALESCE((SELECT SUM(COALESCE(d.end_ts,EXTRACT(EPOCH FROM now()))-d.start_ts) FROM dt d WHERE d.job_id=j.id AND d.code LIKE 'B%'),0)/60.0 AS break_min
    FROM jobs j;
CREATE OR REPLACE VIEW v_hourly AS SELECT h.job_id, to_timestamp(h.hr*3600) AS hour_start,
    h.n*j.pcs_pulse AS produced_pcs,
    COALESCE((SELECT SUM(qty) FROM ng_log g WHERE g.job_id=h.job_id AND floor(g.ts/3600)=h.hr),0) AS ng_pcs
    FROM hr_count h JOIN jobs j ON j.id=h.job_id;
"""

def _seed(con, table, key, cols, vals, replace):
    sets = ",".join(f"{c}=EXCLUDED.{c}" for c in cols if c != key)
    con.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join(['?'] * len(cols))}) ON CONFLICT({key}) DO "
                + (f"UPDATE SET {sets}" if replace else "NOTHING"), vals)

def init_db():
    if PG: ensure_pg_database()
    con = db()
    con.executescript(SCHEMA_PG if PG else SCHEMA_SQLITE)
    con.commit()
    ver = con.execute("SELECT v FROM settings WHERE k='codes_ver'").fetchone()
    first = ver is None or ver["v"] != "2"      # ชุดรหัสตามแบบฟอร์มโรงงาน v2: เขียนทับชื่อครั้งเดียว
    con.execute("DELETE FROM dt_codes WHERE code LIKE 'D0%'")
    for i, n in enumerate(NG_NAMES, 1):
        _seed(con, "ng_types", "idx", ["idx", "code", "name"], (i, f"N{i}", n), first and i <= 18)
    for c, n in CODE_NAMES:
        _seed(con, "dt_codes", "code", ["code", "name"], (c, n), first)
    _seed(con, "settings", "k", ["k", "v"], ("codes_ver", "2"), True)
    if not con.execute("SELECT 1 FROM products").fetchone():
        con.execute("INSERT INTO products(inventory_id,ct_cycle,pcs_cycle,pcs_pulse) VALUES('SM2R0121CU',399.84,34,1)")
    # รุ่นเก่าใช้ผู้ใช้ "admin" ซึ่งกรอกด้วยปุ่มตัวเลขไม่ได้ -> เปลี่ยนเป็นรหัสตัวเลข
    if con.execute("SELECT 1 FROM users WHERE emp_id='admin'").fetchone() and not con.execute("SELECT 1 FROM users WHERE emp_id='9999'").fetchone():
        con.execute("UPDATE users SET emp_id='9999' WHERE emp_id='admin'")
    if not con.execute("SELECT 1 FROM users").fetchone():
        con.execute("INSERT INTO users VALUES(?,?,?,?)",
                    ("9999", "Administrator", generate_password_hash("1234"), "admin"))
        print("!! สร้างผู้ใช้เริ่มต้น รหัส 9999 / PIN 1234  กรุณาเปลี่ยนรหัสผ่านหลังเข้าสู่ระบบ")
    for k, v in [("line", os.environ.get("LINE", "VP55")), ("shifts", os.environ.get("SHIFTS", "08:00-12:00,13:00-17:00")), ("temp_interval_min", os.environ.get("TEMP_INTERVAL_MIN", "60")), ("debounce_ms", "50"), ("count_edge", "rise"),
                 ("secret", secrets.token_hex(24))]:
        _seed(con, "settings", "k", ["k", "v"], (k, v), False)
    con.commit(); con.close()

# ---------------------------------------------------------------- hardware
class SimDIO:
    sim = True
    def __init__(self): self.bits = 0; self.out = 0
    def read(self): return self.bits
    def write(self, v): self.out = v
    def pulse(self):
        self.bits |= 1 << BIT_SENSOR
        threading.Timer(0.08, lambda: setattr(self, "bits", self.bits & ~(1 << BIT_SENSOR))).start()

class ContecDIO:
    sim = False
    def __init__(self, device):
        import ctypes
        self.ct = ctypes
        self.dll = ctypes.WinDLL("cdio.dll")          # จาก CONTEC API-DIO(WDM)
        self.id = ctypes.c_short()
        r = self.dll.DioInit(device.encode(), ctypes.byref(self.id))
        if r != 0:
            raise RuntimeError(f"DioInit ล้มเหลว code={r} (ตรวจชื่ออุปกรณ์ใน CONTEC Configuration เช่น DIO000)")
    def read(self):
        d = self.ct.c_ubyte()
        self.dll.DioInpByte(self.id, 0, self.ct.byref(d)); return d.value
    def write(self, v):
        self.dll.DioOutByte(self.id, 0, v)
    def close(self): self.dll.DioExit(self.id)

DIO = None

# ---------------------------------------------------------------- job logic
def active_job():
    return one("SELECT * FROM jobs WHERE status!='ended' ORDER BY id DESC LIMIT 1")

def accrue(job, now):
    delta = (now - job["last_ts"]) if job["status"] in ("running", "stopped") else 0
    run("UPDATE jobs SET accum_sec=accum_sec+?, last_ts=? WHERE id=?", (delta, now, job["id"]))

def log_event(job_id, kind, emp, info=""):
    run("INSERT INTO events(job_id,ts,kind,emp_id,info) VALUES(?,?,?,?,?)", (job_id, time.time(), kind, emp, info))

def set_status(job, new, emp, info=""):
    now = time.time(); accrue(job, now)
    run("UPDATE jobs SET status=? WHERE id=?", (new, job["id"]))
    log_event(job["id"], new, emp, info)

# ---- กะการทำงาน: SHIFTS="08:00-12:00,13:00-17:00" (เว้นว่าง = ไม่จำกัดเวลา) ----
def parse_shifts(text):
    out = []
    for part in (text or "").replace(" ", "").split(","):
        if not part: continue
        a, b = part.split("-"); h1, m1 = map(int, a.split(":")); h2, m2 = map(int, b.split(":"))
        s_, e_ = h1 * 60 + m1, h2 * 60 + m2
        if not (0 <= s_ < e_ <= 24 * 60): raise ValueError(part)
        out.append((s_, e_))
    return sorted(out)

def shift_index(t=None):
    """คืนลำดับกะที่ตรงกับเวลา (1,2,...), 0 = ไม่ได้กำหนดกะ, None = อยู่นอกเวลากะ (เช่น พักเที่ยง)"""
    sh = parse_shifts(setting("shifts", ""))
    if not sh: return 0
    lt = time.localtime(time.time() if t is None else t); mins = lt.tm_hour * 60 + lt.tm_min
    for i, (a, b) in enumerate(sh, 1):
        if a <= mins < b: return i
    return None

def shift_label():
    sh = parse_shifts(setting("shifts", ""))
    if not sh: return ""
    i = shift_index(); f = lambda m: f"{m // 60:02d}:{m % 60:02d}"
    return f"กะ {i} · {f(sh[i - 1][0])}–{f(sh[i - 1][1])}" if i else "นอกเวลากะ"

def by_shift(job_id, today_only=False):
    sh = parse_shifts(setting("shifts", "")); j = one("SELECT pcs_pulse FROM jobs WHERE id=?", (job_id,)); acc = {}
    def key(ts):
        lt = time.localtime(ts); mins = lt.tm_hour * 60 + lt.tm_min
        return time.strftime("%Y-%m-%d", lt), next((i for i, (a, b) in enumerate(sh, 1) if a <= mins < b), 0)
    for r in rows("SELECT hr,n FROM hr_count WHERE job_id=?", (job_id,)):
        acc.setdefault(key(r["hr"] * 3600), [0, 0])[0] += r["n"] * j["pcs_pulse"]
    for r in rows("SELECT ts,qty FROM ng_log WHERE job_id=?", (job_id,)):
        acc.setdefault(key(r["ts"]), [0, 0])[1] += r["qty"]
    today = time.strftime("%Y-%m-%d")
    return [dict(date=d, shift=i, produced=v[0], ng=v[1]) for (d, i), v in sorted(acc.items()) if not today_only or d == today]

def begin_break(job, code, emp):
    run("INSERT INTO dt(job_id,code,start_ts,emp_id) VALUES(?,?,?,?)", (job["id"], code, time.time(), emp))
    set_status(job, "break", emp, code)

def metrics(job):
    now = job["end_ts"] or time.time()
    run_sec = job["accum_sec"] + ((now - job["last_ts"]) if job["status"] in ("running", "stopped") else 0)
    dts = rows("SELECT code,start_ts,end_ts FROM dt WHERE job_id=?", (job["id"],))
    loss_sec, by_code, brk = 0.0, {}, {}
    for d in dts:
        s = (d["end_ts"] or now) - d["start_ts"]
        if d["code"].startswith("D"):
            loss_sec += s; by_code[d["code"]] = by_code.get(d["code"], 0) + s
        else:
            brk[d["code"]] = brk.get(d["code"], 0) + s
    ct_pcs = job["ct_cycle"] / job["pcs_cycle"]
    total = max(0, job["pulses"] * job["pcs_pulse"] + job["manual_adj"])
    ngs = rows("SELECT code,SUM(qty) q FROM ng_log WHERE job_id=? GROUP BY code HAVING SUM(qty)>0", (job["id"],))
    ng = sum(x["q"] for x in ngs)
    ok = max(0, total - ng)
    std = max(run_sec - loss_sec, 0) / ct_pcs
    avail = max(0.0, min(1.0, (run_sec - loss_sec) / run_sec)) if run_sec > 0 else 0.0
    qual = (ok / total) if total > 0 else 0.0
    perf = (total / std) if std > 0 else 0.0
    return dict(run_min=run_sec / 60, loss_min=loss_sec / 60, total=total, ng=ng, ok=ok,
                acc_target=run_sec / ct_pcs, std=std, avail=avail, qual=qual, perf=perf,
                oee=avail * qual * perf, ct_pcs=ct_pcs, ot=max(0, total - job["shift_qty"]),
                dt_breakdown=[{"code": c, "min": s / 60} for c, s in sorted(by_code.items())],
                brk_breakdown=[{"code": c, "min": s / 60} for c, s in sorted(brk.items())],
                ng_breakdown=[{"code": x["code"], "qty": x["q"]} for x in
                              sorted(ngs, key=lambda x: int(x["code"][1:]) if x["code"][1:].isdigit() else 0)])

# ---------------------------------------------------------------- poller
def poller():
    last_in, last_count, last_out_t, last_out, last_sch, paused_gaps = 0, 0.0, 0.0, -1, 0.0, set()
    while True:
        try:
            now = time.time(); cur = DIO.read()
            edge = setting("count_edge", "rise")
            s_prev, s_cur = (last_in >> BIT_SENSOR) & 1, (cur >> BIT_SENSOR) & 1
            hit = (s_cur and not s_prev) if edge == "rise" else (s_prev and not s_cur)
            if hit and (now - last_count) * 1000 >= int(setting("debounce_ms", "50")):
                last_count = now
                with LOCK:
                    j = active_job()
                    if j and j["status"] == "running":
                        run("UPDATE jobs SET pulses=pulses+1 WHERE id=?", (j["id"],))
                        run("INSERT INTO hr_count(job_id,hr,n) VALUES(?,?,1) ON CONFLICT(job_id,hr) DO UPDATE SET n=hr_count.n+1",
                            (j["id"], int(now // 3600)))
            if (cur >> BIT_BREAK_BTN) & 1 and not (last_in >> BIT_BREAK_BTN) & 1:
                with LOCK:
                    j = active_job()
                    if j and j["status"] == "running": begin_break(j, "B1", "button")
                    elif j and j["status"] == "break": set_status(j, "running", "button")
            last_in = cur
            if now - last_sch > 1:          # พักอัตโนมัตินอกเวลากะ (เช่น 12:00-13:00) และกลับมาทำงานเมื่อเข้ากะ
                last_sch = now
                with LOCK:
                    j = active_job(); sh = parse_shifts(setting("shifts", ""))
                    if j and sh:
                        lt = time.localtime(now); mins = lt.tm_hour * 60 + lt.tm_min; inside = shift_index() is not None
                        gk = (j["id"], time.strftime("%Y-%m-%d", lt), sum(1 for a, b in sh if b <= mins))
                        if j["status"] == "running" and not inside and gk not in paused_gaps:
                            paused_gaps.add(gk); begin_break(j, "B1", "auto")      # ถ้าพนักงานกดทำงานต่อเองในช่วงนี้ จะไม่พักซ้ำ
                        elif j["status"] == "break" and inside:
                            od = one("SELECT * FROM dt WHERE job_id=? AND end_ts IS NULL", (j["id"],))
                            if od and od["emp_id"] == "auto" and now - od["start_ts"] < 3 * 3600:
                                run("UPDATE dt SET end_ts=? WHERE id=?", (now, od["id"])); set_status(j, "running", "auto")
            if now - last_out_t > 0.25:
                last_out_t = now
                j = active_job(); st = j["status"] if j else "none"
                out = {"running": 1 << OUT_GREEN, "break": 1 << OUT_AMBER, "stopped": 1 << OUT_RED}.get(st, 0)
                if out != last_out: DIO.write(out); last_out = out
        except Exception as e:
            print("poller error:", e); time.sleep(1)
        time.sleep(0.005)

# ---------------------------------------------------------------- web
app = Flask(__name__)

def jb(): return request.get_json(silent=True) or {}
def err(m, c=400): return jsonify(error=m), c

def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if "emp" not in session: return err("กรุณาเข้าสู่ระบบ", 401)
        return f(*a, **k)
    return w

def admin_required(f):
    @wraps(f)
    @login_required
    def w(*a, **k):
        if session.get("role") != "admin": return err("ต้องเป็นผู้ดูแลระบบ", 403)
        return f(*a, **k)
    return w

def _digits(x): return "".join(c for c in str(x) if c.isdigit()).lstrip("0")

def resolve_emp(e):
    """รับเลขที่กรอก (เช่น 768 หรือ 00768) แล้วหารหัสพนักงานจริง (เช่น B00768); ต้องตรงกับพนักงานคนเดียว"""
    e = str(e or "").strip()
    if not e: return None
    u = one("SELECT emp_id FROM users WHERE emp_id=?", (e,))
    if u: return u["emp_id"]
    dg = _digits(e)
    m = [x["emp_id"] for x in rows("SELECT emp_id FROM users") if dg and _digits(x["emp_id"]) == dg]
    return m[0] if len(m) == 1 else None

def fix_emp(d):
    e = resolve_emp(d.get("emp_id"))
    if e: d["emp_id"] = e
    return bool(e)

@app.get("/login")
def login():
    return LOGIN_HTML

@app.post("/api/emp_check")
@login_required
def emp_check():
    e = resolve_emp(jb().get("emp_id"))
    if not e: return err("ไม่พบรหัสพนักงานนี้")
    return jsonify(emp_id=e, name=one("SELECT name FROM users WHERE emp_id=?", (e,))["name"])

@app.post("/login_json")
def login_json():
    d = jb(); u = one("SELECT * FROM users WHERE emp_id=?", (resolve_emp(d.get("emp_id")),))
    if u and check_password_hash(u["pw_hash"], str(d.get("password", ""))):
        session.clear(); session.update(emp=u["emp_id"], name=u["name"], role=u["role"])
        return jsonify(ok=True)
    print(f"[login] ล้มเหลว: เลขที่กรอก={d.get('emp_id')!r} -> {'ไม่พบผู้ใช้นี้' if not u else 'PIN ไม่ตรง'}")
    return err("PIN ไม่ถูกต้อง", 401)

@app.post("/api/products")
@admin_required
def products_save():
    d = jb()
    try:
        run("INSERT INTO products(inventory_id,ct_cycle,pcs_cycle,pcs_pulse) VALUES(?,?,?,?)",
            (d["inventory_id"].strip(), float(d["ct_cycle"]), int(d["pcs_cycle"]), int(d.get("pcs_pulse") or 1)))
    except Exception: return err("ข้อมูลสินค้าไม่ถูกต้อง")
    return jsonify(ok=True)

@app.post("/api/products/delete")
@admin_required
def products_del():
    run("DELETE FROM products WHERE id=?", (jb().get("id"),)); return jsonify(ok=True)

@app.route("/logout")
def logout():
    session.clear(); return redirect("/login")

@app.route("/")
def index():
    if "emp" not in session: return redirect("/login")
    return INDEX_HTML

@app.get("/api/state")
@login_required
def state():
    with LOCK:
        j = active_job()
        out = dict(now=time.time(), sim=DIO.sim, inputs=DIO.read(),
                   user=dict(emp_id=session["emp"], name=session["name"], role=session["role"]),
                   ng_types=rows("SELECT code,name FROM ng_types ORDER BY idx"),
                   dt_codes=rows("SELECT code,name FROM dt_codes ORDER BY CAST(SUBSTR(code,2) AS INTEGER)"),
                   products=rows("SELECT * FROM products ORDER BY inventory_id"), line=setting("line"),
                   shifts_text=setting("shifts", ""), shift_label=shift_label(),
                   shift_total=sum(e - s for s, e in parse_shifts(setting("shifts", ""))),
                   settings=dict(temp_interval_min=setting("temp_interval_min"), debounce_ms=setting("debounce_ms"),
                                 count_edge=setting("count_edge")),
                   job=None)
        if j:
            m = metrics(j)
            last = one("SELECT MAX(ts) t FROM temp_log WHERE job_id=?", (j["id"],))["t"] or j["start_ts"]
            od = one("SELECT code FROM dt WHERE job_id=? AND end_ts IS NULL", (j["id"],))
            out.update(shift_rows=by_shift(j["id"], True), job=j, m=m, open_dt=od["code"] if od else None,
                       temp_due_in=last + float(setting("temp_interval_min")) * 60 - time.time(),
                       temps=rows("SELECT * FROM temp_log WHERE job_id=? ORDER BY ts DESC LIMIT 8", (j["id"],)),
                       ng_totals={x["code"]: x["qty"] for x in m["ng_breakdown"]})
        return jsonify(out)

@app.post("/api/job/start")
@login_required
def job_start():
    with LOCK:
        if active_job(): return err("มีงานที่กำลังทำอยู่แล้ว")
        d = jb()
        try:
            p = one("SELECT * FROM products WHERE id=?", (int(d["product_id"]),))
            ct, pc, pp, plan = p["ct_cycle"], p["pcs_cycle"], p["pcs_pulse"], float(d["shift_plan_min"])
            assert ct > 0 and pc > 0 and pp > 0 and plan > 0
        except Exception:
            return err("เลือกสินค้าและแผนเวลาให้ครบ")
        d["inventory_id"] = p["inventory_id"]; d["line"] = setting("line", "")
        now = time.time()
        jid = run("""INSERT INTO jobs(line,inventory_id,order_job,shift_plan_min,shift_qty,ct_cycle,pcs_cycle,pcs_pulse,
                     emp_id,start_ts,status,accum_sec,last_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (d.get("line", ""), d.get("inventory_id", ""), d.get("order_job", ""), plan,
                   int(plan * 60 * pc / ct), ct, pc, pp, session["emp"], now, "running", 0, now), ret_id=True)
        log_event(jid, "start", session["emp"])
        return jsonify(ok=True)

def _need_job(*statuses):
    j = active_job()
    if not j or (statuses and j["status"] not in statuses): return None
    return j

@app.post("/api/job/break")
@login_required
def job_break():
    with LOCK:
        j = _need_job("running")
        if not j: return err("ต้องอยู่ในสถานะกำลังผลิต")
        code = jb().get("code") or "B1"
        if not one("SELECT 1 x FROM dt_codes WHERE code=? AND code LIKE 'B%'", (code,)): return err("เลือกรหัสพัก")
        begin_break(j, code, session["emp"]); return jsonify(ok=True)

@app.post("/api/job/resume")
@login_required
def job_resume():
    with LOCK:
        j = _need_job("break", "stopped")
        if not j: return err("ไม่มีสถานะที่ต้องกลับมาทำงาน")
        now = time.time()
        run("UPDATE dt SET end_ts=? WHERE job_id=? AND end_ts IS NULL", (now, j["id"]))
        set_status(j, "running", session["emp"]); return jsonify(ok=True)

@app.post("/api/job/stop")
@login_required
def job_stop():
    with LOCK:
        j = _need_job("running")
        code = jb().get("code")
        if not j: return err("ต้องอยู่ในสถานะกำลังผลิต")
        if not one("SELECT 1 x FROM dt_codes WHERE code=? AND code LIKE 'D%'", (code,)): return err("เลือกรหัส Downtime")
        run("INSERT INTO dt(job_id,code,start_ts,emp_id) VALUES(?,?,?,?)", (j["id"], code, time.time(), session["emp"]))
        set_status(j, "stopped", session["emp"], code); return jsonify(ok=True)

@app.post("/api/job/end")
@login_required
def job_end():
    with LOCK:
        j = _need_job()
        if not j: return err("ไม่มีงานที่เปิดอยู่")
        now = time.time()
        run("UPDATE dt SET end_ts=? WHERE job_id=? AND end_ts IS NULL", (now, j["id"]))
        accrue(j, now)
        run("UPDATE jobs SET status='ended', end_ts=? WHERE id=?", (now, j["id"]))
        log_event(j["id"], "end", session["emp"]); return jsonify(ok=True, job_id=j["id"])

@app.post("/api/adjust")
@login_required
def adjust():
    with LOCK:
        j = _need_job()
        if not j: return err("ไม่มีงานที่เปิดอยู่")
        d = jb(); code = str(d.get("code", ""))
        try: q = abs(int(d.get("qty", 0)))
        except Exception: return err("ค่าไม่ถูกต้อง")
        if q == 0 or code[:1] not in ("I", "L") or not one("SELECT 1 x FROM dt_codes WHERE code=?", (code,)): return err("เลือกรหัสและจำนวน")
        if not fix_emp(d): return err("ไม่พบรหัสพนักงานนี้")
        delta = q if code[0] == "I" else -q
        cur_total = j["pulses"] * j["pcs_pulse"] + j["manual_adj"]
        cur_ng = one("SELECT COALESCE(SUM(qty),0) s FROM ng_log WHERE job_id=?", (j["id"],))["s"]
        if cur_total + delta < 0: return err(f"ลดยอดต่ำกว่า 0 ไม่ได้ (ยอดผลิตปัจจุบัน {cur_total} ชิ้น)")
        if cur_total + delta < cur_ng: return err(f"ลดยอดต่ำกว่ายอด NG รวม ({cur_ng} ชิ้น) ไม่ได้")
        run("UPDATE jobs SET manual_adj=manual_adj+? WHERE id=?", (delta, j["id"]))
        log_event(j["id"], "rsi" if delta > 0 else "rsd", d["emp_id"].strip(), f"{code}:{q}"); return jsonify(ok=True)

@app.post("/api/ng")
@login_required
def ng():
    d = jb()
    with LOCK:
        j = _need_job()
        if not j: return err("ไม่มีงานที่เปิดอยู่")
        if not fix_emp(d): return err("ไม่พบรหัสพนักงานนี้")
        cur_total = max(0, j["pulses"] * j["pcs_pulse"] + j["manual_adj"])
        cur_ng_all = one("SELECT COALESCE(SUM(qty),0) s FROM ng_log WHERE job_id=?", (j["id"],))["s"]
        for it in d.get("items", []):
            try: q = int(it["qty"])
            except Exception: continue
            if q == 0 or not one("SELECT 1 x FROM ng_types WHERE code=?", (it["code"],)): continue
            cur = one("SELECT COALESCE(SUM(qty),0) s FROM ng_log WHERE job_id=? AND code=?", (j["id"], it["code"]))["s"]
            if cur + q < 0: return err(f"{it['code']}: ลดต่ำกว่า 0 ไม่ได้")
            if cur_ng_all + q > cur_total:
                return err(f"ยอด NG รวมเกินยอดผลิตไม่ได้ (ผลิตแล้ว {cur_total} ชิ้น, NG ปัจจุบัน {cur_ng_all} ชิ้น)")
            run("INSERT INTO ng_log(job_id,code,qty,emp_id,ts) VALUES(?,?,?,?,?)",
                (j["id"], it["code"], q, d["emp_id"].strip(), time.time()))
            cur_ng_all += q
        return jsonify(ok=True)

@app.post("/api/temp")
@login_required
def temp():
    d = jb()
    with LOCK:
        j = _need_job()
        if not j: return err("ไม่มีงานที่เปิดอยู่")
        if not fix_emp(d): return err("ไม่พบรหัสพนักงานนี้")
        try: t1, t2 = float(d["t1"]), float(d.get("t2") or 0)
        except Exception: return err("กรอกอุณหภูมิเป็นตัวเลข")
        run("INSERT INTO temp_log(job_id,ts,emp_id,t1,t2,note) VALUES(?,?,?,?,?,?)",
            (j["id"], time.time(), d["emp_id"].strip(), t1, t2, d.get("note", "")))
        return jsonify(ok=True)

@app.post("/api/password")
@login_required
def password():
    d = jb(); u = one("SELECT * FROM users WHERE emp_id=?", (session["emp"],))
    if not check_password_hash(u["pw_hash"], d.get("old", "")): return err("รหัสผ่านเดิมไม่ถูกต้อง")
    if len(d.get("new", "")) < 4: return err("PIN ใหม่ต้องมีอย่างน้อย 4 ตัว")
    run("UPDATE users SET pw_hash=? WHERE emp_id=?", (generate_password_hash(d["new"]), session["emp"]))
    return jsonify(ok=True)

@app.get("/api/users")
@admin_required
def users_list():
    return jsonify(rows("SELECT emp_id,name,role FROM users ORDER BY emp_id"))

@app.post("/api/users")
@admin_required
def users_save():
    d = jb(); e = str(d.get("emp_id", "")).strip()
    if not e or len(d.get("password", "")) < 4: return err("ต้องมีรหัสพนักงานและ PIN อย่างน้อย 4 ตัว")
    role = "admin" if d.get("role") == "admin" else "operator"
    run("INSERT INTO users(emp_id,name,pw_hash,role) VALUES(?,?,?,?) ON CONFLICT(emp_id) DO UPDATE SET name=EXCLUDED.name, pw_hash=EXCLUDED.pw_hash, role=EXCLUDED.role",
        (e, d.get("name", e), generate_password_hash(d["password"]), role))
    return jsonify(ok=True)

@app.post("/api/users/delete")
@admin_required
def users_del():
    e = jb().get("emp_id")
    if e == session["emp"]: return err("ลบตัวเองไม่ได้")
    run("DELETE FROM users WHERE emp_id=?", (e,)); return jsonify(ok=True)

@app.post("/api/ng_types")
@admin_required
def ng_types():
    for it in jb().get("items", []):
        run("UPDATE ng_types SET name=? WHERE code=?", (it["name"], it["code"]))
    return jsonify(ok=True)

@app.post("/api/settings")
@admin_required
def settings_save():
    d = jb()
    try:
        set_setting("temp_interval_min", float(d["temp_interval_min"]))
        set_setting("debounce_ms", int(d["debounce_ms"]))
    except Exception: return err("ค่าไม่ถูกต้อง")
    set_setting("count_edge", "fall" if d.get("count_edge") == "fall" else "rise")
    if d.get("line") is not None: set_setting("line", str(d["line"]).strip())
    if d.get("shifts") is not None:
        try: parse_shifts(d["shifts"])
        except Exception: return err("รูปแบบเวลากะไม่ถูกต้อง เช่น 08:00-12:00,13:00-17:00")
        set_setting("shifts", d["shifts"].replace(" ", ""))
    return jsonify(ok=True)

@app.post("/api/sim/pulse")
@login_required
def sim_pulse():
    if not DIO.sim: return err("ไม่ใช่โหมดจำลอง", 400)
    DIO.pulse(); return jsonify(ok=True)

@app.get("/export/<int:jid>.csv")
@login_required
def export(jid):
    j = one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not j: return err("ไม่พบงาน", 404)
    m = metrics(j); f = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else ""
    o = io.StringIO(); w = csv.writer(o)
    w.writerow(["# SUMMARY"])
    for k in ("line", "inventory_id", "order_job", "shift_plan_min", "shift_qty", "ct_cycle", "pcs_cycle", "emp_id"):
        w.writerow([k, j[k]])
    w.writerow(["start", f(j["start_ts"])]); w.writerow(["end", f(j["end_ts"])])
    for k in ("total", "ng", "ok", "acc_target", "std", "loss_min"): w.writerow([k, round(m[k], 2)])
    for k in ("avail", "qual", "perf", "oee"): w.writerow([k + " %", round(m[k] * 100, 1)])
    w.writerow([]); w.writerow(["# PER SHIFT", "date", "shift", "produced_pcs", "ng_pcs"])
    for r in by_shift(jid): w.writerow(["", r["date"], r["shift"] or "นอกเวลากะ", r["produced"], r["ng"]])
    w.writerow([]); w.writerow(["# NG", "code", "qty"])
    for x in m["ng_breakdown"]: w.writerow(["", x["code"], x["qty"]])
    w.writerow([]); w.writerow(["# DOWNTIME", "code", "min"])
    for x in m["dt_breakdown"]: w.writerow(["", x["code"], round(x["min"], 2)])
    w.writerow([]); w.writerow(["# TEMPERATURE", "time", "emp_id", "temp1", "temp2", "note"])
    for t in rows("SELECT * FROM temp_log WHERE job_id=? ORDER BY ts", (jid,)):
        w.writerow(["", f(t["ts"]), t["emp_id"], t["t1"], t["t2"], t["note"]])
    return Response("\ufeff" + o.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=job_{jid}.csv"})

# ---------------------------------------------------------------- pages
LOGIN_HTML = r"""<!doctype html><html lang=th><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1,user-scalable=no"><title>เข้าสู่ระบบ</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0;height:100%;overflow:hidden}
body{
  height:100vh;height:100dvh;background:#0a3fb0;color:#fff;
  font-family:"Segoe UI",Tahoma,sans-serif;font-variant-numeric:tabular-nums;
  touch-action:manipulation;user-select:none;-webkit-user-select:none;
  padding:clamp(8px,2vmin,20px);display:flex;align-items:center;justify-content:center;
}
.pad{
  width:min(94vw,clamp(290px,46vmin,440px));max-height:94dvh;
  display:flex;flex-direction:column;gap:clamp(5px,1.2vh,10px);
}
h2{margin:0;text-align:center;font-size:clamp(18px,3.2vmin,30px);line-height:1.15}
.sub{text-align:center;opacity:.9;font-size:clamp(13px,2.1vmin,18px)}
.disp{
  font-size:clamp(26px,5.2vmin,46px);font-weight:800;text-align:center;
  background:#fff;color:#111;border-radius:10px;
  min-height:clamp(44px,8.5vh,72px);padding:4px 10px;letter-spacing:6px;
  display:flex;align-items:center;justify-content:center;overflow:hidden;
}
.err{
  color:#ffd84a;text-align:center;min-height:1.35em;
  font-weight:700;font-size:clamp(13px,2vmin,18px);
}
.kpg{
  display:grid;grid-template-columns:repeat(3,1fr);
  gap:clamp(6px,1.2vmin,10px);
}
button{
  font-family:inherit;font-size:clamp(20px,4.2vmin,36px);font-weight:700;
  border:0;border-radius:10px;background:#e8e8f4;color:#111;
  min-height:clamp(42px,9.2vh,76px);padding:0;cursor:pointer;
  transition:transform .05s,filter .08s;
}
button:active{transform:scale(.96);filter:brightness(.9)}
button.fn{font-size:clamp(16px,3vmin,26px);background:#d6dcf0}
.ok{
  background:#2ecc71;color:#111;width:100%;
  font-size:clamp(18px,3.2vmin,26px);min-height:clamp(44px,8.8vh,66px);
}
</style>
<div class=pad id=app></div>
<script>
let stage='id',emp='',v='',msg='';const A=document.getElementById('app');
function draw(){A.innerHTML=`<h2>Machine OEE Panel</h2><div class=sub>${stage=='id'?'กรอกเลขพนักงาน':'กรอก PIN ของ '+emp}</div><div class=disp>${stage=='id'?(v||'&nbsp;'):('●'.repeat(v.length)||'&nbsp;')}</div><div class=err>${msg}</div>
<div class=kpg>${[7,8,9,4,5,6,1,2,3,'ล้าง',0,'⌫'].map(k=>`<button class="${typeof k=='string'?'fn':''}" data-k="${k}">${k}</button>`).join('')}</div><button class=ok data-k="OK">${stage=='id'?'ถัดไป':'เข้าสู่ระบบ'}</button>`}
A.onclick=async e=>{const b=e.target.closest('button');if(!b)return;const k=b.dataset.k;msg='';
 if(k=='⌫')v=v.slice(0,-1);else if(k=='ล้าง')v='';
 else if(k=='OK'){if(!v)return;
  if(stage=='id'){emp=v;v='';stage='pin'}
  else{const r=await fetch('/login_json',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({emp_id:emp,password:v})});
   if(r.ok){location='/';return}msg='เลขพนักงานหรือ PIN ไม่ถูกต้อง';v='';emp='';stage='id'}}
 else if(v.length<12)v+=k;draw()};
draw();
</script></html>
"""

INDEX_HTML = r"""<!doctype html><html lang=th><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1,user-scalable=no">
<title>Machine OEE Panel</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0;overflow-x:hidden}
body{
  height:100vh;height:100dvh;display:flex;flex-direction:column;overflow:hidden;
  font-family:"Segoe UI",Tahoma,sans-serif;font-variant-numeric:tabular-nums;
  background:#0a3fb0;color:#fff;touch-action:manipulation;user-select:none;-webkit-user-select:none;
}

/* แถบแจ้งเตือนอุณหภูมิ */
.banner{
  flex-shrink:0;background:#e74c3c;text-align:center;
  padding:clamp(6px,1.2vh,12px) 10px;font-size:clamp(14px,2.4vmin,22px);
  font-weight:700;display:none;animation:bl 1s infinite;cursor:pointer;
}
@keyframes bl{50%{opacity:.55}}

/* ส่วนหัว (ปรับขนาดตัวอักษรและคอลัมน์ตามจออัตโนมัติ) */
.top{
  flex-shrink:0;display:grid;
  grid-template-columns:minmax(78px,.85fr) minmax(135px,1.55fr) minmax(105px,1fr) minmax(135px,1.2fr) minmax(130px,1.2fr);
  gap:clamp(2px,.5vw,8px);padding:clamp(4px,.9vh,10px) clamp(6px,1vw,12px);align-items:center;
}
.top>div{padding:2px clamp(3px,.6vw,8px);min-width:0;overflow-wrap:break-word}
.top b{font-size:clamp(12px,1.85vmin,20px);display:inline-block;max-width:100%}
.big{font-size:clamp(22px,4vmin,46px);font-weight:800;line-height:1.05}
.sm{font-size:clamp(10px,1.35vmin,13px);opacity:.85;line-height:1.2}
.top-clock{text-align:right}
#clock{font-size:clamp(18px,3vmin,32px);font-weight:700;line-height:1.1}
.nav-row{display:flex;flex-wrap:wrap;gap:clamp(4px,.6vw,6px);margin-top:3px}
.nav-pill{
  color:#fff;text-decoration:none;background:rgba(255,255,255,.16);
  border:1px solid rgba(255,255,255,.28);border-radius:6px;
  padding:clamp(3px,.5vh,5px) clamp(7px,.9vw,10px);
  font-size:clamp(11px,1.45vmin,14px);font-weight:700;display:inline-block;
}
.nav-pill:active{background:rgba(255,255,255,.3)}

/* พื้นที่แดชบอร์ดหลัก */
.main{
  flex:1;min-height:0;display:grid;grid-template-columns:3fr 2.25fr;
  gap:clamp(4px,.8vmin,10px);padding:0 clamp(5px,.8vw,10px);
}
.cols{
  display:grid;grid-template-columns:repeat(3,minmax(0,1fr));
  gap:clamp(4px,.65vmin,8px);min-height:0;
}
.card{
  background:#e8e8f4;color:#111;min-height:0;display:flex;flex-direction:column;
  border-radius:6px;overflow:hidden;
}
.card h3{
  flex-shrink:0;margin:0;background:#1646b8;color:#fff;text-align:center;
  padding:clamp(4px,.8vh,8px) 4px;font-size:clamp(12px,1.9vmin,19px);
}
.card .v{
  flex:1;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch;
  padding:clamp(4px,.9vmin,10px) clamp(4px,.7vw,8px);
  text-align:center;font-size:clamp(12px,1.75vmin,18px);
}
.card .v b{display:block;font-size:clamp(17px,2.9vmin,30px);line-height:1.15;margin:1px 0 clamp(3px,.6vh,6px)}
.bar{
  flex-shrink:0;background:#555;color:#fff;text-align:center;
  padding:clamp(3px,.6vh,6px);font-weight:700;font-size:clamp(13px,2vmin,20px);
}
table{width:100%;font-size:clamp(11px,1.45vmin,15px);border-collapse:collapse}
td,th{padding:clamp(2px,.4vh,4px) 4px;border-bottom:1px solid #bbb}

/* คอลัมน์ขวา: Progress + OEE + Status */
.side{display:flex;flex-direction:column;gap:clamp(4px,.8vh,8px);min-height:0}
.prog{flex-shrink:0;padding:clamp(2px,.6vh,8px) clamp(6px,1vw,12px)}
.prog .row{
  display:flex;justify-content:space-between;align-items:baseline;gap:6px;
  font-size:clamp(13px,2.15vmin,22px);font-weight:600;line-height:1.32;
}
.prog-title{color:#ffd84a;font-size:clamp(16px,2.7vmin,28px);font-weight:800}
.red{color:#c0262d}.pr{color:#ff8a8a}.pg{color:#5cff8a}
.oee{
  flex:1;min-height:0;background:#e8e8f4;color:#111;border-radius:6px;
  display:grid;grid-template-columns:1.15fr 1fr;align-items:center;
  gap:clamp(4px,.9vw,10px);padding:clamp(6px,1.1vmin,12px);
}
.oee .t{
  font-size:clamp(34px,6.8vmin,90px);font-weight:900;text-align:center;
  line-height:1;white-space:nowrap;
}
.oee-info{font-size:clamp(11px,1.65vmin,17px);line-height:1.55;min-width:0;overflow-wrap:break-word}
#shsum{font-size:clamp(10px,1.35vmin,14px);display:inline-block;margin-top:2px}
.status{
  flex-shrink:0;font-size:clamp(20px,3.8vmin,46px);font-weight:800;
  padding:clamp(6px,1.2vh,14px) 10px;text-align:center;border-radius:6px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
}

/* แถบปุ่มสั่งงานด้านล่าง (ขยายเต็มความกว้าง กดง่ายทุกขนาดจอ) */
.btns{
  flex-shrink:0;display:grid;
  grid-template-columns:repeat(auto-fit,minmax(clamp(105px,12.5vw,165px),1fr));
  gap:clamp(5px,.9vmin,10px);padding:clamp(5px,1vmin,10px);
}
button{
  font-family:inherit;font-size:clamp(13px,2vmin,21px);
  min-height:clamp(44px,7.6vh,72px);padding:clamp(6px,1vh,12px) 6px;
  border:0;border-radius:10px;background:#e8e8f4;color:#111;cursor:pointer;font-weight:700;
  transition:transform .05s,filter .08s;
}
button:active{transform:scale(.97);filter:brightness(.92)}
button.g{background:#2ecc71}button.a{background:#f5a623}button.r{background:#e74c3c;color:#fff}button.k{background:#222;color:#fff}button.cx{background:#d5d5d5}

/* หน้าต่างป๊อปอัปทัชสกรีน (หัวข้อและปุ่มล่างตรึงอยู่กับที่ ไม่ตกขอบจอ) */
dialog{
  border:0;border-radius:14px;padding:clamp(10px,2vmin,18px);
  width:min(96vw,var(--dw,960px));max-width:96vw;max-height:94vh;max-height:94dvh;
  overflow:hidden;color:#111;background:#fff;
}
dialog[open]{display:flex;flex-direction:column}
dialog::backdrop{background:#000b}
dialog h3{flex-shrink:0;margin:0 0 clamp(6px,1vh,10px);font-size:clamp(16px,2.4vmin,22px)}

.disp{
  flex-shrink:0;font-size:clamp(26px,5vmin,44px);font-weight:800;text-align:right;
  background:#eef;border-radius:8px;padding:clamp(4px,1vh,8px) 14px;
  min-height:clamp(44px,8vh,66px);margin:0 0 clamp(6px,1vh,10px);
  display:flex;align-items:center;justify-content:flex-end;overflow:hidden;
}
.kpg{display:grid;grid-template-columns:repeat(3,1fr);gap:clamp(6px,1.1vmin,8px)}
.key{
  font-size:clamp(22px,4vmin,34px);min-height:clamp(42px,8.5vh,68px);padding:0;
}
.scroll-body{
  flex:1;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch;padding:2px;
}
.tiles{
  display:grid;grid-template-columns:repeat(auto-fit,minmax(var(--min-w,145px),1fr));
  gap:clamp(6px,1vmin,8px);
}
.tile{
  display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;
  font-size:clamp(16px,2.3vmin,22px);padding:clamp(8px,1.2vh,12px) 6px;
  min-height:clamp(54px,8.5vh,78px);text-align:center;word-break:break-word;
}
.tile small{font-size:clamp(11px,1.4vmin,13px);font-weight:500;line-height:1.25}
.tile.sel{outline:4px solid #0a3fb0}
.row2{
  flex-shrink:0;display:grid;grid-template-columns:1fr 1fr;
  gap:clamp(6px,1vmin,8px);margin-top:clamp(8px,1.2vh,12px);
}
.row1{grid-template-columns:1fr}
.row2 button{min-height:clamp(44px,7.5vh,60px);font-size:clamp(16px,2.2vmin,20px)}

/* หน้าตั้งค่า Admin */
dialog input,dialog select{width:100%;padding:9px 10px;font-size:16px;margin:3px 0 6px;border:1px solid #bbb;border-radius:6px}
.adm{font-size:14px;user-select:text;display:flex;flex-direction:column;min-height:0;flex:1}
.adm .scroll-body button{min-height:44px;font-size:16px;padding:8px 14px;margin:4px 0}
.tbl-wrap{width:100%;overflow-x:auto;margin:4px 0 8px}
.grid3{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:6px 10px}

/* แท็บเล็ตแนวตั้ง / จอแคบ (เปลี่ยนเป็นเลื่อนแนวตั้งเพื่อให้อ่านง่ายไม่เบียดกัน) */
@media (max-width:900px), (orientation:portrait) and (max-width:1024px){
  body{height:auto;min-height:100vh;min-height:100dvh;overflow-y:auto}
  .top{grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}
  .top-clock{text-align:left}
  .main{flex:none;grid-template-columns:1fr;gap:8px}
  .card{min-height:190px}
  .oee{flex:none;padding:12px}
}

/* มือถือ / จอแนวตั้งขนาดเล็ก */
@media (max-width:600px){
  .top{grid-template-columns:repeat(2,minmax(0,1fr));padding:6px 8px}
  .top-clock{grid-column:1 / -1;display:flex;justify-content:space-between;align-items:center;border-top:1px solid rgba(255,255,255,.2);padding-top:6px}
  .cols{grid-template-columns:1fr}
  .card{min-height:auto}
  .oee{grid-template-columns:1fr;text-align:center}
  .btns{grid-template-columns:repeat(2,minmax(0,1fr));padding:8px}
  .tiles{grid-template-columns:repeat(auto-fit,minmax(120px,1fr))}
}
</style>
<div class=banner id=tbanner onclick="flowTemp()">ถึงเวลาบันทึกอุณหภูมิ — แตะเพื่อกรอก</div>
<div class=top>
 <div><div class=sm>LINE</div><div class=big id=line>-</div></div>
 <div><div class=sm>Inventory ID</div><b id=inv>-</b><div class=sm>Order Job Nbr.</div><b id=ord>-</b></div>
 <div><div class=sm>SHIFT PLAN</div><b id=plan>-</b><div class=sm>SHIFT QTY</div><b id=sq>-</b></div>
 <div><div class=sm>ผู้ใช้</div><b id=user></b><div class=nav-row><a class=nav-pill href="#" onclick="openAdmin();return false">ตั้งค่า</a><a class=nav-pill href="/logout">ออกจากระบบ</a></div></div>
 <div class=top-clock><div id=date class=sm></div><div id=clock></div><div id=shiftlbl class=sm></div></div>
</div>
<div class=main>
 <div class=cols>
  <div class=card><h3>Availability</h3><div class=v>Time Loss<b class=red id=loss>0</b>min.<table id=dtt></table><div id=brk style="font-size:clamp(11px,1.4vmin,13px);margin-top:6px"></div></div><div class=bar id=av>0%</div></div>
  <div class=card><h3>Quality</h3><div class=v>NG Loss<b class=red id=ngl>0</b>pcs.<table id=ngt></table></div><div class=bar id=qu>0%</div></div>
  <div class=card><h3>Performance</h3><div class=v>STD<b id=std>0</b>ACTUAL<b id=act>0</b>OT<b id=ot>0</b></div><div class=bar id=pf>0%</div></div>
 </div>
 <div class=side>
  <div class=prog><div class=row><span class=prog-title>PROGRESS</span><span id=ptime></span></div>
   <div class=row><span>Acc Target</span><span id=tg>0</span><span>pcs</span></div>
   <div class=row><span>Acc Actual (OK)</span><span id=ok class=pg>0</span><span>pcs</span></div>
   <div class=row><span>NG</span><span id=ng>0</span><span>pcs</span></div></div>
  <div class=oee><div class=t id=oee>0%</div><div class=oee-info>CT/pcs : <b id=ctp></b> sec<br>Pieces/cycle : <b id=pc></b> pcs<br>CT/cycle : <b id=ctc></b> sec<br>ผลิตรวม (OK+NG): <b id=tot></b><br><span id=shsum></span></div></div>
  <div class=status id=status>-</div>
 </div>
</div>
<div class=btns id=btns></div>
<dialog id=dlg></dialog>
<script>
const $=id=>document.getElementById(id); let S=null;
async function api(u,b){const r=await fetch(u,{method:b?'POST':'GET',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});
 if(r.status==401){location='/login';throw 0}const j=await r.json();if(!r.ok){alert(j.error||'error');throw j}return j}
const pct=x=>(x*100).toFixed(1)+'%', n0=x=>Math.round(x);
function close_(){const d=$('dlg');d.onclick=null;d.close()}
/* ---------- touch widgets: ไม่ต้องใช้แป้นพิมพ์ ปรับขนาดตามหน้าจอ ---------- */
function kp(title,o={}){return new Promise(res=>{let v='';const d=$('dlg');d.style.setProperty('--dw','clamp(300px,48vmin,440px)');
 const keys=['7','8','9','4','5','6','1','2','3',o.neg?'±':(o.dec?'.':''),'0','⌫'];
 const draw=()=>{d.innerHTML=`<h3>${title}</h3><div class=disp>${v||'&nbsp;'}</div><div class=kpg>`+keys.map(k=>k?`<button class=key data-k="${k}">${k}</button>`:'<span></span>').join('')+
  `</div><div class=row2><button class=cx data-a=x>ยกเลิก</button><button class=g data-a=ok>ตกลง</button></div>`;if(!d.open)d.showModal()};
 d.onclick=e=>{const b=e.target.closest('button');if(!b)return;const k=b.dataset.k,a=b.dataset.a;
  if(a=='ok'){if(!v||v=='-'||v.endsWith('.'))return;d.onclick=null;return res(v)}
  if(a=='x'){d.onclick=null;return res(null)}
  if(k=='⌫')v=v.slice(0,-1);else if(k=='±')v=v.startsWith('-')?v.slice(1):'-'+v;
  else if(k=='.'){if(!v.includes('.'))v+=v?'.':'0.'}else if(v.length<(o.max||9))v+=k;draw()};
 draw()})}
function pick(title,items,o={}){return new Promise(res=>{const d=$('dlg');d.style.setProperty('--dw',(o.w||1060)+'px');
 const minW=o.minW||'clamp(130px,16vw,180px)';
 d.innerHTML=`<h3>${title}</h3><div class=scroll-body><div class=tiles style="--min-w:${minW}">`+items.map((x,i)=>`<button class="tile ${x.cls||''}" data-i="${i}">${x.label}<small>${x.sub||''}</small></button>`).join('')+
  `</div></div><div class="row2 row1"><button class=cx data-a=x>${o.done||'ยกเลิก'}</button></div>`;if(!d.open)d.showModal();
 d.onclick=e=>{const b=e.target.closest('button');if(!b)return;d.onclick=null;res(b.dataset.i!==undefined?items[+b.dataset.i]:null)}})}
async function who(){for(;;){const e=await kp('กรอกเลขพนักงาน',{max:10});if(!e)return null;
 try{const r=await api('/api/emp_check',{emp_id:e});return{val:r.emp_id,name:r.name}}catch(x){}}}
/* ---------- flows ---------- */
async function flowStart(){
 const p=await pick('เลือกสินค้า',S.products.map(x=>({label:x.inventory_id,sub:`CT ${x.ct_cycle}s · ${x.pcs_cycle} pcs/cycle`,val:x.id})),{minW:'clamp(150px,22vw,240px)',w:860});if(!p)return close_();
 const o=await kp('Order Job Nbr.',{max:14});if(!o)return close_();
 const opts=(S.shift_total?[S.shift_total]:[]).concat([480,540,600,720]).filter((v,i,a)=>a.indexOf(v)==i);
 const pl=await pick('Shift Plan (นาที)',opts.map(n=>({label:n,sub:n==S.shift_total?'ตามกะ':'',val:n})).concat([{label:'อื่น ๆ',val:0}]),{minW:'clamp(110px,15vw,140px)',w:760});if(!pl)return close_();
 let pm=pl.val;if(!pm){pm=await kp('Shift Plan (นาที)',{max:4});if(!pm)return close_()}
 await api('/api/job/start',{product_id:p.val,order_job:o,shift_plan_min:pm});close_();load()}
async function flowBreak(){const c=await pick('พัก — เลือกรหัส',S.dt_codes.filter(x=>x.code[0]=='B').map(x=>({label:x.code,sub:x.name,val:x.code,cls:'a'})),{minW:'clamp(140px,20vw,190px)',w:840});
 if(!c)return close_();await api('/api/job/break',{code:c.val});close_();load()}
async function flowStop(){const c=await pick('หยุดเครื่อง (DT) — เลือกสาเหตุ',S.dt_codes.filter(x=>x.code[0]=='D').map(x=>({label:x.code,sub:x.name,val:x.code})),{minW:'clamp(140px,17vw,190px)',w:1120});
 if(!c)return close_();await api('/api/job/stop',{code:c.val});close_();load()}
async function flowNG(){const e=await who();if(!e)return close_();
 for(;;){const t=S.ng_totals||{};const c=await pick('NG — แตะรหัสที่พบ (กด "เสร็จ" เมื่อครบ)',S.ng_types.map(x=>({label:x.code,sub:x.name+(t[x.code]?` · รวม ${t[x.code]}`:''),val:x.code,name:x.name})),{minW:'clamp(130px,15vw,175px)',w:1160,done:'เสร็จ'});
  if(!c)break;const q=await kp(c.val+' '+c.name+' — จำนวน (± เพื่อแก้ไข)',{max:4,neg:1});if(!q)continue;
  try{await api('/api/ng',{emp_id:e.val,items:[{code:c.val,qty:q}]})}catch(x){}await load()}
 close_();load()}
async function flowTemp(){const e=await who();if(!e)return close_();
 const a=await kp('อุณหภูมิ บน (°C)',{dec:1,max:6});if(!a)return close_();
 const b=await kp('อุณหภูมิ ล่าง (°C)',{dec:1,max:6});if(!b)return close_();
 await api('/api/temp',{emp_id:e.val,t1:a,t2:b});close_();load()}
async function flowAdj(){const k=await pick('ปรับยอด',[{label:'RSI (+)',sub:'เพิ่มยอด',val:'I',cls:'g'},{label:'RSD (−)',sub:'ลดยอด',val:'L',cls:'r'}],{minW:'clamp(160px,32vw,260px)',w:640});if(!k)return close_();
 const c=await pick(k.label,S.dt_codes.filter(x=>x.code[0]==k.val).map(x=>({label:x.code,sub:x.name,val:x.code})),{minW:'clamp(150px,22vw,230px)',w:820});if(!c)return close_();
 const q=await kp(c.val+' จำนวน',{max:4});if(!q)return close_();const e=await who();if(!e)return close_();
 await api('/api/adjust',{code:c.val,qty:q,emp_id:e.val});close_();load()}
async function flowEnd(){const c=await pick('ปิดงานนี้และสรุปผล?',[{label:'ปิดงาน',val:1,cls:'r'}],{minW:'220px',w:420});if(!c)return close_();
 const r=await api('/api/job/end',{});close_();load();location='/export/'+r.job_id+'.csv'}
async function act(u){await api(u,{});load()}
function renderButtons(){const j=S.job,st=j&&j.status,b=[];
 if(!j)b.push(['เปิดงาน (Start)','g','flowStart()']);
 else{if(st=='running')b.push(['พัก (Break)','a','flowBreak()'],['หยุดเครื่อง (DT)','r','flowStop()']);else b.push(['กลับมาทำงาน','g',"act('/api/job/resume')"]);
  b.push(['บันทึก NG','','flowNG()'],['อุณหภูมิ','','flowTemp()'],['ปรับยอด RSI/RSD','','flowAdj()'],['ปิดงาน (End)','k','flowEnd()']);
  if(S.sim)b.push(['จำลองเซ็นเซอร์','',"api('/api/sim/pulse',{}).then(()=>setTimeout(load,120))"])}
 $('btns').innerHTML=b.map(x=>`<button class="${x[1]}" onclick="${x[2]}">${x[0]}</button>`).join('')}
/* ---------- admin (ใช้คีย์บอร์ดได้ — สำหรับหัวหน้า/ผู้ดูแล) ---------- */
async function openAdmin(){const d=$('dlg');d.style.setProperty('--dw','900px');
 let h=`<div class=adm><h3>ตั้งค่า</h3><div class=scroll-body><b>เปลี่ยน PIN ของฉัน</b><input id=p_old type=password placeholder="PIN เดิม"><input id=p_new type=password placeholder="PIN ใหม่ (≥4)">
 <button onclick="api('/api/password',{old:p_old.value,new:p_new.value}).then(()=>alert('เปลี่ยนแล้ว'))">เปลี่ยน</button><hr>`;
 if(S.user.role=='admin'){const us=await api('/api/users');
  h+=`<b>ผู้ใช้</b><div class=tbl-wrap><table>${us.map(u=>`<tr><td>${u.emp_id}</td><td>${u.name}</td><td>${u.role}</td><td><a href="#" onclick="api('/api/users/delete',{emp_id:'${u.emp_id}'}).then(openAdmin);return false">ลบ</a></td></tr>`).join('')}</table></div>
  <input id=u_e placeholder="รหัสพนักงาน"><input id=u_n placeholder="ชื่อ"><input id=u_p type=password placeholder="PIN ตัวเลข (≥4)"><select id=u_r><option>operator</option><option>admin</option></select>
  <button onclick="api('/api/users',{emp_id:u_e.value,name:u_n.value,password:u_p.value,role:u_r.value}).then(openAdmin)">เพิ่ม/แก้ไขผู้ใช้</button><hr>
  <b>สินค้า (ให้พนักงานแตะเลือกตอนเปิดงาน)</b><div class=tbl-wrap><table>${S.products.map(p=>`<tr><td>${p.inventory_id}</td><td>CT ${p.ct_cycle}</td><td>${p.pcs_cycle} pcs/cycle</td><td>${p.pcs_pulse}/พัลส์</td><td><a href="#" onclick="api('/api/products/delete',{id:${p.id}}).then(()=>load().then(openAdmin));return false">ลบ</a></td></tr>`).join('')}</table></div>
  <input id=g_i placeholder="Inventory ID"><input id=g_c type=number step=any placeholder="CT/cycle (วินาที)"><input id=g_p type=number placeholder="Pieces/cycle"><input id=g_u type=number value=1 placeholder="ชิ้นต่อ 1 พัลส์เซ็นเซอร์">
  <button onclick="api('/api/products',{inventory_id:g_i.value,ct_cycle:g_c.value,pcs_cycle:g_p.value,pcs_pulse:g_u.value}).then(()=>load().then(openAdmin))">เพิ่มสินค้า</button><hr>
  <b>ชื่อ NG</b><div class=grid3>${S.ng_types.map(x=>`<div>${x.code}<input class=ngn data-c="${x.code}" value="${x.name}"></div>`).join('')}</div>
  <button onclick="api('/api/ng_types',{items:[...document.querySelectorAll('.ngn')].map(i=>({code:i.dataset.c,name:i.value}))}).then(()=>{alert('บันทึกแล้ว');load()})">บันทึกชื่อ NG</button><hr>
  <b>ระบบ</b><label>Line</label><input id=s_l value="${S.line||''}"><label>เวลากะ เช่น 08:00-12:00,13:00-17:00 (เว้นว่าง = ไม่จำกัด)</label><input id=s_s value="${S.shifts_text||''}"><label>บันทึกอุณหภูมิทุก (นาที)</label><input id=s_t value="${S.settings.temp_interval_min}">
  <label>Debounce เซ็นเซอร์ (ms)</label><input id=s_d value="${S.settings.debounce_ms}">
  <label>นับที่ขอบสัญญาณ</label><select id=s_e><option value=rise ${S.settings.count_edge=='rise'?'selected':''}>ขาขึ้น</option><option value=fall ${S.settings.count_edge=='fall'?'selected':''}>ขาลง</option></select>
  <button onclick="api('/api/settings',{line:s_l.value,shifts:s_s.value,temp_interval_min:s_t.value,debounce_ms:s_d.value,count_edge:s_e.value}).then(()=>{alert('บันทึกแล้ว');load()})">บันทึกระบบ</button>`}
 h+=`</div><div class="row2 row1"><button class=cx onclick="close_()">ปิด</button></div></div>`;d.innerHTML=h;if(!d.open)d.showModal()}
/* ---------- render ---------- */
function render(){$('user').textContent=S.user.emp_id+' '+S.user.name;renderButtons();$('shiftlbl').textContent=S.shift_label||'';
 const j=S.job,m=S.m,st=$('status'),tb=$('tbanner');
 if(!j){['line','inv','ord','plan','sq'].forEach(i=>$(i).textContent='-');$('line').textContent=S.line||'-';st.textContent='ไม่มีงาน (กด เปิดงาน)';st.style.background='#555';st.style.color='#fff';tb.style.display='none';
  ['loss','ngl','std','act','ot','tg','ok','ng','tot'].forEach(i=>$(i).textContent=0);$('ok').className='';['av','qu','pf','oee'].forEach(i=>$(i).textContent='0%');$('dtt').innerHTML=$('ngt').innerHTML=$('brk').textContent='';return}
 $('line').textContent=j.line;$('inv').textContent=j.inventory_id;$('ord').textContent=j.order_job;$('plan').textContent=j.shift_plan_min+' min.';$('sq').textContent=j.shift_qty.toLocaleString();
 $('loss').textContent=m.loss_min.toFixed(2);$('ngl').textContent=m.ng;$('std').textContent=n0(m.std)+' pcs.';$('act').textContent=m.total+' pcs.';$('ot').textContent=m.ot+' pcs.';
 $('av').textContent=pct(m.avail);$('qu').textContent=pct(m.qual);$('pf').textContent=pct(m.perf);$('oee').textContent=pct(m.oee);
 const tgVal=n0(m.acc_target);
 $('tg').textContent=tgVal;$('ok').textContent=m.ok;$('ok').className=m.ok>=tgVal?'pg':'pr';$('ng').textContent=m.ng;$('tot').textContent=m.total;
 $('ctp').textContent=m.ct_pcs.toFixed(3);$('pc').textContent=j.pcs_cycle;$('ctc').textContent=j.ct_cycle;
 $('dtt').innerHTML='<tr><th>CODE</th><th>TIME(min)</th></tr>'+m.dt_breakdown.map(x=>`<tr><td>${x.code}</td><td>${x.min.toFixed(2)}</td></tr>`).join('');
 $('brk').textContent=m.brk_breakdown.length?'พัก: '+m.brk_breakdown.map(x=>`${x.code} ${x.min.toFixed(1)} นาที`).join(', '):'';
 $('ngt').innerHTML='<tr><th>CODE</th><th>NG(pcs)</th></tr>'+m.ng_breakdown.map(x=>`<tr><td>${x.code}</td><td>${x.qty}</td></tr>`).join('');
 $('shsum').textContent=(S.shift_rows||[]).map(r=>(r.shift?'กะ '+r.shift:'นอกกะ')+': '+r.produced+' (NG '+r.ng+')').join(' · ');
 const map={running:['Process..','#0a3fb0','#5cff8a'],break:['พัก: '+S.open_dt,'#b8860b','#fff'],stopped:['หยุด: '+S.open_dt,'#a01010','#fff']}[j.status];
 st.textContent=map[0];st.style.background=map[1];st.style.color=map[2];tb.style.display=S.temp_due_in<=0?'block':'none'}
function tick(){const d=new Date();$('clock').textContent=d.toLocaleTimeString('en-GB');$('date').textContent=d.toLocaleDateString('th-TH',{weekday:'long',year:'numeric',month:'long',day:'numeric'});$('ptime').textContent=$('clock').textContent}
async function load(){try{S=await api('/api/state');if(!$('dlg').open)render()}catch(e){}}
setInterval(tick,1000);tick();setInterval(load,1000);load();
</script></html>
"""

# ---------------------------------------------------------------- main
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", action="store_true", help="โหมดจำลอง ไม่ใช้ฮาร์ดแวร์")
    ap.add_argument("--device", default=os.environ.get("DIO_DEVICE", "DIO000"), help="ชื่ออุปกรณ์ CONTEC (ตั้งใน CONTEC Configuration)")
    ap.add_argument("--reset-admin", nargs="?", const="1234", metavar="PIN", help="ตั้งผู้ดูแล 9999 ใหม่ด้วย PIN นี้ (ค่าเริ่มต้น 1234) แล้วออก")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "5000")))
    a = ap.parse_args()
    init_db()
    if a.reset_admin:
        run("INSERT INTO users(emp_id,name,pw_hash,role) VALUES(?,?,?,?) ON CONFLICT(emp_id) DO UPDATE SET pw_hash=EXCLUDED.pw_hash, role=EXCLUDED.role",
            ("9999", "Administrator", generate_password_hash(a.reset_admin), "admin"))
        print(f"ตั้งผู้ดูแลแล้ว: รหัส 9999 / PIN {a.reset_admin}"); raise SystemExit
    app.secret_key = os.environ.get("SECRET_KEY") or setting("secret")
    a.sim = a.sim or os.environ.get("SIM", "0") == "1"
    DIO = SimDIO() if a.sim else ContecDIO(a.device)
    threading.Thread(target=poller, daemon=True).start()
    print(f"เปิดที่ http://localhost:{a.port}  ({'SIM' if a.sim else 'CONTEC ' + a.device})")
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=a.port, threaded=True)