"""Playlist «Mediathek» je Person pflegen."""
import os
import threading
import time

S = None
W = None
log = None
KENNUNG = "homelabmusic-mediathek"
TAKT = 1800
DAUER_TOLERANZ = 5
NACHTRAG_FRIST = 86400
_lock = threading.Lock()


def start(server_modul):
    global S, W, log
    import wochenmix
    S, W, log = server_modul, wochenmix, server_modul.log
    with S.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS mediathek_nachtrag (benutzer TEXT, titel TEXT, kuenstler TEXT,
                     album TEXT, dauer REAL, mbid TEXT, erstellt REAL)""")
    threading.Thread(target=_schleife, daemon=True).start()
    log.info("Mediathek-Pflege bereit")


def _schleife():
    time.sleep(120)
    while True:
        lauf()
        time.sleep(TAKT)


def anstossen(sekunden=45):
    t = threading.Timer(sekunden, lauf)
    t.daemon = True
    t.start()


def lauf(nur=None, warten=False):
    if not _lock.acquire(blocking=warten, timeout=120 if warten else -1):
        return {"status": "läuft schon"}
    ergebnis = {}
    try:
        for user in S.USERS.values():
            if nur and user["name"] != nur:
                continue
            try:
                r = reparieren(user)
                if r:
                    ergebnis[user["name"]] = r
            except Exception:
                log.exception("Mediathek %s: Pflege fehlgeschlagen", user["name"])
    finally:
        _lock.release()
    return ergebnis


def _api(nd, methode, pfad, **kw):
    r = S.http.request(methode, f"{S.ND_URL}/api{pfad}", headers=nd.h, timeout=60, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


def _playlist(nd, user):
    for p in _api(nd, "GET", "/playlist", params={"_start": 0, "_end": 1000}) or []:
        if p.get("ownerName") == user["navidrome_user"] and KENNUNG in (p.get("comment") or ""):
            return p
    return None


def _eintraege(nd, pid):
    return _api(nd, "GET", f"/playlist/{pid}/tracks",
                params={"_start": 0, "_end": 20000, "_sort": "id", "_order": "ASC"}) or []


def _titel(s):
    return S.norm(s.get("title"))


def _album(s):
    return S.norm(s.get("album"))


def _gleicher_kuenstler(a, b):
    ka = S.artists(a.get("artist")) | S.artists(a.get("albumArtist"))
    kb = S.artists(b.get("artist")) | S.artists(b.get("albumArtist"))
    return bool(ka & kb)


def _gleiches_album(a, b):
    x, y = _album(a), _album(b)
    return bool(x and y) and (x == y or x.startswith(y) or y.startswith(x))


def index(songs):
    nach_titel, nach_mbid = {}, {}
    for s in songs:
        nach_titel.setdefault(_titel(s), []).append(s)
        if s.get("mbzRecordingID"):
            nach_mbid.setdefault(s["mbzRecordingID"], []).append(s)
    return nach_titel, nach_mbid


def ersatz(alt, idx):
    nach_titel, nach_mbid = idx
    alt_id = alt.get("mediaFileId") or alt.get("id")
    mbid = alt.get("mbzRecordingID") or alt.get("mbid")
    dauer = alt.get("duration") or 0
    if mbid:
        treffer = [s for s in nach_mbid.get(mbid, [])
                   if s["id"] != alt_id and abs((s.get("duration") or 0) - dauer) <= 2 * DAUER_TOLERANZ]
        if treffer:
            return min(treffer, key=lambda s: (not _gleiches_album(alt, s), abs((s.get("duration") or 0) - dauer)))
    kandidaten = [s for s in nach_titel.get(_titel(alt), [])
                  if s["id"] != alt_id and abs((s.get("duration") or 0) - dauer) <= DAUER_TOLERANZ
                  and (_gleicher_kuenstler(alt, s) or _gleiches_album(alt, s))]
    if not kandidaten:
        return None
    return min(kandidaten, key=lambda s: (not _gleiches_album(alt, s), not _gleicher_kuenstler(alt, s),
                                          abs((s.get("duration") or 0) - dauer)))


def reparieren(user):
    nd = W.ND(user)
    p = _playlist(nd, user)
    with S.db() as c:
        nachtrag = [dict(r) for r in c.execute("SELECT rowid, * FROM mediathek_nachtrag WHERE benutzer=?", (user["name"],))]
    if not p:
        _nachtrag_aufraeumen(nachtrag, erledigt=set())
        return None
    pid = p["id"]
    eintraege = _eintraege(nd, pid)
    fehlend = [e for e in eintraege if e.get("missing")]
    if not fehlend and not nachtrag:
        return None
    songs = nd.songs()
    idx = index(songs)
    kinder = W.CFG["kinder_bibliothek_id"]
    ersetzt, weg, offen, neu = [], [], [], []

    for alt in fehlend:
        s = ersatz(alt, idx)
        if s is None:
            offen.append(alt["title"])
            continue
        aktuell = _eintraege(nd, pid)
        pos = next((int(e["id"]) for e in aktuell if e["mediaFileId"] == alt["mediaFileId"] and e.get("missing")), None)
        if pos is None:
            continue
        schon = any(e["mediaFileId"] == s["id"] for e in aktuell)
        if s.get("libraryId") == kinder or schon:
            _api(nd, "DELETE", f"/playlist/{pid}/tracks", params={"id": pos})
            weg.append(f"{alt['title']} ({'in «Kinder»' if not schon else 'schon drin'})")
            continue
        _api(nd, "POST", f"/playlist/{pid}/tracks", json={"ids": [s["id"]]})
        ende = len(aktuell) + 1
        _api(nd, "PUT", f"/playlist/{pid}/tracks/{ende}", json={"insert_before": str(pos)})
        nachher = _eintraege(nd, pid)
        if len(nachher) > pos and nachher[pos]["mediaFileId"] == alt["mediaFileId"]:
            _api(nd, "DELETE", f"/playlist/{pid}/tracks", params={"id": pos + 1})
        else:
            log.warning("Mediathek %s: %s nicht an Stelle %d, alter Eintrag bleibt", user["name"], s["title"], pos)
        ersetzt.append(f"{alt['title']} → {s.get('album')}")

    erledigt = set()
    if nachtrag:
        drin = {e["mediaFileId"] for e in _eintraege(nd, pid)}
        ids = []
        for n in nachtrag:
            s = ersatz({"title": n["titel"], "artist": n["kuenstler"], "album": n["album"], "duration": n["dauer"],
                        "mbid": n["mbid"]}, idx)
            if s is None or s.get("libraryId") == kinder:
                continue
            erledigt.add(n["rowid"])
            if s["id"] not in drin and s["id"] not in ids:
                ids.append(s["id"])
        if ids:
            _api(nd, "POST", f"/playlist/{pid}/tracks", json={"ids": ids})
            neu = ids
    _nachtrag_aufraeumen(nachtrag, erledigt)

    if ersetzt or weg or neu:
        log.info("Mediathek %s: %d ersetzt %s, %d entfernt %s, %d nachgetragen, %d ohne Ersatz %s", user["name"],
                 len(ersetzt), ersetzt, len(weg), weg, len(neu), len(offen), offen)
    return {"ersetzt": ersetzt, "entfernt": weg, "nachgetragen": len(neu), "ohne_ersatz": offen} \
        if (ersetzt or weg or neu or offen) else None


def _nachtrag_aufraeumen(nachtrag, erledigt):
    alt = {n["rowid"] for n in nachtrag if time.time() - n["erstellt"] > NACHTRAG_FRIST}
    weg = erledigt | alt
    if weg:
        with S.db() as c:
            c.execute(f"DELETE FROM mediathek_nachtrag WHERE rowid IN ({','.join('?' * len(weg))})", list(weg))


def verschieben(user, body):
    album_id = str(body.get("album_id") or "").strip()
    ziel = body.get("ziel")
    if not album_id or ziel not in ("kinder", "musik"):
        return 400, {"status": "fehler", "meldung": "album_id und ziel (kinder|musik) nötig."}
    musik, kinder = W.CFG["musik_bibliothek_id"], W.CFG["kinder_bibliothek_id"]
    von, nach = (musik, kinder) if ziel == "kinder" else (kinder, musik)
    nd = W.ND(user)
    songs = nd.songs(album_id=album_id)
    if not songs:
        return 404, {"status": "fehler", "meldung": "Album nicht gefunden."}
    name = songs[0].get("album") or "Album"
    if any(s.get("libraryId") != von for s in songs):
        wo = "in «Kinder»" if ziel == "kinder" else "in der Musik"
        return 409, {"status": "fehler", "meldung": f"«{name}» ist schon {wo}."}
    ordner = sorted({os.path.dirname(s.get("path") or "") for s in songs})
    if "" in ordner:
        return 409, {"status": "fehler", "meldung": f"«{name}» liegt nicht in einem eigenen Ordner."}
    basis = os.path.join(W.MEDIA, W.ORDNER[von])
    for o in ordner:
        pfad = os.path.join(basis, o)
        if not os.path.isdir(pfad):
            return 409, {"status": "fehler", "meldung": f"Ordner von «{name}» nicht gefunden."}
        dateien = [f for f in os.listdir(pfad) if os.path.splitext(f)[1].lower() in W.AUDIO]
        eigene = sum(1 for s in songs if os.path.dirname(s["path"]) == o)
        if len(dateien) > eigene:
            return 409, {"status": "fehler",
                         "meldung": f"Im Ordner von «{name}» liegen weitere Songs; bitte von Hand verschieben."}
    grund = f"Aus der App von {user['name']}"
    for o in ordner:
        W.ordner_verschieben(o, von, nach, grund, modus="an" if ziel == "kinder" else "musik")
    for k in {o.split("/")[0] for o in ordner}:
        W._rest_mitnehmen(k, von, nach)
    if ziel == "musik":
        with S.db() as c:
            c.executemany("INSERT INTO mediathek_nachtrag VALUES (?,?,?,?,?,?,?)",
                          [(user["name"], s.get("title"), s.get("artist"), s.get("album"), s.get("duration"),
                            s.get("mbzRecordingID") or None, time.time()) for s in songs])
    anstossen()
    if ziel == "kinder":
        text = f"«{name}» ist jetzt in «Kinder» und verschwindet aus der Musik und allen Mediatheken."
    else:
        text = f"«{name}» ist jetzt in der Musik und kommt in deine Mediathek."
    log.info("Mediathek %s: %s nach %s verschoben (%s)", user["name"], name, ziel, ", ".join(ordner))
    return 200, {"status": "ok", "meldung": text}
