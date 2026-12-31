"""Persönliche Film- und Serienempfehlungen als Jellyfin-Playlists."""

import json
import re
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import httpx

import sofort

S = None
log = None
JF_URL = JF_KEY = SR_URL = SR_KEY = None
VORRECHNEN_SEKUNDEN = 6 * 3600
HALBWERTSZEIT_TAGE = 90
SEERR_TTL = 24 * 3600
MINDESTENS = 3
NAMEN = {"fuer_dich": "Für dich", "beliebt": "Beliebt bei uns"}
_cache, _cache_lock = {}, threading.Lock()
_ergebnis, _ergebnis_lock = {}, threading.Lock()
_lauf_lock = threading.Lock()
_token_cache = {}
_seerr_ids = {}
POSTER = "https://image.tmdb.org/t/p/w342"
HINTERGRUND = "https://image.tmdb.org/t/p/w1280"
PROFIL = "https://image.tmdb.org/t/p/w185"
_details = {}
_staffelstand = {}
STAFFEL_TTL = 60


def start(server_modul):
    global S, log, JF_URL, JF_KEY, SR_URL, SR_KEY
    S, log = server_modul, server_modul.log
    sofort.start(server_modul)
    cfg = S.CONFIG
    if not all(cfg.get(k) for k in ("jellyfin_url", "jellyfin_api_key", "seerr_url", "seerr_api_key")):
        log.info("Filmwunsch: Jellyfin oder Seerr nicht konfiguriert")
        return
    JF_URL, JF_KEY = cfg["jellyfin_url"].rstrip("/"), cfg["jellyfin_api_key"]
    SR_URL, SR_KEY = cfg["seerr_url"].rstrip("/"), cfg["seerr_api_key"]
    with S.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS film_playlist (benutzer TEXT, art TEXT, playlist_id TEXT,
                     name TEXT, geaendert REAL, PRIMARY KEY (benutzer, art))""")
        c.execute("""CREATE TABLE IF NOT EXISTS film_abgelehnt (benutzer TEXT, art TEXT, tmdb INTEGER, titel TEXT,
                     erstellt REAL, PRIMARY KEY (benutzer, art, tmdb))""")
        c.execute("""CREATE TABLE IF NOT EXISTS film_wunsch_weg (benutzer TEXT, art TEXT, tmdb INTEGER,
                     PRIMARY KEY (benutzer, art, tmdb))""")
    threading.Thread(target=_schleife, daemon=True).start()
    log.info("Filmwunsch bereit")


def bereit():
    return JF_URL is not None


def jf(methode, pfad, **kwargs):
    r = S.http.request(methode, f"{JF_URL}{pfad}", headers={"Authorization": f'MediaBrowser Token="{JF_KEY}"'}, **kwargs)
    r.raise_for_status()
    return r.json() if r.content else None


def sr(pfad, ttl=SEERR_TTL, **params):
    schluessel = (pfad, tuple(sorted(params.items())))
    with _cache_lock:
        zeit, daten = _cache.get(schluessel, (0, None))
    if daten is not None and time.time() - zeit < ttl:
        return daten
    r = S.http.get(f"{SR_URL}/api/v1{pfad}?{urlencode(params, quote_via=quote)}", headers={"X-Api-Key": SR_KEY})
    r.raise_for_status()
    daten = r.json()
    with _cache_lock:
        if len(_cache) > 400:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:200]:
                del _cache[k]
        _cache[schluessel] = (time.time(), daten)
    return daten


def _abklingen(text):
    try:
        d = datetime.fromisoformat((text or "")[:19]).replace(tzinfo=timezone.utc)
    except ValueError:
        return 0.5
    tage = max(0.0, (datetime.now(timezone.utc) - d).total_seconds() / 86400)
    return 0.5 ** (tage / HALBWERTSZEIT_TAGE)


def _personen():
    jf_ids = {u["Name"].lower(): u["Id"] for u in jf("GET", "/Users")}
    seerr = {u.get("jellyfinUserId"): u["id"] for u in sr("/user", ttl=3600, take=100)["results"] if u.get("jellyfinUserId")}
    personen = []
    for user in S.USERS.values():
        jid = jf_ids.get((user.get("jellyfin_user") or user["name"]).lower())
        if jid:
            personen.append((user, jid, seerr.get(jid)))
    return personen


def _bibliothek():
    items = jf("GET", "/Items", params={"Recursive": "true", "IncludeItemTypes": "Movie,Series",
                                        "Fields": "ProviderIds,Genres,Path", "EnableUserData": "false"})["Items"]
    bib = {}
    for it in items:
        if (it.get("Path") or "").startswith(sofort.WURZEL):
            continue
        tmdb = (it.get("ProviderIds") or {}).get("Tmdb")
        if tmdb:
            art = "movie" if it["Type"] == "Movie" else "tv"
            bib[(art, int(tmdb))] = {"id": it["Id"], "name": it["Name"], "art": art,
                                     "genres": set(it.get("Genres") or []), "jahr": it.get("ProductionYear")}
    return bib


def _signale(jid, seerr_id, bib):
    nach_id = {v["id"]: k for k, v in bib.items()}
    sig = defaultdict(lambda: {"gewicht": 0.0, "titel": None})
    gesehen = set()

    def plus(k, w, titel):
        sig[k]["gewicht"] += w
        sig[k]["titel"] = sig[k]["titel"] or titel

    basis = {"userId": jid, "Recursive": "true", "Fields": "ProviderIds,UserData"}
    for it in jf("GET", "/Items", params={**basis, "IncludeItemTypes": "Movie", "IsPlayed": "true"})["Items"]:
        k = nach_id.get(it["Id"])
        if k:
            plus(k, 1.0 * _abklingen(it["UserData"].get("LastPlayedDate")), it["Name"])
            gesehen.add(k)
    folgen = defaultdict(list)
    for it in jf("GET", "/Items", params={**basis, "IncludeItemTypes": "Episode", "IsPlayed": "true"})["Items"]:
        folgen[it.get("SeriesId")].append(it["UserData"].get("LastPlayedDate") or "")
    for sid, daten in folgen.items():
        k = nach_id.get(sid)
        if k:
            plus(k, (1.0 + min(0.5, 0.05 * (len(daten) - 1))) * _abklingen(max(daten)), bib[k]["name"])
            gesehen.add(k)
    for it in jf("GET", "/Items", params={**basis, "IncludeItemTypes": "Movie,Series", "IsFavorite": "true"})["Items"]:
        k = nach_id.get(it["Id"])
        if k:
            plus(k, 1.5, it["Name"])
    for it in jf("GET", "/Items", params={**basis, "IncludeItemTypes": "Movie,Episode", "IsResumable": "true"})["Items"]:
        ud = it["UserData"]
        k = nach_id.get(it.get("SeriesId") or it["Id"])
        if not k or not ud.get("PlaybackPositionTicks"):
            continue
        gesehen.add(k)
        alt = _abklingen(ud.get("LastPlayedDate")) < 0.5 ** (14 / HALBWERTSZEIT_TAGE)
        if it["Type"] == "Movie" and (ud.get("PlayedPercentage") or 0) < 20 and alt:
            plus(k, -0.5, it["Name"])
    if seerr_id:
        for a in sr("/request", ttl=600, take=100, requestedBy=seerr_id)["results"]:
            m = a.get("media") or {}
            if m.get("tmdbId") and a.get("type") in ("movie", "tv"):
                k = (a["type"], int(m["tmdbId"]))
                plus(k, 1.0 * _abklingen(a.get("createdAt")), (bib.get(k) or {}).get("name"))
    return dict(sig), gesehen


def _kandidaten(sig):
    top = sorted(((k, s) for k, s in sig.items() if s["gewicht"] > 0), key=lambda x: -x[1]["gewicht"])[:10]
    kand = defaultdict(lambda: {"punkte": 0.0, "info": None, "quellen": defaultdict(float)})
    for k, s in top:
        try:
            res = sr(f"/{k[0]}/{k[1]}/recommendations", page=1, language="de")["results"]
        except Exception as exc:
            log.warning("Filmwunsch: Empfehlungen zu %s nicht geladen: %s", k, exc)
            continue
        for rang, r in enumerate(res[:20]):
            if r.get("mediaType") not in ("movie", "tv"):
                continue
            kk = (r["mediaType"], int(r["id"]))
            w = s["gewicht"] * (1 - rang / 25)
            kand[kk]["punkte"] += w
            kand[kk]["info"] = r
            kand[kk]["quellen"][k] += w
    for k, s in sig.items():
        if s["gewicht"] < 0 and k in kand:
            kand[k]["punkte"] += s["gewicht"]
    return kand


def _genre_auffuellen(sig, gesehen, bib, schon):
    gewicht = defaultdict(float)
    for k, s in sig.items():
        for g in (bib.get(k) or {}).get("genres", ()):
            gewicht[g] += s["gewicht"]
    werte = []
    for k, it in bib.items():
        if k in gesehen or k in sig or k in schon:
            continue
        p = sum(gewicht[g] for g in it["genres"])
        if p > 0:
            werte.append((p, k))
    return [k for _, k in sorted(werte, reverse=True)]


def _erste_folge(jid, serie_id):
    folgen = jf("GET", "/Items", params={"userId": jid, "ParentId": serie_id, "Recursive": "true",
                                          "IncludeItemTypes": "Episode", "IsPlayed": "false",
                                          "SortBy": "ParentIndexNumber,IndexNumber", "Limit": "10"})["Items"]
    regulaer = [f for f in folgen if (f.get("ParentIndexNumber") or 0) > 0]
    return (regulaer or folgen or [{}])[0].get("Id")


def _eintraege(jid, keys, bib):
    ids = []
    for k in keys:
        it = bib[k]
        eid = it["id"] if it["art"] == "movie" else _erste_folge(jid, it["id"])
        if eid:
            ids.append(eid)
    return ids


def _playlist(user, jid, art, name, ids):
    with S.db() as c:
        row = c.execute("SELECT playlist_id, name FROM film_playlist WHERE benutzer=? AND art=?",
                        (user["name"], art)).fetchone()
    pid = row["playlist_id"] if row else None
    if pid:
        try:
            alt = [i["Id"] for i in jf("GET", f"/Playlists/{pid}/Items", params={"userId": jid})["Items"]]
        except Exception:
            alt, pid = None, None
    if not ids:
        if pid:
            jf("DELETE", f"/Items/{pid}")
        with S.db() as c:
            c.execute("DELETE FROM film_playlist WHERE benutzer=? AND art=?", (user["name"], art))
        return
    if pid and alt == ids and row["name"] == name:
        return
    if pid:
        jf("DELETE", f"/Items/{pid}")
    pid = jf("POST", "/Playlists", json={"Name": name, "Ids": ids, "UserId": jid,
                                         "MediaType": "Video", "IsPublic": False})["Id"]
    with S.db() as c:
        c.execute("INSERT OR REPLACE INTO film_playlist (benutzer, art, playlist_id, name, geaendert) VALUES (?,?,?,?,?)",
                  (user["name"], art, pid, name, time.time()))


def _neu(kand, bib, sig):
    status = {2: "angefragt", 3: "angefragt", 4: "teilweise", 5: "vorhanden"}
    liste = []
    for k, c in sorted(kand.items(), key=lambda x: -x[1]["punkte"]):
        if k in bib or k in sig or c["punkte"] <= 0:
            continue
        r = c["info"]
        liste.append({"art": k[0], "tmdb": k[1], "titel": r.get("title") or r.get("name"),
                      "jahr": (r.get("releaseDate") or r.get("firstAirDate") or "")[:4],
                      "poster": r.get("posterPath"), "punkte": round(c["punkte"], 2),
                      "genres": r.get("genreIds") or [], "sprache": r.get("originalLanguage"),
                      "status": status.get((r.get("mediaInfo") or {}).get("status"), "neu"),
                      "weil": [sig[q]["titel"] for q, _ in sorted(c["quellen"].items(), key=lambda x: -x[1])[:2]
                               if sig.get(q, {}).get("titel")]})
        if len(liste) >= 30:
            break
    return liste


def lauf():
    if not _lauf_lock.acquire(blocking=False):
        return
    try:
        t0 = time.time()
        bib = _bibliothek()
        personen = [(u, jid, sid, *_signale(jid, sid, bib)) for u, jid, sid in _personen()]
        for u, _, sid, sig, _ in personen:
            _seerr_ids[u["name"]] = sid
            for k, titel in _abgelehnt(u["name"]).items():
                sig[k] = {"gewicht": -1.0, "titel": titel}
        familie = defaultdict(float)
        for _, _, _, sig, _ in personen:
            for k, s in sig.items():
                if k in bib and s["gewicht"] > 0:
                    familie[k] += s["gewicht"]
        for user, jid, sid, sig, gesehen in personen:
            try:
                _person(user, jid, sig, gesehen, bib, familie)
            except Exception:
                log.exception("Filmwunsch: %s", user["name"])
        log.info("Filmwunsch: %d Personen in %.0f s, Bibliothek %d Titel", len(personen), time.time() - t0, len(bib))
    finally:
        _lauf_lock.release()


def _person(user, jid, sig, gesehen, bib, familie):
    positiv = {k: s for k, s in sig.items() if s["gewicht"] > 0}
    kand = _kandidaten(sig)
    vorhanden = [k for k, c in sorted(kand.items(), key=lambda x: -x[1]["punkte"])
                 if k in bib and k not in gesehen and k not in sig and c["punkte"] > 0]
    playlists = {}
    if len(positiv) >= 3:
        fuer = vorhanden[:20]
        if len(fuer) < 5:
            fuer += _genre_auffuellen(sig, gesehen, bib, set(fuer))[:10 - len(fuer)]
        playlists["fuer_dich"] = (NAMEN["fuer_dich"], fuer)
        stark = sorted(positiv.items(), key=lambda x: -x[1]["gewicht"])
        nr = 0
        for k, s in stark[:5]:
            treffer = [kk for kk in vorhanden if kand[kk]["quellen"].get(k, 0) > 0]
            if len(treffer) >= 3 and s["titel"] and nr < 2:
                nr += 1
                tat = "geschaut" if k in gesehen else "gewünscht"
                playlists[f"weil_{nr}"] = (f"Weil du «{s['titel']}» {tat} hast", treffer[:15])
        playlists["beliebt"] = ("", [])
    else:
        beliebt = [k for k, _ in sorted(familie.items(), key=lambda x: -x[1]) if k not in gesehen and k not in sig][:12]
        playlists["beliebt"] = (NAMEN["beliebt"], beliebt)
        playlists["fuer_dich"] = ("", [])
    for nr in (1, 2):
        playlists.setdefault(f"weil_{nr}", ("", []))
    for art, (name, keys) in list(playlists.items()):
        if len(keys) < MINDESTENS:
            name, keys = "", []
            playlists[art] = (name, keys)
        try:
            _playlist(user, jid, art, name, _eintraege(jid, keys, bib))
        except httpx.HTTPStatusError as e:
            log.warning("Filmwunsch %s: Playlist %s nicht geschrieben: %s %s", user["name"], art,
                        e.response.status_code, e.response.text[:200])
    ergebnis = {
        "signale": sorted(({"art": k[0], "tmdb": k[1], "titel": s["titel"], "gewicht": round(s["gewicht"], 2)}
                           for k, s in sig.items()), key=lambda x: -x["gewicht"]),
        "playlists": {n: [bib[k]["name"] for k in keys] for _, (n, keys) in playlists.items() if n},
        "neu": _neu(kand, bib, sig),
        "bibliothek": [{"art": k[0], "tmdb": k[1], "titel": bib[k]["name"], "jahr": bib[k]["jahr"],
                        "jellyfin_id": bib[k]["id"], "status": "vorhanden"}
                       for k in (playlists["fuer_dich"][1] or playlists["beliebt"][1])],
        "serien": [k[1] for k in gesehen if k[0] == "tv"],
        "zeit": time.time(),
    }
    with _ergebnis_lock:
        _ergebnis[user["name"]] = ergebnis
    log.info("Filmwunsch %s: %d Signale, %d für dich, %d Weil-du-Reihen, %d neue", user["name"], len(positiv),
             len(playlists["fuer_dich"][1]), sum(1 for a, (n, _) in playlists.items() if a.startswith("weil") and n),
             len(ergebnis["neu"]))


def _schleife():
    time.sleep(120)
    while True:
        try:
            lauf()
        except Exception:
            log.exception("Filmwunsch: Lauf fehlgeschlagen")
        time.sleep(VORRECHNEN_SEKUNDEN)


def jellyfin_person(token):
    zeit, user = _token_cache.get(token, (0, None))
    if user and time.time() - zeit < 600:
        return user
    try:
        r = S.http.get(f"{JF_URL}/Users/Me", headers={"Authorization": f'MediaBrowser Token="{token}"'})
        name = r.json()["Name"].lower() if r.status_code == 200 else None
    except Exception:
        name = None
    user = next((u for u in S.USERS.values() if (u.get("jellyfin_user") or u["name"]).lower() == name), None)
    if user:
        _token_cache[token] = (time.time(), user)
    return user


def _abgelehnt(name):
    with S.db() as c:
        rows = c.execute("SELECT art, tmdb, titel FROM film_abgelehnt WHERE benutzer=?", (name,)).fetchall()
    return {(r[0], r[1]): r[2] for r in rows}


def _angefragt():
    st = {}
    for a in sr("/request", ttl=120, take=500)["results"]:
        m = a.get("media") or {}
        if m.get("tmdbId") and a.get("type") in ("movie", "tv"):
            st[(a["type"], int(m["tmdbId"]))] = m.get("status")
    return st


def _status(k, bib, angefragt):
    if k in bib:
        return "vorhanden"
    return "angefragt" if k in angefragt else "neu"


def _eintrag(r, art=None):
    art = art or r.get("mediaType")
    return {"art": art, "tmdb": int(r["id"]), "titel": r.get("title") or r.get("name"),
            "jahr": (r.get("releaseDate") or r.get("firstAirDate") or "")[:4],
            "poster": POSTER + r["posterPath"] if r.get("posterPath") else None}


def _mit_status(eintraege, bib, angefragt, weg):
    nach_tmdb = {k: v["id"] for k, v in bib.items()}
    aus = []
    for e in eintraege:
        k = (e["art"], e["tmdb"])
        if k in weg:
            continue
        e["status"] = _status(k, bib, angefragt)
        e["jellyfin_id"] = nach_tmdb.get(k)
        aus.append(e)
    return aus


def _neue_staffeln(serien, bib):
    heute = date.today().isoformat()
    aus = []
    for tmdb in serien:
        try:
            tv = sr(f"/tv/{tmdb}", ttl=6 * 3600, language="de")
        except Exception:
            continue
        status = {s["seasonNumber"]: s.get("status") for s in (tv.get("mediaInfo") or {}).get("seasons", [])}
        for s in tv.get("seasons", []):
            n = s.get("seasonNumber") or 0
            if n > 0 and s.get("airDate") and s["airDate"] <= heute and status.get(n, 1) in (1, None):
                e = _eintrag(tv, "tv")
                e.update(staffel=n, status="neu", jellyfin_id=(bib.get(("tv", tmdb)) or {}).get("id"),
                         poster=POSTER + s["posterPath"] if s.get("posterPath") else e["poster"])
                aus.append(e)
                break
    return aus


def _ergebnis_von(user):
    with _ergebnis_lock:
        e = _ergebnis.get(user["name"])
    if e is None:
        if _lauf_lock.acquire(timeout=60):
            _lauf_lock.release()
        with _ergebnis_lock:
            e = _ergebnis.get(user["name"])
        if e is None:
            lauf()
            with _ergebnis_lock:
                e = _ergebnis.get(user["name"])
    return e


def seite(user):
    e = _ergebnis_von(user)
    if e is None:
        return 404, {"status": "fehler", "meldung": "Für dich gibt es noch keine Empfehlungen (kein Jellyfin-Konto gefunden)."}
    bib, angefragt, weg = _bibliothek_kurz(), _angefragt(), _abgelehnt(user["name"])
    neu = [dict(x, poster=POSTER + x["poster"] if x.get("poster") else None) for x in e["neu"]]
    neu = _mit_status(neu, bib, angefragt, weg)
    reihen = [{"titel": "Deine Wünsche", "id": "wuensche", "eintraege": _wuensche(user, bib, angefragt)},
              {"titel": "Für dich", "eintraege": [x for x in neu if x["status"] != "vorhanden"][:20]}]
    gruppen = defaultdict(list)
    for x in neu:
        if x.get("weil"):
            gruppen[x["weil"][0]].append(x)
    for quelle, liste in sorted(gruppen.items(), key=lambda g: -len(g[1]))[:2]:
        if len(liste) >= 3:
            reihen.append({"titel": f"Weil du «{quelle}» magst", "eintraege": liste[:15]})
    staffeln = _neue_staffeln(e["serien"], bib)
    if staffeln:
        reihen.append({"titel": "Neue Staffeln deiner Serien", "eintraege": staffeln})
    if e["bibliothek"]:
        reihen.append({"titel": "Schon da – noch nicht geschaut", "eintraege": [
            dict(x, poster=f"/Items/{x['jellyfin_id']}/Images/Primary?maxHeight=450") for x in e["bibliothek"]]})
    reihen.append({"titel": "Gerade im Trend", "eintraege": _trend(bib, angefragt, weg)})
    reihen = [r for r in reihen if r["eintraege"]]
    return 200, {"status": "ok", "name": user["name"], "reihen": reihen}


def _wuensche(user, bib, angefragt):
    sid = _seerr_ids.get(user["name"])
    if not sid:
        return []
    with S.db() as c:
        weg = {(r[0], r[1]) for r in c.execute("SELECT art, tmdb FROM film_wunsch_weg WHERE benutzer=?", (user["name"],))}
    jetzt = datetime.now(timezone.utc)
    grenze, frisch = (jetzt - timedelta(days=60)).isoformat(), (jetzt - timedelta(days=14)).isoformat()
    keys = []
    for a in sr("/request", ttl=120, take=40, requestedBy=sid, sort="added")["results"]:
        m = a.get("media") or {}
        k = (a.get("type"), int(m["tmdbId"])) if m.get("tmdbId") else None
        if not k or k[0] not in ("movie", "tv") or k in weg or k in keys or (a.get("createdAt") or "") < grenze:
            continue
        if m.get("status") == 5 and (m.get("mediaAddedAt") or m.get("updatedAt") or "") < frisch:
            continue
        keys.append(k)

    def info(k):
        try:
            return _eintrag(sr(f"/{k[0]}/{k[1]}", language="de"), k[0])
        except Exception:
            return None
    with ThreadPoolExecutor(6) as ex:
        eintraege = [e for e in ex.map(info, keys[:15]) if e]
    nach_tmdb = {k: v["id"] for k, v in bib.items()}
    for e in eintraege:
        k = (e["art"], e["tmdb"])
        e["status"] = "vorhanden" if k in bib else "angefragt"
        e["jellyfin_id"] = nach_tmdb.get(k)
    return eintraege


def _trend(bib, angefragt, weg):
    try:
        res = sr("/discover/trending", ttl=6 * 3600, page=1, language="de")["results"]
    except Exception as exc:
        log.warning("Filmwunsch: Trend nicht geladen: %s", exc)
        return []
    return _mit_status([_eintrag(r) for r in res if r.get("mediaType") in ("movie", "tv") and r.get("posterPath")],
                       bib, angefragt, weg)[:20]


def wunsch_ausblenden(user, body):
    art, tmdb = body.get("art"), body.get("tmdb")
    if art not in ("movie", "tv") or not str(tmdb).isdigit():
        return 400, {"status": "fehler", "meldung": "art und tmdb fehlen."}
    with S.db() as c:
        c.execute("INSERT OR IGNORE INTO film_wunsch_weg VALUES (?,?,?)", (user["name"], art, int(tmdb)))
    return 200, {"status": "ok", "meldung": "Aus «Deine Wünsche» entfernt."}


SPRACHEN_ALLE = "de|en|fr|es|it|nl|da|sv|no|ko|ja"
REIHENFOLGE = {"movie": [28, 35, 18, 80, 53, 878, 14, 12, 16, 10751, 27, 10749, 99, 36, 9648, 10752, 10402, 37],
               "tv": [18, 80, 35, 10765, 10759, 9648, 16, 99, 10751, 10762, 10764, 10768, 37]}


def kategorien():
    aus = {}
    for art, pfad in (("movie", "/genres/movie"), ("tv", "/genres/tv")):
        rang = REIHENFOLGE[art]
        genres = [g for g in sr(pfad, ttl=7 * 86400, language="de") if g["id"] in rang]
        aus[art] = [{"id": g["id"], "name": g["name"]} for g in sorted(genres, key=lambda g: rang.index(g["id"]))]
    return 200, {"status": "ok", **aus}


def _discover(art, seite=1, **filter_):
    pfad = "/discover/movies" if art == "movie" else "/discover/tv"
    try:
        res = sr(pfad, ttl=12 * 3600, page=seite, **filter_)["results"]
    except Exception as exc:
        log.warning("Filmwunsch: Stöbern %s %s nicht geladen: %s", art, filter_, exc)
        return []
    return [_eintrag(r, art) for r in res if r.get("posterPath")]


def kategorie(user, params):
    art = "tv" if params.get("art") == "tv" else "movie"
    genre = params.get("genre") or ""
    if not genre.isdigit():
        return 400, {"status": "fehler", "meldung": "genre fehlt."}
    _, k = kategorien()
    name = next((g["name"] for g in k[art] if str(g["id"]) == genre), "diese Kategorie")
    nur_neu, nur_de = params.get("zeitraum") == "neu", params.get("sprache") == "de"
    seite = min(max(int(params.get("seite") or 1) if str(params.get("seite") or 1).isdigit() else 1, 1), 20)
    heute = date.today()
    datum = "primaryReleaseDate" if art == "movie" else "firstAirDate"
    ab = (heute - timedelta(days=730)).isoformat()
    basis = {"genre": genre, "language": "de" if nur_de else SPRACHEN_ALLE}
    if nur_neu:
        basis[datum + "Gte"] = ab
    bib, angefragt, weg = _bibliothek_kurz(), _angefragt(), _abgelehnt(user["name"])
    beliebt = dict(basis, sortBy="popularity.desc", voteCountGte=5 if nur_de or nur_neu else 20)
    if seite > 1:
        return 200, {"status": "ok", "reihen": [{"id": "beliebt", "titel": f"Beliebt: {name}",
                     "eintraege": _mit_status(_discover(art, seite, **beliebt), bib, angefragt, weg)}]}
    abfragen = {
        "beliebt": beliebt,
        "top": dict(basis, sortBy="vote_average.desc", voteCountGte=(50 if nur_de else 1000) if art == "movie" else
                    (30 if nur_de else 500), **{datum + "Lte": (heute - timedelta(days=180)).isoformat()}),
        "neu": dict(basis, sortBy="popularity.desc", voteCountGte=5,
                    **{datum + "Gte": (heute - timedelta(days=365)).isoformat(), datum + "Lte": heute.isoformat()}),
    }
    with ThreadPoolExecutor(3) as ex:
        roh = {key: ex.submit(_discover, art, 1, **f) for key, f in abfragen.items()}
        roh = {key: f.result() for key, f in roh.items()}
    e = _ergebnis_von(user) or {"neu": [], "signale": []}
    fuer = [dict(x, poster=POSTER + x["poster"] if x.get("poster") else None) for x in e["neu"]
            if x["art"] == art and int(genre) in (x.get("genres") or [])
            and (not nur_neu or (x.get("jahr") or "0") >= ab[:4]) and (not nur_de or x.get("sprache") == "de")]
    bekannt = {(x["art"], x["tmdb"]) for x in e["signale"]}
    da = sorted(((kk, v) for kk, v in bib.items() if kk[0] == art and name in v["genres"] and kk not in bekannt
                 and kk not in weg and (not nur_neu or (v["jahr"] or 0) >= int(ab[:4]))),
                key=lambda x: -(x[1]["jahr"] or 0))
    reihen = [
        {"id": "fuer", "titel": f"Für dich: {name}", "eintraege": _mit_status(fuer, bib, angefragt, weg)[:20]},
        {"id": "beliebt", "titel": f"Beliebt: {name}", "mehr": True,
         "eintraege": _mit_status(roh["beliebt"], bib, angefragt, weg)},
        {"id": "top", "titel": "Top bewertet", "eintraege": _mit_status(roh["top"], bib, angefragt, weg)},
        {"id": "neu", "titel": "Neu erschienen", "eintraege": _mit_status(roh["neu"], bib, angefragt, weg)},
        {"id": "da", "titel": "Schon da – noch nicht geschaut", "eintraege": [
            {"art": kk[0], "tmdb": kk[1], "titel": v["name"], "jahr": v["jahr"], "jellyfin_id": v["id"],
             "status": "vorhanden", "poster": f"/Items/{v['id']}/Images/Primary?maxHeight=450"} for kk, v in da[:20]]},
    ]
    return 200, {"status": "ok", "name": name, "reihen": [r for r in reihen if r["eintraege"]]}


KACHEL = "https://image.tmdb.org/t/p/w780"


def _seerr_liste(pfad, art=None, **params):
    try:
        res = sr(pfad, ttl=6 * 3600, **params)["results"]
    except Exception as exc:
        log.warning("Filmwunsch: %s nicht geladen: %s", pfad, exc)
        return []
    return [_eintrag(r, art) for r in res if r.get("posterPath") and (art or r.get("mediaType") in ("movie", "tv"))]


def _genre_kacheln(art):
    rang = REIHENFOLGE[art]
    try:
        roh = sr(f"/discover/genreslider/{art}", ttl=86400, language="de")
    except Exception as exc:
        log.warning("Filmwunsch: Genre-Kacheln %s nicht geladen: %s", art, exc)
        _, k = kategorien()
        return [dict(g, bild=None) for g in k[art]]
    genres = sorted((g for g in roh if g["id"] in rang), key=lambda g: rang.index(g["id"]))
    return [{"id": g["id"], "name": g["name"], "bild": KACHEL + g["backdrops"][0] if g.get("backdrops") else None}
            for g in genres]


def stoebern(user):
    bib, angefragt, weg = _bibliothek_kurz(), _angefragt(), _abgelehnt(user["name"])
    abfragen = {
        "trend": lambda: _seerr_liste("/discover/trending", page=1, language="de"),
        "filme": lambda: _discover("movie", 1, sortBy="popularity.desc", language=SPRACHEN_ALLE),
        "kino": lambda: _seerr_liste("/discover/movies/upcoming", "movie", page=1, language="de"),
        "serien": lambda: _discover("tv", 1, sortBy="popularity.desc", language=SPRACHEN_ALLE),
        "serien_neu": lambda: _seerr_liste("/discover/tv/upcoming", "tv", page=1, language="de"),
        "genres_film": lambda: _genre_kacheln("movie"),
        "genres_serie": lambda: _genre_kacheln("tv"),
    }
    with ThreadPoolExecutor(len(abfragen)) as ex:
        roh = {k: ex.submit(f) for k, f in abfragen.items()}
        roh = {k: f.result() for k, f in roh.items()}
    titel = {"trend": "Im Trend", "filme": "Beliebte Filme", "kino": "Demnächst im Kino",
             "serien": "Beliebte Serien", "serien_neu": "Neue Serien"}
    reihen = [{"id": k, "titel": t, "eintraege": _mit_status(roh[k], bib, angefragt, weg)} for k, t in titel.items()]
    return 200, {"status": "ok", "reihen": [r for r in reihen if r["eintraege"]],
                 "genres": {"movie": roh["genres_film"], "tv": roh["genres_serie"]}}


def _bibliothek_kurz():
    zeit, bib = _cache.get("bibliothek", (0, None))
    if bib is None or time.time() - zeit > 300:
        bib = _bibliothek()
        _cache["bibliothek"] = (time.time(), bib)
    return bib


DEUTEN_FILM = """Du hilfst einer Familie in der Schweiz, Filme und Serien für ihren privaten Mediaserver zu finden.
Schlage zum Wunsch 12 echte, auf TMDB bekannte Filme oder Serien vor, die genau passen (Stimmung, Genre, Epoche,
Zielgruppe). Ist der Wunsch selbst ein Titel (auch ungenau, übersetzt oder mit Tippfehler geschrieben, etwa
«der pate 2»), dann sucht die Person genau diesen: Er steht an erster Stelle, danach kommen weitere Teile der
Reihe und ähnliche Titel. Nennt der Wunsch dagegen ein Vorbild («wie X», «so etwas wie X»), dann nenne ähnliche
Titel, nicht das Vorbild selbst. Wenn die Person ausdrücklich
Serien oder Filme will, nur diese. Der Geschmack der Person (Titel, die sie mag) ist nur Hintergrund; der Wunsch geht vor.
"titel": Originaltitel, wie er auf TMDB steht; "jahr": Erscheinungsjahr (bei Serien die erste Staffel);
"art": "movie" oder "tv"; "ueberschrift": kurze deutsche Überschrift, höchstens 6 Wörter."""
SCHEMA_FILM = {
    "type": "object",
    "properties": {
        "ueberschrift": {"type": "string"},
        "vorschlaege": {"type": "array", "items": {
            "type": "object",
            "properties": {"titel": {"type": "string"}, "jahr": {"type": "integer"},
                           "art": {"type": "string", "enum": ["movie", "tv"]}},
            "required": ["titel", "jahr", "art"], "additionalProperties": False}},
    },
    "required": ["ueberschrift", "vorschlaege"],
    "additionalProperties": False,
}
_deutungen = {}
MODELL_FILM = "claude-haiku-5-5"


def _deuten(q, mag):
    import entdecken
    schluessel = (S.norm(q), tuple(mag))
    if schluessel in _deutungen and time.time() - _deutungen[schluessel][0] < 86400:
        return _deutungen[schluessel][1]
    client = entdecken._client()
    if client is None:
        return None
    start = time.time()
    hinweis = f"\nDie Person mag: {', '.join(mag)}" if mag else ""
    modell = S.CONFIG.get("claude_modell_film") or MODELL_FILM
    ausweich = {} if modell.startswith("claude-haiku") else {"betas": ["server-side-fallback-2026-07-01"],
                                                             "fallbacks": "default"}
    try:
        r = client.beta.messages.create(
            model=modell, max_tokens=3000,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA_FILM}},
            system=DEUTEN_FILM, messages=[{"role": "user", "content": f"Wunsch: {q}{hinweis}"}], **ausweich)
        if r.stop_reason != "end_turn":
            raise ValueError(f"stop_reason {r.stop_reason}")
        d = json.loads(next(b.text for b in r.content if b.type == "text"))
    except Exception as exc:
        log.warning("Filmwunsch: Deutung «%s» fehlgeschlagen (%.1f s): %s", q, time.time() - start, exc)
        return None
    log.info("Filmwunsch: Deutung «%s» mit %s in %.1f s (%d/%d Tokens): %d Vorschläge", q, modell,
             time.time() - start, r.usage.input_tokens, r.usage.output_tokens, len(d["vorschlaege"]))
    _deutungen[schluessel] = (time.time(), d)
    return d


def _nachschlagen(v):
    try:
        res = sr("/search", query=v["titel"], page=1, language="de")["results"]
    except Exception:
        return None
    passend = [r for r in res if r.get("mediaType") == v["art"]]
    for r in passend:
        jahr = (r.get("releaseDate") or r.get("firstAirDate") or "0")[:4]
        if jahr.isdigit() and abs(int(jahr) - v["jahr"]) <= 1:
            return _eintrag(r)
    return _eintrag(passend[0]) if passend else None


def _woerter(text):
    text = unicodedata.normalize("NFKD", (text or "").replace("ß", "ss"))
    return re.findall(r"[a-z0-9]+", "".join(ch for ch in text if not unicodedata.combining(ch)).lower())


def _ist_titel(q, roh):
    w = _woerter(q)
    if not w:
        return False
    for r in [r for r in roh if r.get("mediaType") in ("movie", "tv")][:8]:
        for t in (r.get("title") or r.get("name"), r.get("originalTitle") or r.get("originalName")):
            tw = _woerter(t)
            if all(x in tw for x in w[:-1]) and any(y.startswith(w[-1]) for y in tw):
                return True
    return False


def suche(user, q, ki=None):
    import entdecken
    q = (q or "").strip()[:200]
    if not q:
        return 400, {"status": "fehler", "meldung": "Suchtext fehlt."}
    bib, angefragt, weg = _bibliothek_kurz(), _angefragt(), _abgelehnt(user["name"])
    roh = sr("/search", ttl=600, query=q, page=1, language="de")["results"]
    beschreibung = len(q.split()) >= 3 and not _ist_titel(q, roh)
    lohnt = beschreibung and entdecken._client() is not None
    deutung = None
    if (ki is None and lohnt) or (ki == "1" and len(q.split()) >= 3):
        e = _ergebnis_von(user) or {}
        mag = [s["titel"] for s in e.get("signale", []) if s["gewicht"] > 0 and s["titel"]][:8]
        deutung = _deuten(q, mag)
    if deutung:
        with ThreadPoolExecutor(12) as pool:
            treffer = [x for x in pool.map(_nachschlagen, deutung["vorschlaege"][:15]) if x]
        titel = deutung["ueberschrift"]
    else:
        treffer, titel = [_eintrag(r) for r in roh if r.get("mediaType") in ("movie", "tv")], f"Suche «{q}»"
    gesehen, eindeutig = set(), []
    for x in treffer:
        if (x["art"], x["tmdb"]) not in gesehen:
            gesehen.add((x["art"], x["tmdb"]))
            eindeutig.append(x)
    return 200, {"status": "ok", "titel": titel, "ki": bool(deutung), "ki_moeglich": lohnt and not deutung,
                 "eintraege": _mit_status(eindeutig, bib, angefragt, weg)}


def wunsch(user, body):
    art, tmdb = body.get("art"), body.get("tmdb")
    if art not in ("movie", "tv") or not str(tmdb).isdigit():
        return 400, {"status": "fehler", "meldung": "art und tmdb fehlen."}
    if user["name"] not in _seerr_ids:
        _ergebnis_von(user)
    sid = _seerr_ids.get(user["name"])
    if not sid:
        return 403, {"status": "fehler", "meldung": "Kein Seerr-Konto verknüpft."}
    daten = {"mediaType": art, "mediaId": int(tmdb)}
    if art == "tv":
        daten["seasons"] = [int(s) for s in (body.get("staffeln") or [1])]
    r = S.http.post(f"{SR_URL}/api/v1/request", headers={"X-Api-Key": SR_KEY, "X-Api-User": str(sid)}, json=daten)
    if r.status_code not in (200, 201):
        log.warning("Filmwunsch %s: Anfrage %s %s abgelehnt: %s %s", user["name"], art, tmdb, r.status_code, r.text[:200])
        meldung = (r.json().get("message") if r.headers.get("content-type", "").startswith("application/json") else None)
        return 409 if r.status_code == 409 else 502, {"status": "fehler", "meldung": meldung or f"Seerr: HTTP {r.status_code}"}
    with _cache_lock:
        for k in [k for k in _cache if isinstance(k, tuple) and k[0] == "/request"]:
            _cache.pop(k, None)
    _staffelstand.pop(int(tmdb), None)
    log.info("Filmwunsch %s: gewünscht %s %s %s", user["name"], art, tmdb, daten.get("seasons", ""))
    return 200, {"status": "angefragt", "meldung": "Gewünscht. Sobald es da ist, steht es in Jellyfin."}


def ablehnen(user, body):
    art, tmdb = body.get("art"), body.get("tmdb")
    if art not in ("movie", "tv") or not str(tmdb).isdigit():
        return 400, {"status": "fehler", "meldung": "art und tmdb fehlen."}
    with S.db() as c:
        if body.get("rueckgaengig"):
            c.execute("DELETE FROM film_abgelehnt WHERE benutzer=? AND art=? AND tmdb=?", (user["name"], art, int(tmdb)))
            return 200, {"status": "ok", "meldung": "Wieder erlaubt."}
        c.execute("INSERT OR REPLACE INTO film_abgelehnt VALUES (?,?,?,?,?)",
                  (user["name"], art, int(tmdb), (body.get("titel") or "")[:200], time.time()))
    log.info("Filmwunsch %s: abgelehnt %s %s %s", user["name"], art, tmdb, body.get("titel"))
    return 200, {"status": "ok", "meldung": "Kommt nicht mehr."}


def _trailer(videos):
    yt = [v for v in videos or [] if v.get("site") == "YouTube" and v.get("key")]
    for art in ("Trailer", "Teaser"):
        for v in yt:
            if v.get("type") == art:
                return {"youtube": v["key"], "name": v.get("name") or art}
    return None


def _staffeln_stand(tmdb, x=None):
    zeit, st = _staffelstand.get(tmdb, (0, None))
    if x is None and st is not None and time.time() - zeit < STAFFEL_TTL:
        return st
    if x is None:
        r = S.http.get(f"{SR_URL}/api/v1/tv/{tmdb}", headers={"X-Api-Key": SR_KEY})
        r.raise_for_status()
        x = r.json()
    mi = x.get("mediaInfo") or {}
    st = {}
    for s in mi.get("seasons") or []:
        z = {5: "da", 4: "teilweise", 2: "gewuenscht", 3: "gewuenscht"}.get(s.get("status"))
        if z:
            st[s["seasonNumber"]] = z
    for q in mi.get("requests") or []:
        if q.get("status") == 3:
            continue
        for s in q.get("seasons") or []:
            st.setdefault(s["seasonNumber"], "gewuenscht")
    if len(_staffelstand) > 300:
        for alt in sorted(_staffelstand, key=lambda kk: _staffelstand[kk][0])[:150]:
            del _staffelstand[alt]
    _staffelstand[tmdb] = (time.time(), st)
    return st


def details(user, params):
    art, tmdb = params.get("art"), params.get("tmdb") or ""
    if art not in ("movie", "tv") or not tmdb.isdigit():
        return 400, {"status": "fehler", "meldung": "art und tmdb fehlen."}
    k = (art, int(tmdb))
    zeit, d = _details.get(k, (0, None))
    if d is None or time.time() - zeit > SEERR_TTL:
        r = S.http.get(f"{SR_URL}/api/v1/{art}/{tmdb}?language=de", headers={"X-Api-Key": SR_KEY})
        if r.status_code == 404:
            return 404, {"status": "fehler", "meldung": "Titel nicht gefunden."}
        r.raise_for_status()
        x = r.json()
        laufzeit = x.get("runtime") or next(iter(x.get("episodeRunTime") or []), None)
        d = {"art": art, "tmdb": int(tmdb), "titel": x.get("title") or x.get("name"),
             "originaltitel": x.get("originalTitle") or x.get("originalName"),
             "jahr": (x.get("releaseDate") or x.get("firstAirDate") or "")[:4],
             "poster": POSTER + x["posterPath"] if x.get("posterPath") else None,
             "hintergrund": HINTERGRUND + x["backdropPath"] if x.get("backdropPath") else None,
             "beschreibung": x.get("overview") or "", "slogan": x.get("tagline") or "",
             "dauer": laufzeit, "genres": [g["name"] for g in x.get("genres") or []],
             "bewertung": round(x["voteAverage"], 1) if x.get("voteAverage") else None,
             "besetzung": [{"name": c["name"], "rolle": c.get("character") or "",
                            "bild": PROFIL + c["profilePath"] if c.get("profilePath") else None}
                           for c in ((x.get("credits") or {}).get("cast") or [])[:15]],
             "staffeln": [{"nummer": s["seasonNumber"], "name": s.get("name") or f"Staffel {s['seasonNumber']}",
                           "folgen": s.get("episodeCount"), "start": s.get("airDate")}
                          for s in x.get("seasons") or [] if s.get("seasonNumber")],
             "trailer": _trailer(x.get("relatedVideos"))}
        if len(_details) > 300:
            for alt in sorted(_details, key=lambda kk: _details[kk][0])[:150]:
                del _details[alt]
        _details[k] = (time.time(), d)
        if art == "tv":
            _staffeln_stand(int(tmdb), x)
    if art == "tv":
        try:
            st = _staffeln_stand(int(tmdb))
        except Exception as e:
            log.warning("Filmwunsch: Staffelstand %s nicht lesbar: %s", tmdb, e)
            st = {}
        d = {**d, "staffeln": [{**s, "zustand": st.get(s["nummer"], "fehlt")} for s in d["staffeln"]]}
    bib, angefragt = _bibliothek_kurz(), _angefragt()
    status = _status(k, bib, angefragt)
    return 200, {"status": "ok", **d, "zustand": status, "jellyfin_id": (bib.get(k) or {}).get("id"),
                 "abgelehnt": k in _abgelehnt(user["name"])}


def anfrage(methode, pfad, params, body, user):
    if pfad.startswith("/filme/sofort"):
        return sofort.anfrage(methode, pfad, params, body, user)
    if methode == "GET" and pfad == "/filme/seite":
        return seite(user)
    if methode == "GET" and pfad == "/filme/suche":
        return suche(user, params.get("q"), params.get("ki"))
    if methode == "POST" and pfad == "/filme/wunsch":
        return wunsch(user, body)
    if methode == "POST" and pfad == "/filme/ablehnen":
        return ablehnen(user, body)
    if methode == "POST" and pfad == "/filme/wunsch-ausblenden":
        return wunsch_ausblenden(user, body)
    if methode == "GET" and pfad == "/filme/kategorien":
        return kategorien()
    if methode == "GET" and pfad == "/filme/stoebern":
        return stoebern(user)
    if methode == "GET" and pfad == "/filme/kategorie":
        return kategorie(user, params)
    if methode == "GET" and pfad == "/filme/details":
        return details(user, params)
    if methode == "GET" and pfad == "/filme/fuerdich":
        with _ergebnis_lock:
            e = _ergebnis.get(user["name"])
        if e is None:
            return 404, {"status": "fehler", "meldung": "Noch nicht berechnet (kurz nach dem Start oder ohne Jellyfin-Konto)."}
        return 200, {"status": "ok", **e}
    if methode == "POST" and pfad == "/filme/neu-rechnen":
        threading.Thread(target=lauf, daemon=True).start()
        return 202, {"status": "gestartet", "meldung": "Empfehlungen werden neu berechnet."}
    return 404, {"status": "fehler", "meldung": "Unbekannter Pfad."}
