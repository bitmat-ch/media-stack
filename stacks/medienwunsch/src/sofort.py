"""Sofort schauen: Titel über AltMount streamen statt herunterladen."""

import calendar
import re
import threading
import time

WURZEL = "/srv/sofort/"
BILD = "https://image.tmdb.org/t/p/w300"
ANGABEN_FRIST = 20
AUFRAEUMEN_TAGE = 7
UEBERGABE_RUHE = 86400
SUCHFRIST = 150
HAENGT_NACH = 600
IMPORT_FRIST = 120
PRUEFTAKT = 300

S = log = None
_start = {}
_lock = threading.Lock()
_bib_ids = {}
_eingelesen = {}
_gefunden = {}
_importiert = {}
_gemeldet = set()
_import_lock = threading.Lock()


def _cfg(k, standard=None):
    return S.CONFIG.get(k, standard)


def bereit():
    return bool(S and _cfg("radarr_sofort_url") and _cfg("sonarr_sofort_url"))


def freigegeben(user):
    return user["name"].lower() in {n.lower() for n in _cfg("sofort_freigabe", [])}


def _arr(welcher, methode, pfad, **kw):
    url, key = _cfg(f"{welcher}_sofort_url").rstrip("/"), _cfg(f"{welcher}_sofort_api_key")
    r = S.http.request(methode, f"{url}/api/v3{pfad}", headers={"X-Api-Key": key}, timeout=60, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


def _fw():
    import filmwunsch
    return filmwunsch


def _bibliothek_id(name):
    if name not in _bib_ids:
        for v in _fw().jf("GET", "/Library/VirtualFolders"):
            _bib_ids[v["Name"]] = v["ItemId"]
    return _bib_ids.get(name)


def _jf_einlesen(bib_name):
    if time.time() - _eingelesen.get(bib_name, 0) < 15:
        return
    _eingelesen[bib_name] = time.time()
    try:
        _fw().jf("POST", f"/Items/{_bibliothek_id(bib_name)}/Refresh",
                 params={"Recursive": "true", "MetadataRefreshMode": "Default", "ImageRefreshMode": "Default"})
    except Exception as e:
        log.warning("Sofort: %s neu einlesen ging nicht: %s", bib_name, e)


def _jf_item(bib_name, typ, pfad):
    bid = _bibliothek_id(bib_name)
    if not bid:
        return None
    items = _fw().jf("GET", "/Items", params={"ParentId": bid, "Recursive": "true", "IncludeItemTypes": typ,
                                              "Fields": "Path,ProviderIds", "EnableUserData": "false"})["Items"]
    it = next((i for i in items if i.get("Path") == pfad), None)
    if not it:
        return None
    if any((it.get("ProviderIds") or {}).values()):
        _gefunden.pop(pfad, None)
        return it["Id"]
    erst = _gefunden.setdefault(pfad, time.time())
    return it["Id"] if time.time() - erst > ANGABEN_FRIST else None


def _laufend():
    n = 0
    for s in _fw().jf("GET", "/Sessions", params={"activeWithinSeconds": 120}):
        if ((s.get("NowPlayingItem") or {}).get("Path") or "").startswith(WURZEL):
            n += 1
    return n


def _lokal_film(tmdb):
    e = _fw()._bibliothek_kurz().get(("movie", tmdb))
    return e["id"] if e else None


def _lokal_folge(tmdb, staffel, folge):
    serie = _fw()._bibliothek_kurz().get(("tv", tmdb))
    if not serie:
        return None
    folgen = _fw().jf("GET", "/Items", params={"ParentId": serie["id"], "Recursive": "true",
                                               "IncludeItemTypes": "Episode", "ParentIndexNumber": staffel,
                                               "Fields": "Path", "EnableUserData": "false"})["Items"]
    return next((f["Id"] for f in folgen if f.get("ParentIndexNumber") == staffel and f.get("IndexNumber") == folge
                 and f.get("LocationType") != "Virtual"), None)


def _warteschlange(welcher, **params):
    return _arr(welcher, "GET", "/queue", params={"pageSize": 200, **params}).get("records") or []


def _haengt(r):
    if r.get("status") != "completed":
        return False
    if r.get("trackedDownloadState") == "importBlocked":
        return True
    return r.get("trackedDownloadStatus") in ("warning", "error") \
        and time.time() - (_zeit(r.get("added")) or time.time()) > HAENGT_NACH


def _gruende(r):
    g = [m for s in r.get("statusMessages") or [] for m in s.get("messages") or []]
    return g or [r.get("errorMessage") or r.get("trackedDownloadState") or "unbekannt"]


def _schlicht(titel):
    t = titel.lower().replace("&", " and ")
    return " ".join(re.sub(r"[^\w]+|_", " ", t.replace("'", "").replace("’", "")).split())


def _titel_passt(release, namen, jahre, serie):
    m = re.match(r"(.+?)[ ._-]+S\d{1,2}E\d" if serie else r"(.+)[ ._(]+(?=(?:19|20)\d\d\)?(?:[ ._]|$))", release, re.I)
    if not m:
        return False
    namen = {_schlicht(n) for n in namen if n} - {""}
    if serie:
        kopf = m.group(1)
        if _schlicht(kopf) in namen:
            return True
        j = re.match(r"(.+?)[ ._(]+((?:19|20)\d\d)\)?$", kopf)
        return bool(j) and int(j.group(2)) in jahre and _schlicht(j.group(1)) in namen
    j = re.match(r"\(?((?:19|20)\d\d)", release[m.end():])
    jahr = int(j.group(1))
    return any(abs(jahr - x) <= 1 for x in jahre) and _schlicht(m.group(1)) in namen


def _sicher(welcher, r):
    serie = welcher == "sonarr"
    art = "series" if serie else "movie"
    if r.get("trackedDownloadState") != "importBlocked" \
            or not any(f"matched to {art} by ID" in g for g in _gruende(r)):
        return None
    dateien = _arr(welcher, "GET", "/manualimport",
                   params={"downloadId": r["downloadId"], "filterExistingFiles": "false"})
    if len(dateien) != 1 or dateien[0].get("rejections"):
        return None
    d = dateien[0]
    ziel = r.get("seriesId" if serie else "movieId")
    if not ziel or (d.get(art) or {}).get("id") != ziel:
        return None
    t = _arr(welcher, "GET", f"/{art}/{ziel}")
    jahre = {t.get("year")}
    datei = {"path": d["path"], "quality": d["quality"], "languages": d["languages"],
             "releaseGroup": d.get("releaseGroup") or "", "downloadId": r["downloadId"]}
    if serie:
        folgen = d.get("episodes") or []
        if [e.get("id") for e in folgen] != [r.get("episodeId")]:
            return None
        jahre.add(int(folgen[0]["airDate"][:4]) if folgen[0].get("airDate") else t.get("year"))
        datei.update(seriesId=ziel, episodeIds=[r["episodeId"]])
    else:
        datei.update(movieId=ziel)
    namen = [t.get("title"), t.get("originalTitle")] + [a.get("title") for a in t.get("alternateTitles") or []]
    return datei if _titel_passt(r.get("title") or "", namen, jahre - {None}, serie) else None


def _abschliessen(welcher, r):
    did = r.get("downloadId")
    with _import_lock:
        if did in _importiert:
            return time.time() - _importiert[did] < IMPORT_FRIST
        datei = _sicher(welcher, r)
        if not datei:
            return False
        _arr(welcher, "POST", "/command", json={"name": "ManualImport", "importMode": "auto", "files": [datei]})
        _importiert[did] = time.time()
    log.info("Sofort: blockierten Import bestätigt: %s", r.get("title"))
    return True


def _eintraege_zustand(welcher, eintraege):
    if any(not _haengt(r) for r in eintraege):
        return {"zustand": "bereitet_vor"}
    for r in eintraege:
        try:
            if _abschliessen(welcher, r):
                return {"zustand": "bereitet_vor"}
        except Exception:
            log.exception("Sofort: blockierter Import %s", r.get("title"))
    return {"zustand": "nichts_gefunden"}


def _melden(haengend):
    url = (_cfg("sofort_waechter_hc") or "").rstrip("/")
    if not url:
        return
    if haengend:
        zeilen = ["«Sofort schauen»: bereitgestellt, aber nicht importiert.", ""]
        zeilen += [f"- {w}-sofort: {r.get('title')}: {_gruende(r)[0]}" for w, r in haengend]
        zeilen += ["", "Abhilfe: ssh -L 30392:127.0.0.1:30392 -L 30393:127.0.0.1:30393 admin@192.168.1.10, dann "
                   "http://localhost:30392 (Serien) bzw. :30393 (Filme), Activity → Queue: von Hand importieren oder "
                   "mit Blocklist entfernen.", "https://doku.example.com/dienste/sofort-schauen/"]
        text = "\n".join(zeilen)
    else:
        text = "ok"
    try:
        S.http.post(url + ("/fail" if haengend else ""), content=text.encode(), timeout=15)
    except Exception:
        log.warning("Healthchecks nicht erreichbar")


def importe_pruefen():
    haengend = []
    for welcher in ("sonarr", "radarr"):
        for r in _warteschlange(welcher):
            if not _haengt(r):
                continue
            try:
                if _abschliessen(welcher, r):
                    continue
            except Exception:
                log.exception("Sofort: blockierter Import %s", r.get("title"))
            haengend.append((welcher, r))
            if r.get("downloadId") not in _gemeldet:
                _gemeldet.add(r.get("downloadId"))
                log.warning("Sofort: Import hängt, bitte ansehen: %s: %s", r.get("title"), _gruende(r)[0])
    _melden(haengend)
    return haengend


def _pruef_schleife():
    time.sleep(60)
    while True:
        try:
            importe_pruefen()
        except Exception:
            log.exception("Sofort: Importe prüfen fehlgeschlagen")
        time.sleep(PRUEFTAKT)


def _film_radarr(tmdb):
    return next(iter(_arr("radarr", "GET", "/movie", params={"tmdbId": tmdb}) or []), None)


def _film_bereitstellen(user, tmdb):
    m = _film_radarr(tmdb)
    if not m:
        m = _arr("radarr", "GET", "/movie/lookup/tmdb", params={"tmdbId": tmdb})
        prof = next(p["id"] for p in _arr("radarr", "GET", "/qualityprofile") if p["name"] == "Sofort 1080p")
        m.update(qualityProfileId=prof, rootFolderPath="/srv/sofort/filme", monitored=True,
                 minimumAvailability="released", addOptions={"searchForMovie": True})
        _arr("radarr", "POST", "/movie", json=m)
    elif not m.get("hasFile"):
        _arr("radarr", "POST", "/command", json={"name": "MoviesSearch", "movieIds": [m["id"]]})
    code, antwort = _fw().wunsch(user, {"art": "movie", "tmdb": tmdb})
    if code not in (200, 409):
        log.warning("Sofort %s: normale Anfrage für Film %s ging nicht: %s", user["name"], tmdb, antwort.get("meldung"))


def _film_zustand(tmdb, gestartet):
    m = _film_radarr(tmdb)
    if not m:
        return {"zustand": "neu"}
    if m.get("hasFile"):
        pfad = m["movieFile"]["path"]
        jid = _jf_item("Sofort Filme", "Movie", pfad)
        if not jid:
            _jf_einlesen("Sofort Filme")
            return {"zustand": "bereitet_vor"}
        return {"zustand": "bereit", "jellyfin_id": jid}
    eintraege = [r for r in _warteschlange("radarr", movieIds=m["id"]) if r.get("movieId") == m["id"]]
    if eintraege:
        return _eintraege_zustand("radarr", eintraege)
    return {"zustand": "nichts_gefunden" if gestartet and time.time() - gestartet > SUCHFRIST else "sucht"}


def _tvdb(tmdb):
    x = S.http.get(f"{_fw().SR_URL}/api/v1/tv/{tmdb}", headers={"X-Api-Key": _fw().SR_KEY}).json()
    return (x.get("externalIds") or {}).get("tvdbId")


def _serie_sonarr(tmdb, anlegen=False):
    alle = _arr("sonarr", "GET", "/series")
    s = next((x for x in alle if x.get("tmdbId") == tmdb), None)
    if s or not anlegen:
        return s
    tvdb = _tvdb(tmdb)
    if not tvdb:
        raise ValueError("Keine TVDB-Nummer für diese Serie")
    s = next((x for x in alle if x.get("tvdbId") == tvdb), None)
    if s:
        return s
    s = _arr("sonarr", "GET", "/series/lookup", params={"term": f"tvdb:{tvdb}"})[0]
    prof = next(p["id"] for p in _arr("sonarr", "GET", "/qualityprofile") if p["name"] == "Sofort 1080p")
    s.update(qualityProfileId=prof, rootFolderPath="/srv/sofort/serien", monitored=True, seasonFolder=True,
             addOptions={"monitor": "none", "searchForMissingEpisodes": False})
    return _arr("sonarr", "POST", "/series", json=s)


def _folge_sonarr(serie, staffel, folge, warten=0):
    ende = time.time() + warten
    while True:
        f = next((e for e in _arr("sonarr", "GET", "/episode", params={"seriesId": serie["id"], "seasonNumber": staffel})
                  if e["episodeNumber"] == folge), None)
        if f or time.time() >= ende:
            return f
        time.sleep(1)


def _folge_bereitstellen(tmdb, staffel, folge):
    serie = _serie_sonarr(tmdb, anlegen=True)
    ep = _folge_sonarr(serie, staffel, folge, warten=30)
    if not ep:
        raise ValueError(f"Folge S{staffel:02d}E{folge:02d} nicht gefunden")
    if not ep.get("hasFile"):
        _arr("sonarr", "PUT", "/episode/monitor", json={"episodeIds": [ep["id"]], "monitored": True})
        _arr("sonarr", "POST", "/command", json={"name": "EpisodeSearch", "episodeIds": [ep["id"]]})


def _folge_zustand(tmdb, staffel, folge, gestartet):
    serie = _serie_sonarr(tmdb)
    ep = _folge_sonarr(serie, staffel, folge) if serie else None
    if not ep:
        return {"zustand": "neu"}
    if ep.get("hasFile"):
        pfad = _arr("sonarr", "GET", f"/episodefile/{ep['episodeFileId']}")["path"]
        jid = _jf_item("Sofort Serien", "Episode", pfad)
        if not jid:
            _jf_einlesen("Sofort Serien")
            return {"zustand": "bereitet_vor"}
        return {"zustand": "bereit", "jellyfin_id": jid}
    eintraege = [r for r in _warteschlange("sonarr", seriesIds=serie["id"]) if r.get("episodeId") == ep["id"]]
    if eintraege:
        return _eintraege_zustand("sonarr", eintraege)
    return {"zustand": "nichts_gefunden" if gestartet and time.time() - gestartet > SUCHFRIST else "sucht"}


def _schluessel(body):
    art, tmdb = body.get("art"), str(body.get("tmdb") or "")
    if art not in ("movie", "tv") or not tmdb.isdigit():
        return None
    if art == "movie":
        return ("movie", int(tmdb), None, None)
    staffel, folge = str(body.get("staffel") or ""), str(body.get("folge") or "")
    if not staffel.isdigit() or not folge.isdigit():
        return None
    return ("tv", int(tmdb), int(staffel), int(folge))


def zustand(k):
    art, tmdb, staffel, folge = k
    lokal = _lokal_film(tmdb) if art == "movie" else _lokal_folge(tmdb, staffel, folge)
    if lokal:
        z = {"zustand": "lokal", "jellyfin_id": lokal}
    else:
        gestartet = _start.get(k)
        z = _film_zustand(tmdb, gestartet) if art == "movie" else _folge_zustand(tmdb, staffel, folge, gestartet)
    if art == "tv":
        try:
            st = _fw()._staffeln_stand(tmdb)
        except Exception:
            st = {}
        z["staffel_zustand"] = st.get(staffel, "fehlt")
    return z


def folgen(params):
    tmdb, staffel = str(params.get("tmdb") or ""), str(params.get("staffel") or "")
    if not tmdb.isdigit() or not staffel.isdigit():
        return 400, {"status": "fehler", "meldung": "tmdb und staffel fehlen."}
    x = _fw().sr(f"/tv/{tmdb}/season/{staffel}", ttl=6 * 3600, language="de")
    heute = time.strftime("%Y-%m-%d")
    aus = [{"folge": e["episodeNumber"], "titel": e.get("name") or f"Folge {e['episodeNumber']}",
            "beschreibung": e.get("overview") or "", "datum": e.get("airDate"), "dauer": e.get("runtime"),
            "bild": BILD + e["stillPath"] if e.get("stillPath") else None}
           for e in x.get("episodes") or [] if e.get("airDate") and e["airDate"] <= heute]
    return 200, {"status": "ok", "folgen": aus}


def _zeit(text):
    if not text:
        return None
    try:
        return calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def _benutzer():
    return [u["Id"] for u in _fw().jf("GET", "/Users")]


def _nutzerdaten(item_id, uid):
    try:
        return _fw().jf("GET", f"/UserItems/{item_id}/UserData", params={"userId": uid}) or {}
    except Exception as e:
        if getattr(getattr(e, "response", None), "status_code", None) == 404:
            return {}
        raise


def _zuletzt(item_id, benutzer):
    zeiten = [_zeit(_nutzerdaten(item_id, uid).get("LastPlayedDate")) for uid in benutzer]
    return max([z for z in zeiten if z] or [None], key=lambda z: z or 0)


def _noch_in_gebrauch(item_id, benutzer, jetzt):
    zuletzt = _zuletzt(item_id, benutzer) if item_id else None
    return bool(zuletzt) and jetzt - zuletzt < UEBERGABE_RUHE


def _uebertragen(von, nach, benutzer, probe):
    n = 0
    for uid in benutzer:
        a = _nutzerdaten(von, uid)
        if not (a.get("Played") or a.get("PlaybackPositionTicks")):
            continue
        b = _nutzerdaten(nach, uid)
        if b.get("Played") or (b.get("PlaybackPositionTicks") or 0) >= (a.get("PlaybackPositionTicks") or 0):
            continue
        n += 1
        if not probe:
            _fw().jf("POST", f"/UserItems/{nach}/UserData", params={"userId": uid},
                     json={"Played": bool(a.get("Played")), "PlaybackPositionTicks": a.get("PlaybackPositionTicks") or 0})
    return n


def _warteschlange_leeren(welcher, eintraege):
    for r in eintraege:
        _arr(welcher, "DELETE", f"/queue/{r['id']}", params={"removeFromClient": "true", "blocklist": "false"})


def aufraeumen(probe=True):
    jetzt, frist = time.time(), AUFRAEUMEN_TAGE * 86400
    bericht = []
    laufend = {((s.get("NowPlayingItem") or {}).get("Path") or "") for s in _fw().jf("GET", "/Sessions",
                                                                                     params={"activeWithinSeconds": 300})}
    bib, benutzer = _fw()._bibliothek(), _benutzer()
    jf_items = {}
    for name, typ in (("Sofort Filme", "Movie"), ("Sofort Serien", "Episode")):
        bid = _bibliothek_id(name)
        if bid:
            for i in _fw().jf("GET", "/Items", params={"ParentId": bid, "Recursive": "true", "IncludeItemTypes": typ,
                                                       "Fields": "Path", "EnableUserData": "false"})["Items"]:
                jf_items[i.get("Path")] = i["Id"]

    def alter(pfad, hinzu):
        jid = jf_items.get(pfad)
        zuletzt = _zuletzt(jid, benutzer) if jid else None
        return jetzt - max(zuletzt or 0, _zeit(hinzu) or jetzt)

    for m in _arr("radarr", "GET", "/movie"):
        titel = f"{m['title']} ({m.get('year')})"
        if not m.get("hasFile"):
            if jetzt - (_zeit(m.get("added")) or jetzt) > 86400:
                bericht.append(f"Film {titel}: nichts gefunden, weg")
                if not probe:
                    _warteschlange_leeren("radarr", [r for r in _warteschlange("radarr", movieIds=m["id"])
                                                     if r.get("movieId") == m["id"]])
                    _arr("radarr", "DELETE", f"/movie/{m['id']}", params={"deleteFiles": "true"})
            continue
        pfad = m["movieFile"]["path"]
        if pfad in laufend:
            continue
        lokal = bib.get(("movie", m.get("tmdbId")))
        if lokal and _noch_in_gebrauch(jf_items.get(pfad), benutzer, jetzt):
            log.info("Sofort aufräumen: Film %s liegt in «Filme», Sofort-Fassung bleibt noch (kürzlich abgespielt)", titel)
            continue
        if lokal:
            n = _uebertragen(jf_items[pfad], lokal["id"], benutzer, probe) if pfad in jf_items else 0
            bericht.append(f"Film {titel}: liegt jetzt in «Filme», Stand übertragen ({n}), Sofort-Fassung weg")
        elif alter(pfad, m["movieFile"].get("dateAdded")) > frist:
            bericht.append(f"Film {titel}: {AUFRAEUMEN_TAGE} Tage nicht abgespielt, weg")
        else:
            continue
        if not probe:
            _arr("radarr", "DELETE", f"/movie/{m['id']}", params={"deleteFiles": "true"})
    for s in _arr("sonarr", "GET", "/series"):
        dateien = {d["id"]: d for d in _arr("sonarr", "GET", "/episodefile", params={"seriesId": s["id"]})}
        folgen = [e for e in _arr("sonarr", "GET", "/episode", params={"seriesId": s["id"]}) if e.get("episodeFileId")]
        try:
            stand = _fw()._staffeln_stand(s["tmdbId"]) if s.get("tmdbId") else {}
        except Exception:
            stand = None
        if not dateien:
            if jetzt - (_zeit(s.get("added")) or jetzt) <= 86400:
                continue
            eintraege = [r for r in _warteschlange("sonarr", seriesIds=s["id"]) if r.get("seriesId") == s["id"]]
            gesucht = any(k[0] == "tv" and k[1] == s.get("tmdbId") and jetzt - t < 86400 for k, t in list(_start.items()))
            if gesucht or any(jetzt - (_zeit(r.get("added")) or jetzt) <= 86400 for r in eintraege):
                continue
            bericht.append(f"Serie {s['title']}: nichts angekommen, weg")
            if not probe:
                _warteschlange_leeren("sonarr", eintraege)
                _arr("sonarr", "DELETE", f"/series/{s['id']}", params={"deleteFiles": "true"})
            continue
        weg = set()
        for e in folgen:
            d = dateien.get(e["episodeFileId"])
            if not d or d["path"] in laufend or d["id"] in weg:
                continue
            name = f"{s['title']} S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}"
            lokal = _lokal_folge(s.get("tmdbId"), e["seasonNumber"], e["episodeNumber"]) if s.get("tmdbId") else None
            if lokal and _noch_in_gebrauch(jf_items.get(d["path"]), benutzer, jetzt):
                log.info("Sofort aufräumen: %s liegt in «Serien», Sofort-Fassung bleibt noch (kürzlich abgespielt)", name)
                continue
            if lokal:
                n = _uebertragen(jf_items[d["path"]], lokal, benutzer, probe) if d["path"] in jf_items else 0
                bericht.append(f"{name}: liegt jetzt in «Serien», Stand übertragen ({n}), Sofort-Fassung weg")
            elif stand is not None and stand.get(e["seasonNumber"]) not in ("da", "teilweise", "gewuenscht") \
                    and alter(d["path"], d.get("dateAdded")) > frist:
                bericht.append(f"{name}: {AUFRAEUMEN_TAGE} Tage nicht abgespielt, Staffel nicht gewünscht, weg")
            else:
                continue
            weg.add(d["id"])
            if not probe:
                _arr("sonarr", "DELETE", f"/episodefile/{d['id']}")
                _arr("sonarr", "PUT", "/episode/monitor", json={"episodeIds": [e["id"]], "monitored": False})
        if weg and len(weg) == len(dateien):
            bericht.append(f"Serie {s['title']}: keine Sofort-Folge mehr, Eintrag weg")
            if not probe:
                _arr("sonarr", "DELETE", f"/series/{s['id']}", params={"deleteFiles": "true"})
    if bericht and not probe:
        _eingelesen.clear()
        _jf_einlesen("Sofort Filme")
        _jf_einlesen("Sofort Serien")
    for b in bericht:
        log.info("Sofort aufräumen%s: %s", " (Probe)" if probe else "", b)
    return bericht


def _aufraeum_schleife():
    time.sleep(300)
    while True:
        art = _cfg("sofort_aufraeumen", "probe")
        if art != "aus":
            try:
                aufraeumen(probe=art != "an")
            except Exception:
                log.exception("Sofort: Aufräumen fehlgeschlagen")
        time.sleep(1800)


def anfrage(methode, pfad, params, body, user):
    if not bereit():
        return 503, {"status": "fehler", "meldung": "Sofort schauen ist nicht eingerichtet."}
    if methode == "GET" and pfad == "/filme/sofort/freigabe":
        return 200, {"status": "ok", "sofort": freigegeben(user)}
    if not freigegeben(user):
        return 403, {"status": "fehler", "meldung": "Sofort schauen ist für dich noch nicht freigegeben."}
    if methode == "GET" and pfad == "/filme/sofort/zustand":
        k = _schluessel(params)
        if not k:
            return 400, {"status": "fehler", "meldung": "art, tmdb (und bei Serien staffel, folge) fehlen."}
        return 200, {"status": "ok", **zustand(k)}
    if methode == "POST" and pfad == "/filme/sofort":
        k = _schluessel(body)
        if not k:
            return 400, {"status": "fehler", "meldung": "art, tmdb (und bei Serien staffel, folge) fehlen."}
        z = zustand(k)
        if z["zustand"] in ("lokal", "bereit"):
            return 200, {"status": "ok", **z}
        if _laufend() >= int(_cfg("sofort_gleichzeitig", 3)):
            return 429, {"status": "besetzt", "meldung": "Gerade laufen schon zu viele Sofort-Titel. Bitte später nochmals."}
        with _lock:
            _start[k] = time.time()
        if k[0] == "movie":
            _film_bereitstellen(user, k[1])
        else:
            _folge_bereitstellen(k[1], k[2], k[3])
        log.info("Sofort %s: bereitstellen %s", user["name"], k)
        return 200, {"status": "ok", **zustand(k)}
    if methode == "GET" and pfad == "/filme/sofort/folgen":
        return folgen(params)
    if methode == "POST" and pfad == "/filme/sofort/aufraeumen":
        probe = body.get("probe", True) is not False
        return 200, {"status": "ok", "probe": probe, "bericht": aufraeumen(probe=probe)}
    if methode == "POST" and pfad == "/filme/sofort/behalten":
        tmdb, staffel = str(body.get("tmdb") or ""), str(body.get("staffel") or "")
        if not tmdb.isdigit() or not staffel.isdigit():
            return 400, {"status": "fehler", "meldung": "tmdb und staffel fehlen."}
        return _fw().wunsch(user, {"art": "tv", "tmdb": int(tmdb), "staffeln": [int(staffel)]})
    return 404, {"status": "fehler", "meldung": "Unbekannter Pfad."}


def start(server_modul):
    global S, log
    S, log = server_modul, server_modul.log
    log.info("Sofort schauen %s", "bereit" if bereit() else "nicht eingerichtet")
    if bereit():
        threading.Thread(target=_aufraeum_schleife, daemon=True).start()
        threading.Thread(target=_pruef_schleife, daemon=True).start()
