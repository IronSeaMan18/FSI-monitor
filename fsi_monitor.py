#!/usr/bin/env python3
"""
FSI Vessel Arrival Monitor v3.17.2
==================================
Local:  python fsi_monitor.py          -> http://localhost:8090
Cloud:  set PORT env var (Render auto-sets it)

Data Sources (see VERSION.md for the history of each):
  Bilbao PA     - ~60 vessels, 3 weeks ahead (Googlebot UA bypass, flags inline)
  Aviles PA     - CSV with IMO + flag, merged with ShipNext
  Vilagarcia PA - feed with flag, no IMO
  Marin PA      - ~10 vessels, 10 days (no IMO, no flag)
  ShipNext      - 9 ports, all planned vessels (no flag field)
  flags.json    - committed IMO->flag seed; VesselFinder is IP-blocked from Render
  managers.json - committed IMO->ISM manager directory (hand-entered, see v3.12.0)

Full version history with root causes: VERSION.md. Bug tracker: BUGS.md.
"""
import http.server, json, os, re, unicodedata, socketserver, sys, threading, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, parse_qs, unquote, urlencode
import html as htmllib

VERSION = "3.17.2"
PORT = int(os.environ.get("PORT", 8090))
HOST = "0.0.0.0"

VF_BASE   = "https://www.vesselfinder.com"
SN_BASE   = "https://shipnext.com/api/v1/ports"
BILBAO_URL = "https://www.bilbaoport.eus/en/vessel-activity/scheduled-calls/"
MARIN_URL  = "https://www.apmarin.com/es/paginas/buques_esperados"

# ShipNext port IDs (resolved from /api/v1/ports/public/{sefName})
SN_PORTS = {
    "ESGIJ": "58238f70821bd20e38598a87",  # Gijon
    "ESAVS": "58206e746c69920ef8543580",  # Aviles
    "ESTAN": "5828c5146742c90cc0eb71c7",  # Santander
    # ESBIO (Bilbao) uses direct PA scrape - 3 weeks planning, better than ShipNext
    "ESPAS": "582826581c912f0ebcb63c9e",  # Pasajes
    "FRBAY": "58209fb4f4f7e611988749eb",  # Bayonne
    "ESSCI": "5829003f6742c90cc0eb7296",  # San Ciprian
    "ESFER": "582365a0821bd20e385989d8",  # Ferrol
    "ESCOR": "582303d7821bd20e38598841",  # A Coruna
    "ESVGO": "582a46575baa9509b886eeed",  # Vigo
    # ESMRN (Marin) and ESVIL (Vilagarcia) not in ShipNext -> VF
}

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR   = os.environ.get("DATA_DIR", SCRIPT_DIR)
DB_FILE    = os.path.join(DATA_DIR, "fsi_vessels_db.json")
SEED_FILE  = os.path.join(SCRIPT_DIR, "flags.json")   # committed to git - survives restarts
_AIS_SEED  = {}   # B-115: flags.json as resolved from AIS/VesselFinder - never overwritten by port data

UA     = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
UA_BOT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
XMAP   = {"XB": "PT", "XA": "DK", "XI": "NO"}
TRACKED_FLAGS = ("MT", "LR", "MH", "HK")

BILBAO_FLAGS = {
    "mt":"MT","lr":"LR","mh":"MH","pa":"PA","cy":"CY","pt":"PT","no":"NO",
    "nl":"NL","ag":"AG","bb":"BB","ie":"IE","fr":"FR","de":"DE","fi":"FI",
    "hk":"HK","cn":"CN","gb":"GB","es":"ES","it":"IT","dk":"DK","sg":"SG",
    "bs":"BS","gi":"GI","bm":"BM","tr":"TR","gr":"GR","se":"SE",
}

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

# --- FIX #9/#20: ETA normalisation (Spanish + English months) --------------
MONTHS = {
    "jan":1,"ene":1,"feb":2,"mar":3,"apr":4,"abr":4,"may":5,"jun":6,
    "jul":7,"aug":8,"ago":8,"sep":9,"set":9,"oct":10,"nov":11,"dec":12,"dic":12,
}

def parse_eta(raw):
    """Normalise any source ETA into (iso_string, display_string).
    Handles: ISO8601, '5 Ago', '29 Jul', '25/07 20:00', 'Jun 09, 14:00'."""
    if not raw:
        return "", ""
    s = str(raw).strip()
    now = datetime.now()
    dt = None
    try:
        # ISO 8601 (ShipNext)
        if re.match(r"^\d{4}-\d{2}-\d{2}", s):
            dt = datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
        # DD/MM[/YY[YY]] [HH:MM]   (Marin, Aviles CSV, Vilagarcia feed)
        elif re.match(r"^\d{1,2}/\d{1,2}", s):
            m = re.match(r"^(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?:[ T]+(\d{1,2}):(\d{2}))?", s)
            d, mo = int(m.group(1)), int(m.group(2))
            hh = int(m.group(4) or 0); mi = int(m.group(5) or 0)
            if m.group(3):                        # explicit year present - trust it
                yr = int(m.group(3))
                if yr < 100: yr += 2000
            else:
                yr = now.year
                if mo < now.month - 6: yr += 1    # year rollover
            dt = datetime(yr, mo, d, hh, mi)
        else:
            # '5 Ago' / '29 Jul' (Bilbao)  |  'Jun 09, 14:00' (VF/ShipNext display)
            m = re.match(r"^(\d{1,2})\s+([A-Za-zÁ-úá-ú]{3,})", s)
            if m:
                d, mon = int(m.group(1)), m.group(2)[:3].lower()
            else:
                m = re.match(r"^([A-Za-z]{3,})\.?\s+(\d{1,2})", s)
                if not m: return "", s
                mon, d = m.group(1)[:3].lower(), int(m.group(2))
            mo = MONTHS.get(mon)
            if not mo: return "", s
            tm = re.search(r"(\d{1,2}):(\d{2})", s)
            hh = int(tm.group(1)) if tm else 0
            mi = int(tm.group(2)) if tm else 0
            yr = now.year
            if mo < now.month - 6: yr += 1
            dt = datetime(yr, mo, d, hh, mi)
    except Exception:
        return "", s
    if not dt:
        return "", s
    return dt.isoformat(timespec="minutes"), dt.strftime("%d %b, %H:%M")

# --- FIX #11/#20: name cleaning & key normalisation -----------------------
_NAME_OK = re.compile(r"^[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9 .,'&()/+-]{1,48}$")
_JUNK = {"buque","vessel","ship","name","nombre","total","totales","n/a","-","--",
         "eta","etd","fecha","date","escala","barco"}

def clean_name(raw):
    """Strip provisional '*' markers, padding, HTML residue. '' => reject row."""
    if not raw: return ""
    n = re.sub(r"<[^>]+>", " ", str(raw))
    n = n.replace("\xa0", " ")
    n = re.sub(r"[\*\u2020\u2021]+\s*$", "", n)     # trailing * / dagger = provisional
    n = re.sub(r"\s+", " ", n).strip(" -–—.")
    if not n or len(n) < 2: return ""
    if n.lower() in _JUNK: return ""
    if n.isdigit(): return ""
    if not _NAME_OK.match(n): return ""
    return n

def norm_key(name):
    """Collapse to a stable dedupe key: 'Containerships Nord *' == 'containerships  nord'."""
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")

# --- FIX #1/#2/#6: DB layer - in-memory, locked, atomic, seeded -----------
_DB = None
_DB_LOCK = threading.RLock()
_DB_DIRTY = False
_flag_neg = {}          # FIX #8: negative cache {imo: ts}
NEG_TTL = 86400         # 24 h

def _blank_db():
    return {"vessels": {}, "flags": {},
            "meta": {"created": datetime.now().isoformat(timespec="seconds"),
                     "runs": 0, "lastRun": None, "version": VERSION}}

def load_db():
    """Return the in-memory DB. Reads disk ONCE at first call."""
    global _DB
    with _DB_LOCK:
        if _DB is not None:
            return _DB
        db = _blank_db()
        if os.path.exists(DB_FILE):
            try:
                with open(DB_FILE, "r", encoding="utf-8") as f:
                    disk = json.load(f)
                if isinstance(disk, dict):
                    db["vessels"] = disk.get("vessels", {}) or {}
                    db["flags"]   = disk.get("flags", {}) or {}
                    db["psc"]     = disk.get("psc", {}) or {}
                    m = disk.get("meta", {}) or {}
                    db["meta"].update({k: v for k, v in m.items() if v is not None})
            except Exception as e:
                log(f"DB read failed ({e}) - starting fresh, old file kept")
        # FIX #6: merge committed seed (seed never overwrites live DB values)
        if os.path.exists(SEED_FILE):
            try:
                with open(SEED_FILE, "r", encoding="utf-8") as f:
                    seed = json.load(f)
                n = 0
                _AIS_SEED.clear()
                _AIS_SEED.update({k: v for k, v in (seed or {}).items() if re.match(r"^[A-Z]{2}$", str(v))})
                for imo, fc in (seed or {}).items():
                    if imo not in db["flags"] and re.match(r"^[A-Z]{2}$", str(fc)):
                        db["flags"][imo] = fc; n += 1
                log(f"flags.json seed loaded: +{n} (total {len(db['flags'])})")
            except Exception as e:
                log(f"seed load failed: {e}")
        db["meta"].setdefault("runs", 0)
        db["meta"].setdefault("created", datetime.now().isoformat(timespec="seconds"))
        db["meta"]["version"] = VERSION
        _DB = db
        return _DB

def save_db(db=None):
    """FIX #2: atomic write under lock. Safe under 25-thread concurrency."""
    global _DB_DIRTY
    with _DB_LOCK:
        d = db if db is not None else _DB
        if d is None: return
        tmp = DB_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=1, ensure_ascii=False)
            os.replace(tmp, DB_FILE)      # atomic on POSIX
            _DB_DIRTY = False
        except Exception as e:
            log(f"DB save error: {e}")
            try: os.remove(tmp)
            except Exception: pass

def bump_run():
    """FIX #3/#4: every fetch endpoint records a run."""
    with _DB_LOCK:
        db = load_db()
        db.setdefault("meta", {})
        db["meta"]["runs"] = db["meta"].get("runs", 0) + 1
        db["meta"]["lastRun"] = datetime.now().isoformat(timespec="seconds")

# --- FIX #10/#11: merge that actually updates -----------------------------
def merge_into_db(db, vessels, port_id, port_name, source_tag):
    now = datetime.now().isoformat(timespec="seconds")
    added = updated = 0
    with _DB_LOCK:
        db.setdefault("vessels", {})
        for v in vessels:
            imo  = (v.get("imo") or "").strip()
            name = v.get("name", "")
            if not imo and not name:
                continue
            key = f"{imo}_{port_id}" if imo else f"N_{norm_key(name)}_{port_id}"
            rec = db["vessels"].get(key)
            if rec:
                rec["lastSeen"] = now
                rec["name"] = name or rec.get("name", "")
                # FIX #10: volatile fields ALWAYS refresh (ETA is the point of the tool)
                rec["flagPA"] = v.get("flagPA", ""); rec["flagNote"] = v.get("flagNote", "")
                if v.get("imo") and not rec.get("imo"): rec["imo"] = v["imo"]
                for fld in ("eta", "etaISO", "etdISO", "flagCode", "flagName", "origin", "dest", "agent", "line"):
                    nv = v.get(fld)
                    if nv not in (None, "", 0):
                        rec[fld] = nv
                rec["lastETA"] = v.get("eta") or rec.get("lastETA", "")
                # static fields: fill only if missing
                for fld in ("gt", "dwt", "built", "loa", "beam", "type"):
                    if v.get(fld) and not rec.get(fld):
                        rec[fld] = v[fld]
                rec["source"] = source_tag
                updated += 1
            else:
                db["vessels"][key] = {
                    "imo": imo, "name": name, "type": v.get("type", ""),
                    "flagCode": v.get("flagCode", ""), "flagName": v.get("flagName", ""),
                    "portId": port_id, "portName": port_name,
                    "firstSeen": now, "lastSeen": now,
                    "eta": v.get("eta", ""), "lastETA": v.get("eta", ""),
                    "etaISO": v.get("etaISO", ""), "etdISO": v.get("etdISO", ""),
                    "flagPA": v.get("flagPA", ""), "flagNote": v.get("flagNote", ""),
                    "gt": v.get("gt", 0), "dwt": v.get("dwt", 0),
                    "built": v.get("built", ""), "loa": v.get("loa", ""), "beam": v.get("beam", ""),
                    "origin": v.get("origin", ""), "dest": v.get("dest", ""),
                    "agent": v.get("agent", ""), "line": v.get("line", ""),
                    "source": source_tag,
                }
                added += 1
    return added, updated

# --- FIX #1/#3/#5/#8: flag resolution ------------------------------------
def get_flag(imo):
    """FIX #1: pure in-memory lookup. ZERO disk I/O. Never blocks."""
    if not imo: return ""
    with _DB_LOCK:
        return load_db()["flags"].get(imo, "")

def save_flag(imo, fc, flush=True):
    """FIX #12: validate before persisting. FIX #2: locked."""
    if not imo: return False
    fc = XMAP.get(str(fc).upper(), str(fc).upper())
    if not re.match(r"^[A-Z]{2}$", fc):
        return False
    with _DB_LOCK:
        db = load_db()
        db.setdefault("flags", {})
        if db["flags"].get(imo) == fc:
            return True
        db["flags"][imo] = fc
    if flush:
        save_db()
    return True

# --- v3.12.0: ISM manager directory + outreach (recusal) log -------------
# Manager identity CANNOT be resolved automatically: Equasis needs a login and
# every other source paywalls the ISM-manager field (free trackers publish the
# BENEFICIAL OWNER and mislabel it "manager" - see VERSION.md v3.12.0). So each
# entry is hand-entered once and kept forever; managers recur across ships far
# more than ships recur, so coverage compounds.
MGR_FILE      = os.path.join(SCRIPT_DIR, "managers.json")   # committed, like flags.json
OUTREACH_FILE = os.path.join(DATA_DIR, "outreach.json")     # runtime, gitignored

MY_FLAGS = ("MT", "LR", "MH", "HK")   # flags under which FSI authority is held

_MGR = None
_MGR_LOCK = threading.RLock()
_OUT = None
_OUT_LOCK = threading.RLock()

def _clean_co(v, n=90):
    """Company/person free text: strip markup, collapse space, cap length."""
    if not v: return ""
    t = re.sub(r"<[^>]+>", " ", str(v))
    t = re.sub(r"\s+", " ", t).strip()
    return t[:n]

_EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[A-Za-z]{2,}$")

def load_managers():
    """IMO -> {ism, ismEmail, contact, owner, source, verified, updated}."""
    global _MGR
    with _MGR_LOCK:
        if _MGR is not None:
            return _MGR
        m = {}
        if os.path.exists(MGR_FILE):
            try:
                with open(MGR_FILE, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    m = {k: v for k, v in d.items() if isinstance(v, dict)}
                log(f"managers.json loaded: {len(m)} vessels")
            except Exception as e:
                log(f"managers.json load failed: {e}")
        else:
            log("managers.json absent - starting empty")
        _MGR = m
        return _MGR

def save_managers():
    """Atomic write, same tmp+os.replace pattern as the DB (B-002)."""
    with _MGR_LOCK:
        if _MGR is None: return
        tmp = MGR_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_MGR, f, indent=1, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, MGR_FILE)
        except Exception as e:
            log(f"managers.json save error: {e}")
            try: os.remove(tmp)
            except Exception: pass

def get_manager(imo):
    if not imo: return {}
    with _MGR_LOCK:
        return load_managers().get(imo, {})

def save_manager(imo, ism="", ism_email="", contact="", owner="", source="", verified=False):
    """Validated write. ISM manager is mandatory; everything else optional.

    `verified` records provenance: True = read off Equasis / the company's own
    site, False = inferred from an aggregator and still to be confirmed. The
    UI shows unverified entries differently so a guess is never mistaken for
    a fact.
    """
    if not re.match(r"^\d{7}$", imo or ""):
        return False
    ism = _clean_co(ism)
    if len(ism) < 2:
        return False
    em = _clean_co(ism_email, 120)
    if em and not _EMAIL_RE.match(em):
        return False
    with _MGR_LOCK:
        load_managers()
        rec = dict(_MGR.get(imo, {}))          # v3.13.0: keep phone/notes etc. researched offline
        rec.update({"ism": ism, "ismEmail": em,
                    "contact": _clean_co(contact), "owner": _clean_co(owner),
                    "source": _clean_co(source, 60), "verified": bool(verified),
                    "updated": datetime.now().isoformat(timespec="seconds")})
        _MGR[imo] = rec
    save_managers()
    return True

def load_outreach():
    """Recusal log: every manager approach, so a later inspection assignment
    for that manager can be recognised and declared."""
    global _OUT
    with _OUT_LOCK:
        if _OUT is not None:
            return _OUT
        o = []
        if os.path.exists(OUTREACH_FILE):
            try:
                with open(OUTREACH_FILE, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, list): o = d
            except Exception as e:
                log(f"outreach.json load failed: {e}")
        _OUT = o
        return _OUT

def log_outreach(imo, vessel, flag, port, manager, email):
    """Append one approach. conflict=True when the vessel flies a flag under
    which FSI authority is held - those are the ones needing a declaration."""
    with _OUT_LOCK:
        load_outreach()
        _OUT.append({"ts": datetime.now().isoformat(timespec="seconds"),
                     "imo": _clean_co(imo, 7), "vessel": _clean_co(vessel),
                     "flag": _clean_co(flag, 2).upper(), "port": _clean_co(port),
                     "manager": _clean_co(manager), "email": _clean_co(email, 120),
                     "conflict": _clean_co(flag, 2).upper() in MY_FLAGS})
        tmp = OUTREACH_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_OUT, f, indent=1, ensure_ascii=False)
            os.replace(tmp, OUTREACH_FILE)
        except Exception as e:
            log(f"outreach.json save error: {e}")
            try: os.remove(tmp)
            except Exception: pass
            return False
    return True

def fetch_flag_vf(imo):
    """Fetch flag from VesselFinder. Returns '' on any failure (incl. IP block)."""
    if not imo: return ""
    ts = _flag_neg.get(imo)
    if ts and (time.time() - ts) < NEG_TTL:
        return ""                                    # FIX #8: don't retry known failures
    try:
        req = urllib.request.Request(
            f"{VF_BASE}/vessels/details/{imo}",
            headers={"User-Agent": UA_BOT, "Accept": "text/html"})
        html = urllib.request.urlopen(req, timeout=6).read().decode("utf-8", errors="replace")
        if "Radware" in html or "Verifying your browser" in html:
            _flag_neg[imo] = time.time(); return ""
        m = re.search(r"flags/4x3/(\w+)\.svg", html)
        fc = XMAP.get(m.group(1).upper(), m.group(1).upper()) if m else ""
        if fc:
            return fc
        _flag_neg[imo] = time.time()
        return ""
    except Exception as e:                            # FIX #7: no bare except
        _flag_neg[imo] = time.time()
        log(f"flag {imo}: {type(e).__name__}")
        return ""

# FIX #5: background resolver - requests never block on VesselFinder
_resolve_q = []
_resolve_seen = {}     # imo -> last time it was queued (BUG FIX: was a set that
                        # never expired, so any IMO that failed once via VF was
                        # permanently excluded from retry, defeating NEG_TTL below)
_resolve_lock = threading.Lock()
_resolver_started = False

def queue_flags(imos):
    now = time.time()
    with _resolve_lock:
        for i in imos:
            if not i or get_flag(i):
                continue
            last = _resolve_seen.get(i)
            if last is None or (now - last) > NEG_TTL:
                _resolve_seen[i] = now
                _resolve_q.append(i)

def _resolver_loop():
    while True:
        try:
            with _resolve_lock:
                batch = _resolve_q[:12]; del _resolve_q[:12]
            if not batch:
                time.sleep(3); continue
            found = 0
            for imo in batch:
                fc = fetch_flag_vf(imo)
                if fc and save_flag(imo, fc, flush=False):
                    found += 1
                time.sleep(0.4)                        # be gentle with VF
            if found:
                save_db()                              # FIX #1: one write per batch
                log(f"resolver: +{found} flags (queue {len(_resolve_q)})")
        except Exception as e:
            log(f"resolver error: {type(e).__name__}: {e}")
            time.sleep(5)

def start_resolver():
    global _resolver_started
    if _resolver_started: return
    _resolver_started = True
    threading.Thread(target=_resolver_loop, daemon=True, name="flag-resolver").start()
    log("background flag resolver started")

# --- ShipNext -------------------------------------------------------------
def fetch_shipnext(port_id):
    """FIX #5: returns immediately with CACHED flags. Unknowns go to background queue."""
    sn_id = SN_PORTS.get(port_id)
    if not sn_id: return []
    req = urllib.request.Request(f"{SN_BASE}/{sn_id}/planned-vessels",
                                 headers={"User-Agent": UA})
    data = json.loads(urllib.request.urlopen(req, timeout=15).read())
    out = []
    for v in data.get("data", []):
        name = clean_name(v.get("name", ""))
        if not name: continue
        imo = (v.get("imo") or "").strip()
        det = v.get("details", {}) or {}
        rt  = v.get("route", {}) or {}
        iso, disp = parse_eta((rt.get("to") or {}).get("date", ""))
        out.append({
            "name": name, "imo": imo, "type": det.get("type", ""),
            "eta": disp, "etaISO": iso,
            "flagCode": get_flag(imo), "flagName": "",
            "gt": 0, "dwt": int(det.get("dwt") or 0),
            "built": str(det.get("blt") or ""), "loa": "", "beam": "",
            "origin": (rt.get("from") or {}).get("name", ""),
            "dest": "", "agent": "", "line": "",
        })
    queue_flags([v["imo"] for v in out if v["imo"] and not v["flagCode"]])
    return out

# --- VesselFinder expected ------------------------------------------------
def fetch_vf_expected(vf_code):
    req = urllib.request.Request(
        f"{VF_BASE}/ports/{vf_code}",
        headers={"User-Agent": UA_BOT, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"})
    html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="replace")
    vessels = []
    tables = re.findall(r"<table[^>]*>(.+?)</table>", html, re.DOTALL)
    if not tables: return vessels
    tbody = re.search(r"<tbody>(.*)</tbody>", tables[0], re.DOTALL)
    if not tbody: return vessels
    for row in tbody.group(1).split("<tr>"):
        if "vessels/details" not in row: continue
        name = clean_name((re.search(r'named-title["\s>]+([^<]+)', row) or [None, ""])[1]
                          if re.search(r'named-title["\s>]+([^<]+)', row) else "")
        if not name: continue
        imo_m  = re.search(r"vessels/details/(\d+)", row)
        flag_m = re.search(r'flags/4x3/(\w+)\.svg.*?title="([^"]+)"', row)
        type_m = re.search(r'named-subtitle["\s>]+([^<]+)', row)
        time_m = re.search(r"<td>([^<]+)</td>", row)
        gt_m   = re.search(r"col-gt[^>]*>(\d[\d,]*)<", row)
        dwt_m  = re.search(r"col-dwt[^>]*>(\d[\d,]*)<", row)
        size_m = re.search(r"(\d{2,4})\s*x\s*(\d{2,4})", row)
        fc = XMAP.get(flag_m.group(1).upper(), flag_m.group(1).upper()) if flag_m else ""
        imo = imo_m.group(1) if imo_m else ""
        iso, disp = parse_eta(time_m.group(1).strip() if time_m else "")
        gt_v  = gt_m.group(1).replace(",", "") if gt_m else ""
        dwt_v = dwt_m.group(1).replace(",", "") if dwt_m else ""
        if fc and imo:
            save_flag(imo, fc, flush=False)          # VF port page is a free flag source
        vessels.append({
            "name": name, "imo": imo,
            "type": type_m.group(1).strip() if type_m else "",
            "eta": disp, "etaISO": iso,
            "flagCode": fc, "flagName": flag_m.group(2) if flag_m else "",
            "gt": int(gt_v) if gt_v.isdigit() else 0,
            "dwt": int(dwt_v) if dwt_v.isdigit() else 0,
            "loa": size_m.group(1) if size_m else "", "beam": size_m.group(2) if size_m else "",
            "origin": "", "dest": "", "agent": "", "line": "", "built": "",
        })
    if vessels: save_db()
    return vessels

# --- Bilbao Port Authority ------------------------------------------------
def fetch_bilbao():
    html = None
    for ua in (UA_BOT, UA, "Mozilla/5.0 (compatible; bingbot/2.0)", "curl/7.81.0"):
        try:
            req = urllib.request.Request(BILBAO_URL, headers={
                "User-Agent": ua, "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "identity"})
            text = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", errors="replace")
            if "flags/" in text and re.search(r"<td[^>]*>", text):
                html = text
                log(f"Bilbao OK: {len(html)}b (UA={ua[:22]})")
                break
            log(f"Bilbao: {len(text)}b no table (UA={ua[:22]})")
        except Exception as e:
            log(f"Bilbao {type(e).__name__} (UA={ua[:22]})")
    if not html:
        log("Bilbao: all strategies failed")
        return []
    # B-114: the page now holds several tables (in port, recent arrivals,
    # recent departures, at berth, expected). Only the "Expected arrival"
    # table is parsed, and columns are mapped by header text, not position.
    cl = lambda c: re.sub(r"<[^>]+>", "", c).replace("\xa0", " ").strip()
    vessels = []
    for tbl in re.findall(r"<table[^>]*>([\s\S]*?)</table>", html):
        heads = [cl(h).lower() for h in re.findall(r"<th[^>]*>([\s\S]*?)</th>", tbl)]
        col = lambda *keys: next((i for i, h in enumerate(heads) if any(k in h for k in keys)), -1)
        i_eta = col("expected", "eta", "llegada prevista")
        if i_eta < 0: continue
        i_name, i_loa, i_gt = col("vessel", "buque"), col("length", "eslora"), next((i for i, h in enumerate(heads) if h in ("gt", "gross tonnage", "arqueo")), -1)
        i_org, i_dst = col("origin", "origen"), col("destination", "destino")
        for row in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tbl):
            flag_m = re.search(r"flags/(\w{2})\.png", row)
            if not flag_m: continue
            cells = re.findall(r"<td[^>]*>([\s\S]*?)</td>", row)
            g = lambda i: cl(cells[i]) if 0 <= i < len(cells) else ""
            name = clean_name(cells[i_name]) if 0 <= i_name < len(cells) else ""
            if not name: continue
            fc = BILBAO_FLAGS.get(flag_m.group(1).lower(), flag_m.group(1).upper())
            gt_raw = g(i_gt).replace(",", "").replace(".", "")
            iso, disp = parse_eta(g(i_eta))
            if not iso: continue                  # non-date in ETA column = not a scheduled call
            if disp.endswith(", 00:00"): disp = disp[:-7]   # Bilbao gives date only - no fake 00:00
            vessels.append({
                "name": name, "imo": "", "type": "",
                "eta": disp, "etaISO": iso,
                "flagCode": fc, "flagName": "",
                "gt": int(gt_raw) if gt_raw.isdigit() else 0, "dwt": 0,
                "loa": g(i_loa), "beam": "", "built": "",
                "origin": g(i_org), "dest": g(i_dst),
                "agent": "", "line": "",
            })
    # FIX #20: collapse duplicates created by provisional '*' rows
    seen, uniq = {}, []
    for v in vessels:
        k = norm_key(v["name"])
        if k in seen:
            prev = uniq[seen[k]]
            if v.get("etaISO") and (not prev.get("etaISO") or v["etaISO"] < prev["etaISO"]):
                uniq[seen[k]] = v                     # keep earliest ETA
            continue
        seen[k] = len(uniq); uniq.append(v)
    if len(uniq) != len(vessels):
        log(f"Bilbao: collapsed {len(vessels)-len(uniq)} duplicate rows")
    conflicts = 0
    for v in uniq:
        r = name_lookup(v["name"], v["loa"])
        if not r:
            continue
        v["imo"] = r["imo"]
        if not v["type"] and r.get("vtype"): v["type"] = r["vtype"]
        if not v["dwt"] and r.get("dwt"): v["dwt"] = r["dwt"]
        if not v["built"] and r.get("built"): v["built"] = str(r["built"])
        vf = r.get("flag", "")
        if vf and v["flagCode"] and vf != v["flagCode"]:
            v["flagPA"], v["flagCode"] = v["flagCode"], vf
            v["flagNote"] = f"Port authority lists {v['flagPA']}; AIS/VesselFinder shows {vf}"
            conflicts += 1
        elif vf and not v["flagCode"]:
            v["flagCode"] = vf
    if conflicts:
        log(f"Bilbao: {conflicts} flag conflict(s) port authority vs AIS")
    log(f"Bilbao: {len(uniq)} vessels parsed")
    return uniq

# --- Marin Port Authority -------------------------------------------------
def fetch_marin():
    req = urllib.request.Request(MARIN_URL, headers={
        "User-Agent": UA_BOT, "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9,es;q=0.8"})
    html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", errors="replace")
    vessels = []
    tables = re.findall(r"<table[^>]*>([\s\S]{10,20000}?)</table>", html)
    if not tables: return vessels
    for row in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tables[0]):
        cells = re.findall(r"<td[^>]*>([\s\S]*?)</td>", row)
        if len(cells) < 4: continue
        cl = lambda c: re.sub(r"<[^>]+>", "", c).replace("\xa0", " ").strip()
        name = clean_name(cells[0])
        if not name: continue
        iso, disp = parse_eta(cl(cells[8]) if len(cells) > 8 else "")
        vessels.append({
            "name": name, "imo": "",
            "type": cl(cells[7]) if len(cells) > 7 else "",
            "eta": disp or (cl(cells[8]) if len(cells) > 8 else ""), "etaISO": iso,
            "flagCode": "", "flagName": "",
            "gt": 0, "dwt": 0, "loa": "", "beam": "", "built": "",
            "origin": cl(cells[1]) if len(cells) > 1 else "",
            "dest": cl(cells[2]) if len(cells) > 2 else "",
            "agent": cl(cells[4]) if len(cells) > 4 else "", "line": "",
        })
    log(f"Marin: {len(vessels)} vessels parsed")
    return vessels


# --- Spanish country name -> ISO code (Avilés / Vilagarcía PA feeds) -------
ES_FLAGS = {
 "ESPANA":"ES","ESPAÑA":"ES","PORTUGAL":"PT","MADEIRA":"PT","MALTA":"MT",
 "LIBERIA":"LR","ISLAS MARSHALL":"MH","ISLAS MARSHALL (REP)":"MH","HONG KONG":"HK",
 "PANAMA":"PA","PANAMÁ":"PA","CHIPRE":"CY","PAISES BAJOS":"NL","PAÍSES BAJOS":"NL",
 "HOLANDA":"NL","BARBADOS":"BB","GIBRALTAR":"GI","LITUANIA":"LT","ITALIA":"IT",
 "ALEMANIA":"DE","FRANCIA":"FR","REINO UNIDO":"GB","GRAN BRETANA":"GB","GRAN BRETAÑA":"GB",
 "NORUEGA":"NO","DINAMARCA":"DK","SUECIA":"SE","FINLANDIA":"FI","IRLANDA":"IE",
 "BELGICA":"BE","BÉLGICA":"BE","GRECIA":"GR","TURQUIA":"TR","TURQUÍA":"TR",
 "RUSIA":"RU","CHINA":"CN","SINGAPUR":"SG","BAHAMAS":"BS","GRAN BAHAMAS":"BS",
 "BERMUDAS":"BM","ANTIGUA Y BARBUDA":"AG","ANTIGUA":"AG","SAN VICENTE":"VC",
 "SAN VICENTE Y LAS GRANADINAS":"VC","ISLAS CAIMAN":"KY","ISLAS CAIMÁN":"KY",
 "LUXEMBURGO":"LU","SUIZA":"CH","POLONIA":"PL","ESTONIA":"EE","LETONIA":"LV",
 "CROACIA":"HR","TOGO":"TG","SIERRA LEONA":"SL","TANZANIA":"TZ","COMORAS":"KM",
 "MOLDAVIA":"MD","UCRANIA":"UA","JAPON":"JP","JAPÓN":"JP","COREA":"KR",
 "COREA DEL SUR":"KR","INDIA":"IN","VIETNAM":"VN","FILIPINAS":"PH","INDONESIA":"ID",
 "MARRUECOS":"MA","ARGELIA":"DZ","TUNEZ":"TN","TÚNEZ":"TN","EGIPTO":"EG",
 "ISRAEL":"IL","ESTADOS UNIDOS":"US","EEUU":"US","CANADA":"CA","CANADÁ":"CA",
 "BRASIL":"BR","ARGENTINA":"AR","MEXICO":"MX","MÉXICO":"MX","CHILE":"CL",
 "PERU":"PE","PERÚ":"PE","COLOMBIA":"CO","VENEZUELA":"VE","CUBA":"CU",
 "AUSTRALIA":"AU","NUEVA ZELANDA":"NZ","SUDAFRICA":"ZA","SUDÁFRICA":"ZA",
 "TAIWAN":"TW","TAILANDIA":"TH","MALASIA":"MY","EMIRATOS ARABES UNIDOS":"AE",
 "ARABIA SAUDI":"SA","QATAR":"QA","KUWAIT":"KW","IRAN":"IR","BULGARIA":"BG",
 "RUMANIA":"RO","RUMANÍA":"RO","GEORGIA":"GE","BELICE":"BZ","CAMBOYA":"KH",
 "MONGOLIA":"MN","PALAU":"PW","VANUATU":"VU","ISLAS COOK":"CK","NIUE":"NU",
 "SANTO TOME Y PRINCIPE":"ST","GUINEA ECUATORIAL":"GQ","NIGERIA":"NG",
 "ISLAS FEROE":"FO","ISLA DE MAN":"IM","JAMAICA":"JM","REPUBLICA DOMINICANA":"DO",
}
ES_FLAGS.update({
 "SANTA KITTS NEVIS":"KN","SAN CRISTOBAL Y NIEVES":"KN","SAINT KITTS Y NEVIS":"KN",
 "SAN KITTS NEVIS":"KN","ISLAS VIRGENES BRITANICAS":"VG","DOMINICA":"DM","TUVALU":"TV",
 "KIRIBATI":"KI","SANTA LUCIA":"LC","GRANADA":"GD","ESLOVENIA":"SI","MONTENEGRO":"ME",
 "ALBANIA":"AL","ISLANDIA":"IS","AUSTRIA":"AT","HUNGRIA":"HU","REPUBLICA CHECA":"CZ",
})

def _fold(s):
    """Accent-strip + expand Spanish abbreviations: 'Is. Marshall' -> 'ISLAS MARSHALL'."""
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    s = re.sub(r"\s+", " ", s).strip().upper()
    s = re.sub(r"\bIS\.?\s+", "ISLAS ", s)
    s = re.sub(r"\bSTA\.?\s+", "SANTA ", s)
    s = re.sub(r"\bSTO\.?\s+", "SANTO ", s)
    s = re.sub(r"\bREP\.?\s+", "REPUBLICA ", s)
    s = re.sub(r"[.\-]", " ", s)
    return re.sub(r"\s+", " ", s).strip()

_ES_FOLDED = {}
_UNMAPPED_LOGGED = set()

def es_flag(name):
    if not name: return ""
    if not _ES_FOLDED:
        _ES_FOLDED.update({_fold(k): v for k, v in ES_FLAGS.items()})
    k = _fold(name)
    fc = _ES_FOLDED.get(k, "")
    if not fc and k and k not in _UNMAPPED_LOGGED:
        _UNMAPPED_LOGGED.add(k)
        log(f"UNMAPPED flag name '{name}' -> add to ES_FLAGS")
    return fc

AVILES_CSV = "https://www.puertoaviles.es/es-ES/Servicios/Buques-en-el-Puerto/movimientos.csv"
VILAG_URL  = "https://portovilagarcia.es/MDB_BARCOS.php"

def _pa_rows(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    data = urllib.request.urlopen(req, timeout=timeout).read()
    # B-107: Aviles serves cp1252 (ESPA\xd1A), not UTF-8. Decoding as UTF-8 with
    # errors="replace" turned every accented flag name into U+FFFD, so es_flag()
    # never matched ESPANA and every Spanish-flagged vessel came out blank.
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError:
        raw = data.decode("cp1252", errors="replace")
    return [l.split(";") for l in raw.replace("\r", "\n").split("\n") if l.strip()]

def fetch_aviles():
    """Aviles PA CSV - 22 fields, includes IMO + flag + GT + callsign."""
    rows = _pa_rows(AVILES_CSV)
    SKIP = {"ULTIMAS SALIDAS"}                 # already departed
    out = []
    for r in rows:
        if len(r) < 22 or r[0].strip().upper() in SKIP: continue
        name = clean_name(r[5])
        if not name: continue
        imo = re.sub(r"\D", "", r[17] or "")
        pa  = es_flag(r[20])
        ais = _AIS_SEED.get(imo, "") if len(imo) == 7 else ""
        fc  = ais or pa or (get_flag(imo) if len(imo) == 7 else "")
        conflict = bool(pa and ais and pa != ais)       # B-115: e.g. WILSON GRIP PA=MT, AIS=BS
        if imo and fc and not conflict: save_flag(imo, fc, flush=False)
        iso, disp = parse_eta(r[3])
        gt = re.sub(r"\D", "", (r[18] or "").split(",")[0])
        out.append({
            "name": name, "imo": imo if len(imo) == 7 else "",
            "type": (r[21] or "").strip().title(),
            "eta": disp or r[3].strip(), "etaISO": iso,
            "flagCode": fc, "flagName": (r[20] or "").strip().title(),
            "flagPA": pa if conflict else "",
            "flagNote": f"Port authority lists {pa}; AIS/VesselFinder shows {ais}" if conflict else "",
            "gt": int(gt) if gt.isdigit() else 0, "dwt": 0,
            "built": "", "loa": (r[9] or "").split(",")[0], "beam": "",
            "origin": (r[6] or "").strip().title(), "dest": (r[7] or "").strip().title(),
            "agent": (r[10] or "").strip().title(), "line": "",
        })
    if out: save_db()
    log(f"Aviles: {len(out)} vessels parsed")
    return out

def fetch_vilagarcia():
    """Vilagarcia PA feed - 15 fields, name + Spanish flag + ETA (no IMO)."""
    rows = _pa_rows(VILAG_URL)
    out = []
    for r in rows:
        if len(r) < 15 or r[0].strip().upper() == "S": continue   # S = sailed
        name = clean_name(r[1])
        if not name: continue
        iso, disp = parse_eta(r[4])
        qty = re.sub(r"\D", "", r[11] or "")
        out.append({
            "name": name, "imo": "",
            "type": (r[14] or "").strip().title(),
            "eta": disp or r[4].strip(), "etaISO": iso,
            "flagCode": es_flag(r[2]), "flagName": (r[2] or "").strip().title(),
            "gt": 0, "dwt": int(qty) if qty.isdigit() else 0,
            "built": "", "loa": "", "beam": "",
            "origin": (r[12] or r[3] or "").strip().title(), "dest": "",
            "agent": (r[6] or "").strip().title(), "line": (r[13] or "").strip().title(),
        })
    log(f"Vilagarcia: {len(out)} vessels parsed")
    return out


def _toint(x):
    m = re.search(r"\d+", str(x or ""))
    return int(m.group()) if m else 0

# --- PSC status: Paris MoU THETIS public inspections (v3.17.0) ----------
THETIS_URL = "https://portal.emsa.europa.eu/o/portlet-public/rest/inspection/getPublicInspections.json"
PSC_TTL = 7 * 86400              # cache per IMO for 7 days
_psc_lock = threading.Lock()
_psc_last = [0.0]                # throttle: at most 1 THETIS request every 2 s (all threads)

def fetch_psc(imo):
    """Last 3 years of Paris MoU inspections for one IMO (THETIS caps the window at 3 y)."""
    today = datetime.now().date()
    start = today - timedelta(days=3 * 365 - 1)
    form = {"shipImoNumber": imo, "periodMin": start.strftime("%d/%m/%Y"),
            "periodMax": today.strftime("%d/%m/%Y"), "pscInspectionRegime": "1",
            "page": "1", "start": "0", "limit": "50"}
    req = urllib.request.Request(THETIS_URL, data=urlencode(form).encode(),
                                 headers={"User-Agent": UA, "Accept": "application/json",
                                          "Content-Type": "application/x-www-form-urlencoded"})
    with _psc_lock:
        wait = 2.0 - (time.time() - _psc_last[0])
        if wait > 0:
            time.sleep(wait)
        _psc_last[0] = time.time()          # v3.17.0: spacing measured start-to-start (was end-to-start = ~3 s/vessel)
        data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    insp = []
    for r in data.get("results") or []:
        try:
            d = datetime.strptime(r.get("inspectionDate", ""), "%d/%m/%Y")
        except Exception:
            continue
        fl = r.get("flag") or {}
        it = r.get("inspectionType") or {}
        insp.append({"date": d.strftime("%Y-%m-%d"), "port": r.get("portAndMS") or "",
                     "defs": r.get("ndeficiencies") or 0,
                     "type": it.get("description") or it.get("type") or "",
                     "flag": (fl.get("code") or "").upper(), "flagName": fl.get("description") or ""})
    insp.sort(key=lambda x: x["date"], reverse=True)
    res = data.get("resume") or {}
    return {"imo": imo, "ts": time.time(), "count": len(insp),
            "detentions": res.get("detentions") or 0, "last": insp[0] if insp else None}

_psc_cv = threading.Condition()
_psc_q_hi, _psc_q_lo = [], []          # hi = asked for by a browser, lo = background warm
_psc_pending = set()
_psc_err = {}                           # imo -> (ts, error name); shown as n/a for 10 min
_psc_worker_on = [False]

def psc_cached(imo):
    with _DB_LOCK:
        c = load_db().setdefault("psc", {}).get(imo)
    return c if c and time.time() - c.get("ts", 0) < PSC_TTL else None

def psc_enqueue(imos, high=False):
    """Queue IMOs for the background worker. Browser requests jump ahead of warm-up."""
    todo = [i for i in dict.fromkeys(imos) if re.fullmatch(r"\d{7}", i or "") and not psc_cached(i)]
    with _psc_cv:
        if not _psc_worker_on[0]:
            _psc_worker_on[0] = True
            threading.Thread(target=_psc_worker, daemon=True, name="psc-worker").start()
        for i in todo:
            if i in _psc_pending:
                if high and i in _psc_q_lo:
                    _psc_q_lo.remove(i); _psc_q_hi.append(i)
                continue
            _psc_pending.add(i)
            (_psc_q_hi if high else _psc_q_lo).append(i)
        _psc_cv.notify()

def _psc_worker():
    done = 0
    while True:
        with _psc_cv:
            while not _psc_q_hi and not _psc_q_lo:
                if done:
                    save_db(); done = 0
                _psc_cv.wait()
            imo = (_psc_q_hi or _psc_q_lo).pop(0)
        try:
            if not psc_cached(imo):
                s = fetch_psc(imo)                     # throttled 1 req / 2 s
                with _DB_LOCK:
                    load_db().setdefault("psc", {})[imo] = s
                _psc_err.pop(imo, None)
                done += 1
                if done >= 10:
                    save_db(); done = 0
        except Exception as e:
            _psc_err[imo] = (time.time(), type(e).__name__)
            log(f"PSC {imo}: {type(e).__name__}: {e}")
        finally:
            with _psc_cv:
                _psc_pending.discard(imo)

def get_psc(imo):
    with _DB_LOCK:
        cached = load_db().setdefault("psc", {}).get(imo)
    if cached and time.time() - cached.get("ts", 0) < PSC_TTL:
        return dict(cached, cached=True)
    s = fetch_psc(imo)
    with _DB_LOCK:
        load_db().setdefault("psc", {})[imo] = s
    save_db()
    return dict(s, cached=False)

# --- names.json: name + LOA -> IMO / flag (built by refresh_flags.py) -------
NAMES_FILE = os.path.join(SCRIPT_DIR, "names.json")
_NAMES = None

def _nkey(name, loa):
    return re.sub(r"[^A-Z0-9]+", " ", (name or "").upper()).strip() + "|" + str(_toint(loa) or "")

def name_lookup(name, loa):
    """Cross-check for sources without IMO (Bilbao): exact name + LOA resolved offline."""
    global _NAMES
    if _NAMES is None:
        try:
            with open(NAMES_FILE, encoding="utf-8") as f:
                _NAMES = json.load(f)
        except Exception:
            _NAMES = {}
        log(f"names.json: {sum(1 for v in _NAMES.values() if v.get('status') == 'ok')} resolved name+LOA entries")
    r = _NAMES.get(_nkey(name, loa))
    return r if r and r.get("status") == "ok" else None

# --- Santander Port Authority: vessels at berth + scheduled berthings -----
SANTANDER_URL = "https://www.puertosantander.es/es/buques-en-el-puerto"

def fetch_santander():
    """Table grouped by berth: Registro | Buque y procedencia | Bandera | Inicio | Final | Consignatario."""
    req = urllib.request.Request(SANTANDER_URL, headers={"User-Agent": UA, "Accept": "text/html"})
    html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", errors="replace")
    html = re.sub(r"<!--[\s\S]*?-->", "", html)
    tb = re.search(r"<table[\s\S]*?</table>", html, re.I)
    if not tb:
        log("Santander: no table found")
        return []
    out, berth = [], ""
    for tr in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tb.group(), re.I):
        th = re.findall(r"<th[^>]*colspan[^>]*>([\s\S]*?)</th>", tr, re.I)
        if th:
            berth = re.sub(r"<[^>]+>|\s+", " ", th[0]).strip()
            continue
        cells = [re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", x))).strip()
                 for x in re.findall(r"<td[^>]*>([\s\S]*?)</td>", tr, re.I)]
        if len(cells) < 6:
            continue
        m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", cells[1])
        name = clean_name(m.group(1) if m else cells[1])
        if not name:
            continue
        iso, disp = parse_eta(cells[3].replace(" - ", " "))
        etd, _ = parse_eta(cells[4].replace(" - ", " "))
        try:   # skip harbour craft on long-term berths (tugs etc.)
            if iso and etd and (datetime.fromisoformat(etd) - datetime.fromisoformat(iso)).days > 20:
                continue
        except Exception:
            pass
        fc = cells[2].strip().upper()
        fc = XMAP.get(fc, fc) if re.fullmatch(r"[A-Z]{2}", fc) else ""
        out.append({"name": name, "imo": "", "type": "", "eta": disp, "etaISO": iso, "etdISO": etd,
                    "flagCode": fc, "flagName": "", "gt": 0, "dwt": 0, "built": "", "loa": "",
                    "beam": "", "origin": m.group(2) if m else "", "dest": berth,
                    "agent": cells[5].title(), "line": ""})
    log(f"Santander: {len(out)} vessels parsed")
    return out

# --- v3.17.0: warm the PSC cache without a browser (boot + every 6 h) -------
SN_NAMES = {"ESGIJ": "Gijón", "ESAVS": "Avilés", "ESTAN": "Santander", "ESPAS": "Pasajes",
            "FRBAY": "Bayonne", "ESSCI": "San Ciprián", "ESFER": "Ferrol", "ESCOR": "A Coruña",
            "ESVGO": "Vigo"}

def _warm_loop(first_delay=20, every=6 * 3600):
    """Render redeploys daily (seed commit) and wipes the cache; refill it before anyone looks.
    Pulls the same lists the dashboard does, then queues PSC lookups (tracked flags first).
    THETIS throttle (1 req / 2 s) still applies; cached IMOs are skipped."""
    time.sleep(first_delay)
    while True:
        vessels = []
        jobs = [("ESBIO", "Bilbao", fetch_bilbao, {}, "BIO-PA"), ("ESAVS", "Avilés", fetch_aviles, {}, "AVS-PA"),
                ("ESTAN", "Santander", fetch_santander, {}, "SDR-PA"), ("ESVIL", "Vilagarcía", fetch_vilagarcia, {}, "VIL-PA"),
                ("ESMRN", "Marín", fetch_marin, {}, "MRN-PA")]
        jobs += [(pid, SN_NAMES.get(pid, pid), fetch_shipnext, {"port_id": pid}, "SN") for pid in SN_PORTS]
        for pid, pname, fn, kw, tag in jobs:
            try:
                vs = fn(**kw)
                merge_into_db(load_db(), vs, pid, pname, tag)
                vessels += [v for v in vs if v.get("imo")]
            except Exception as e:
                log(f"warm {pid}: {type(e).__name__}: {e}")
        save_db()
        vessels.sort(key=lambda v: v.get("flagCode") not in TRACKED_FLAGS)
        psc_enqueue([v["imo"] for v in vessels])
        log(f"warm: {len(vessels)} vessels listed, PSC queue {len(_psc_q_hi) + len(_psc_q_lo)}")
        time.sleep(every)

# --- HTTP server ----------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args): pass

    def _json(self, code, data, cors="*"):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if cors:                                       # FIX #17: opt-in per endpoint
            self.send_header("Access-Control-Allow-Origin", cors)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try: self.wfile.write(body)
        except Exception: pass

    def _fetch_endpoint(self, fn, pid, pname, tag, **kw):
        """Shared wrapper: FIX #3 (bump_run) + FIX #7 (typed errors)."""
        try:
            vs = fn(**kw)
            db = load_db()
            a, u = merge_into_db(db, vs, pid, pname, tag)
            bump_run(); save_db()
            self._json(200, {"vessels": vs, "count": len(vs), "added": a, "updated": u})
            try:   # v3.17.0: warm PSC cache in the background, tracked flags first
                psc_enqueue([v["imo"] for v in sorted(vs, key=lambda v: v.get("flagCode") not in TRACKED_FLAGS) if v.get("imo")])
            except Exception as e:
                log(f"PSC warm: {type(e).__name__}: {e}")
        except urllib.error.HTTPError as e:
            log(f"{tag} {pid}: HTTP {e.code}")
            self._json(200, {"error": f"HTTP {e.code}", "vessels": [], "count": 0})
        except Exception as e:
            log(f"{tag} {pid}: {type(e).__name__}: {e}")
            self._json(200, {"error": f"{type(e).__name__}", "vessels": [], "count": 0})

    def do_GET(self):
        p = urlparse(self.path)
        q = parse_qs(p.query)
        if p.path in ("/", "/index.html"):
            body = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try: self.wfile.write(body)
            except Exception: pass

        elif p.path == "/api/ping":                    # FIX #16: keep-alive
            self._json(200, {"ok": True, "version": VERSION,
                             "managers": len(load_managers()),
                             "queue": len(_resolve_q),
                             "flags": len(load_db().get("flags", {}))})

        elif p.path == "/api/port":
            vf = q.get("vf", [""])[0]
            if not re.match(r"^[A-Z]{5}\d{3}$", vf):
                return self._json(400, {"error": "Invalid code", "vessels": [], "count": 0})
            self._fetch_endpoint(fetch_vf_expected, q.get("pid", [""])[0],
                                 unquote(q.get("pname", [""])[0]), "VF", vf_code=vf)

        elif p.path == "/api/shipnext":
            pid = q.get("pid", [""])[0]
            if pid not in SN_PORTS:
                return self._json(400, {"error": f"Port {pid} not in ShipNext",
                                        "vessels": [], "count": 0})
            self._fetch_endpoint(fetch_shipnext, pid,
                                 unquote(q.get("pname", [""])[0]), "SN", port_id=pid)

        elif p.path == "/api/bilbao":
            self._fetch_endpoint(fetch_bilbao, "ESBIO", "Bilbao", "BIO-PA")

        elif p.path == "/api/psc" and q.get("imos"):
            imos = [i for i in q["imos"][0].split(",") if re.fullmatch(r"\d{7}", i)][:200]
            res, pending, errors = {}, [], {}
            for i in imos:
                cached = psc_cached(i)
                if cached:
                    res[i] = cached
                elif i in _psc_err and time.time() - _psc_err[i][0] < 600:
                    errors[i] = _psc_err[i][1]
                else:
                    pending.append(i)
            psc_enqueue(pending, high=True)
            self._json(200, {"results": res, "pending": pending, "errors": errors,
                             "queue": len(_psc_q_hi) + len(_psc_q_lo)})

        elif p.path == "/api/psc":
            imo = q.get("imo", [""])[0]
            if not re.fullmatch(r"\d{7}", imo):
                return self._json(400, {"imo": imo, "error": "invalid IMO"})
            try:
                self._json(200, get_psc(imo))
            except Exception as e:
                log(f"PSC {imo}: {type(e).__name__}: {e}")
                self._json(200, {"imo": imo, "error": type(e).__name__})

        elif p.path == "/api/santander":
            self._fetch_endpoint(fetch_santander, "ESTAN", "Santander", "SDR-PA")

        elif p.path == "/api/aviles":
            self._fetch_endpoint(fetch_aviles, "ESAVS", "Avilés", "AVS-PA")

        elif p.path == "/api/vilagarcia":
            self._fetch_endpoint(fetch_vilagarcia, "ESVIL", "Vilagarcía", "VIL-PA")

        elif p.path == "/api/marin":
            self._fetch_endpoint(fetch_marin, "ESMRN", "Marín", "MRN-PA")

        elif p.path == "/api/saveflag":                # FIX #12/#17: validated, no CORS
            imo = q.get("imo", [""])[0]
            fc  = q.get("fc", [""])[0]
            ok = bool(re.match(r"^\d{7}$", imo)) and save_flag(imo, fc)
            self._json(200, {"imo": imo, "flagCode": fc, "saved": ok}, cors=None)

        elif p.path == "/api/savemanager":             # v3.12.0: validated, no CORS
            imo = q.get("imo", [""])[0]
            ok = save_manager(imo,
                              ism=q.get("ism", [""])[0],
                              ism_email=q.get("email", [""])[0],
                              contact=q.get("contact", [""])[0],
                              owner=q.get("owner", [""])[0],
                              source=q.get("source", [""])[0],
                              verified=q.get("verified", ["0"])[0] == "1")
            self._json(200, {"imo": imo, "saved": ok, "manager": get_manager(imo)}, cors=None)

        elif p.path == "/api/managers":                # read-only
            self._json(200, {"managers": load_managers(), "count": len(load_managers())})

        elif p.path == "/api/logoutreach":             # v3.12.0: recusal log, no CORS
            ok = log_outreach(q.get("imo", [""])[0], q.get("vessel", [""])[0],
                              q.get("fc", [""])[0], q.get("port", [""])[0],
                              q.get("manager", [""])[0], q.get("email", [""])[0])
            self._json(200, {"logged": ok, "entries": len(load_outreach())}, cors=None)

        elif p.path == "/api/outreach":                # read-only
            o = load_outreach()
            self._json(200, {"outreach": o, "count": len(o),
                             "conflicts": sum(1 for e in o if e.get("conflict"))})

        elif p.path == "/api/history":
            db = load_db()
            self._json(200, {"vessels": db.get("vessels", {}),
                             "meta": db.get("meta", {}),
                             "flags": len(db.get("flags", {}))})

        elif p.path == "/api/clearold":
            with _DB_LOCK:
                db = load_db()
                cut = (datetime.now() - timedelta(days=30)).isoformat()
                before = len(db["vessels"])
                db["vessels"] = {k: v for k, v in db["vessels"].items()
                                 if v.get("lastSeen", "") >= cut}
                removed = before - len(db["vessels"])
            save_db()
            self._json(200, {"removed": removed, "remaining": len(load_db()["vessels"])})

        elif p.path == "/api/health":                  # FIX #19: source health check
            out = {}
            for pid, sn in SN_PORTS.items():
                try:
                    r = urllib.request.Request(f"{SN_BASE}/{sn}/planned-vessels",
                                               headers={"User-Agent": UA})
                    d = json.loads(urllib.request.urlopen(r, timeout=8).read())
                    out[pid] = {"ok": True, "n": len(d.get("data", []))}
                except Exception as e:
                    out[pid] = {"ok": False, "err": type(e).__name__}
            self._json(200, {"shipnext": out, "flagsCached": len(load_db()["flags"]),
                             "managersCached": len(load_managers()),
                             "queue": len(_resolve_q)})
        else:
            self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers()


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

HTML = r"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><title>FSI Arrival Monitor v3.17.2</title><link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>⚓</text></svg>"><link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet"><style>*{box-sizing:border-box;margin:0;padding:0}:root{--bg:#060b14;--bg2:#0a1220;--brd:#162a42;--brd2:#2a5a8c;--t1:#d8e2ec;--t2:#8899aa;--t3:#4a5a6a;--blue:#5ea8f0;--green:#5cb88a;--amber:#e8b84a;--red:#e06060;--m:'JetBrains Mono',monospace;--s:'DM Sans',system-ui,sans-serif}html{background:var(--bg);color:var(--t1);font-family:var(--s);font-size:13px;line-height:1.5}::-webkit-scrollbar{width:5px;height:5px}::-webkit-scrollbar-track{background:var(--bg2)}::-webkit-scrollbar-thumb{background:var(--brd);border-radius:3px}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}@keyframes pulse{0%,100%{opacity:1}50%{opacity:.25}}@keyframes spin{to{transform:rotate(360deg)}}.hdr{background:linear-gradient(180deg,#0c1a2e,var(--bg));border-bottom:1px solid var(--brd);padding:14px 22px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}.hdr-brand{display:flex;align-items:center;gap:10px}.hdr-icon{width:34px;height:34px;border-radius:7px;background:linear-gradient(135deg,#1a4a7c,#0d2a4c);display:flex;align-items:center;justify-content:center;font-size:17px;border:1px solid var(--brd2)}.hdr h1{font-size:15px;font-weight:700;color:#e8f0f8}.hdr p{font-size:10px;color:var(--t3);margin-top:1px}.hdr-actions{display:flex;gap:7px;align-items:center;flex-wrap:wrap}.btn{display:inline-flex;align-items:center;gap:4px;padding:5px 13px;border-radius:5px;font-size:11px;font-weight:600;border:1px solid var(--brd);background:var(--bg2);color:var(--t2);cursor:pointer;transition:all .12s;font-family:var(--s);white-space:nowrap}.btn:hover{border-color:var(--brd2);color:var(--blue)}.btn-green{color:var(--green);border-color:#1a5040}.btn-primary{background:linear-gradient(135deg,#1a4a7c,#0d3060);color:#fff;border-color:var(--brd2)}.btn-amber{color:var(--amber);border-color:#5a4a10}.chip{display:inline-flex;align-items:center;gap:4px;padding:4px 10px;border-radius:5px;font-size:11px;font-weight:500;border:1px solid var(--brd);background:transparent;color:var(--t3);cursor:pointer;transition:all .12s;font-family:var(--s);white-space:nowrap}.chip:hover{border-color:#3a5a7a;color:var(--t2)}.chip.active{background:#132a48;border-color:var(--brd2);color:var(--blue)}.chip .badge{padding:1px 5px;border-radius:8px;font-size:9px;font-weight:700;background:#0e1e30;color:var(--t3);margin-left:2px}.chip.active .badge{background:#1a3a60;color:#8ec8ff}.card{background:var(--bg2);border:1px solid var(--brd);border-radius:7px;padding:13px 16px}.card-label{font-size:9px;font-weight:700;color:var(--t3);text-transform:uppercase;letter-spacing:.07em}.card-value{font-size:24px;font-weight:700;font-family:var(--m);margin-top:2px}.input{padding:7px 11px;border-radius:5px;background:var(--bg);border:1px solid var(--brd);color:var(--t1);font-size:12px;outline:none;font-family:var(--s);width:100%}.input:focus{border-color:var(--brd2)}select.input{cursor:pointer;width:auto}.table-wrap{background:var(--bg2);border:1px solid var(--brd);border-radius:7px;overflow:auto;max-height:62vh}table{width:100%;border-collapse:collapse;min-width:1050px}thead th{padding:9px 11px;text-align:left;font-size:9px;font-weight:700;color:var(--t3);text-transform:uppercase;letter-spacing:.08em;border-bottom:1px solid var(--brd);background:var(--bg);position:sticky;top:0;z-index:2;cursor:pointer;user-select:none;white-space:nowrap}thead th:hover{color:var(--t2)}thead th.sorted{color:var(--blue)}tbody tr{border-bottom:1px solid #0e1a28;transition:background .08s}tbody tr:hover{background:#0b1522}tbody td{padding:9px 11px}tr.stale{opacity:.5}.main{padding:14px 22px;display:flex;flex-direction:column;gap:12px}.stats-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:8px}.filters-bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.section-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}.section-title{font-size:10px;font-weight:700;color:var(--t2);text-transform:uppercase;letter-spacing:.06em}.chips-wrap{display:flex;flex-wrap:wrap;gap:5px}.picker-body{margin-top:9px;border-top:1px solid var(--brd);padding-top:9px}.region-bar{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:7px}.region-btn{padding:2px 9px;border-radius:3px;font-size:9px;font-weight:700;border:1px solid var(--brd);background:var(--bg2);color:var(--t3);cursor:pointer;text-transform:uppercase;letter-spacing:.04em}.region-btn.active{background:#132a48;border-color:var(--brd2);color:var(--blue)}.region-group{margin-bottom:7px}.region-group-label{font-size:8px;color:var(--t3);font-weight:700;text-transform:uppercase;letter-spacing:.08em;margin-bottom:3px;padding-left:2px}.picker-scroll{max-height:200px;overflow-y:auto}.loading{display:none;align-items:center;gap:8px;padding:12px;background:var(--bg2);border:1px solid var(--brd);border-radius:7px;font-size:12px;color:var(--t2)}.spinner{width:16px;height:16px;border:2px solid var(--brd);border-top-color:var(--blue);border-radius:50%;animation:spin .6s linear infinite}.plog{font-size:10px;color:var(--t3);font-family:var(--m);padding:4px 0;min-height:16px}.info{background:var(--bg2);border:1px solid var(--brd);border-radius:7px;padding:13px;font-size:11px;color:var(--t3);line-height:1.7}.db-bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:8px 14px;background:#0c1520;border:1px solid var(--brd);border-radius:7px;font-size:10px;color:var(--t3);font-family:var(--m)}.db-bar b{color:var(--amber)}.live-tag{display:inline-flex;padding:2px 8px;border-radius:4px;font-size:10px;font-weight:700;font-family:var(--m);background:#0c2a1c;color:#6ec090;border:1px solid #1a5a3a}.empty-msg{padding:36px;text-align:center;color:var(--t3);font-style:italic}.sel-bar{display:none;align-items:center;gap:10px;padding:10px 16px;background:#1a2a10;border:1px solid #3a5a20;border-radius:7px;font-size:12px;color:#b0d890}.sel-bar b{color:#e8f0a0}.ck{width:15px;height:15px;accent-color:var(--blue);cursor:pointer}@media(max-width:700px){.hdr{padding:10px 14px}.main{padding:10px 14px}.table-wrap{max-height:45vh}}</style></head><body><div class="hdr"><div class="hdr-brand"><div class="hdr-icon">⚓</div><div><h1>FSI Vessel Arrival Monitor v3.17.2</h1><p>Expected Arrivals — Bilbao PA + Marín PA + ShipNext + VesselFinder</p></div></div><div class="hdr-actions"><span class="live-tag">● LIVE + DB</span><span style="font-size:10px;color:var(--t3);font-family:var(--m)" id="upd"></span><button class="btn btn-primary" onclick="fetchAll()">↻ Refresh</button><button class="btn btn-green" onclick="exportCSV()">↓ CSV</button></div></div><div class="main"><div class="db-bar" id="dbBar">📦 Database: loading...</div><div class="stats-grid" id="stats"></div><div class="loading" id="loadBar"><div class="spinner"></div><span id="loadTxt">Fetching...</span></div><div class="plog" id="plog"></div><div id="errPanel" style="display:none;padding:8px 13px;background:#2a1010;border:1px solid #5a2020;border-radius:7px;font-size:11px;color:#e09090;font-family:var(--m)"></div><div class="sel-bar" id="selBar"><b id="selCount">0</b> vessels selected <button class="btn btn-amber" onclick="genCombinedReq()">📧 Combined Inspection Request</button> <button class="btn" onclick="genManagerInquiry()">🏢 Manager Inquiry</button> <button class="btn" onclick="clearSel()">Clear</button></div><div class="card"><div class="section-head"><span class="section-title">🏗 Ports (<span id="pC">0</span>)</span><button class="btn" onclick="tPicker('port')" id="portPickerBtn">+ Add Ports</button></div><div class="chips-wrap" id="sP"></div><div id="portPicker" style="display:none" class="picker-body"><input class="input" placeholder="Search ports..." oninput="rPP(this.value)" id="pS"><div class="region-bar" id="rBar"></div><div class="picker-scroll" id="pPL"></div></div></div><div class="card"><div class="section-head"><span class="section-title">🏴 Flag Filter (tap to toggle)</span><span style="display:flex;gap:6px"><button class="btn" onclick="S.flags=['MT','LR','MH','HK'];sv();render()">All 4</button><button class="btn" onclick="S.flags=[];sv();render()" title="Show every flag arriving - needed for manager inquiries, which are not limited to your authorised flags">🌐 All flags</button></span></div><div class="chips-wrap" id="sF"></div></div><div class="filters-bar"><input class="input" style="flex:1 1 200px;min-width:170px;width:auto;font-family:var(--m)" placeholder="🔍 Search vessel name or IMO..." oninput="S.q=this.value;render()"><select class="input" onchange="S.ft=this.value;render()"><option value="all">All Types</option><option>Bulk Carrier</option><option>Container Ship</option><option>General Cargo</option><option>Oil Tanker</option><option>Chemical Tanker</option><option>LPG Tanker</option><option>LNG Tanker</option><option>Car-carrier</option><option>Ro-Ro</option><option>Vehicles Carrier</option><option>Reefer</option></select><label class="btn" style="cursor:pointer"><input type="checkbox" id="hpChk" onchange="S.hidePast=this.checked;sv();render()" style="accent-color:var(--blue);margin-right:5px">Hide past ETA</label><label class="btn" style="cursor:pointer" title="Estimated from last Paris MoU inspection date (THETIS); risk profile not public"><input type="checkbox" id="pscChk" onchange="S.pscOnly=this.checked;render()" style="accent-color:var(--red);margin-right:5px">PSC due/window only</label><select class="input" onchange="S.src=this.value;render()"><option value="all">All Sources</option><option value="live">Live Today</option><option value="db">History Only</option></select></div><div class="table-wrap"><table><thead id="tH"></thead><tbody id="tB"></tbody></table></div><div class="info"><strong style="color:#778899">ℹ️ Data sources:</strong><br>🌟 <b style="color:var(--amber)">Bilbao</b>: Port Authority → <b>~65 vessels, 3 weeks ahead</b> (flag, GT, LOA, origin, dest).<br>🌟 <b style="color:var(--amber)">Marín</b>: Port Authority → <b>~8 vessels, 10 days</b> (name, origin, dest, agent, cargo).<br>🌐 <b style="color:var(--blue)">9 ports</b> (Gijón, Avilés, Santander, Pasajes, Bayonne, San Ciprián, Ferrol, A Coruña, Vigo): ShipNext → all planned vessels.<br>📡 <b style="color:var(--t2)">Marín, Vilagarcía</b>: VesselFinder → 10 per port.<br><span style="color:var(--amber)">📧</span> Tick vessels → <b>combined inspection request</b> per flag.<br>🌟 <b style="color:var(--amber)">Santander</b>: Port Authority → vessels at berth + scheduled berthings (flag, agent, berth), merged with ShipNext.<br>⚠ <b style="color:var(--amber)">Flag cross-check</b> (Bilbao): port-authority flag compared with AIS/VesselFinder; conflicts marked "⚠ port: XX" — verify in Equasis.<br>🛂 <b style="color:var(--t2)">PSC</b> (Paris MoU THETIS, last 3 y, cached 7 days): <b style="color:var(--red)">PSC due</b> &gt;12 m since last inspection · <b style="color:var(--amber)">PSC window</b> 10–12 m · Not due &lt;10 m · No PSC 3y. Estimate only — risk profile is not public. Hover for date/port/deficiencies.<br>🏢 <b style="color:var(--t2)">Equasis link</b> per vessel (needs login) → ISM manager, owner, PSC/inspection history.<br><span style="color:var(--t2)">🏢</span> Tick vessels → <b>manager inquiry</b> (all flags, not just yours). Managers are stored per IMO once entered.</div></div><script>
const PORTS=[{id:"ESGIJ",name:"Gijón",vf:"ESGIJ001",region:"Cantabrian",sn:true},{id:"ESAVS",name:"Avilés",vf:"ESAVS001",region:"Cantabrian",direct:"aviles",sn:true},{id:"ESTAN",name:"Santander",vf:"ESSDR001",region:"Cantabrian",direct:"santander",sn:true},{id:"ESBIO",name:"Bilbao",vf:"ESBIO001",region:"Cantabrian",direct:"bilbao"},{id:"ESPAS",name:"Pasajes",vf:"ESPAS001",region:"Cantabrian",sn:true},{id:"FRBAY",name:"Bayonne",vf:"FRBAY001",region:"Cantabrian",sn:true},{id:"ESSCI",name:"San Ciprián",vf:"ESSCI001",region:"Galicia",sn:true},{id:"ESFER",name:"Ferrol",vf:"ESFRO001",region:"Galicia",sn:true},{id:"ESCOR",name:"A Coruña",vf:"ESLCG001",region:"Galicia",sn:true},{id:"ESMRN",name:"Marín",vf:"ESMRN001",region:"Galicia",direct:"marin"},{id:"ESVIL",name:"Vilagarcía",vf:"ESVIL001",region:"Galicia",direct:"vilagarcia"},{id:"ESVGO",name:"Vigo",vf:"ESVGO001",region:"Galicia",sn:true}];
const FLAGS=[{c:"MT",n:"Malta",e:"🇲🇹"},{c:"LR",n:"Liberia",e:"🇱🇷"},{c:"MH",n:"Marshall Islands",e:"🇲🇭"},{c:"HK",n:"Hong Kong",e:"🇭🇰"}];
const XMAP={XB:"PT",XA:"DK",XI:"NO"};
const flagAdmin={MT:{name:"Transport Malta",email:"maritime.surveys@transport.gov.mt",dept:"Merchant Shipping Directorate"},LR:{name:"LISCR (Liberia)",email:"inspection@liscr.com",dept:"Technical Department"},MH:{name:"RMIRS (Marshall Islands)",email:"inspections@register-iri.com",dept:"Maritime Safety Division"},HK:{name:"Hong Kong Marine Department",email:"mardep@mardep.gov.hk",dept:"Flag State Quality Control (FSQC) / Hong Kong Shipping Registry"}};
function lsMig(nk,oks,dv){let raw=localStorage.getItem(nk);if(raw)return raw;for(const ok of oks){const old=localStorage.getItem(ok);if(old){localStorage.setItem(nk,old);return old}}return dv}
const S={ports:JSON.parse(lsMig("fsi13_p",["fsi12_p","fsi11_p","fsi10_p"],'["ESGIJ","ESAVS","ESTAN","ESBIO","ESPAS","FRBAY","ESSCI","ESFER","ESCOR","ESMRN","ESVIL","ESVGO"]')),flags:JSON.parse(lsMig("fsi13_f",["fsi12_f"],'["MT","LR","MH","HK"]')),live:[],db:[],combined:[],sel:new Set(),q:"",ft:"all",src:"all",sb:"eta",sd:"asc",loading:false,logs:[],errs:[],hidePast:JSON.parse(localStorage.getItem("fsi13_hp")||"true"),req:loadReq(),psc:{},pscOnly:false,po:{port:false,flag:false},today:new Date().toISOString().slice(0,10)};
const sv=()=>{localStorage.setItem("fsi13_p",JSON.stringify(S.ports));localStorage.setItem("fsi13_f",JSON.stringify(S.flags));localStorage.setItem("fsi13_hp",JSON.stringify(S.hidePast))};
const el=id=>document.getElementById(id);
function flagEmoji(c){const f=FLAGS.find(x=>x.c===c);if(f)return f.e;if(/^[A-Z]{2}$/.test(c||""))return String.fromCodePoint(...[...c].map(ch=>0x1F1E6+ch.charCodeAt(0)-65));return "🏳️"}
function lg(m){S.logs.push(m);el("plog").innerHTML=S.logs.slice(-3).join(" &nbsp;|&nbsp; ")}
// B-106: an empty saved port selection made the dashboard silently dead (no fetch, no message).
// Heal it at page load only - never mid-session, where the user may have just clicked None to pick a subset.
if(!S.ports.length){S.ports=PORTS.map(p=>p.id);sv();S.healedPorts=true}
function shortDate(s){if(!s||s==="?"||s==="—")return"—";try{const d=new Date(s);if(!d||isNaN(d.getTime()))return String(s).slice(0,16);return d.toLocaleDateString("en-GB",{day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit"})}catch(e){return s}}
function normKey(n){return (n||"").toLowerCase().replace(/[^a-z0-9]+/g,"_").replace(/^_+|_+$/g,"")}
function vKey(v){return (v.imo||("N_"+normKey(v.name)))+"_"+(v.portId||"")}
function buildCombined(){const map=new Map();S.db.forEach(v=>{map.set(vKey(v),{...v,_src:"db"})});S.live.forEach(v=>{const k=vKey(v);const ex=map.get(k);map.set(k,{...(ex||{}),...v,portId:v.portId||"",portName:v.portName||"",lastSeen:S.today,_src:"live",firstSeen:ex?.firstSeen||S.today})});const vals=[...map.values()];const byKey=new Map();vals.filter(v=>v.imo).forEach(v=>byKey.set((v.portId||"")+"|"+normKey(v.name),v));S.combined=vals.filter(v=>{if(v.imo)return true;const t=byKey.get((v.portId||"")+"|"+normKey(v.name));if(!t)return true;["agent","dest","origin","type","loa","etdISO"].forEach(f=>{if(!t[f]&&v[f])t[f]=v[f]});if(v.flagCode&&t.flagCode&&v.flagCode!==t.flagCode&&!t.flagPA){t.flagPA=v.flagCode;t.flagNote="Port authority lists "+v.flagCode+"; AIS/VesselFinder shows "+t.flagCode}else if(v.flagCode&&!t.flagCode)t.flagCode=v.flagCode;return false})}
async function loadHistory(){try{const r=await fetch("/api/history");const d=await r.json();if(d.vessels){S.db=Object.values(d.vessels).filter(v=>v.name);lg("📦 DB: "+S.db.length+" vessels");updateDbBar(d.meta||{})}}catch(e){lg("⚠ DB: "+e.message)}}
function updateDbBar(m){const t=S.db.length,r=m?.runs||0,l=m?.lastRun?shortDate(m.lastRun):"never";el("dbBar").innerHTML="📦 DB: <b>"+t+"</b> vessels | Runs: <b>"+r+"</b> | Last: <b>"+l+'</b> | <button class="btn" style="font-size:9px;padding:2px 8px" onclick="clearOld()">🗑 >30d</button>'}
async function clearOld(){if(!confirm("Remove >30 days old?"))return;const r=await fetch("/api/clearold");const d=await r.json();lg("🗑 "+d.removed+" removed");await loadHistory();buildCombined();render()}
async function fetchAll(){if(S.loading)return;S.loading=true;S.live=[];S.logs=[];S.errs=[];
if(S.healedPorts){lg("⚠ No ports were selected — restored all "+S.ports.length);S.healedPorts=false}
el("loadBar").style.display="flex";el("loadTxt").textContent="Starting...";render();
const sp=PORTS.filter(p=>S.ports.includes(p.id));
if(!sp.length){S.loading=false;el("loadBar").style.display="none";lg("⚠ No ports selected — open + Add Ports and choose ports, or All");buildCombined();render();return}
const jobs=[];
for(const p of sp){
  if(p.direct){jobs.push({p,url:"/api/"+p.direct,tag:"PA"});if(p.sn)jobs.push({p,url:"/api/shipnext?pid="+p.id+"&pname="+encodeURIComponent(p.name),tag:"SN+"})}
  else if(p.sn)jobs.push({p,url:"/api/shipnext?pid="+p.id+"&pname="+encodeURIComponent(p.name),tag:"SN"});
  else jobs.push({p,url:"/api/port?vf="+p.vf+"&pid="+p.id+"&pname="+encodeURIComponent(p.name),tag:"VF"});
}
let done=0,tA=0;const total=jobs.length;
async function runJob(j){
  try{
    const r=await fetch(j.url,{signal:AbortSignal.timeout(45000)});
    const d=await r.json();
    if(d.error){S.errs.push(j.p.name+" ("+j.tag+"): "+d.error);lg("x "+j.p.name+": "+d.error)}
    if(d.vessels&&d.vessels.length){
      const have=new Set(S.live.filter(v=>v.portId===j.p.id&&v.imo).map(v=>v.imo));
      let n=0;
      d.vessels.forEach(v=>{
        if(j.tag==="SN+"&&v.imo&&have.has(v.imo))return;
        if(XMAP[v.flagCode])v.flagCode=XMAP[v.flagCode];
        v.portId=j.p.id;v.portName=j.p.name;S.live.push(v);n++;
      });
      tA+=d.added||0;lg("* "+j.p.name+": "+n+" ("+j.tag+")");
    }
  }catch(e){S.errs.push(j.p.name+" ("+j.tag+"): "+(e.name||e.message));lg("x "+j.p.name+": "+(e.name||e.message))}
  done++;el("loadTxt").textContent="Loading "+done+"/"+total;buildCombined();render();
}
// concurrency-limited parallel pool (4 at a time)
const queue=[...jobs];
await Promise.all(Array.from({length:Math.min(4,queue.length)},async()=>{
  while(queue.length){const j=queue.shift();await runJob(j)}
}));
await loadHistory();buildCombined();S.loading=false;el("loadBar").style.display="none";
lg("done: "+getF().length+" matched | "+S.live.length+" live | +"+tA+" new");
el("upd").textContent="Updated "+new Date().toLocaleTimeString("en-GB");render()}
const PSCQ={busy:false,q:[],tries:{}};
function pscStatus(imo){const p=S.psc[imo];if(!p||p==="loading"||p.error)return null;if(!p.last)return {k:"none",l:"No PSC 3y",c:"var(--blue)"};const m=(Date.now()-new Date(p.last.date+"T00:00:00").getTime())/(30.4375*864e5);if(m>12)return {k:"due",l:"PSC due",c:"var(--red)",m};if(m>=10)return {k:"window",l:"PSC window",c:"var(--amber)",m};return {k:"ok",l:"Not due",c:"var(--t3)",m}}
function pscCell(v){const i=v.imo;if(!i)return '<span style="color:var(--t3)">—</span>';const p=S.psc[i];if(p===undefined||p==="loading")return '<span style="color:var(--t3);font-size:10px" title="Checking THETIS…">…</span>';if(p.error)return '<span title="THETIS lookup failed ('+esc(p.error)+')" style="color:var(--t3);font-size:10px">n/a</span>';const s=pscStatus(i),L=p.last;let tip=L?("Last PSC: "+L.date.slice(8,10)+"/"+L.date.slice(5,7)+"/"+L.date.slice(0,4)+" · "+L.port+" · "+L.defs+" deficienc"+(L.defs==1?"y":"ies")+" · "+L.type+" ("+Math.floor(s.m)+" months ago)"):"No Paris MoU inspection in the last 3 years";tip+=" | 3 y: "+p.count+" inspection(s), "+p.detentions+" detention(s). Estimate from last inspection date only — ship risk profile is not public.";const mis=L&&L.flag&&v.flagCode&&L.flag!==v.flagCode;if(mis)tip+=" | THETIS flag at last inspection: "+L.flag+(L.flagName?" ("+L.flagName+")":"")+" ≠ list flag "+v.flagCode;return '<span title="'+esc(tip)+'" style="display:inline-block;padding:2px 7px;border-radius:9px;font-size:10px;font-weight:700;white-space:nowrap;cursor:help;color:'+s.c+';border:1px solid '+s.c+'">'+s.l+'</span>'+(mis?'<div title="'+esc(tip)+'" style="font-size:9px;color:var(--amber);font-weight:600;white-space:nowrap;cursor:help">⚠ THETIS: '+L.flag+'</div>':'')}
function pscQueue(list){list.forEach(v=>{const i=v.imo;if(i&&/^\d{7}$/.test(i)&&!(i in S.psc)&&!PSCQ.q.includes(i))PSCQ.q.push(i)});pscRun()}
async function pscRun(){if(PSCQ.busy)return;PSCQ.busy=true;try{while(PSCQ.q.length){const batch=[...new Set(PSCQ.q)].slice(0,150);PSCQ.q=PSCQ.q.filter(i=>!batch.includes(i));batch.forEach(i=>{if(!(i in S.psc))S.psc[i]="loading"});let d;try{const r=await fetch("/api/psc?imos="+batch.join(","),{signal:AbortSignal.timeout(30000)});d=await r.json()}catch(e){d={results:{},pending:batch,errors:{}};await new Promise(r=>setTimeout(r,4000))}Object.entries(d.results||{}).forEach(([i,s])=>{S.psc[i]=s});Object.entries(d.errors||{}).forEach(([i,e])=>{S.psc[i]={error:e}});pscRender();const pend=(d.pending||[]).filter(i=>S.psc[i]==="loading");pend.forEach(i=>{PSCQ.tries[i]=(PSCQ.tries[i]||0)+1;if(PSCQ.tries[i]>80)S.psc[i]={error:"timeout"}});const again=pend.filter(i=>S.psc[i]==="loading");if(again.length){PSCQ.q.push(...again);await new Promise(r=>setTimeout(r,3000))}}}finally{PSCQ.busy=false;pscRender()}}
async function pscEnsure(imos,ms){pscQueue(imos.map(i=>({imo:i})));const t0=Date.now();while(imos.some(i=>!(i in S.psc)||S.psc[i]==="loading")&&Date.now()-t0<ms)await new Promise(r=>setTimeout(r,500))}
function etaDay(v){if(v.etaISO){const d=new Date(v.etaISO);if(!isNaN(d))return d.toLocaleDateString("en-GB",{day:"2-digit",month:"short"})}return String(v.eta||v.lastETA||"TBC").replace(/(,|\s+at)?\s*\d{1,2}:\d{2}.*$/,"").trim()||"TBC"}
let pscT=null;function pscRender(){clearTimeout(pscT);pscT=setTimeout(render,250)}
function getF(skipPsc){const cut=new Date(Date.now()-2*864e5).toISOString();return S.combined.filter(v=>{const ref=v.etdISO||v.etaISO;if(S.hidePast&&ref&&ref<cut)return false;const fc=v.flagCode||"";if(S.flags.length>0&&!S.flags.includes(fc)&&!S.flags.includes(v.flagPA||""))return false;const t=v.type||"";if(S.ft!=="all"&&!t.toLowerCase().includes(S.ft.toLowerCase()))return false;if(S.src==="live"&&v._src!=="live")return false;if(S.src==="db"&&v._src!=="db")return false;const pid=v.portId||"";if(S.ports.length>0&&pid&&!S.ports.includes(pid))return false;if(S.q){const s=S.q.toLowerCase();if(!(v.name||"").toLowerCase().includes(s)&&!(v.imo||"").includes(s))return false}if(S.pscOnly&&!skipPsc){const st=pscStatus(v.imo);if(!st||(st.k!=="due"&&st.k!=="window"))return false}return true})}
function getS(a){const s=S.sb,d=S.sd;return[...a].sort((x,y)=>{let c=0;if(s==="eta")c=(x.etaISO||"9999").localeCompare(y.etaISO||"9999");else if(s==="name")c=(x.name||"").localeCompare(y.name||"");else if(s==="flag")c=(x.flagCode||"").localeCompare(y.flagCode||"");else if(s==="type")c=(x.type||"").localeCompare(y.type||"");else if(s==="port")c=(x.portName||"").localeCompare(y.portName||"");else if(s==="gt")c=(x.gt||0)-(y.gt||0);else if(s==="dwt")c=(x.dwt||0)-(y.dwt||0);return d==="asc"?c:-c})}
function render(){const f=getF(),so=getS(f);
const ep=el("errPanel");if(ep){if(S.errs.length){ep.style.display="block";ep.innerHTML="&#9888; Failed: "+S.errs.slice(0,6).join(" | ")+(S.errs.length>6?" (+"+(S.errs.length-6)+" more)":"")}else ep.style.display="none"}
const hc=el("hpChk");if(hc)hc.checked=S.hidePast;const pc=el("pscChk");if(pc)pc.checked=S.pscOnly;pscQueue(S.pscOnly?getS(getF(true)):so);el("stats").innerHTML=[{l:"Matched",v:f.length,c:"var(--blue)"},{l:"Live Today",v:f.filter(v=>v._src==="live").length,c:"var(--green)"},{l:"History",v:f.filter(v=>v._src==="db").length,c:"#aa88cc"},{l:"Direct PA",v:f.filter(v=>["ESBIO","ESMRN","ESAVS","ESVIL","ESTAN"].includes(v.portId)&&v._src==="live").length,c:"var(--amber)"},{l:"VesselFinder",v:f.filter(v=>!["ESBIO","ESMRN","ESAVS","ESVIL","ESTAN"].includes(v.portId)&&v._src==="live").length,c:"var(--blue)"}].map(s=>'<div class="card"><div class="card-label">'+s.l+'</div><div class="card-value" style="color:'+s.c+'">'+s.v+'</div></div>').join("");
el("sP").innerHTML=S.ports.map(pid=>{const p=PORTS.find(x=>x.id===pid);if(!p)return"";const c=f.filter(v=>v.portId===pid).length;return '<button class="chip active" onclick="tP(\''+pid+'\')">'+(p.bcn||p.direct?'🌟 ':'')+p.name+' <span class="badge">'+c+'</span></button>'}).join("")||"<em style='font-size:11px;color:var(--t3)'>Select ports</em>";el("pC").textContent=S.ports.length;
  // Flag toggle chips with live counts
  const fc_counts={MT:0,LR:0,MH:0,HK:0};S.combined.forEach(v=>{if(fc_counts[v.flagCode]!==undefined)fc_counts[v.flagCode]++});
  const FL3=FLAGS;
  if(el("sF"))el("sF").innerHTML=FLAGS.map(f=>'<button class="chip '+(S.flags.includes(f.c)?"active":"")+'" onclick="tF(\''+f.c+'\')"><span style="font-size:13px">'+f.e+'</span> '+f.n+' <span class="badge">'+fc_counts[f.c]+'</span></button>').join("");
// flags always MT/LR/MH - no dynamic rendering needed
const selCount=[...S.sel].filter(k=>f.some(v=>vKey(v)===k)).length;el("selBar").style.display=selCount>0?"flex":"none";el("selCount").textContent=selCount;
const cols=[{k:"sel",l:"☐",x:1},{k:"eta",l:"ETA"},{k:"name",l:"Vessel"},{k:"flag",l:"Flag"},{k:"type",l:"Type"},{k:"port",l:"Port"},{k:"origin",l:"From"},{k:"gt",l:"GT"},{k:"dwt",l:"DWT"},{k:"psc",l:"PSC",x:1},{k:"lnk",l:"🔗",x:1}];el("tH").innerHTML="<tr>"+cols.map(c=>{const is=S.sb===c.k,ar=is?(S.sd==="asc"?" ↑":" ↓"):"",oc=c.x?"":'onclick="hs(\''+c.k+'\')"';return '<th class="'+(is?'sorted':'')+'" '+oc+'>'+c.l+ar+'</th>'}).join("")+"</tr>";
if(!so.length){el("tB").innerHTML='<tr><td colspan="11" class="empty-msg">'+(S.loading?"Fetching...":S.pscOnly&&(PSCQ.busy||PSCQ.q.length)?"Checking PSC history in THETIS… (1 vessel / 2 s)":S.ports.length?"No vessels match.":"No ports selected — open <b>+ Add Ports</b> and choose ports, or <b>All</b>.")+"</td></tr>";return}
el("tB").innerHTML=so.map(v=>{const imo=v.imo||"",nm=v.name||"",fc=v.flagCode||"",fn=v.flagName||"";const eta=v.eta||v.lastETA||"";const isLive=v._src==="live";const vk=vKey(v).replace(/'/g,"\\'");const checked=S.sel.has(vKey(v))?"checked":"";const vfLnk=imo?'<a href="https://www.vesselfinder.com/vessels/details/'+imo+'" target="_blank" title="VesselFinder">🚢</a>':'<a href="https://www.vesselfinder.com/vessels?name='+encodeURIComponent(nm)+'" target="_blank" title="Search on VesselFinder">🔍</a>';const eqLnk=imo?' <a href="https://www.equasis.org/EquasisWeb/restricted/ShipInfo?fs=Search&P_IMO='+imo+'" target="_blank" title="Equasis (login required) — ISM manager, owner, PSC history">🏢</a>':'';const lnk=vfLnk+eqLnk;return '<tr class="'+(isLive?"":"stale")+'"><td><input type="checkbox" class="ck" '+checked+' onchange="toggleSel(\''+vk+'\')"></td><td style="font-size:11px;font-family:var(--m);color:'+(isLive?"var(--amber)":"var(--t3)")+';white-space:nowrap">'+(v.etaISO?shortDate(v.etaISO):(eta||"—"))+'</td><td><div style="font-weight:600;color:var(--t1);font-size:12px">'+reqBtn(v)+nm+"</div>"+(imo?'<div style="font-size:10px;color:var(--t3);font-family:var(--m)">IMO '+imo+"</div>":"")+'</td><td style="white-space:nowrap"><span style="font-size:14px">'+flagEmoji(fc)+'</span> <span style="font-size:11px;color:var(--t2)">'+fc+'</span>'+(v.flagPA&&v.flagPA!==fc?' <span title="'+(v.flagNote||"")+' - check Equasis" style="color:var(--amber);font-size:10px;font-weight:600">⚠ port: '+v.flagPA+'</span>':'')+'<div style="font-size:9px;color:var(--t3)">'+fn+'</div></td><td style="font-size:11px;color:var(--t2)">'+(v.type||"—")+'</td><td style="font-size:11px;color:var(--t2);font-weight:600">'+(v.portName||"—")+'</td><td style="font-size:10px;color:var(--t3)">'+(v.origin||"—")+'</td><td style="font-size:11px;font-family:var(--m);color:var(--t2)">'+(v.gt?v.gt.toLocaleString():"—")+'</td><td style="font-size:11px;font-family:var(--m);color:var(--t2)">'+(v.dwt?v.dwt.toLocaleString():"—")+'</td><td>'+pscCell(v)+'</td><td>'+lnk+"</td></tr>"}).join("")}
function loadReq(){let r={};try{r=JSON.parse(localStorage.getItem("fsi_req")||"{}")||{}}catch(e){r={}}const cut=Date.now()-45*864e5;for(const k in r)if(!r[k]||!(r[k].ts>=cut))delete r[k];return r}
function saveReq(){try{localStorage.setItem("fsi_req",JSON.stringify(S.req))}catch(e){}}
function reqKey(v){return (v.imo||("N_"+normKey(v.name)))+"|"+(v.portId||"")}
function toggleReq(k){S.req=loadReq();if(S.req[k])delete S.req[k];else S.req[k]={ts:Date.now()};saveReq();render()}
function reqBtn(v){const k=reqKey(v),r=S.req[k],f=t=>new Date(t).toLocaleDateString("en-GB",{day:"2-digit",month:"short"});if(r&&r.ts>=Date.now()-45*864e5)return '<button onclick="toggleReq(\''+k+'\')" title="Request sent '+f(r.ts)+' for this port call · auto-clears '+f(r.ts+45*864e5)+' · click to undo" style="cursor:pointer;font-size:9px;font-weight:700;padding:1px 6px;margin-right:6px;border-radius:9px;border:1px solid var(--green);color:var(--green);background:transparent;vertical-align:1px">✓ Req '+f(r.ts)+'</button>';return '<button onclick="toggleReq(\''+k+'\')" title="Mark as already requested (this vessel at this port; clears after 45 days)" style="cursor:pointer;font-size:11px;padding:0 4px;margin-right:6px;border-radius:5px;border:1px solid var(--brd2);color:var(--t3);background:transparent;vertical-align:1px">✉</button>'}
function toggleSel(k){if(S.sel.has(k))S.sel.delete(k);else S.sel.add(k);render()}
function clearSel(){S.sel.clear();render()}
async function genCombinedReq(){try{const f=getF();const selected=f.filter(v=>S.sel.has(vKey(v)));if(!selected.length)return alert("No vessels selected");const need=selected.map(v=>v.imo).filter(i=>/^\d{7}$/.test(i||""));const pending=()=>need.some(i=>!(i in S.psc)||S.psc[i]==="loading");const modal=document.createElement("div");const build=checking=>{const pscUnknown=checking?0:selected.filter(v=>v.imo&&!pscStatus(v.imo)).length;const byFlag={};selected.forEach(v=>{const fc=v.flagCode||"??";if(!byFlag[fc])byFlag[fc]=[];byFlag[fc].push(v)});let html="";for(const[fc,vessels]of Object.entries(byFlag)){const admin=flagAdmin[fc]||{name:"Flag Admin ("+fc+")",email:"[email]",dept:"Maritime Safety"};const subject="Vessel attendance opportunity — "+fc+" flagged vessels";const vesselList=vessels.map(v=>"* "+v.name.toUpperCase()+(v.imo?" - IMO "+v.imo:"")+" - "+(v.portName||"TBC")+" - ETA "+etaDay(v)+((pscStatus(v.imo)||{}).k==="due"?" - due to Paris MOU PSC":"")).join("\n");const body="Good day,\n\nPlease be informed that the following vessels are scheduled to one of ports within my coverage, in case needed it could be a good opportunity to arrange attendance:\n\n"+vesselList+"\n\nBest regards";html+='<div style="margin-bottom:20px;padding:16px;background:var(--bg);border:1px solid var(--brd);border-radius:7px"><h3 style="color:var(--t1);font-size:13px;margin:0 0 8px 0">'+flagEmoji(fc)+" "+admin.name+" — "+vessels.length+' vessel(s)</h3><div style="font-size:10px;color:var(--t3);margin-bottom:4px">To: <span style="color:var(--blue);font-family:var(--m)">'+admin.email+'</span></div><pre id="body_'+fc+'" style="font-size:11px;color:var(--t1);font-family:var(--s);padding:10px;background:#050a12;border:1px solid var(--brd);border-radius:4px;white-space:pre-wrap;line-height:1.6;max-height:250px;overflow-y:auto;user-select:all">'+body+'</pre><div style="display:flex;gap:8px;margin-top:8px"><button class="btn btn-primary" onclick="navigator.clipboard.writeText(document.getElementById(\'body_'+fc+"').textContent);this.textContent='✓ Copied!'\">📋 Copy</button><a class=\"btn\" href=\"mailto:"+admin.email+"?subject="+encodeURIComponent(subject)+"&body="+encodeURIComponent(body)+"\" style=\"text-decoration:none\">📧 Email</a></div></div>"}return '<div style="background:var(--bg2);border:1px solid var(--brd2);border-radius:10px;padding:20px;max-width:750px;width:100%;max-height:90vh;overflow-y:auto"><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px"><h2 style="color:var(--t1);font-size:15px;margin:0">📧 Inspection Requests — '+selected.length+' vessels'+(checking?' <span style="font-size:10px;color:var(--t3);font-weight:400">· ⏳ checking PSC status…</span>':pscUnknown?' <span style="font-size:10px;color:var(--amber);font-weight:400">· PSC status unknown for '+pscUnknown+' — no "due" note added</span>':'')+'</h2><button class="btn" onclick="this.closest(\'div[style*=fixed]\').remove()" style="font-size:16px;padding:2px 8px">✕</button></div>'+html+"</div>"};modal.style.cssText="position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.85);z-index:999;display:flex;align-items:center;justify-content:center;padding:20px";modal.onclick=e=>{if(e.target===modal)modal.remove()};modal.innerHTML=build(pending());document.body.appendChild(modal);if(pending()){await pscEnsure(need,20000);if(modal.isConnected)modal.innerHTML=build(false)}}catch(e){console.error(e);alert("Combined request failed: "+(e&&e.message||e))}}
function tP(id){const i=S.ports.indexOf(id);if(i>=0)S.ports.splice(i,1);else S.ports.push(id);sv();render();if(S.po.port)rPP(el("pS")?.value||"")}
function tF(c){const i=S.flags.indexOf(c);if(i>=0)S.flags.splice(i,1);else S.flags.push(c);sv();render()}
function tR(r){const ids=PORTS.filter(p=>p.region===r).map(p=>p.id);const all=ids.every(id=>S.ports.includes(id));if(all)S.ports=S.ports.filter(id=>!ids.includes(id));else ids.forEach(id=>{if(!S.ports.includes(id))S.ports.push(id)});sv();render();rPP(el("pS")?.value||"")}
function tPicker(t){S.po[t]=!S.po[t];el(t+"Picker").style.display=S.po[t]?"block":"none";el(t+"PickerBtn").textContent=S.po[t]?"Close ✕":"+ "+(t==="port"?"Add Ports":"Manage Flags");if(S.po[t])t==="port"?rPP():rFP()}
function hs(c){if(S.sb===c)S.sd=S.sd==="asc"?"desc":"asc";else{S.sb=c;S.sd="asc"}render()}
function rPP(s=""){const regs=[...new Set(PORTS.map(p=>p.region))];s=(s||"").toLowerCase();el("rBar").innerHTML='<button class="region-btn" style="color:var(--green)" onclick="S.ports=PORTS.map(p=>p.id);sv();render();rPP()">All</button><button class="region-btn" style="color:var(--red)" onclick="S.ports=[];sv();render();rPP()">None</button>'+regs.map(r=>'<button class="region-btn '+(PORTS.filter(p=>p.region===r).every(p=>S.ports.includes(p.id))?"active":"")+'" onclick="tR(\''+r+'\')">'+r+"</button>").join("");let h="";regs.forEach(r=>{const rp=PORTS.filter(p=>p.region===r&&(!s||p.name.toLowerCase().includes(s)));if(!rp.length)return;h+='<div class="region-group"><div class="region-group-label">'+r+'</div><div class="chips-wrap">'+rp.map(p=>'<button class="chip '+(S.ports.includes(p.id)?"active":"")+'" onclick="tP(\''+p.id+'\')">'+(p.bcn||p.direct?"🌟 ":"")+p.name+"</button>").join("")+"</div></div>"});el("pPL").innerHTML=h}
function rFP(s=""){s=(s||"").toLowerCase();el("fPL").innerHTML=FLAGS.filter(f=>!s||f.n.toLowerCase().includes(s)).map(f=>'<button class="chip '+(S.flags.includes(f.c)?"active":"")+'" onclick="tF(\''+f.c+'\')"><span style="font-size:13px">'+f.e+"</span> "+f.n+"</button>").join("")}
// --- v3.12.0: ISM manager inquiry ---------------------------------------
const SIG="Capt. Gitlevych Illya\nFlag State Inspector / Auditor\ninfo@ironsea.es · +34 603 730 040 (WhatsApp)\nLinkedIn: https://www.linkedin.com/in/gitlevych/";
const MYFLAGS=["MT","LR","MH","HK"];
const MONTHS_EN=["January","February","March","April","May","June","July","August","September","October","November","December"];
let _MI={};
function esc(x){return String(x==null?"":x).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function fmtDay(iso){if(!iso)return "TBC";const d=new Date(iso);if(isNaN(d.getTime()))return "TBC";return d.getDate()+" "+MONTHS_EN[d.getMonth()]}
function loadManagers(){return fetch("/api/managers").then(r=>r.json()).then(d=>{S.mgr=d.managers||{}}).catch(()=>{S.mgr=S.mgr||{}})}
function mgrBody(vs,contact){
 const one=vs.length===1;
 const lead=one?("I understand "+vs[0].name+(vs[0].imo?" (IMO "+vs[0].imo+")":"")+" is due in "+(vs[0].portName||"port")+" on "+fmtDay(vs[0].etaISO)+"."):
   ("I understand the following vessels under your management are due in my area:\n\n"+vs.map(v=>"• "+v.name+(v.imo?" (IMO "+v.imo+")":"")+" — "+(v.portName||"TBC")+" — "+fmtDay(v.etaISO)).join("\n"));
 return (contact?("Dear "+contact):"Dear Sirs")+",\n\n"+lead+"\n\nI'm a Flag State Inspector and qualified ISM/ISPS/MLC internal auditor, based in Gijón and authorised by Liberia, the Marshall Islands and Malta. I can offer a pre-PSC inspection and/or internal audit "+(one?"while she's":"while they are")+" in port, attending directly with no travel time or cost involved.\n\nHappy to send a quotation once I know which service would be useful.\n\nBest regards,\n\n"+SIG}
function mgrSubject(vs){return vs.length===1?("Pre-PSC inspection / ISM internal audit — "+vs[0].name+", "+(vs[0].portName||"")+", "+fmtDay(vs[0].etaISO)):("Pre-PSC inspection / ISM internal audit — "+vs.length+" vessels, northern Spain")}
function miCard(g,i){
 const m=g.m||{},vs=g.vs,v0=vs[0],body=mgrBody(vs,m.contact||""),subj=mgrSubject(vs);
 const conf=vs.filter(v=>MYFLAGS.includes(v.flagCode||""));
 const cw=conf.length?'<div style="margin:6px 0;padding:6px 9px;background:#2a2210;border:1px solid #5a4a10;border-radius:4px;font-size:10px;color:var(--amber)">⚠ '+conf.map(v=>esc(v.name)+" ("+esc(v.flagCode)+")").join(", ")+' — you hold FSI authority for this flag. Logging marks it declarable.</div>':"";
 let head="",form="";
 if(m.ism){
  const vb=m.verified?'<span style="color:var(--green)">✓ verified</span>':'<span style="color:var(--amber)">⚠ unverified'+(m.source?" ("+esc(m.source)+")":"")+'</span>';
  head='<h3 style="color:var(--t1);font-size:13px;margin:0 0 4px 0">🏢 '+esc(m.ism)+" — "+vs.length+' vessel(s)</h3><div style="font-size:10px;color:var(--t3);margin-bottom:4px">'+vb+(m.owner?' · owner: '+esc(m.owner):"")+(m.phone?' · ☎ '+esc(m.phone):"")+'</div><div style="font-size:10px;color:var(--t3);margin-bottom:4px">To: '+(m.ismEmail?'<span style="color:var(--blue);font-family:var(--m)">'+esc(m.ismEmail)+"</span>":'<span style="color:var(--red)">no email on file</span> — <a href="https://www.google.com/search?q='+encodeURIComponent(m.ism+" contact DPA email")+'" target="_blank">find contact</a> · <a href="https://www.google.com/search?q='+encodeURIComponent(m.ism+" linkedin")+'" target="_blank">LinkedIn</a>')+"</div>"+(m.notes?'<div style="font-size:10px;color:var(--t2);margin-bottom:6px;padding:6px 8px;background:#0c1520;border:1px solid var(--brd);border-radius:4px;line-height:1.5">'+esc(m.notes)+"</div>":"");
 }else{
  const nm=encodeURIComponent(v0.name||""),imo=v0.imo||"";
  head='<h3 style="color:var(--t1);font-size:13px;margin:0 0 6px 0">❓ Manager unknown — '+esc(v0.name)+(imo?" (IMO "+esc(imo)+")":"")+'</h3><div style="font-size:10px;color:var(--t3);margin-bottom:6px">Look it up, then paste it in — stored permanently against this IMO.<br>1. <a href="https://www.google.com/search?q='+nm+'+ISM+manager" target="_blank">Google “'+esc(v0.name)+' ISM manager”</a> → gives the ISM company<br>2. <a href="https://www.google.com/search?q='+nm+'+ISM+manager+site:magicport.ai" target="_blank">MagicPort</a> · '+(imo?'<a href="https://www.equasis.org/EquasisWeb/restricted/ShipInfo?fs=Search&P_IMO='+imo+'" target="_blank">Equasis (authoritative)</a>':"<i>no IMO — Equasis unavailable</i>")+'<br>3. Then search the company name for its contact page.</div>';
  form='<div style="display:grid;grid-template-columns:1fr 1fr;gap:5px;margin:7px 0"><input class="input" id="mi_ism_'+i+'" placeholder="ISM manager company *"><input class="input" id="mi_em_'+i+'" placeholder="ISM manager email"><input class="input" id="mi_ct_'+i+'" placeholder="Contact person (optional)"><input class="input" id="mi_ow_'+i+'" placeholder="Registered owner (optional)"></div><label style="font-size:10px;color:var(--t3);display:flex;align-items:center;gap:5px;margin-bottom:6px"><input type="checkbox" id="mi_vf_'+i+'" style="accent-color:var(--blue)"> Read off Equasis / the company’s own site (verified)</label><button class="btn btn-green" onclick="miSave('+i+')">💾 Save manager</button>';
 }
 const acts=m.ism?'<div style="display:flex;gap:8px;margin-top:8px;align-items:center;flex-wrap:wrap"><button class="btn btn-primary" onclick="navigator.clipboard.writeText(document.getElementById(\'mi_body_'+i+'\').textContent);this.textContent=\'✓ Copied!\'">📋 Copy</button>'+(m.ismEmail?'<a class="btn" href="mailto:'+esc(m.ismEmail)+"?subject="+encodeURIComponent(subj)+"&body="+encodeURIComponent(body)+'" style="text-decoration:none">📧 Email</a>':"")+'<button class="btn btn-amber" onclick="miLog('+i+')">✓ Log as sent</button><span id="milog_'+i+'" style="font-size:10px;color:var(--t3)"></span></div>':"";
 return '<div style="margin-bottom:18px;padding:14px;background:var(--bg);border:1px solid var(--brd);border-radius:7px">'+head+cw+form+(m.ism?'<pre id="mi_body_'+i+'" style="font-size:11px;color:var(--t1);font-family:var(--s);padding:10px;background:#050a12;border:1px solid var(--brd);border-radius:4px;white-space:pre-wrap;line-height:1.6;max-height:260px;overflow-y:auto;user-select:all">'+esc(body)+"</pre>":"")+acts+"</div>"}
function genManagerInquiry(){
 const sel=getF().filter(v=>S.sel.has(vKey(v)));
 if(!sel.length)return alert("No vessels selected");
 S.mgr=S.mgr||{};
 const groups={};
 sel.forEach(v=>{const m=S.mgr[v.imo||""]||{};const k=m.ism?("M:"+m.ism):("U:"+vKey(v));if(!groups[k])groups[k]={m:m,vs:[]};groups[k].vs.push(v)});
 const gs=Object.values(groups);_MI={};gs.forEach((g,i)=>{_MI[i]=g});
 const known=gs.filter(g=>g.m&&g.m.ism).length;
 const html=gs.map((g,i)=>miCard(g,i)).join("");
 const old=document.getElementById("miModal");if(old)old.remove();
 const modal=document.createElement("div");modal.id="miModal";
 modal.style.cssText="position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.85);z-index:999;display:flex;align-items:center;justify-content:center;padding:20px";
 modal.onclick=e=>{if(e.target===modal)modal.remove()};
 modal.innerHTML='<div style="background:var(--bg2);border:1px solid var(--brd2);border-radius:10px;padding:20px;max-width:780px;width:100%;max-height:90vh;overflow-y:auto"><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px"><h2 style="color:var(--t1);font-size:15px;margin:0">🏢 Manager Inquiries — '+sel.length+" vessel(s), "+known+" of "+gs.length+' with a manager on file</h2><button class="btn" onclick="document.getElementById(\'miModal\').remove()" style="font-size:16px;padding:2px 8px">✕</button></div>'+html+"</div>";
 document.body.appendChild(modal)}
function miSave(i){
 const g=_MI[i],v=g.vs[0],imo=v.imo||"";
 if(!/^\d{7}$/.test(imo))return alert("This vessel has no IMO, so a manager cannot be stored against it.");
 const ism=el("mi_ism_"+i).value.trim();if(!ism)return alert("ISM manager company is required.");
 const ver=el("mi_vf_"+i).checked;
 const qs="imo="+imo+"&ism="+encodeURIComponent(ism)+"&email="+encodeURIComponent(el("mi_em_"+i).value.trim())+"&contact="+encodeURIComponent(el("mi_ct_"+i).value.trim())+"&owner="+encodeURIComponent(el("mi_ow_"+i).value.trim())+"&source="+encodeURIComponent(ver?"equasis/company site":"manual")+"&verified="+(ver?"1":"0");
 fetch("/api/savemanager?"+qs).then(r=>r.json()).then(d=>{if(!d.saved){alert("Rejected — check the email format.");return}S.mgr[imo]=d.manager;genManagerInquiry()}).catch(e=>alert("Save failed: "+e))}
function miLog(i){
 const g=_MI[i],m=g.m||{};
 Promise.all(g.vs.map(v=>fetch("/api/logoutreach?imo="+encodeURIComponent(v.imo||"")+"&vessel="+encodeURIComponent(v.name||"")+"&fc="+encodeURIComponent(v.flagCode||"")+"&port="+encodeURIComponent(v.portName||"")+"&manager="+encodeURIComponent(m.ism||"")+"&email="+encodeURIComponent(m.ismEmail||"")).then(r=>r.json())))
  .then(rs=>{el("milog_"+i).textContent="✓ logged "+rs.length+" (recusal log: "+(rs[rs.length-1]||{}).entries+")"})
  .catch(e=>{el("milog_"+i).textContent="log failed: "+e})}
function exportCSV(){const d=getS(getF());const h=["ETA","Vessel","IMO","Flag","Flag Name","Type","Port","From","To","GT","DWT","LOA","Agent","Line","VesselFinder","Equasis","PSC status","Last PSC","PSC port","PSC deficiencies"];const rows=d.map(v=>[v.eta||v.lastETA||"",v.name,v.imo,v.flagCode,v.flagName||"",v.type||"",v.portName||"",v.origin||"",v.dest||"",v.gt||"",v.dwt||"",v.loa||"",v.agent||"",v.line||"",v.imo?"https://www.vesselfinder.com/vessels/details/"+v.imo:"",v.imo?"https://www.equasis.org/EquasisWeb/restricted/ShipInfo?fs=Search&P_IMO="+v.imo:"",(pscStatus(v.imo)||{}).l||"",(((S.psc[v.imo]||{}).last)||{}).date||"",(((S.psc[v.imo]||{}).last)||{}).port||"",(((S.psc[v.imo]||{}).last)||{}).defs??""]);const csv_data=[h,...rows].map(r=>r.map(c=>'"'+String(c||"").replace(/"/g,'""')+'"').join(",")).join("\n");const a=document.createElement("a");a.href=URL.createObjectURL(new Blob(["\ufeff"+csv_data],{type:"text/csv;charset=utf-8"}));a.download="fsi-arrivals-"+new Date().toISOString().slice(0,10)+".csv";a.click()}
S.mgr={};loadManagers();render();fetchAll();
setInterval(()=>{fetch("/api/ping").catch(()=>{})},600000);
setInterval(()=>{if(!S.loading)fetchAll()},1800000);
</script></body></html>"""


if __name__ == "__main__":
    db = load_db()
    mgr = load_managers()
    start_resolver()
    threading.Thread(target=_warm_loop, daemon=True, name="psc-warm").start()
    server = ThreadedHTTPServer((HOST, PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"""
+===========================================================+
   FSI Vessel Arrival Monitor v{VERSION}
   Bilbao PA + Marin PA + ShipNext + VesselFinder
   Flags tracked: {' / '.join(TRACKED_FLAGS)}

   Dashboard : {url}
   Database  : {DB_FILE}
   Tracked   : {len(db.get('vessels', {}))} vessels, {len(db.get('flags', {}))} cached flags
   Managers  : {len(mgr)} vessels with ISM manager on file
   Binding   : {HOST}:{PORT}
+===========================================================+
""", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("shutting down, flushing DB...")
        save_db()
        server.server_close()
