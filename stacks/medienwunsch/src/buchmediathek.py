"""Büchersammlung pro Person."""
import time

B = None
_bereit = False


def _tabellen(c):
    global _bereit
    if _bereit:
        return
    c.execute("""CREATE TABLE IF NOT EXISTS buch_mediathek (benutzer TEXT, buch TEXT, seit REAL, grund TEXT,
                 PRIMARY KEY (benutzer, buch))""")
    c.execute("CREATE TABLE IF NOT EXISTS buch_mediathek_stand (benutzer TEXT PRIMARY KEY, uebernahme REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS buch_neu_stand (schluessel TEXT PRIMARY KEY, zeit REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS buch_neu_aus (benutzer TEXT, buch TEXT, PRIMARY KEY (benutzer, buch))")
    if "in_mediathek" not in {r[1] for r in c.execute("PRAGMA table_info(buch_wunsch)")}:
        c.execute("ALTER TABLE buch_wunsch ADD COLUMN in_mediathek INTEGER")
    _bereit = True


def _zum_wunsch(bib, w):
    treffer = [(i, art) for t, a, i, art in bib
               if B.aehnlich(t, w["titel"]) >= 0.85 and B.autor_passt(a, w["autor"])]
    art = "Hörbuch" if (w["art"] or "") == "audiobook" else "E-Book"
    return [i for i, a in treffer if a == art] or [i for i, _ in treffer]


def stand(p):
    name, jetzt = p["name"], time.time()
    bib = B.bibliothek(p)
    da = {i for _, _, i, _ in bib}
    neu = {}
    with B.S.db() as c:
        _tabellen(c)
        erstmals = c.execute("SELECT 1 FROM buch_mediathek_stand WHERE benutzer=?", (name,)).fetchone() is None
        if erstmals:
            for mp in p["me"].get("mediaProgress") or []:
                if mp.get("isFinished") or (mp.get("progress") or 0) > 0 or (mp.get("ebookProgress") or 0) > 0:
                    neu.setdefault(mp.get("libraryItemId"), "begonnen")
            try:
                for r in c.execute("SELECT DISTINCT buch FROM buch_anmerkung WHERE benutzer=? AND COALESCE(geloescht, 0)=0", (name,)):
                    neu.setdefault(r["buch"], "anmerkung")
            except Exception:
                pass
        for w in c.execute("SELECT * FROM buch_wunsch WHERE benutzer=? AND COALESCE(in_mediathek, 0)=0", (name,)).fetchall():
            ids = _zum_wunsch(bib, w)
            if ids:
                for i in ids:
                    neu.setdefault(i, "wunsch")
                c.execute("UPDATE buch_wunsch SET in_mediathek=1 WHERE id=?", (w["id"],))
        for buch, grund in neu.items():
            if buch in da:
                c.execute("INSERT OR IGNORE INTO buch_mediathek (benutzer, buch, seit, grund) VALUES (?,?,?,?)",
                          (name, buch, jetzt, grund))
        if erstmals:
            c.execute("INSERT OR IGNORE INTO buch_mediathek_stand (benutzer, uebernahme) VALUES (?,?)", (name, jetzt))
            B.log.info("Mediathek %s: Erstübernahme mit %d Büchern", name, len([b for b in neu if b in da]))
        import buchupload
        buchupload.B = B
        buchupload.offene_zuordnen(p, bib)
        neu_hinweis = _neu_in_bibliothek(c, p, bib)
        zeilen = c.execute("SELECT buch, seit, grund FROM buch_mediathek WHERE benutzer=? ORDER BY seit DESC", (name,)).fetchall()
    return 200, {"status": "ok", "buecher": [{"id": z["buch"], "seit": z["seit"], "grund": z["grund"]} for z in zeilen if z["buch"] in da],
                 "neu": neu_hinweis}


NEU_TAGE = 14
NEU_MAX = 10


def _neu_in_bibliothek(c, p, bib):
    name, jetzt = p["name"], time.time()
    c.execute("INSERT OR IGNORE INTO buch_neu_stand (schluessel, zeit) VALUES ('seit', ?)", (jetzt,))
    seit = c.execute("SELECT zeit FROM buch_neu_stand WHERE schluessel='seit'").fetchone()["zeit"]
    grenze = max(seit, jetzt - NEU_TAGE * 86400)
    vergeben = {r["buch"] for r in c.execute("SELECT DISTINCT buch FROM buch_mediathek")}
    aus = {r["buch"] for r in c.execute("SELECT buch FROM buch_neu_aus WHERE benutzer=?", (name,))}
    wuensche = c.execute("SELECT titel, autor FROM buch_wunsch").fetchall()
    kandidaten = []
    for lib in B.abs_get(p, "/api/libraries")["libraries"]:
        if lib.get("mediaType") != "book":
            continue
        for it in B.abs_get(p, f"/api/libraries/{lib['id']}/items", sort="addedAt", desc=1, limit=30, minified=1).get("results", []):
            if (it.get("addedAt") or 0) / 1000 > grenze:
                kandidaten.append(it)
    aus_liste = []
    for it in kandidaten:
        i, m = it["id"], it["media"]["metadata"]
        if i in vergeben or i in aus:
            continue
        titel, autor = m.get("title") or "", m.get("authorName") or ""
        if any(B.aehnlich(titel, w["titel"]) >= 0.85 and B.autor_passt(autor, w["autor"]) for w in wuensche):
            continue
        aus_liste.append({"id": i, "titel": titel, "autor": autor})
    return aus_liste[:NEU_MAX]


def aendern(p, body):
    ids = body.get("buecher") or ([body["buch"]] if body.get("buch") else [])
    if body.get("ausblenden") is True and ids and all(isinstance(i, str) and 0 < len(i) < 80 for i in ids):
        with B.S.db() as c:
            _tabellen(c)
            for i in ids:
                c.execute("INSERT OR IGNORE INTO buch_neu_aus (benutzer, buch) VALUES (?,?)", (p["name"], i))
        return 200, {"status": "ok"}
    if not ids or not all(isinstance(i, str) and 0 < len(i) < 80 for i in ids) or not isinstance(body.get("drin"), bool):
        return 400, {"status": "fehler", "meldung": "buch (oder buecher) und drin fehlen."}
    da = {i for _, _, i, _ in B.bibliothek(p)}
    if body["drin"] and not set(ids) <= da:
        with B._cache_lock:
            B._cache.pop(("bib", p["name"]), None)
        da = {i for _, _, i, _ in B.bibliothek(p)}
    with B.S.db() as c:
        _tabellen(c)
        for i in ids:
            if body["drin"]:
                if i in da:
                    c.execute("INSERT OR IGNORE INTO buch_mediathek (benutzer, buch, seit, grund) VALUES (?,?,?,?)",
                              (p["name"], i, time.time(), "hinzugefügt"))
            else:
                c.execute("DELETE FROM buch_mediathek WHERE benutzer=? AND buch=?", (p["name"], i))
    return 200, {"status": "ok"}
