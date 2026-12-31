"""Anmerkungen, Leseposition und PDF je Person."""

import json
import os
import threading
import time

S = None
log = None
ABS_URL = None
PDF_DIENST = None
MEDIEN = "/media"
PFADE = {"/ebooks": "ebooks"}
ARTEN = {"pdf-zeichnung", "pdf-markierung", "pdf-notiz", "epub-markierung", "lesezeichen"}
MAX_ANMERKUNG = 4 << 20
ALT_TAGE = 30
_token_cache = {}
_laufend = {}
_laufend_sperre = threading.Lock()
_rev_sperre = threading.Lock()


def start(server_modul):
    global S, log, ABS_URL, PDF_DIENST, MEDIEN
    S, log = server_modul, server_modul.log
    cfg = S.CONFIG
    if not cfg.get("abs_url"):
        log.info("Lesen: Audiobookshelf nicht konfiguriert")
        return
    ABS_URL = cfg["abs_url"].rstrip("/")
    PDF_DIENST = cfg.get("buch_pdf_url", "http://buch-pdf:8000").rstrip("/")
    MEDIEN = os.environ.get("LESEN_MEDIEN", MEDIEN)
    PFADE.update(cfg.get("abs_pfade", {}))
    with S.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS buch_anmerkung (benutzer TEXT, id TEXT, buch TEXT, daten TEXT,
                     geaendert REAL, geloescht INTEGER, rev INTEGER, gespeichert REAL, PRIMARY KEY (benutzer, id))""")
        c.execute("CREATE INDEX IF NOT EXISTS buch_anmerkung_rev ON buch_anmerkung (benutzer, buch, rev)")
        c.execute("CREATE TABLE IF NOT EXISTS buch_anmerkung_alt (benutzer TEXT, id TEXT, daten TEXT, ersetzt REAL)")
        c.execute("""CREATE TABLE IF NOT EXISTS buch_position (benutzer TEXT, buch TEXT, art TEXT, position TEXT,
                     geaendert REAL, PRIMARY KEY (benutzer, buch, art))""")
    log.info("Lesen bereit (PDF-Dienst %s)", PDF_DIENST)


def bereit():
    return ABS_URL is not None


def person(token):
    zeit, p = _token_cache.get(token, (0, None))
    if p and time.time() - zeit < 600:
        return p
    try:
        r = S.http.get(f"{ABS_URL}/api/me", headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return None
        p = {"name": r.json()["username"], "token": token}
    except Exception:
        return None
    if len(_token_cache) > 200:
        _token_cache.clear()
    _token_cache[token] = (time.time(), p)
    return p


def zustaendig(pfad):
    return pfad in ("/buecher/anmerkungen", "/buecher/position", "/buecher/pdf")


def _zeile(r):
    a = json.loads(r["daten"])
    a["rev"] = r["rev"]
    a["geloescht"] = bool(r["geloescht"])
    return a


def anmerkungen(p, buch, seit):
    with S.db() as c:
        rows = c.execute("SELECT daten, rev, geloescht FROM buch_anmerkung WHERE benutzer=? AND buch=? AND rev>? "
                         "ORDER BY rev", (p["name"], buch, seit)).fetchall()
        rev = c.execute("SELECT COALESCE(MAX(rev), 0) FROM buch_anmerkung WHERE benutzer=? AND buch=?",
                        (p["name"], buch)).fetchone()[0]
    return 200, {"rev": max(rev, seit), "anmerkungen": [_zeile(r) for r in rows]}


def anmerkungen_speichern(p, body):
    buch = str(body.get("buch") or "")
    liste = body.get("aenderungen")
    if not buch or not isinstance(liste, list) or len(liste) > 2000:
        return 400, {"meldung": "Buch oder Änderungen fehlen."}
    ergebnis = []
    jetzt = time.time()
    with _rev_sperre, S.db() as c:
        rev = c.execute("SELECT COALESCE(MAX(rev), 0) FROM buch_anmerkung WHERE benutzer=?", (p["name"],)).fetchone()[0]
        for a in liste:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("id") or "")
            if not aid or len(aid) > 200 or a.get("art") not in ARTEN or str(a.get("buch")) != buch:
                continue
            a.pop("rev", None)
            geloescht = bool(a.get("geloescht"))
            if geloescht:
                a["zeichnung"] = None
            daten = json.dumps(a, ensure_ascii=False, separators=(",", ":"))
            if len(daten) > MAX_ANMERKUNG:
                continue
            geaendert = float(a.get("geaendert") or jetzt)
            alt = c.execute("SELECT daten, rev, geloescht, geaendert FROM buch_anmerkung WHERE benutzer=? AND id=?",
                            (p["name"], aid)).fetchone()
            if alt and alt["geaendert"] > geaendert:
                ergebnis.append(_zeile(alt))
                c.execute("INSERT INTO buch_anmerkung_alt VALUES (?,?,?,?)", (p["name"], aid, daten, jetzt))
                continue
            if alt and not alt["geloescht"]:
                c.execute("INSERT INTO buch_anmerkung_alt VALUES (?,?,?,?)", (p["name"], aid, alt["daten"], jetzt))
            rev += 1
            c.execute("INSERT OR REPLACE INTO buch_anmerkung VALUES (?,?,?,?,?,?,?,?)",
                      (p["name"], aid, buch, daten, geaendert, int(geloescht), rev, jetzt))
            a["rev"], a["geloescht"] = rev, geloescht
            ergebnis.append(a)
        c.execute("DELETE FROM buch_anmerkung_alt WHERE ersetzt < ?", (jetzt - ALT_TAGE * 86400,))
        c.execute("DELETE FROM buch_anmerkung WHERE geloescht=1 AND gespeichert < ?", (jetzt - 90 * 86400,))
    gezeichnet = sum(1 for a in ergebnis if a.get("art") == "pdf-zeichnung")
    log.info("Anmerkungen %s/%s: %d gespeichert (%d Seiten Handschrift)", p["name"], buch[:8], len(ergebnis), gezeichnet)
    return 200, {"rev": rev, "anmerkungen": ergebnis}


def position(p, buch, art):
    with S.db() as c:
        r = c.execute("SELECT position, geaendert FROM buch_position WHERE benutzer=? AND buch=? AND art=?",
                      (p["name"], buch, art)).fetchone()
    return 200, {"position": r["position"] if r else None, "geaendert": r["geaendert"] if r else None}


def position_speichern(p, body):
    buch, art, pos = str(body.get("buch") or ""), body.get("art"), body.get("position")
    if not buch or art not in ("epub", "pdf") or not isinstance(pos, str) or len(pos) > 20000:
        return 400, {"meldung": "Ungültige Position."}
    geaendert = float(body.get("geaendert") or time.time())
    with S.db() as c:
        c.execute("""INSERT INTO buch_position VALUES (?,?,?,?,?)
                     ON CONFLICT (benutzer, buch, art) DO UPDATE SET position=excluded.position,
                     geaendert=excluded.geaendert WHERE excluded.geaendert >= buch_position.geaendert""",
                  (p["name"], buch, art, pos, geaendert))
    return 200, {"status": "ok"}


def _medienpfad(abs_pfad):
    for von, nach in PFADE.items():
        if abs_pfad.startswith(von.rstrip("/") + "/"):
            return nach.rstrip("/") + abs_pfad[len(von.rstrip("/")):]
    return None


def pdf(p, buch, fassung_app=None):
    if not buch or "/" in buch or ".." in buch:
        return 400, {"meldung": "Buch fehlt."}
    r = S.http.get(f"{ABS_URL}/api/items/{buch}", params={"expanded": 1},
                   headers={"Authorization": f"Bearer {p['token']}"})
    if r.status_code != 200:
        return 404, {"meldung": "Buch nicht gefunden."}
    ebook = (r.json().get("media") or {}).get("ebookFile") or {}
    quelle = _medienpfad((ebook.get("metadata") or {}).get("path") or "")
    if not quelle:
        return 404, {"meldung": "Zu diesem Buch gibt es kein E-Book."}
    if quelle.lower().endswith(".pdf"):
        pfad = os.path.join(MEDIEN, quelle)
        fassung = f"original-{int(os.path.getmtime(pfad)) if os.path.isfile(pfad) else 0}"
        return (304, {}) if fassung_app == fassung else ("datei", (pfad, fassung))
    ziel = f"ebooks-pdf/{buch}.pdf"
    pfad = os.path.join(MEDIEN, ziel)
    if os.path.isfile(pfad):
        meta = _meta(pfad)
        with _laufend_sperre:
            stand = _laufend.get(buch)
        fehlgeschlagen = stand and stand[1] and time.time() - stand[0] < 600
        if meta["einstellungen"] < _stand() and not fehlgeschlagen and not _hat_pdf_anmerkungen(buch):
            _starten(buch, quelle, ziel, p["name"], ersetzen=True)
            return 202, {"meldung": "Der Server bereitet eine bessere Fassung des PDFs vor"}
        fassung = f'{meta["einstellungen"]}-{meta["erzeugt"]}'
        return (304, {}) if fassung_app == fassung else ("datei", (pfad, fassung))
    with _laufend_sperre:
        stand = _laufend.get(buch)
        if stand and stand[1] and time.time() - stand[0] < 600:
            return 500, {"meldung": stand[1]}
    _starten(buch, quelle, ziel, p["name"])
    return 202, {"meldung": "Der Server wandelt das Buch in ein PDF um"}


def _meta(pfad):
    try:
        with open(pfad + ".json") as f:
            m = json.load(f)
        return {"einstellungen": int(m.get("einstellungen", 1)), "erzeugt": int(m.get("erzeugt", 0))}
    except (OSError, ValueError):
        return {"einstellungen": 1, "erzeugt": int(os.path.getmtime(pfad))}


_stand_cache = [0, 0.0]


def _stand():
    if time.time() - _stand_cache[1] > 600:
        try:
            _stand_cache[0] = int(S.http.get(f"{PDF_DIENST}/health", timeout=5).json().get("einstellungen", 1))
        except Exception:
            _stand_cache[0] = 0
        _stand_cache[1] = time.time()
    return _stand_cache[0]


def _hat_pdf_anmerkungen(buch):
    with S.db() as c:
        return c.execute("SELECT 1 FROM buch_anmerkung WHERE buch=? AND geloescht=0 AND "
                         "json_extract(daten, '$.art') IN ('pdf-zeichnung', 'pdf-markierung', 'pdf-notiz') LIMIT 1",
                         (buch,)).fetchone() is not None


def _starten(buch, quelle, ziel, wer, ersetzen=False):
    with _laufend_sperre:
        stand = _laufend.get(buch)
        if stand and not stand[1]:
            return
        _laufend[buch] = (time.time(), None)
    threading.Thread(target=_umwandeln, args=(buch, quelle, ziel, wer, ersetzen), daemon=True).start()


def _umwandeln(buch, quelle, ziel, wer, ersetzen=False):
    try:
        r = S.http.post(f"{PDF_DIENST}/umwandeln", json={"quelle": quelle, "ziel": ziel, "ersetzen": ersetzen}, timeout=960)
        if r.status_code != 200:
            raise RuntimeError(r.json().get("meldung", f"Fehler {r.status_code}"))
        log.info("PDF für %s erzeugt (%s, %d KB)", wer, buch[:8], r.json().get("groesse", 0) // 1024)
        with _laufend_sperre:
            _laufend.pop(buch, None)
    except Exception as e:
        log.warning("PDF für %s fehlgeschlagen: %s", buch[:8], e)
        with _laufend_sperre:
            _laufend[buch] = (time.time(), f"PDF nicht erzeugt: {e}")


def anfrage(methode, pfad, params, body, p):
    buch = str(params.get("buch") or "")
    if pfad == "/buecher/anmerkungen":
        if methode == "GET":
            try:
                seit = int(params.get("seit") or 0)
            except ValueError:
                seit = 0
            return anmerkungen(p, buch, seit)
        return anmerkungen_speichern(p, body)
    if pfad == "/buecher/position":
        if methode == "GET":
            return position(p, buch, params.get("art", "epub"))
        return position_speichern(p, body)
    if pfad == "/buecher/pdf" and methode == "GET":
        return pdf(p, buch, params.get("fassung"))
    return 404, {"meldung": "Unbekannter Pfad."}
