"""Vier Playlists pro Person, jeden Montag neu."""

import bisect
import hashlib
import json
import math
import os
import random
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

TZ = ZoneInfo("Europe/Zurich")
MEDIA = "/media"
ORDNER = {1: "music", 4: "hoerspiele"}
DEEZER = "https://api.deezer.com"
KIDS_GENRE = 95
AUDIO = {".mp3", ".flac", ".m4a", ".m4b", ".ogg", ".opus", ".wav", ".aac", ".wma", ".alac", ".aiff"}
BILDER = "/app/bilder"
NAMEN = {"neu": "Neu für dich", "favoriten": "Favoriten", "power": "Power", "entspannung": "Entspannung"}
GESPERRT = {"globi", "kasperli"}
KEINE_SEEDS = {"ncs", "various artists", "verschiedene interpreten", "spinnin records", "monstercat"}
NICHT_RUHIG = ("dubstep", "drum", "dnb", "metal", "hardcore", "hardstyle", "riddim", "trap", "punk",
               "big room", "electro house", "brostep", "neurofunk", "jump up", "rock")

S = None
E = None
CFG = {}
log = None
_lauf_lock = threading.Lock()
_dz_zeit = [0.0]


def start(server_modul):
    global S, CFG, log
    os.umask(0o002)
    S, log = server_modul, server_modul.log
    CFG = {"aktiv": True, "laenge": 30, "kinder_bibliothek_id": 4, "musik_bibliothek_id": 1,
           "kinder_sortierer": "probe", "min_gehoerte_songs": 20, **S.CONFIG.get("wochenmix", {})}
    with S.db() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS mix_auswahl (benutzer TEXT, playlist TEXT, woche TEXT, song_id TEXT);
            CREATE TABLE IF NOT EXISTS mix_vorschlag (benutzer TEXT, schluessel TEXT, woche TEXT);
            CREATE TABLE IF NOT EXISTS mix_offen (id INTEGER PRIMARY KEY, benutzer TEXT, playlist TEXT,
                titel TEXT, kuenstler TEXT, alt_titel TEXT, alt_kuenstler TEXT, woche TEXT, status TEXT,
                erstellt REAL, erledigt REAL);
            CREATE TABLE IF NOT EXISTS mix_zustand (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS kinder_log (zeit REAL, modus TEXT, ordner TEXT, grund TEXT);
        """)
        if "song_id" not in {r[1] for r in c.execute("PRAGMA table_info(mix_offen)")}:
            c.execute("ALTER TABLE mix_offen ADD COLUMN song_id TEXT")
    if CFG["aktiv"]:
        threading.Thread(target=_zeitplan, daemon=True).start()
        threading.Thread(target=_nachziehen, daemon=True).start()
    log.info("Wochenmix bereit (Kinder-Sortierer: %s)", CFG["kinder_sortierer"])


def woche(t=None):
    d = (t or datetime.now(TZ)).isocalendar()
    return f"{d[0]}-W{d[1]:02d}"


def zustand(k, v=None):
    with S.db() as c:
        if v is None:
            r = c.execute("SELECT v FROM mix_zustand WHERE k=?", (k,)).fetchone()
            return r[0] if r else None
        c.execute("INSERT OR REPLACE INTO mix_zustand VALUES (?,?)", (k, v))


def hauptkuenstler(name):
    return S.norm((name or "").replace(";", ",").split(",")[0])


_nd_tokens, _nd_lock = {}, threading.Lock()


class ND:
    def __init__(self, user):
        with _nd_lock:
            token, zeit = _nd_tokens.get(user["navidrome_user"], (None, 0))
            if not token or time.time() - zeit > 3600:
                for versuch in range(4):
                    r = S.http.post(f"{S.ND_URL}/auth/login",
                                    json={"username": user["navidrome_user"], "password": user["navidrome_password"]})
                    if r.status_code != 429:
                        break
                    time.sleep(21)
                r.raise_for_status()
                token = r.json()["token"]
                _nd_tokens[user["navidrome_user"]] = (token, time.time())
        self.h = {"x-nd-authorization": f"Bearer {token}"}

    def songs(self, **params):
        out, start = [], 0
        while True:
            r = S.http.get(f"{S.ND_URL}/api/song", headers=self.h,
                           params={"_start": start, "_end": start + 500, **params}, timeout=60)
            r.raise_for_status()
            teil = r.json()
            out += [x for x in teil if not x.get("missing")]
            if len(teil) < 500:
                return out
            start += 500

    def gehoerte(self):
        out, start = [], 0
        while True:
            r = S.http.get(f"{S.ND_URL}/api/song", headers=self.h, timeout=60,
                           params={"_start": start, "_end": start + 500, "_sort": "play_count", "_order": "DESC"})
            r.raise_for_status()
            teil = r.json()
            out += [x for x in teil if x.get("playCount", 0) > 0 and not x.get("missing")]
            if len(teil) < 500 or teil[-1].get("playCount", 0) == 0:
                return out
            start += 500


def titel_schluessel(s):
    return hauptkuenstler(s.get("albumArtist") or s.get("artist")), S.norm(s.get("title"))


class Kenntnis:
    def __init__(self, songs):
        self.ids = {s["id"] for s in songs}
        self.titel = {titel_schluessel(s) for s in songs}

    def kennt(self, s):
        return s["id"] in self.ids or titel_schluessel(s) in self.titel


MERKMALE = ("energy", "aggressive", "party", "danceable", "relaxed")
MIN_REFERENZ = 150
BEREICH = {"energy": (0.45, 0.87), "relaxed": (0.41, 0.73), "aggressive": (0.52, 0.72),
           "party": (0.50, 0.74), "danceable": (0.52, 0.76)}
RUHE_STRENG, RUHE_KUENSTLER, RUHE_LOCKER = 0.45, 0.43, 0.39
ENERGIE_RUHIG, ENERGIE_RUHIG_LOCKER, ENERGIE_NACHZUG = 0.735, 0.75, 0.76


def merkmale_roh():
    import psycopg
    with psycopg.connect(S.CONFIG["audiomuse_dsn"], connect_timeout=10) as conn:
        rows = conn.execute("""SELECT m.provider_track_id, m.file_path, s.energy, s.other_features FROM score s
                               JOIN track_server_map m ON m.item_id = s.item_id
                               WHERE s.energy IS NOT NULL""").fetchall()
    roh, schluessel = {}, {}
    for tid, pfad, energie, feats in rows:
        f = {}
        for teil in (feats or "").split(","):
            if ":" in teil:
                k, v = teil.split(":", 1)
                try:
                    f[k.strip()] = float(v)
                except ValueError:
                    pass
        schluessel[tid] = pfad or tid
        roh[pfad or tid] = {"energy": energie, "aggressive": f.get("aggressive", 0.5), "party": f.get("party", 0.5),
                     "danceable": f.get("danceable", 0.5), "relaxed": f.get("relaxed", 0.5)}
    for tid, k in schluessel.items():
        roh[tid] = roh[k]
    return roh


def skala(roh, referenz=None):
    werte = list({id(v): v for v in (referenz or roh.values())}.values())
    if not werte:
        return {}
    sortiert = {k: sorted(v[k] for v in werte) for k in MERKMALE}
    fertig, out = {}, {}
    for key, v in roh.items():
        if id(v) not in fertig:
            p = {k: bisect.bisect_right(sortiert[k], v[k]) / len(werte) for k in MERKMALE}
            a = {k: min(1.0, max(0.0, (v[k] - lo) / (hi - lo))) for k, (lo, hi) in BEREICH.items()}
            fertig[id(v)] = {"power": (2 * p["energy"] + p["aggressive"] + p["party"] + p["danceable"]) / 5,
                             "ruhe": (2 * a["relaxed"] + 3 * (1 - a["energy"]) + (1 - a["aggressive"])
                                      + (1 - a["party"]) + (1 - a["danceable"])) / 8,
                             "energie_pct": p["energy"], "energie": v["energy"]}
        out[key] = fertig[id(v)]
    return out


def skala_person(roh, alle_songs, eigene):
    ref = [m for s in alle_songs if hauptkuenstler(s.get("albumArtist") or s.get("artist")) in eigene
           for m in [merkmal_von(roh, s)] if m]
    return skala(roh, ref if len(ref) >= MIN_REFERENZ else None)


def merkmal_von(merk, s):
    m = merk.get(s.get("id"))
    if m:
        return m
    ext = os.path.splitext(s.get("path") or "")[1]
    pfad = (f'{s.get("albumArtist") or s.get("artist")}/{s.get("album")}/'
            f'{int(s.get("discNumber") or 1):02d}-{int(s.get("trackNumber") or 0):02d} - {s.get("title")}{ext}')
    return merk.get(pfad)


def dz(pfad, **params):
    warte = 0.15 - (time.time() - _dz_zeit[0])
    if warte > 0:
        time.sleep(warte)
    _dz_zeit[0] = time.time()
    try:
        r = S.http.get(f"{DEEZER}{pfad}", params=params, timeout=15)
        d = r.json()
        return d if isinstance(d, dict) and "error" not in d else {}
    except (httpx.HTTPError, ValueError):
        return {}


def dz_top(aid, name=None, n=10, holen=None):
    holen = holen or dz
    d = holen(f"/artist/{aid}/top", limit=n).get("data", [])
    if len(d) >= min(n, 5):
        return d[:n]
    name = name or holen(f"/artist/{aid}").get("name")
    if not name:
        return d[:n]
    treffer = [t for t in holen("/search", q=name, limit=60).get("data", []) if (t.get("artist") or {}).get("id") == aid]
    eindeutig = {S.norm(t.get("title_short") or t.get("title")): t for t in sorted(treffer, key=lambda t: t.get("rank", 0))}
    gesehen = {S.norm(t.get("title_short") or t.get("title")) for t in d}
    rest = [t for k, t in eindeutig.items() if k not in gesehen]
    return (d + sorted(rest, key=lambda t: -t.get("rank", 0)))[:n]


def dz_verwandte(aid, n=10, holen=None, mit_bild=False):
    holen = holen or dz
    d = holen(f"/artist/{aid}/related", limit=n).get("data", [])
    if d:
        return d[:n]
    playlists, songs, info = defaultdict(int), defaultdict(int), {}
    for pl in holen(f"/artist/{aid}/playlists", limit=10).get("data", [])[:8]:
        drin = set()
        for t in holen(f"/playlist/{pl['id']}/tracks", limit=100).get("data", []):
            a = t.get("artist") or {}
            if a.get("id") and a["id"] != aid:
                songs[a["id"]] += 1
                drin.add(a["id"])
                info[a["id"]] = a
        for i in drin:
            playlists[i] += 1
    beste = sorted((i for i in playlists if playlists[i] >= 2), key=lambda i: (-playlists[i], -songs[i]))[:n]
    if not beste:
        beste = sorted(songs, key=lambda i: -songs[i])[:n]
    return [(holen(f"/artist/{i}") or info[i]) if mit_bild else info[i] for i in beste]


_dz_artist_cache = {}


def dz_kuenstler(name):
    key = S.norm(name)
    if key not in _dz_artist_cache:
        treffer = dz("/search/artist", q=name, limit=5).get("data", [])
        best = next((a for a in treffer if S.norm(a["name"]) == key), None)
        if not best and treffer and S.ratio(S.norm(treffer[0]["name"]), key) > 0.85:
            best = treffer[0]
        _dz_artist_cache[key] = best
    return _dz_artist_cache[key]


_dz_verwandt = {}


def umfeld(kuenstler_gewicht, namen_original, anzahl=40):
    out = set(kuenstler_gewicht)
    for a, _ in sorted(kuenstler_gewicht.items(), key=lambda x: -x[1])[:anzahl]:
        if a not in _dz_verwandt:
            d = dz_kuenstler(namen_original.get(a, a))
            _dz_verwandt[a] = {hauptkuenstler(r["name"]) for r in
                               dz_verwandte(d["id"], 20)} if d else set()
        out |= _dz_verwandt[a]
    return out


def kandidaten_neu(seeds, anzahl, user, bibliothek_kuenstler, kinder_kuenstler, wochen_key, verbot=frozenset(),
                   server=None, extra=()):
    benutzer = user["name"]
    sperre = E.ablehnungen(benutzer) if E else None
    with S.db() as c:
        schon = {r[0] for r in c.execute("SELECT schluessel FROM mix_vorschlag WHERE benutzer=?", (benutzer,))}
    pool = {}
    for name, gewicht in [x for x in seeds if S.norm(x[0]) not in KEINE_SEEDS][:10]:
        a = dz_kuenstler(name)
        if not a:
            continue
        quellen = [(a, gewicht, True)]
        for r in dz_verwandte(a["id"], 8)[:6]:
            quellen.append((r, gewicht * 0.8, False))
        for art, g, bekannt in quellen:
            akey = S.norm(art["name"])
            if akey in kinder_kuenstler or akey in verbot or any(x in akey for x in GESPERRT):
                continue
            for i, t in enumerate(dz_top(art["id"], art.get("name"), 6)):
                key = f"{S.norm(t['artist']['name'])}|{S.norm(t['title'])}"
                if key in schon or (sperre and E.ist_abgelehnt(sperre, t.get("title"), t["artist"]["name"])):
                    continue
                neu_bonus = 1.0 if akey not in bibliothek_kuenstler else 0.9
                w = g * neu_bonus * (1 - i * 0.08) * random.uniform(0.7, 1.3)
                if key not in pool or pool[key][0] < w:
                    pool[key] = [w, t["title"], t["artist"]["name"], None]
    for w, s in extra:
        key = f"{S.norm(s.get('artist'))}|{S.norm(s.get('title'))}"
        if key in schon or (sperre and E.ist_abgelehnt(sperre, s.get("title"), s.get("artist"))):
            continue
        if key not in pool or pool[key][0] < w:
            pool[key] = [w, s.get("title"), s.get("artist"), s]
    auswahl, auf_server, pro_kuenstler, gesehen = [], [], defaultdict(int), set()
    for key, (w, titel, kuenstler, song) in sorted(pool.items(), key=lambda x: -x[1][0]):
        if len(auswahl) + len(auf_server) >= anzahl:
            break
        a = hauptkuenstler(kuenstler)
        if pro_kuenstler[a] >= 2:
            continue
        if song is None:
            treffer = S.find_song(user, titel, kuenstler)
            if treffer:
                song = server and server["songs"].get(treffer["id"])
                if not song or server["kennt"].kennt(song):
                    continue
                a2 = hauptkuenstler(song.get("albumArtist") or song.get("artist"))
                if a2 in kinder_kuenstler or (E and E.MUELL_TITEL.search(song.get("title") or "")):
                    continue
        if song is not None:
            if song["id"] in gesehen or titel_schluessel(song) in gesehen:
                continue
            gesehen |= {song["id"], titel_schluessel(song)}
            auf_server.append((song, key))
        else:
            auswahl.append((titel, kuenstler, key))
        pro_kuenstler[a] += 1
    with S.db() as c:
        c.executemany("INSERT INTO mix_vorschlag VALUES (?,?,?)",
                      [(benutzer, k, wochen_key) for k in [x[2] for x in auswahl] + [x[1] for x in auf_server]])
    return [(t, k) for t, k, _ in auswahl], [s for s, _ in auf_server]


def ziehen(kandidaten, anzahl, max_pro_kuenstler, ausschluss):
    pool = [(g, s) for g, s in kandidaten if g > 0 and s["id"] not in ausschluss]
    if len(pool) < anzahl * 1.5:
        pool = [(g, s) for g, s in kandidaten if g > 0]
    auswahl, pro, schon = [], defaultdict(int), set()
    schluessel = sorted(pool, key=lambda gs: -(random.random() ** (1.0 / gs[0])))
    for g, s in schluessel:
        a = hauptkuenstler(s.get("albumArtist") or s.get("artist"))
        titel = (a, S.norm(s.get("title")))
        if pro[a] >= max_pro_kuenstler or titel in schon:
            continue
        auswahl.append(s)
        pro[a] += 1
        schon.add(titel)
        if len(auswahl) >= anzahl:
            break
    random.shuffle(auswahl)
    return auswahl


def playlist_setzen(user, name, song_ids, kommentar):
    res = S.nd(user, "getPlaylists")
    alt = next((p for p in res.get("playlists", {}).get("playlist", [])
                if p["name"] == name and p.get("owner") == user["navidrome_user"]), None)
    pid = alt and alt["id"]
    if pid is None:
        S.nd(user, "createPlaylist", name=name, songId=song_ids)
        pid = next(p["id"] for p in S.nd(user, "getPlaylists")["playlists"]["playlist"]
                   if p["name"] == name and p.get("owner") == user["navidrome_user"])
    else:
        n = alt.get("songCount", 0)
        if n:
            S.nd(user, "updatePlaylist", playlistId=pid, songIndexToRemove=list(range(n)))
        if song_ids:
            S.nd(user, "updatePlaylist", playlistId=pid, songIdToAdd=song_ids)
    S.nd(user, "updatePlaylist", playlistId=pid, comment=kommentar, public="false")
    return pid


def bild_setzen(nd, user, pid, key):
    pfad = os.path.join(BILDER, f"{key}.jpg")
    if not os.path.isfile(pfad):
        return
    daten = open(pfad, "rb").read()
    pruef = hashlib.sha1(daten).hexdigest()
    merk_key = f"bild:{user['name']}:{key}:{pid}"
    if zustand(merk_key) == pruef:
        return
    r = S.http.post(f"{S.ND_URL}/api/playlist/{pid}/image", headers=nd.h,
                    files={"image": (f"{key}.jpg", daten, "image/jpeg")})
    if r.status_code < 300:
        zustand(merk_key, pruef)
        log.info("Wochenmix %s: Cover für «%s» gesetzt", user["name"], NAMEN[key])
    else:
        log.warning("Wochenmix %s: Cover für «%s» abgelehnt: %s %s", user["name"], NAMEN[key], r.status_code, r.text[:80])


def wunsch_vormerken(user, playlist, songs, w):
    n = 0
    for titel, kuenstler in songs:
        try:
            match = S.soulsync_wish(user, titel, kuenstler)
        except Exception as exc:
            log.warning("Wochenmix %s: Wunschliste für %s - %s fehlgeschlagen: %s", user["name"], kuenstler, titel, exc)
            continue
        if not match:
            continue
        with S.db() as c:
            c.execute("INSERT INTO mix_offen (benutzer,playlist,titel,kuenstler,alt_titel,alt_kuenstler,woche,status,erstellt)"
                      " VALUES (?,?,?,?,?,?,?,?,?)",
                      (user["name"], playlist, titel, kuenstler, match["name"], ", ".join(match.get("artists", [])),
                       w, "offen", time.time()))
        n += 1
    return n


def klangnachbarn(gehoert, seed_gewicht, kennt, musik_songs, kinder_kuenstler, nah, n_seeds=12):
    if not E:
        return []
    jetzt = datetime.now(timezone.utc)

    def frisch(s):
        try:
            return (jetzt - datetime.fromisoformat(s["playDate"].replace("Z", "+00:00"))).days <= 90
        except (KeyError, ValueError, AttributeError):
            return False
    seeds = [s for s in gehoert if frisch(s)][:n_seeds] or gehoert[:n_seeds]
    out = []
    for s in seeds:
        g = seed_gewicht.get(hauptkuenstler(s.get("albumArtist") or s.get("artist")), 1.0)
        for i, sid in enumerate(E.audiomuse_aehnlich(s["id"], 25)):
            x = musik_songs.get(sid)
            if not x or kennt.kennt(x):
                continue
            a = hauptkuenstler(x.get("albumArtist") or x.get("artist"))
            if a not in nah or a in kinder_kuenstler or a in KEINE_SEEDS or any(y in a for y in GESPERRT) or \
                    E.MUELL_TITEL.search(x.get("title") or ""):
                continue
            out.append((g * 0.8 * (1 - i * 0.03) * random.uniform(0.7, 1.3), x))
    return out


def lauf_person(user, roh, alle_songs, kinder_kuenstler, w):
    name = user["name"]
    nd = ND(user)
    musik, kinder = CFG["musik_bibliothek_id"], CFG["kinder_bibliothek_id"]
    gehoert = [s for s in nd.songs(_sort="play_count", _order="DESC")
               if s.get("playCount", 0) > 0 and s.get("libraryId") == musik]
    gehoert = [s for s in gehoert if not any(x in S.norm(s.get("artist")) for x in GESPERRT)]
    if len(gehoert) < CFG["min_gehoerte_songs"]:
        log.info("Wochenmix %s: erst %d gehörte Songs, noch keine Playlists", name, len(gehoert))
        return {"status": "zu_wenig_verlauf", "gehoert": len(gehoert)}
    favs = [s for s in nd.songs(starred="true") if s.get("libraryId") == musik]
    sperre = E.ablehnungen(name) if E else (set(), set())
    if sperre[0] or sperre[1]:
        frei = lambda x: not E.ist_abgelehnt(sperre, x.get("title"), x.get("albumArtist") or x.get("artist"))
        gehoert, favs, alle_songs = [x for x in gehoert if frei(x)], [x for x in favs if frei(x)], \
            [x for x in alle_songs if frei(x)]
    jetzt = datetime.now(timezone.utc)
    kuenstler_gewicht, kuenstler_90 = defaultdict(float), defaultdict(float)
    for s in gehoert:
        a = hauptkuenstler(s.get("albumArtist") or s.get("artist"))
        kuenstler_gewicht[a] += math.log1p(s["playCount"])
        try:
            alter = (jetzt - datetime.fromisoformat(s["playDate"].replace("Z", "+00:00"))).days
        except (KeyError, ValueError, AttributeError):
            alter = 999
        if alter <= 90:
            kuenstler_90[a] += s["playCount"]
    for s in favs:
        kuenstler_gewicht[hauptkuenstler(s.get("albumArtist") or s.get("artist"))] += 2
    try:
        mediathek = E.mediathek_songs(user) if E else []
    except Exception as exc:
        log.warning("Wochenmix %s: Mediathek nicht lesbar: %s", name, exc)
        mediathek = []
    in_mediathek = defaultdict(int)
    for s in mediathek:
        in_mediathek[hauptkuenstler(s.get("albumArtist") or s.get("artist"))] += 1
    for a, n in in_mediathek.items():
        kuenstler_gewicht[a] += math.log1p(n)
        kuenstler_90[a] += math.log1p(n)
    kennt = Kenntnis(gehoert + favs + mediathek)
    musik_songs = {s["id"]: s for s in alle_songs}
    bibliothek_kuenstler = {hauptkuenstler(s.get("albumArtist") or s.get("artist")) for s in alle_songs}
    namen_original = {}
    for s in gehoert + favs + mediathek:
        namen_original.setdefault(hauptkuenstler(s.get("albumArtist") or s.get("artist")),
                                  (s.get("albumArtist") or s.get("artist")).replace(";", ",").split(",")[0].strip())

    merk = skala_person(roh, alle_songs, set(kuenstler_gewicht))

    with S.db() as c:
        vorwoche = defaultdict(set)
        for pl, sid in c.execute("SELECT playlist, song_id FROM mix_auswahl WHERE benutzer=? AND woche<?", (name, w)):
            vorwoche[pl].add(sid)
        neu_diese_woche = [musik_songs[r[0]] for r in c.execute(
            "SELECT song_id FROM mix_auswahl WHERE benutzer=? AND woche=? AND playlist='neu'", (name, w))
            if r[0] in musik_songs]
        c.execute("DELETE FROM mix_auswahl WHERE benutzer=? AND woche=?", (name, w))
    L = CFG["laenge"]
    neu_anteil = round(L * 0.3)
    ergebnis = {}

    fav_ids = {s["id"] for s in favs}
    kand = {}
    for s in favs + [s for s in gehoert if s.get("playCount", 0) >= 3]:
        g = (3.0 if s["id"] in fav_ids else 0) + math.log1p(s.get("playCount", 0)) + (s.get("rating") or 0) * 0.5
        kand[s["id"]] = (g, s)
    fav = ziehen(list(kand.values()), L, 3, vorwoche["favoriten"])

    def stimmung(feld, schwelle, nur_vertraute=True, max_energie=1.0, erlaubt=None):
        kand = []
        for s in alle_songs:
            m = merkmal_von(merk, s)
            if not m or m[feld] < schwelle or m["energie"] > max_energie:
                continue
            if feld == "ruhe" and any(g in (s.get("genre") or "").lower() for g in NICHT_RUHIG):
                continue
            a = hauptkuenstler(s.get("albumArtist") or s.get("artist"))
            affin = kuenstler_gewicht.get(a, 0)
            if nur_vertraute and affin <= 0 and s["id"] not in fav_ids:
                continue
            if erlaubt is not None and a not in erlaubt and s["id"] not in fav_ids:
                continue
            kand.append(((m[feld] - schwelle + 0.05) * 10 * (1 + affin), s))
        return kand
    pw_kand = stimmung("power", 0.70) or stimmung("power", 0.60)
    nah = umfeld(kuenstler_gewicht, namen_original)
    ru_kand = stimmung("ruhe", RUHE_STRENG, False, ENERGIE_RUHIG, nah)
    if len(ru_kand) < L:
        ru_kand = stimmung("ruhe", RUHE_LOCKER, False, ENERGIE_RUHIG_LOCKER, nah)
    if len(ru_kand) < L:
        ru_kand = stimmung("ruhe", RUHE_STRENG, False, ENERGIE_RUHIG)
    power = ziehen(pw_kand, L - neu_anteil, 2, vorwoche["power"])
    ruhe = ziehen(ru_kand, L - neu_anteil, 2, vorwoche["entspannung"])

    k_stimmung = defaultdict(lambda: {"ruhe": [], "power": []})
    for s in alle_songs:
        m = merkmal_von(merk, s)
        if m:
            a = hauptkuenstler(s.get("albumArtist") or s.get("artist"))
            k_stimmung[a]["ruhe"].append(m["ruhe"])
            k_stimmung[a]["power"].append(m["power"])
            namen_original.setdefault(a, (s.get("albumArtist") or s.get("artist")).replace(";", ",").split(",")[0].strip())
    schnitt = {feld: {a: sum(v[feld]) / len(v[feld]) for a, v in k_stimmung.items() if len(v[feld]) >= 2}
               for feld in ("ruhe", "power")}

    def seeds_stimmung(feld, schwelle):
        g = {a: d * d * (1 + kuenstler_gewicht.get(a, 0)) for a, d in schnitt[feld].items()
             if d >= schwelle and a not in KEINE_SEEDS}
        return [(namen_original.get(a, a), v) for a, v in sorted(g.items(), key=lambda x: -x[1])]

    energisch = frozenset(a for a, d in schnitt["power"].items() if d >= 0.65)
    ruhig = frozenset(a for a, d in schnitt["ruhe"].items() if d >= RUHE_KUENSTLER)

    with S.db() as c:
        diese_woche = defaultdict(list)
        for pl, st, sid in c.execute("SELECT playlist, status, song_id FROM mix_offen WHERE benutzer=? AND woche=?",
                                     (name, w)):
            diese_woche[pl].append((st, sid))

    def neu_fuer(key, seeds, anzahl, verbot=frozenset(), server=None, extra=()):
        if any(st in ("offen", "geliefert") for st, _ in diese_woche.get(key, [])):
            return [], []
        return kandidaten_neu(seeds, anzahl, user, bibliothek_kuenstler, kinder_kuenstler, w, verbot, server, extra)

    top90 = sorted(kuenstler_90.items(), key=lambda x: -x[1]) or sorted(kuenstler_gewicht.items(), key=lambda x: -x[1])
    if neu_diese_woche:
        neu, neu_server = [], neu_diese_woche
    else:
        neu, neu_server = neu_fuer("neu", [(namen_original.get(a, a), v) for a, v in top90], L,
                                   server={"songs": musik_songs, "kennt": kennt},
                                   extra=klangnachbarn(gehoert, dict(top90), kennt, musik_songs, kinder_kuenstler, nah))
    pw_neu, _ = neu_fuer("power", seeds_stimmung("power", 0.72), neu_anteil, ruhig)
    ru_neu, _ = neu_fuer("entspannung", seeds_stimmung("ruhe", RUHE_KUENSTLER), neu_anteil, energisch)

    with S.db() as c:
        c.execute("UPDATE mix_offen SET status='verfallen' WHERE benutzer=? AND status='offen' AND woche<?", (name, w))

    datum = datetime.now(TZ).strftime("%d.%m.%Y")
    for key, songs, neue in (("neu", neu_server, neu), ("favoriten", fav, []), ("power", power, pw_neu),
                             ("entspannung", ruhe, ru_neu)):
        teil = (f"{len(songs)} vom Server, die du noch nicht kennst" if key == "neu" else
                f"{len(songs)} aus deiner Bibliothek") if songs else ""
        hinweis = "kommen nach dem Download dazu" if key == "neu" else "kommen nach Download und Klangprüfung dazu"
        teil2 = f"bis zu {len(neue)} neue Songs ({hinweis})" if neue else ""
        kommentar = f"Wochenmix vom {datum}. " + " + ".join(x for x in (teil, teil2) if x) + ". Aktualisiert jeden Montag."
        geliefert = [sid for st, sid in diese_woche.get(key, []) if st == "geliefert" and sid]
        offen = sum(1 for st, _ in diese_woche.get(key, []) if st == "offen")
        if geliefert or offen:
            hinweis = "kommen nach dem Download dazu" if key == "neu" else "kommen nach Download und Klangprüfung dazu"
            teil2 = f"bis zu {len(geliefert) + offen} neue Songs ({hinweis})"
            kommentar = f"Wochenmix vom {datum}. " + " + ".join(x for x in (teil, teil2) if x) + ". Aktualisiert jeden Montag."
        pid = playlist_setzen(user, NAMEN[key], [s["id"] for s in songs] + geliefert, kommentar)
        try:
            bild_setzen(nd, user, pid, key)
        except Exception as exc:
            log.warning("Wochenmix %s: Cover für «%s» fehlgeschlagen: %s", name, NAMEN[key], exc)
        with S.db() as c:
            c.executemany("INSERT INTO mix_auswahl VALUES (?,?,?,?)", [(name, key, w, s["id"]) for s in songs])
        vorgemerkt = wunsch_vormerken(user, key, neue, w) if neue else 0
        ergebnis[key] = {"bibliothek": len(songs), "neu_vorgemerkt": vorgemerkt}
    log.info("Wochenmix %s: %s", name, json.dumps(ergebnis, ensure_ascii=False))
    return ergebnis


def kinder_sortieren(alle_songs, kinder_songs):
    modus = CFG["kinder_sortierer"]
    if modus not in ("an", "probe"):
        return []
    kinder_kuenstler = {hauptkuenstler(s.get("albumArtist") or s.get("artist")) for s in kinder_songs}
    seit = float(zustand("kinder_geprueft_bis") or 0)
    alben = {}
    for s in alle_songs:
        ordner = os.path.dirname(s.get("path", ""))
        if not ordner:
            continue
        try:
            erstellt = datetime.fromisoformat(s["createdAt"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, AttributeError):
            erstellt = 0
        a = alben.setdefault(ordner, {"kuenstler": s.get("albumArtist") or s.get("artist"), "album": s.get("album"),
                                      "erstellt": 0})
        a["erstellt"] = max(a["erstellt"], erstellt)
    verschoben, kids_artist_cache = [], {}
    with S.db() as c:
        zurueck = {r[0] for r in c.execute("SELECT ordner FROM kinder_log WHERE modus='musik'")}
    for ordner, a in alben.items():
        if a["erstellt"] <= seit or ordner in zurueck:
            continue
        k = hauptkuenstler(a["kuenstler"])
        grund = None
        if k in kinder_kuenstler:
            grund = "Künstler ist schon in «Kinder»"
        else:
            treffer = dz("/search/album", q=f'artist:"{a["kuenstler"]}" album:"{a["album"]}"', limit=3).get("data", [])
            alb = next((x for x in treffer if S.ratio(S.norm(x["title"]), S.norm(a["album"])) > 0.8), None)
            if alb and alb.get("genre_id") == KIDS_GENRE:
                grund = "Deezer: Album im Genre «Kids»"
            else:
                art = alb["artist"] if alb else dz_kuenstler((a["kuenstler"] or "").replace(";", ",").split(",")[0].strip())
                if art:
                    aid = art["id"]
                    if aid not in kids_artist_cache:
                        liste = dz(f"/artist/{aid}/albums", limit=50).get("data", [])
                        kids_artist_cache[aid] = (sum(1 for x in liste if x.get("genre_id") == KIDS_GENRE) / len(liste)
                                                  if len(liste) >= 2 else 0)
                    if kids_artist_cache[aid] >= 0.5:
                        grund = f"Deezer: {kids_artist_cache[aid]:.0%} der Alben von «{art['name']}» im Genre «Kids»"
        if not grund:
            continue
        ordner_nach_kinder(ordner, grund, modus)
        verschoben.append((ordner, grund))
    if modus == "an":
        for kuenstler_ordner in {o.split("/")[0] for o, _ in verschoben}:
            _rest_mitnehmen(kuenstler_ordner)
        zustand("kinder_geprueft_bis", str(time.time()))
    return verschoben


def ordner_nach_kinder(ordner, grund, modus="an"):
    ordner_verschieben(ordner, CFG["musik_bibliothek_id"], CFG["kinder_bibliothek_id"], grund, modus)


def ordner_verschieben(ordner, von, nach, grund, modus="an"):
    quelle = os.path.join(MEDIA, ORDNER[von], ordner)
    ziel = os.path.join(MEDIA, ORDNER[nach], ordner)
    if modus != "probe" and os.path.isdir(quelle):
        os.makedirs(os.path.dirname(ziel), exist_ok=True)
        if os.path.exists(ziel):
            for f in os.listdir(quelle):
                os.rename(os.path.join(quelle, f), os.path.join(ziel, f))
            os.rmdir(quelle)
        else:
            os.rename(quelle, ziel)
        eltern = os.path.dirname(quelle)
        if eltern != os.path.join(MEDIA, ORDNER[von]) and not os.listdir(eltern):
            os.rmdir(eltern)
    with S.db() as c:
        c.execute("INSERT INTO kinder_log VALUES (?,?,?,?)", (time.time(), modus, ordner, grund))
    log.info("Kinder-Sortierer (%s): %s – %s", modus, ordner, grund)


def wunsch_nach_kinder(song_id, benutzer):
    admin = next((u for u in S.USERS.values() if u["name"] == "admin"), None)
    if not admin or not song_id:
        return
    r = S.http.get(f"{S.ND_URL}/api/song/{song_id}", headers=ND(admin).h, timeout=30)
    if r.status_code != 200:
        log.warning("Kinder-Wunsch %s: Song nicht lesbar (HTTP %s)", song_id, r.status_code)
        return
    s = r.json()
    if s.get("libraryId") != CFG["musik_bibliothek_id"]:
        return
    ordner = os.path.dirname(s.get("path", ""))
    if not ordner or not os.path.isdir(os.path.join(MEDIA, ORDNER[1], ordner)):
        log.warning("Kinder-Wunsch %s: Ordner %r nicht gefunden", song_id, ordner)
        return
    andere = [x for x in ND(admin).songs(album_id=s.get("albumId")) if x.get("id") != song_id] if s.get("albumId") else []
    if andere:
        with S.db() as c:
            musik = c.execute(
                f"SELECT COUNT(*) FROM wunsch WHERE ziel IS NOT 'kinder' AND song_id IN ({','.join('?' * len(andere))})",
                [x["id"] for x in andere]).fetchone()[0]
        if musik:
            log.warning("Kinder-Wunsch %s: %s bleibt in der Musik (%d Songs dort für die Musik gewünscht)",
                        song_id, ordner, musik)
            return
    ordner_nach_kinder(ordner, f"Wunsch im Kinder-Modus von {benutzer}")
    _rest_mitnehmen(ordner.split("/")[0])


def _rest_mitnehmen(kuenstler_ordner, von=1, nach=4):
    quelle = os.path.join(MEDIA, ORDNER[von], kuenstler_ordner)
    if not os.path.isdir(quelle):
        return
    for wurzel, _, dateien in os.walk(quelle):
        if any(os.path.splitext(f)[1].lower() in AUDIO for f in dateien):
            return
    ziel = os.path.join(MEDIA, ORDNER[nach], kuenstler_ordner)
    for wurzel, ordner, dateien in os.walk(quelle, topdown=False):
        rel = os.path.relpath(wurzel, quelle)
        zielordner = os.path.normpath(os.path.join(ziel, rel))
        os.makedirs(zielordner, exist_ok=True)
        for f in dateien:
            if not os.path.exists(os.path.join(zielordner, f)):
                os.rename(os.path.join(wurzel, f), os.path.join(zielordner, f))
        if not os.listdir(wurzel):
            os.rmdir(wurzel)
    log.info("Kinder-Sortierer: Reste von %s (ohne Musik) mitgenommen", kuenstler_ordner)


def lauf(nur=None, sortieren=True):
    if not _lauf_lock.acquire(blocking=False):
        return {"status": "läuft schon"}
    try:
        w = woche()
        users = [u for u in S.USERS.values() if nur is None or u["name"] == nur]
        admin = next((u for u in S.USERS.values() if u["name"] == "admin"), users[0])
        nd = ND(admin)
        alle = nd.songs()
        musik = [s for s in alle if s.get("libraryId") == CFG["musik_bibliothek_id"] and not s.get("missing")]
        kinder = [s for s in alle if s.get("libraryId") == CFG["kinder_bibliothek_id"]]
        ergebnis = {"woche": w}
        if sortieren:
            ergebnis["kinder"] = kinder_sortieren(musik, kinder)
        kinder_kuenstler = {hauptkuenstler(s.get("albumArtist") or s.get("artist")) for s in kinder}
        roh = merkmale_roh()
        log.info("Wochenmix %s: %d Songs in der Musik, %d mit Klangmerkmalen", w, len(musik), len(roh))
        for u in users:
            try:
                ergebnis[u["name"]] = lauf_person(u, roh, musik, kinder_kuenstler, w)
            except Exception as exc:
                log.exception("Wochenmix %s fehlgeschlagen", u["name"])
                ergebnis[u["name"]] = {"status": "fehler", "fehler": str(exc)}
        if nur is None:
            zustand("letzte_woche", w)
        return ergebnis
    finally:
        _lauf_lock.release()


def _zeitplan():
    while True:
        time.sleep(300)
        try:
            jetzt = datetime.now(TZ)
            if jetzt.weekday() == 0 and jetzt.hour >= 5 and zustand("letzte_woche") != woche(jetzt):
                log.info("Wochenmix: Montagslauf startet")
                lauf()
        except Exception:
            log.exception("Wochenmix-Zeitplan")


_roh_cache = {"zeit": 0, "daten": {}}
_skala_cache = {}


def _skala_aktuell(user):
    if time.time() - _roh_cache["zeit"] > 3 * 3600:
        _roh_cache.update(zeit=time.time(), daten=merkmale_roh())
    zeit, sk = _skala_cache.get(user["name"], (0, None))
    if sk is None or zeit < _roh_cache["zeit"]:
        alle = [s for s in ND(user).songs() if s.get("libraryId") == CFG["musik_bibliothek_id"]]
        eigene = {hauptkuenstler(s.get("albumArtist") or s.get("artist")) for s in alle
                  if s.get("playCount", 0) > 0 or s.get("starred")}
        sk = skala_person(_roh_cache["daten"], alle, eigene)
        _skala_cache[user["name"]] = (time.time(), sk)
    return sk


def passt_stimmung(playlist, m):
    if playlist == "entspannung":
        return m["ruhe"] >= RUHE_LOCKER and m["energie"] <= ENERGIE_NACHZUG
    if playlist == "power":
        return m["power"] >= 0.6
    return True


def _nachziehen():
    while True:
        time.sleep(600)
        try:
            with S.db() as c:
                offen = c.execute("SELECT * FROM mix_offen WHERE status='offen'").fetchall()
            for r in offen:
                user = next((u for u in S.USERS.values() if u["name"] == r["benutzer"]), None)
                if not user:
                    continue
                song = S.find_song(user, r["titel"], r["kuenstler"]) or (
                    r["alt_titel"] and S.find_song(user, r["alt_titel"], r["alt_kuenstler"]))
                if not song:
                    continue
                if r["playlist"] in ("power", "entspannung"):
                    m = merkmal_von(_skala_aktuell(user), song)
                    if m is None and time.time() - r["erstellt"] < 3 * 86400:
                        continue
                    if m is not None and not passt_stimmung(r["playlist"], m):
                        with S.db() as c:
                            c.execute("UPDATE mix_offen SET status='unpassend', erledigt=?, song_id=? WHERE id=?",
                                      (time.time(), song["id"], r["id"]))
                        log.info("Wochenmix %s: %s - %s passt klanglich nicht zu «%s»", r["benutzer"],
                                 r["kuenstler"], r["titel"], NAMEN[r["playlist"]])
                        continue
                res = S.nd(user, "getPlaylists")
                pid = next((p["id"] for p in res.get("playlists", {}).get("playlist", [])
                            if p["name"] == NAMEN[r["playlist"]] and p.get("owner") == user["navidrome_user"]), None)
                if pid:
                    S.nd(user, "updatePlaylist", playlistId=pid, songIdToAdd=song["id"])
                with S.db() as c:
                    c.execute("UPDATE mix_offen SET status='geliefert', erledigt=?, song_id=? WHERE id=?",
                              (time.time(), song["id"], r["id"]))
                log.info("Wochenmix %s: %s - %s in «%s» nachgezogen", r["benutzer"], r["kuenstler"], r["titel"],
                         NAMEN[r["playlist"]])
        except Exception:
            log.exception("Wochenmix-Nachziehen")


def status(name):
    with S.db() as c:
        rows = c.execute("SELECT playlist, status, count(*) FROM mix_offen WHERE benutzer=? AND woche=? "
                         "GROUP BY 1,2", (name, woche())).fetchall()
        kinder = c.execute("SELECT datetime(zeit,'unixepoch','localtime'), modus, ordner, grund FROM kinder_log "
                           "ORDER BY zeit DESC LIMIT 30").fetchall()
    return {"woche": woche(), "letzte_woche": zustand("letzte_woche"),
            "neue_songs": [dict(playlist=NAMEN[p], status=s, anzahl=n) for p, s, n in rows],
            "kinder_sortierer": CFG["kinder_sortierer"], "kinder_log": [list(k) for k in kinder]}
