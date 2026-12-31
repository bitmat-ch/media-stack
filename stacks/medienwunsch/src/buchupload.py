"""Eigene Bücher hochladen."""
import os
import re
import time
import uuid
from urllib.parse import unquote

import httpx

B = None
MAX_BYTES = 200 << 20
ENDUNGEN = (".epub", ".pdf")
TMP = os.environ.get("UPLOAD_TMP", "/data/upload-tmp")
_bereit = False


def _tabellen(c):
    global _bereit
    if _bereit:
        return
    import buchmediathek
    buchmediathek._tabellen(c)
    c.execute("""CREATE TABLE IF NOT EXISTS buch_upload (id INTEGER PRIMARY KEY, benutzer TEXT, titel TEXT, autor TEXT,
                 buch TEXT, zeit REAL)""")
    _bereit = True


def _sauber(text, laenge=120):
    t = re.sub(r"[\x00-\x1f/\\:*?\"<>|]", " ", text or "")
    return re.sub(r"\s+", " ", t).strip(" .")[:laenge]


def _dienst():
    token = (B.S.CONFIG.get("abs_dienst_token") or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else None


def _ebook_bibliothek(h):
    r = B.S.http.get(f"{B.ABS_URL}/api/libraries", headers=h)
    r.raise_for_status()
    for lib in r.json()["libraries"]:
        n = lib["name"].lower()
        if lib.get("mediaType") == "book" and "book" in n and "hör" not in n and lib.get("folders"):
            return lib["id"], lib["folders"][0]["id"]
    raise RuntimeError("Bibliothek «E-Books» nicht gefunden")


def _ids(h, lib):
    r = B.S.http.get(f"{B.ABS_URL}/api/libraries/{lib}/items", headers=h, params={"limit": 0, "minified": 1}, timeout=60)
    r.raise_for_status()
    return {it["id"]: it for it in r.json().get("results", [])}


def _zuordnen(name, buch, titel, autor):
    jetzt = time.time()
    with B.S.db() as c:
        _tabellen(c)
        c.execute("INSERT OR IGNORE INTO buch_mediathek (benutzer, buch, seit, grund) VALUES (?,?,?,?)",
                  (name, buch, jetzt, "hochgeladen"))
    with B._cache_lock:
        for k in [k for k in B._cache if k and k[0] == "bib"]:
            del B._cache[k]


def hochladen(p, kopf, rfile, laenge):
    if not 0 < laenge <= MAX_BYTES:
        return 413, {"status": "fehler", "meldung": f"Die Datei ist zu gross (höchstens {MAX_BYTES >> 20} MB)."}
    h = _dienst()
    if not h:
        return 503, {"status": "fehler", "meldung": "Hochladen ist auf dem Server nicht eingerichtet (abs_dienst_token)."}
    titel = _sauber(unquote(kopf.get("X-Titel", "")))
    autor = _sauber(unquote(kopf.get("X-Autor", "")))
    ende = os.path.splitext(unquote(kopf.get("X-Dateiname", "")))[1].lower()
    if ende not in ENDUNGEN:
        return 400, {"status": "fehler", "meldung": "Nur EPUB- und PDF-Dateien."}
    if not titel or not autor:
        return 400, {"status": "fehler", "meldung": "Titel und Autor fehlen."}
    os.makedirs(TMP, exist_ok=True)
    tmp = os.path.join(TMP, uuid.uuid4().hex + ende)
    try:
        rest = laenge
        with open(tmp, "wb") as f:
            while rest > 0:
                stueck = rfile.read(min(1 << 20, rest))
                if not stueck:
                    return 400, {"status": "fehler", "meldung": "Die Übertragung wurde unterbrochen."}
                f.write(stueck)
                rest -= len(stueck)
        return _uebernehmen(p, h, tmp, titel, autor, ende)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _uebernehmen(p, h, tmp, titel, autor, ende):
    name = p["name"]
    lib, ordner = _ebook_bibliothek(h)
    vorher = _ids(h, lib)
    for i, it in vorher.items():
        m = it["media"]["metadata"]
        if B.aehnlich(m.get("title") or "", titel) >= 0.9 and B.autor_passt(m.get("authorName") or "", autor):
            _zuordnen(name, i, titel, autor)
            B.log.info("Hochladen %s: «%s» gab es schon (%s)", name, titel, i)
            return 200, {"status": "vorhanden", "id": i, "titel": m.get("title") or titel}
    with open(tmp, "rb") as f:
        r = httpx.post(f"{B.ABS_URL}/api/upload", headers=h, timeout=900,
                       data={"title": titel, "author": autor, "library": lib, "folder": ordner},
                       files={"0": (titel + ende, f, "application/octet-stream")})
    if r.status_code != 200:
        B.log.error("Hochladen %s: Audiobookshelf antwortete %s: %s", name, r.status_code, r.text[:200])
        return 502, {"status": "fehler", "meldung": "Audiobookshelf hat die Datei nicht angenommen."}
    B.S.http.post(f"{B.ABS_URL}/api/libraries/{lib}/scan", headers=h, timeout=60)
    neu = None
    for _ in range(25):
        time.sleep(1.5)
        jetzt = _ids(h, lib)
        gefunden = [i for i in jetzt if i not in vorher]
        if gefunden:
            neu = gefunden[0]
            break
    with B.S.db() as c:
        _tabellen(c)
        c.execute("INSERT INTO buch_upload (benutzer, titel, autor, buch, zeit) VALUES (?,?,?,?,?)",
                  (name, titel, autor, neu, time.time()))
    if not neu:
        B.log.warning("Hochladen %s: «%s» liegt in Audiobookshelf, der Scan hat es noch nicht gefunden", name, titel)
        return 202, {"status": "wartet", "titel": titel,
                     "meldung": "Das Buch ist hochgeladen und erscheint in wenigen Minuten in deiner Mediathek."}
    autoren = [{"name": a.strip()} for a in re.split(r"\s*;\s*", autor) if a.strip()]
    r = B.S.http.patch(f"{B.ABS_URL}/api/items/{neu}/media", headers=h, timeout=60,
                       json={"metadata": {"title": titel, "authors": autoren}})
    if r.status_code != 200:
        B.log.warning("Hochladen %s: Titel/Autor setzen für %s: HTTP %s", name, neu, r.status_code)
    _zuordnen(name, neu, titel, autor)
    B.log.info("Hochladen %s: «%s» von %s als %s", name, titel, autor, neu)
    return 200, {"status": "ok", "id": neu, "titel": titel}


def offene_zuordnen(p, bib):
    with B.S.db() as c:
        _tabellen(c)
        offen = c.execute("SELECT id, titel, autor FROM buch_upload WHERE benutzer=? AND buch IS NULL AND zeit>?",
                          (p["name"], time.time() - 7 * 86400)).fetchall()
        for u in offen:
            for t, a, i, _art in bib:
                if B.aehnlich(t, u["titel"]) >= 0.85 or (B.aehnlich(t, u["titel"]) >= 0.6 and B.autor_passt(a, u["autor"])):
                    c.execute("UPDATE buch_upload SET buch=? WHERE id=?", (i, u["id"]))
                    c.execute("INSERT OR IGNORE INTO buch_mediathek (benutzer, buch, seit, grund) VALUES (?,?,?,?)",
                              (p["name"], i, time.time(), "hochgeladen"))
                    break
