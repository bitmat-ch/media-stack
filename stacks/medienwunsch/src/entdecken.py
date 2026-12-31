"""Schnittstelle zum Reinhören und Wünschen von Musik."""

import json
import math
import random
import struct
import sys
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

S = None
W = None
log = None
_cache, _cache_lock = {}, threading.Lock()
_index = {"zeit": 0.0, "kuenstler": {}, "musik": set(), "songs": {}}
_index_lock = threading.Lock()
INDEX_SEKUNDEN = 600
KACHEL_SEKUNDEN = 6 * 3600
_frisch = threading.local()
_klang_cache, _klang_lock = {}, threading.Lock()


def _auffrischen():
    return getattr(_frisch, "an", False)
GRUND = "App-Wunsch von {name} (Entdecken)"


def start(server_modul):
    global S, W, log
    import wochenmix
    S, W, log = server_modul, wochenmix, server_modul.log
    W.E = sys.modules[__name__]
    with S.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS abgelehnt (benutzer TEXT, art TEXT, schluessel TEXT, anzeige TEXT,
                     erstellt REAL, PRIMARY KEY (benutzer, art, schluessel))""")
        c.execute("""CREATE TABLE IF NOT EXISTS kachel_gesehen (q TEXT, playlists TEXT, benutzer TEXT, zuletzt REAL,
                     PRIMARY KEY (q, playlists))""")
    threading.Thread(target=_reihen_vorrechnen, daemon=True).start()
    threading.Thread(target=_kacheln_vorrechnen, daemon=True).start()
    log.info("Entdecken bereit")


def dz(pfad, ttl=900, **params):
    key = (pfad, tuple(sorted(params.items())))
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl and not _auffrischen():
            return hit[1]
    daten = W.dz(pfad, **params)
    if daten:
        with _cache_lock:
            if len(_cache) > 800:
                for k in sorted(_cache, key=lambda k: _cache[k][0])[:400]:
                    del _cache[k]
            _cache[key] = (time.time(), daten)
    return daten


def bibliothek(user):
    with _index_lock:
        if time.time() - _index["zeit"] > INDEX_SEKUNDEN:
            idx, musik, alle = defaultdict(list), set(), {}
            musik_id = (W.CFG or {}).get("musik_bibliothek_id", 1)
            for s in W.ND(user).songs():
                alle[s["id"]] = s
                nt = S.norm(s.get("title"))
                for a in S.artists(s.get("artist")) | S.artists(s.get("albumArtist")):
                    idx[a].append((nt, s))
                if s.get("libraryId") == musik_id:
                    musik.add(s["id"])
            _index.update(zeit=time.time(), kuenstler=dict(idx), musik=musik, songs=alle)
        return _index["kuenstler"]


def treffer(idx, titel, kuenstler):
    nt = S.norm(titel)
    best, best_r = None, 0.0
    for a in S.artists(kuenstler):
        for t, s in idx.get(a, ()):
            r = 1.0 if t == nt else S.ratio(t, nt)
            if r >= 0.85 and r > best_r:
                best, best_r = s, r
    return best


def angefragt(user):
    with S.db() as c:
        return {r[0] for r in c.execute("SELECT schluessel FROM wunsch WHERE benutzer=? AND status='angefragt'",
                                        (user["name"],))}


def audiomuse_aehnlich(navidrome_id, n=40):
    url, tok = S.CONFIG.get("audiomuse_url"), S.CONFIG.get("audiomuse_token")
    if not url or not tok:
        return []
    try:
        r = S.http.get(f"{url}/api/similar_tracks", params={"item_id": navidrome_id, "n": n},
                       headers={"Authorization": f"Bearer {tok}"}, timeout=15)
        return [x["item_id"] for x in r.json()] if r.status_code == 200 else []
    except Exception as exc:
        log.warning("Entdecken: AudioMuse nicht erreichbar: %s", exc)
        return []


def _titel(t):
    return t.get("title_short") or t.get("title") or ""


def song_dz(t, idx, offen, album=None):
    kuenstler = (t.get("artist") or {}).get("name", "")
    alb = t.get("album") or album or {}
    nd_song = treffer(idx, _titel(t), kuenstler)
    if nd_song:
        status = "bibliothek"
    elif f"{S.norm(kuenstler)}|{S.norm(_titel(t))}" in offen:
        status = "angefragt"
    else:
        status = "neu"
    return {"typ": "bibliothek" if nd_song else "vorschau", "status": status,
            "deezer_id": t.get("id"), "titel": t.get("title"), "kuenstler": kuenstler,
            "kuenstler_id": (t.get("artist") or {}).get("id"), "album": alb.get("title"), "album_id": alb.get("id"),
            "bild": alb.get("cover_medium"), "bild_gross": alb.get("cover_xl"), "dauer": t.get("duration"),
            "vorschau": f"/entdecken/vorschau/{t.get('id')}" if t.get("preview") else None,
            "navidrome_id": nd_song and nd_song["id"], "navidrome_cover": nd_song and nd_song.get("coverArt")}


def song_nd(s):
    return {"typ": "bibliothek", "status": "bibliothek", "deezer_id": None, "titel": s.get("title"),
            "kuenstler": s.get("artist"), "kuenstler_id": None, "album": s.get("album"), "album_id": None,
            "bild": f"/entdecken/cover/{s.get('coverArt') or s.get('id')}",
            "bild_gross": f"/entdecken/cover/{s.get('coverArt') or s.get('id')}?size=1000",
            "dauer": s.get("duration"), "vorschau": None,
            "navidrome_id": s.get("id"), "navidrome_cover": s.get("coverArt") or s.get("id")}


def kuenstler_kurz(a, idx=None):
    out = {"id": a.get("id"), "name": a.get("name"), "bild": a.get("picture_medium"),
           "bild_gross": a.get("picture_xl"), "fans": a.get("nb_fan")}
    if idx is not None:
        out["in_bibliothek"] = len(idx.get(S.norm(a.get("name")), ()))
    return out


def album_kurz(a):
    return {"id": a.get("id"), "titel": a.get("title"), "bild": a.get("cover_medium"),
            "bild_gross": a.get("cover_xl"), "jahr": (a.get("release_date") or "")[:4] or None,
            "jahr_datum": a.get("release_date"),
            "typ": a.get("record_type"), "kuenstler": (a.get("artist") or {}).get("name")}


def _ohne_zusatz(titel):
    return re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", titel or "").strip() or (titel or "")


def hauptname(kuenstler):
    return re.split(r";|,| feat\.? | ft\. | & ", kuenstler or "", flags=re.I)[0].strip()


def dz_suche_song(titel, kuenstler):
    kurz = _ohne_zusatz(titel)
    for q in (f"{hauptname(kuenstler)} {kurz}", kurz):
        for t in dz("/search", q=q, limit=15).get("data", []):
            if S.ratio(S.norm(_ohne_zusatz(_titel(t))), S.norm(kurz)) >= 0.85 and \
                    max((S.ratio(a, b) for a in S.artists(kuenstler) for b in S.artists(t["artist"]["name"])), default=0) >= 0.8:
                return t
    return None


def dz_kuenstler_id(kuenstler):
    a = W.dz_kuenstler(hauptname(kuenstler))
    return a and a["id"]


def jetzt(user):
    eintraege = [e for e in (S.nd(user, "getNowPlaying").get("nowPlaying") or {}).get("entry", [])
                 if e.get("username") == user["navidrome_user"]]
    eintraege.sort(key=lambda e: e.get("minutesAgo", 99))
    quelle = "laeuft"
    if eintraege and eintraege[0].get("minutesAgo", 99) <= 15:
        s = eintraege[0]
    else:
        quelle = "zuletzt"
        r = S.http.get(f"{S.ND_URL}/api/song", headers=W.ND(user).h,
                       params={"_sort": "play_date", "_order": "DESC", "_start": 0, "_end": 1}, timeout=20)
        r.raise_for_status()
        if not r.json():
            return 404, {"meldung": "Noch nichts gehört."}
        s = r.json()[0]
    t = dz_suche_song(s.get("title"), s.get("artist"))
    song = song_nd(s)
    song.update(deezer_id=t and t["id"],
                kuenstler_id=t["artist"]["id"] if t else dz_kuenstler_id(s.get("artist")))
    return 200, {"quelle": quelle, "song": song, "deezer_id": song["deezer_id"], "kuenstler_id": song["kuenstler_id"]}


STIMMUNG = {
    "ruhig": "calm", "entspann": "relaxed chill", "chill": "chill", "gemütlich": "cozy calm", "fröhlich": "happy upbeat",
    "glücklich": "happy", "gute laune": "happy upbeat", "traurig": "sad", "melanchol": "melancholic", "düster": "dark",
    "party": "party dance", "tanz": "danceable", "energ": "energetic", "power": "powerful energetic",
    "aggressiv": "aggressive heavy", "hart": "hard heavy", "sport": "energetic workout", "jogg": "running energetic",
    "lauf": "running energetic", "training": "workout energetic", "klavier": "piano", "piano": "piano",
    "gitarre": "guitar", "akustisch": "acoustic", "instrumental": "instrumental", "gesang": "vocals",
    "romantisch": "romantic", "liebe": "love romantic", "sommer": "summer", "winter": "winter", "nacht": "night",
    "schnell": "fast", "langsam": "slow", "episch": "epic", "verträumt": "dreamy", "träum": "dreamy",
    "schlaf": "sleep ambient", "konzentr": "focus ambient", "lernen": "focus ambient", "arbeit": "focus",
    "auto": "driving", "fahr": "driving", "morgen": "morning", "abend": "evening", "wütend": "angry",
}


RUHIG_EN = ("calm", "relaxed", "chill", "cozy", "sleep", "focus", "dreamy", "slow", "sad", "melancholic", "romantic")
KRAFT_EN = ("energetic", "party", "dance", "workout", "running", "aggressive", "heavy", "powerful", "fast", "angry")


def _achse(beschreibung):
    r = sum(w in beschreibung for w in RUHIG_EN)
    k = sum(w in beschreibung for w in KRAFT_EN)
    return "ruhe" if r > k else "power" if k > r else None


_skala = {"zeit": 0.0, "daten": {}}


def _merkmale():
    if time.time() - _skala["zeit"] > 3600:
        _skala.update(zeit=time.time(), daten=W.skala(W.merkmale_roh()))
    return _skala["daten"]


def _stimmung(q):
    text, gefunden = q.lower(), []
    for wort, en in STIMMUNG.items():
        if re.search(r"(^|\s)" + re.escape(wort), text):
            gefunden.append(en)
    return " ".join(gefunden) or None


_genres = {"zeit": 0.0, "liste": []}


def _genre(user, q):
    if time.time() - _genres["zeit"] > 3600:
        liste = [g["value"] for g in (S.nd(user, "getGenres").get("genres") or {}).get("genre", [])
                 if g.get("songCount", 0) >= 3 and S.norm(g["value"]) not in ("audio drama", "hörspiel")]
        _genres.update(zeit=time.time(), liste=sorted(liste, key=lambda g: -len(g)))
    nq = f" {S.norm(q)} "
    return next((g for g in _genres["liste"] if f" {S.norm(g)} " in nq), None)


def _klangsuche(text, n=20):
    url, tok = S.CONFIG.get("audiomuse_url"), S.CONFIG.get("audiomuse_token")
    if not url or not tok:
        return []
    with _klang_lock:
        hit = _klang_cache.get((text, n))
        if hit and time.time() - hit[0] < KACHEL_SEKUNDEN and not _auffrischen():
            return hit[1]
    try:
        r = S.http.post(f"{url}/api/clap/search", json={"query": text, "limit": n},
                        headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        ids = [x["item_id"] for x in r.json().get("results", [])] if r.status_code == 200 else []
    except Exception as exc:
        log.warning("Entdecken: Klangsuche fehlgeschlagen: %s", exc)
        return []
    if ids:
        with _klang_lock:
            if len(_klang_cache) > 100:
                _klang_cache.pop(min(_klang_cache, key=lambda k: _klang_cache[k][0]))
            _klang_cache[(text, n)] = (time.time(), ids)
    return ids


def _nd_songs(user, ids, n=20, achse=None):
    musik = bibliothek(user) and _index["musik"]
    merk = _merkmale() if achse else {}
    out = []
    for i in ids:
        if i not in musik:
            continue
        if achse:
            m = merk.get(i)
            if not m or (m["ruhe"] < W.RUHE_STRENG or m["energie"] > W.ENERGIE_RUHIG if achse == "ruhe"
                         else m["power"] < 0.6):
                continue
        try:
            s = S.nd(user, "getSong", id=i).get("song")
        except RuntimeError:
            continue
        if s:
            out.append(song_nd(s))
        if len(out) >= n:
            break
    return out


def _playlist_songs(q, idx, offen, n=20):
    pl = dz("/search/playlist", ttl=KACHEL_SEKUNDEN, q=q, limit=5).get("data", [])
    pl = [p for p in pl if p.get("nb_tracks", 0) >= 15]
    if not pl:
        return []
    tracks = dz(f"/playlist/{pl[0]['id']}/tracks", ttl=KACHEL_SEKUNDEN, limit=80).get("data", [])
    random.shuffle(tracks)
    out, pro = [], defaultdict(int)
    for t in tracks:
        x = song_dz(t, idx, offen)
        if x["status"] == "bibliothek" or not x["vorschau"] or pro[x["kuenstler_id"]] >= 2:
            continue
        out.append(x)
        pro[x["kuenstler_id"]] += 1
        if len(out) >= n:
            break
    return out


def erkennen(user, p):
    titel, kuenstler = (p.get("titel") or "").strip(), (p.get("kuenstler") or "").strip()
    if not titel or not kuenstler:
        return 400, {"meldung": "Titel und Künstler fehlen."}
    t = dz_suche_song(titel, kuenstler)
    nd_song = S.find_song(user, titel, kuenstler)
    if nd_song:
        song = song_nd(nd_song)
        song.update(deezer_id=t and t["id"],
                    kuenstler_id=t["artist"]["id"] if t else dz_kuenstler_id(kuenstler))
        return 200, {"song": song}
    if t:
        return 200, {"song": song_dz(t, bibliothek(user), angefragt(user))}
    offen = f"{S.norm(kuenstler)}|{S.norm(titel)}" in angefragt(user)
    return 200, {"song": {"typ": "vorschau", "status": "angefragt" if offen else "neu", "deezer_id": None,
                          "titel": titel, "kuenstler": kuenstler, "kuenstler_id": dz_kuenstler_id(kuenstler),
                          "album": None, "album_id": None, "bild": None, "bild_gross": None, "dauer": None,
                          "vorschau": None, "navidrome_id": None, "navidrome_cover": None}}


DEUTEN = """Du hilfst bei der Musiksuche in einer privaten Musikbibliothek einer Familie in der Schweiz.
Übersetze den Wunsch in diese Felder:
"klang": kurze englische Klangbeschreibung für eine Audio-Text-Suche (CLAP), z. B. "calm acoustic guitar"; null, wenn es nur um bestimmte Künstler geht
"achse": "ruhe" nur für ruhig, entspannt, langsam, schlafen; "power" nur für energisch, Sport, Party, laut; sonst null (z. B. fröhlich, Mitsingen, Kochen)
"genre": ein Genre auf Englisch, nur wenn genannt oder eindeutig gemeint, sonst null
"kuenstler": nur Künstler, die im Wunsch ausdrücklich genannt sind (sonst leere Liste); nie eigene Vorschläge
"aehnlich": 6 bis 10 echte, auf Deezer bekannte Künstler, deren Musik genau zum Wunsch passt (Stil, Stimmung, Epoche); bei genannten Künstlern ähnliche aus derselben Zeit und Szene, nicht die genannten selbst; leer, wenn der Wunsch zu allgemein ist
"deezer": 2 bis 4 englische Suchwörter für passende öffentliche Playlists
"titel": kurze deutsche Überschrift in Du-Form oder ohne Anrede, höchstens 6 Wörter
«Mundart» heisst Schweizerdeutsch gesungen (Schweizer Mundart-Pop und -Rock)."""
_TEXT_ODER_NULL = {"anyOf": [{"type": "string"}, {"type": "null"}]}
SCHEMA = {
    "type": "object",
    "properties": {
        "klang": _TEXT_ODER_NULL,
        "achse": {"anyOf": [{"type": "string", "enum": ["ruhe", "power"]}, {"type": "null"}]},
        "genre": _TEXT_ODER_NULL,
        "kuenstler": {"type": "array", "items": {"type": "string"}},
        "aehnlich": {"type": "array", "items": {"type": "string"}},
        "deezer": {"type": "array", "items": {"type": "string"}},
        "titel": {"type": "string"},
    },
    "required": ["klang", "achse", "genre", "kuenstler", "aehnlich", "deezer", "titel"],
    "additionalProperties": False,
}
_deutungen = {}
_claude = None


def _client():
    global _claude
    if _claude is None and S.CONFIG.get("anthropic_api_key"):
        import anthropic
        _claude = anthropic.Anthropic(api_key=S.CONFIG["anthropic_api_key"], timeout=12.0, max_retries=1)
    return _claude


def _deuten(q):
    schluessel = S.norm(q)
    if schluessel in _deutungen and time.time() - _deutungen[schluessel][0] < 86400:
        return _deutungen[schluessel][1]
    client = _client()
    if client is None:
        return None
    start = time.time()
    try:
        r = client.beta.messages.create(
            model=S.CONFIG.get("claude_modell", "claude-opus-5-5"), max_tokens=2000,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            system=DEUTEN, messages=[{"role": "user", "content": f"Wunsch: {q}"}])
        if r.stop_reason != "end_turn":
            raise ValueError(f"stop_reason {r.stop_reason}")
        d = json.loads(next(b.text for b in r.content if b.type == "text"))
    except Exception as exc:
        log.warning("Entdecken: Deutung «%s» fehlgeschlagen (%.1f s): %s", q, time.time() - start, exc)
        return None
    deutung = {"klang": (d["klang"] or "").strip() or None, "genre": (d["genre"] or "").strip() or None,
               "achse": d["achse"], "kuenstler": d["kuenstler"][:5], "aehnlich": d.get("aehnlich", [])[:10],
               "deezer": " ".join((d["deezer"][0] if d["deezer"] else "").split()[:4]),
               "titel": d["titel"].strip() or q}
    log.info("Entdecken: Deutung «%s» in %.1f s (%d/%d Tokens): %s", q, time.time() - start,
             r.usage.input_tokens, r.usage.output_tokens, deutung)
    _deutungen[schluessel] = (time.time(), deutung)
    return deutung


def _vorbilder_songs(user, namen, idx, offen, pro=3, n=24):
    songs, kuenstler = [], []
    for name in namen:
        treffer = dz("/search/artist", q=name, limit=3).get("data", [])
        a = next((x for x in treffer if S.norm(x["name"]) == S.norm(name)), None)
        if not a:
            continue
        kuenstler.append(kuenstler_kurz(a, idx))
        eigene = 0
        for t in W.dz_top(a["id"], a.get("name"), 10, holen=dz):
            x = song_dz(t, idx, offen)
            if x["status"] == "bibliothek" or not x["vorschau"]:
                continue
            songs.append(x)
            eigene += 1
            if eigene >= pro:
                break
    random.shuffle(songs)
    return _filtern(user, songs)[:n], kuenstler


def _suche_ki(user, q, deutung, idx, offen):
    abschnitte = []
    if deutung["klang"]:
        beschreibung = " ".join(x for x in (deutung["klang"], deutung["genre"]) if x)
        eigene = _filtern(user, _nd_songs(user, _klangsuche(beschreibung, 100), achse=deutung["achse"]))
        if eigene:
            abschnitte.append({"titel": deutung["titel"], "untertitel": "Auf dem Server", "songs": eigene})
    neue, vorbilder = _vorbilder_songs(user, deutung.get("aehnlich") or [], idx, offen)
    for suchwoerter in dict.fromkeys(x for x in (deutung["deezer"], deutung["klang"], deutung["genre"]) if x):
        if len(neue) >= 8:
            break
        neue = _filtern(user, _playlist_songs(suchwoerter, idx, offen))
        if neue:
            break
    if neue:
        abschnitte.append({"titel": f"Neu: {deutung['titel']}", "untertitel": "Zum Reinhören und Wünschen",
                           "songs": neue})
    kuenstler = vorbilder[:8]
    for kid in dict.fromkeys(x["kuenstler_id"] for x in neue if x.get("kuenstler_id")):
        if any(k["id"] == kid for k in kuenstler):
            continue
        a = dz(f"/artist/{kid}")
        if a:
            kuenstler.append(kuenstler_kurz(a, idx))
        if len(kuenstler) >= 8:
            break
    return 200, {"abschnitte": abschnitte, "schwerpunkt": "ki", "deutung": deutung,
                 "kuenstler": kuenstler, "songs": [], "alben": []}


THEMEN = [
    (("weihnacht", "christmas", "xmas", "x-mas", "advent", "wiehnacht"), "Weihnachtshits",
     ("Weihnachten Hits", "Christmas Hits")),
    (("silvester", "neujahr", "new year"), "Silvester-Party", ("Silvester Party Hits", "New Year Party")),
    (("halloween",), "Halloween", ("Halloween Hits", "Halloween Party")),
    (("oktoberfest", "wiesn", "bierzelt"), "Oktoberfest-Hits", ("Oktoberfest Hits", "Wiesn Hits")),
    (("après", "apres", "skihütte", "ski hits"), "Après-Ski", ("Après Ski Hits", "Apres Ski")),
    (("ballermann", "mallorca party"), "Ballermann-Hits", ("Ballermann Hits", "Mallorca Party")),
    (("fasnacht", "fasching", "karneval", "guggen"), "Fasnacht", ("Fasching Hits", "Karneval Hits")),
    (("hochzeit", "wedding"), "Hochzeit", ("Hochzeit Songs", "Wedding Songs")),
    (("geburtstag", "birthday"), "Geburtstag", ("Geburtstag Party Hits", "Birthday Party")),
    (("sommerhit", "summer hit"), "Sommerhits", ("Sommerhits", "Summer Hits")),
    (("eurovision", "esc "), "Eurovision", ("Eurovision Hits", "Eurovision Song Contest")),
    (("60er", "60s", "sixties"), "Hits der 60er", ("60er Hits", "60s Hits")),
    (("70er", "70s", "seventies"), "Hits der 70er", ("70er Hits", "70s Hits")),
    (("80er", "80s", "eighties"), "Hits der 80er", ("80er Hits", "80s Hits")),
    (("90er", "90s", "nineties"), "Hits der 90er", ("90er Hits", "90s Hits")),
    (("2000er", "nullerjahre", "2000s"), "Hits der 2000er", ("2000er Hits", "2000s Hits")),
    (("2010er", "2010s"), "Hits der 2010er", ("2010er Hits", "2010s Hits")),
    (("charts", "top hits", "aktuelle hits", "hits aktuell"), "Aktuelle Hits", ("Top Hits Schweiz", "Hits aktuell")),
    (("mundart", "schwiizer", "schweizerdeutsch"), "Mundart", ("Mundart Hits", "Schweizer Mundart")),
    (("disney",), "Disney", ("Disney Hits", "Disney Songs")),
    (("filmmusik", "filmhits", "soundtrack", "movie song"), "Filmhits", ("Movie Soundtrack Hits", "Filmmusik Hits")),
]

MUELL_TITEL = re.compile(r"karaoke|playback|backing track|originally performed|made famous|in the style of|"
                         r"tribute to|instrumental version|instrumentale?s? version|8[- ]bit|lullaby|"
                         r"spieluhr|music box|sound-?alike", re.I)
MUELL_KUENSTLER = re.compile(r"karaoke|tribute|\bcollection\b|kinder ?lieder|lullaby|\bcover band\b|hit crew|"
                             r"sound-?alike|\bparty hits\b|weihnachtslieder|christmas songs|xmas hits|"
                             r"\bthe countdown singers\b|\bmovie sounds\b|\bcovers\b|piano cover", re.I)
_konsens = {}
_konsens_lock = threading.Lock()


def _thema(q):
    text = " " + q.lower().replace("-", " ").replace("’", "'") + " "
    for woerter, titel, suchen in THEMEN:
        for w in woerter:
            if re.search(r"[\s\(]" + re.escape(w.replace("-", " ")), text):
                return titel, suchen
    return None


def _ist_muell(t, q=""):
    titel, kuenstler = t.get("title") or "", (t.get("artist") or {}).get("name") or ""
    if MUELL_TITEL.search(titel) and not MUELL_TITEL.search(q):
        return True
    return bool(MUELL_KUENSTLER.search(kuenstler)) and not MUELL_KUENSTLER.search(q)


def _song_schluessel(t):
    return S.norm(hauptname((t.get("artist") or {}).get("name"))), S.norm(_ohne_zusatz(_titel(t)))


def _ohne_doppel(tracks):
    gesehen, out = set(), []
    for t in tracks:
        k = _song_schluessel(t)
        if k not in gesehen:
            gesehen.add(k)
            out.append(t)
    return out


def _konsens_hits(suchen, n=40):
    schluessel = tuple(suchen)
    with _konsens_lock:
        hit = _konsens.get(schluessel)
        if hit and time.time() - hit[0] < 12 * 3600 and not _auffrischen():
            return hit[1], hit[2]
    listen, ids = [], set()
    for s in suchen:
        for p in dz("/search/playlist", ttl=43200, q=s, limit=10).get("data", []):
            if p.get("nb_tracks", 0) >= 30 and p["id"] not in ids and len(listen) < 6:
                ids.add(p["id"])
                listen.append(p)
    zahl, beste = defaultdict(int), {}
    for p in listen:
        im_einen = set()
        for t in dz(f"/playlist/{p['id']}/tracks", ttl=43200, limit=100).get("data", []):
            if not t.get("readable", True) or _ist_muell(t):
                continue
            k = _song_schluessel(t)
            if k in im_einen:
                continue
            im_einen.add(k)
            zahl[k] += 1
            if k not in beste or t.get("rank", 0) > beste[k].get("rank", 0):
                beste[k] = t
    if len(listen) >= 2:
        reihe = sorted(beste, key=lambda k: (-zahl[k], -beste[k].get("rank", 0)))
        reihe = [k for k in reihe if zahl[k] >= 2] or reihe
    else:
        reihe = sorted(beste, key=lambda k: -beste[k].get("rank", 0))
    tracks = [beste[k] for k in reihe[:n]]
    if tracks:
        with _konsens_lock:
            if len(_konsens) > 200:
                _konsens.clear()
            _konsens[schluessel] = (time.time(), tracks, listen)
    return tracks, listen


def _thema_aus_playlists(q):
    nq = S.norm(q)
    if len(nq) < 4 or len(q.split()) > 2 or _ist_name(q):
        return None
    passend = [p for p in dz("/search/playlist", q=q, limit=10).get("data", [])
               if p.get("nb_tracks", 0) >= 30 and re.search(r"\b" + re.escape(nq) + r"\b", S.norm(p.get("title")))]
    return (q,) if len(passend) >= 3 else None


def _ist_name(q):
    nq = S.norm(q)
    if any(S.norm(a.get("name")) == nq and (a.get("nb_fan") or 0) >= 1000
           for a in dz("/search/artist", q=q, limit=8).get("data", [])):
        return True
    return any(S.norm(_ohne_zusatz(_titel(t))) == nq and t.get("rank", 0) >= 400000 and not _ist_muell(t)
               for t in dz("/search", q=q, limit=30).get("data", [])[:10])


def _suche_thema(user, q, titel, suchen, idx, offen, aus_liste, kinder=False):
    tracks, listen = _konsens_hits(suchen)
    if not tracks:
        return None
    songs = _filtern(user, [song_dz(t, idx, offen) for t in tracks])
    eigene = [x for x in songs if x["status"] == "bibliothek"]
    abschnitte = [{"titel": titel, "untertitel": "Die bekanntesten Songs" + (
        f", {len(eigene)} davon auf dem Server" if eigene else ""), "songs": songs[:30]}]
    if len(eigene) >= 3:
        abschnitte.append({"titel": "Schon auf dem Server", "untertitel": titel, "songs": eigene})
    if kinder:
        k_tracks, _ = _konsens_hits((f"{q} für Kinder", f"Kinderlieder {q}"))
        k_songs = _filtern(user, [song_dz(t, idx, offen) for t in k_tracks])
        if len(k_songs) >= 5:
            abschnitte.insert(0, {"titel": f"Für Kinder: {titel}", "untertitel": "Die bekanntesten Kinderlieder dazu",
                                  "songs": k_songs[:30]})
    zahl = defaultdict(int)
    for t in tracks:
        zahl[t["artist"]["id"]] += 1
    kuenstler, gesehen = [], set()
    if not aus_liste:
        for a in dz("/search/artist", q=q, limit=8).get("data", []):
            if S.norm(a.get("name")) == S.norm(q) and a["id"] not in gesehen:
                gesehen.add(a["id"])
                kuenstler.append(kuenstler_kurz(a, idx))
    for t in sorted(tracks, key=lambda t: -zahl[t["artist"]["id"]]):
        a = t["artist"]
        if a["id"] not in gesehen and a.get("picture_medium"):
            gesehen.add(a["id"])
            kuenstler.append(kuenstler_kurz(a, idx))
        if len(kuenstler) >= 8:
            break
    playlists = [playlist_kurz(p) for p in listen]
    if aus_liste:
        return 200, {"abschnitte": abschnitte, "schwerpunkt": "thema", "kuenstler": kuenstler,
                     "songs": [], "alben": [], "playlists": playlists}
    return 200, {"abschnitte": abschnitte, "schwerpunkt": "thema", "kuenstler": kuenstler,
                 "songs": _songs_namenssuche(q, idx, offen), "alben": _alben_namenssuche(q), "playlists": playlists}


def _songs_namenssuche(q, idx, offen):
    tracks = [t for t in dz("/search", q=q, limit=30).get("data", []) if not _ist_muell(t, q)]
    tracks = _ohne_doppel(tracks)
    spitze = max((t.get("rank", 0) for t in tracks), default=0)
    bekannt = [t for t in tracks if t.get("rank", 0) >= spitze * 0.03]
    return [song_dz(t, idx, offen) for t in (bekannt if len(bekannt) >= 5 else tracks)[:20]]


def _alben_namenssuche(q):
    return [album_kurz(a) for a in dz("/search/album", q=q, limit=15).get("data", [])
            if not (MUELL_TITEL.search(a.get("title") or "") and not MUELL_TITEL.search(q))
            and not (MUELL_KUENSTLER.search((a.get("artist") or {}).get("name") or "")
                     and not MUELL_KUENSTLER.search(q))][:10]


def playlist_kurz(p):
    return {"id": p.get("id"), "titel": p.get("title"), "bild": p.get("picture_medium"),
            "bild_gross": p.get("picture_xl"), "anzahl": p.get("nb_tracks"),
            "von": (p.get("user") or p.get("creator") or {}).get("name")}


def _playlists_namenssuche(q):
    return [playlist_kurz(p) for p in dz("/search/playlist", ttl=KACHEL_SEKUNDEN, q=q, limit=12).get("data", [])
            if p.get("nb_tracks", 0) >= 15][:8]


def _top(q, antwort):
    nq = S.norm(q)
    if antwort.get("schwerpunkt") == "thema":
        return {"art": "playlist", "playlist": antwort["playlists"][0]} if antwort.get("playlists") else None
    if antwort.get("schwerpunkt"):
        return None
    kuenstler = [a for a in dz("/search/artist", q=q, limit=8).get("data", [])
                 if not (MUELL_KUENSTLER.search(a.get("name") or "") and not MUELL_KUENSTLER.search(q))]
    genau = next((a for a in kuenstler if S.norm(a.get("name")) == nq and (a.get("nb_fan") or 0) >= 1000), None)
    songs = antwort.get("songs") or []
    rang = {t["id"]: t.get("rank", 0) for t in dz("/search", q=q, limit=30).get("data", [])}
    song = next((x for x in songs[:5] if S.norm(_ohne_zusatz(x.get("titel"))) == nq), None)
    if song and (not genau or (rang.get(song["deezer_id"], 0) >= 700000 and (genau.get("nb_fan") or 0) < 200000)):
        return {"art": "song", "song": song}
    if genau:
        return {"art": "kuenstler", "kuenstler": kuenstler_kurz(genau, _index["kuenstler"])}
    fast = next((a for a in kuenstler[:3] if (a.get("nb_fan") or 0) >= 10000 and S.ratio(S.norm(a.get("name")), nq) >= 0.85),
                None)
    if fast:
        return {"art": "kuenstler", "kuenstler": kuenstler_kurz(fast, _index["kuenstler"])}
    if songs and len(nq) >= 6 and nq in S.norm(f"{songs[0].get('kuenstler')} {songs[0].get('titel')}"):
        return {"art": "song", "song": songs[0]}
    return None


def vorschlaege(user, q):
    q = (q or "").strip()
    nq = S.norm(q)
    if len(nq) < 2:
        return 200, {"vorschlaege": []}
    out, gesehen = [], set()

    def dazu(text, suche_text, art):
        if S.norm(suche_text) not in gesehen and S.norm(suche_text) != nq:
            gesehen.add(S.norm(suche_text))
            out.append({"text": text, "suche": suche_text, "art": art})

    for woerter, titel, _ in THEMEN:
        kandidaten = [S.norm(w) for w in woerter] + S.norm(titel).split()
        if any(k.startswith(nq) or (len(nq) >= 4 and nq.startswith(k)) for k in kandidaten):
            dazu(titel, titel, "thema")
    idx = bibliothek(user)
    eigene = sorted(((len(v), k) for k, v in idx.items() if k.startswith(nq)), reverse=True)[:2]
    for _, k in eigene:
        name = next((x[1].get("artist") for x in idx[k] if S.norm(x[1].get("artist")) == k), None)
        if name:
            dazu(name, name, "kuenstler")
    deezer = sorted(dz("/search/artist", q=q, limit=8).get("data", []), key=lambda a: -(a.get("nb_fan") or 0))
    for a in deezer:
        if sum(x["art"] == "kuenstler" for x in out) >= 3:
            break
        if (a.get("nb_fan") or 0) >= 5000 and not MUELL_KUENSTLER.search(a.get("name") or "") and \
                any(w.startswith(nq) for w in [S.norm(a.get("name"))] + S.norm(a.get("name")).split()):
            dazu(a["name"], a["name"], "kuenstler")
    songs = 0
    for t in _ohne_doppel([t for t in dz("/search", q=q, limit=30).get("data", []) if not _ist_muell(t)]):
        woerter = S.norm(f"{_titel(t)} {t['artist']['name']}").split()
        if t.get("rank", 0) >= 300000 and songs < 3 and \
                all(any(w.startswith(x) for w in woerter) for x in nq.split()):
            titel = _ohne_zusatz(_titel(t))
            dazu(f"{titel} · {t['artist']['name']}", f"{titel} {t['artist']['name']}", "song")
            songs += 1
    return 200, {"vorschlaege": out[:7]}


def suche(user, q, kinder=False):
    code, antwort = _suche_inhalt(user, q, kinder)
    if code != 200:
        return code, antwort
    q = q.strip()
    if "playlists" not in antwort:
        antwort["playlists"] = [] if antwort.get("schwerpunkt") in ("stimmung", "ki") else _playlists_namenssuche(q)
    try:
        antwort["top"] = _top(q, antwort)
    except Exception as exc:
        log.warning("Entdecken: Top-Treffer «%s» fehlgeschlagen: %s", q, exc)
        antwort["top"] = None
    return code, antwort


def _suche_inhalt(user, q, kinder=False):
    q = (q or "").strip()
    if not q:
        return 400, {"meldung": "Suchbegriff fehlt."}
    idx, offen = bibliothek(user), angefragt(user)
    thema = _thema(q)
    if thema:
        antwort = _suche_thema(user, q, thema[0], thema[1], idx, offen, aus_liste=not _ist_name(q), kinder=kinder)
        if antwort:
            return antwort
    elif len(q.split()) <= 2 and not _stimmung(q) and not _genre(user, q):
        suchen = _thema_aus_playlists(q)
        antwort = suchen and _suche_thema(user, q, q, suchen, idx, offen, aus_liste=False, kinder=kinder)
        if antwort:
            return antwort
    if len(q.split()) >= 3:
        deutung = _deuten(q)
        if deutung and deutung["klang"]:
            return _suche_ki(user, q, deutung, idx, offen)
        if deutung and deutung["kuenstler"]:
            q = deutung["kuenstler"][0]
    genre, stimmung = _genre(user, q), _stimmung(q)
    abschnitte = []
    if stimmung:
        beschreibung = f"{stimmung} {genre}" if genre else stimmung
        eigene = _filtern(user, _nd_songs(user, _klangsuche(beschreibung, 100), achse=_achse(stimmung)))
        if eigene:
            abschnitte.append({"titel": f"Klingt nach «{q}»", "untertitel": "Auf dem Server", "songs": eigene})
        neue = _filtern(user, _playlist_songs(f"{stimmung} {genre or ''}".strip(), idx, offen))
        if neue:
            abschnitte.append({"titel": f"Neu: «{q}»", "untertitel": "Zum Reinhören und Wünschen", "songs": neue})
    elif genre:
        try:
            g = S.nd(user, "getSongsByGenre", genre=genre, count=100).get("songsByGenre", {}).get("song", [])
        except RuntimeError:
            g = []
        g = [x for x in g if x.get("libraryId", 1) == (W.CFG or {}).get("musik_bibliothek_id", 1)]
        random.shuffle(g)
        if g:
            abschnitte.append({"titel": genre, "untertitel": "Auf dem Server", "songs": [song_nd(x) for x in g[:20]]})
        neue = _filtern(user, _playlist_songs(genre, idx, offen))
        if neue:
            abschnitte.append({"titel": f"Neu: {genre}", "untertitel": "Zum Reinhören und Wünschen", "songs": neue})
    return 200, {"abschnitte": abschnitte, "schwerpunkt": "stimmung" if stimmung else "genre" if genre else None,
                 "kuenstler": [kuenstler_kurz(a, idx) for a in dz("/search/artist", q=q, limit=8).get("data", [])
                               if not (MUELL_KUENSTLER.search(a.get("name") or "") and not MUELL_KUENSTLER.search(q))],
                 "songs": _songs_namenssuche(q, idx, offen),
                 "alben": _alben_namenssuche(q)}


def beteiligte(a):
    gesehen = {}
    for k in [a.get("artist") or {}, *(a.get("contributors") or [])]:
        if k.get("id") and k.get("name"):
            gesehen.setdefault(k["id"], {"id": k["id"], "name": k["name"]})
    return list(gesehen.values())


_beteiligte = {}


def mitwirkende(kid, ids):
    if not re.fullmatch(r"\d{1,15}", kid or "") or not re.fullmatch(r"\d{1,15}(,\d{1,15}){0,24}", ids or ""):
        return 400, {"meldung": "kuenstler und ids (höchstens 25) nötig."}
    ids = ids.split(",")
    neu = [aid for aid in ids if aid not in _beteiligte]
    if len(_beteiligte) > 5000:
        _beteiligte.clear()
        neu = ids
    with ThreadPoolExecutor(4) as pool:
        for aid, a in zip(neu, pool.map(lambda aid: W.dz(f"/album/{aid}"), neu)):
            if namen := beteiligte(a):
                _beteiligte[aid] = namen
    return 200, {"alben": {aid: {"zuerst": _beteiligte[aid][0]["id"] == int(kid),
                                 "namen": [k["name"] for k in _beteiligte[aid]]}
                           for aid in ids if aid in _beteiligte}}


def kuenstler(user, kid):
    a = dz(f"/artist/{kid}")
    if not a:
        return 404, {"meldung": "Künstler nicht gefunden."}
    idx, offen = bibliothek(user), angefragt(user)
    alben = sorted(dz(f"/artist/{kid}/albums", limit=100).get("data", []),
                   key=lambda x: x.get("release_date") or "", reverse=True)
    auf_server = {album_schluessel(s.get("album")) for _, s in idx.get(S.norm(a.get("name")), ())}
    return 200, {"kuenstler": {**kuenstler_kurz(a, idx), "alben_anzahl": a.get("nb_album"),
                               "folgt": str(kid) in gefolgt(user)},
                 "top": [song_dz(t, idx, offen) for t in W.dz_top(int(kid), a.get("name"), 15, holen=dz)],
                 "alben": [{**album_kurz(x), "auf_server": album_schluessel(x.get("title")) in auf_server}
                           for x in alben],
                 "aehnlich": [kuenstler_kurz(x, idx) for x in W.dz_verwandte(int(kid), 15, holen=dz, mit_bild=True)]}


_AUSGABE = re.compile(r"\s*[\(\[][^\)\]]*\b(deluxe|edition|remaster(ed)?|expanded|anniversary|version|bonus)\b"
                      r"[^\)\]]*[\)\]]", re.I)


def album_schluessel(titel):
    return S.norm(_AUSGABE.sub("", titel or ""))


STIMMUNGEN = {
    "entspannt": "Entspannt", "power": "Power", "party": "Party", "bunt": "Bunt gemischt"}
_mediathek_cache = {}


def mediathek_songs(user):
    import mediathek
    zeit, songs = _mediathek_cache.get(user["name"], (0, None))
    if songs is None or time.time() - zeit > 600:
        nd = W.ND(user)
        p = mediathek._playlist(nd, user)
        songs = [] if not p else [
            {**e, "id": e.get("mediaFileId") or e.get("id")} for e in mediathek._eintraege(nd, p["id"])
            if not e.get("missing")]
        _mediathek_cache[user["name"]] = (time.time(), songs)
    return songs


_kenntnis_cache = {}


def kenntnis(user):
    zeit, k = _kenntnis_cache.get(user["name"], (0, None))
    if k is None or time.time() - zeit > 600:
        try:
            nd = W.ND(user)
            k = W.Kenntnis(nd.gehoerte() + nd.songs(starred="true") + mediathek_songs(user))
        except Exception as exc:
            log.warning("Entdecken %s: Hörstand nicht lesbar: %s", user["name"], exc)
            return None
        _kenntnis_cache[user["name"]] = (time.time(), k)
    return k


def stimmung_mix(user, stimmung):
    if stimmung not in STIMMUNGEN:
        return 400, {"meldung": "Unbekannte Stimmung."}
    songs = mediathek_songs(user)
    if not songs:
        return 200, {"titel": STIMMUNGEN[stimmung], "songs": [], "meldung": "Deine Mediathek ist noch leer."}
    if stimmung == "bunt":
        kandidaten = list(songs)
        random.shuffle(kandidaten)
    else:
        sk = W._skala_aktuell(user)
        roh = W._roh_cache["daten"]
        bewertet = []
        for x in songs:
            m, r = W.merkmal_von(sk, x), W.merkmal_von(roh, x)
            if not m or not r:
                continue
            if stimmung == "entspannt":
                if m["ruhe"] < W.RUHE_STRENG or m["energie"] > W.ENERGIE_RUHIG:
                    continue
                wert = m["ruhe"]
            elif stimmung == "power":
                if m["power"] < 0.6:
                    continue
                wert = m["power"]
            else:
                wert = (r["party"] + r["danceable"]) / 2
                if wert < 0.55:
                    continue
            bewertet.append((wert, x))
        bewertet.sort(key=lambda t: -t[0])
        kandidaten = [x for _, x in bewertet[:80]]
        random.shuffle(kandidaten)
    pro, out = defaultdict(int), []
    for x in kandidaten:
        k = S.norm(hauptname(x.get("artist")))
        if pro[k] >= 3:
            continue
        pro[k] += 1
        out.append(song_nd(x))
        if len(out) >= 40:
            break
    return 200, {"titel": STIMMUNGEN[stimmung], "songs": _filtern(user, out)}


def _musik_songs(ids, achse=None):
    merk = _merkmale() if achse else {}
    out = []
    for i in ids:
        s = _index["songs"].get(i)
        if not s or i not in _index["musik"]:
            continue
        if achse:
            m = merk.get(i)
            if not m or (m["ruhe"] < W.RUHE_STRENG or m["energie"] > W.ENERGIE_RUHIG if achse == "ruhe"
                         else m["power"] < 0.6):
                continue
        out.append(s)
    return out


def kategorie(user, q, playlist_suche=None):
    q = (q or "").strip()
    if not q:
        return 400, {"meldung": "Kategorie fehlt."}
    idx, offen = bibliothek(user), angefragt(user)
    try:
        kennt = W.Kenntnis(mediathek_songs(user))
    except Exception as exc:
        log.warning("Entdecken %s: Mediathek nicht lesbar: %s", user["name"], exc)
        kennt = None

    def in_mediathek(x):
        return bool(kennt and x.get("navidrome_id") and
                    kennt.kennt({"id": x["navidrome_id"], "artist": x.get("kuenstler"), "title": x.get("titel")}))

    thema = _thema(q)
    genre, stimmung = (None, None) if thema else (_genre(user, q), _stimmung(q))
    titel, art, eigene, neue, playlists, kuenstler_ = q, None, [], [], [], []
    if thema:
        art, titel = "thema", thema[0]
        tracks, _ = _konsens_hits(thema[1])
        songs = _filtern(user, [song_dz(t, idx, offen) for t in tracks])
        eigene = [x for x in songs if x["status"] == "bibliothek"]
        neue = [x for x in songs if x["status"] != "bibliothek"][:30]
        _, r = suche(user, q)
        playlists, kuenstler_ = r.get("playlists") or [], r.get("kuenstler") or []
        weg = {S.norm(q), S.norm(titel)}
        kuenstler_ = [k for k in kuenstler_ if S.norm(k.get("name")) not in weg and k.get("bild")]
    elif stimmung:
        art = "stimmung"
        beschreibung = f"{stimmung} {genre}" if genre else stimmung
        eigene = [song_nd(s) for s in _musik_songs(_klangsuche(beschreibung, 1500), achse=_achse(stimmung))]
        neue = _playlist_songs(f"{stimmung} {genre or ''}".strip(), idx, offen, n=30)
        playlists = _playlists_namenssuche(playlist_suche or stimmung)
    elif genre:
        art, titel = "genre", genre
        try:
            g = S.nd(user, "getSongsByGenre", genre=genre, count=500).get("songsByGenre", {}).get("song", [])
        except RuntimeError:
            g = []
        musik_id = (W.CFG or {}).get("musik_bibliothek_id", 1)
        g = [x for x in g if x.get("libraryId", musik_id) == musik_id]
        random.shuffle(g)
        eigene = [song_nd(x) for x in g]
        neue = _playlist_songs(genre, idx, offen, n=30)
        playlists = _playlists_namenssuche(playlist_suche or genre)
    else:
        return 404, {"meldung": f"Zu «{q}» gibt es keine Kategorie."}
    eigene, neue = _filtern(user, eigene), _filtern(user, neue)
    meine = [x for x in eigene if in_mediathek(x)]
    rest = [x for x in eigene if not in_mediathek(x)]
    log.info("Entdecken %s: Kategorie «%s» (%s): %d Mediathek, %d Server, %d neu, %d Playlists%s", user["name"],
             titel, art, len(meine), len(rest), len(neue), len(playlists), " (aufgefrischt)" if _auffrischen() else "")
    if not _auffrischen():
        with S.db() as c:
            c.execute("INSERT OR REPLACE INTO kachel_gesehen VALUES (?, ?, ?, ?)",
                      (q, playlist_suche or "", user["name"], time.time()))
    return 200, {"titel": titel, "art": art, "playlists": playlists, "mediathek": meine[:40],
                 "server": rest[:40], "neu": neue, "kuenstler": kuenstler_[:8]}


def charts(user):
    idx, offen = bibliothek(user), angefragt(user)
    tracks = [t for t in dz("/chart/0/tracks", ttl=3600, limit=50).get("data", []) if not _ist_muell(t)]
    return 200, {"titel": "Charts", "songs": _filtern(user, [song_dz(t, idx, offen) for t in tracks[:40]])}


def album_abgleich(user, nid):
    try:
        nd = (S.nd(user, "getAlbum", id=nid) or {}).get("album")
    except RuntimeError:
        nd = None
    if not nd:
        return 404, {"meldung": "Album nicht gefunden."}
    titel, kuenstler = _ohne_zusatz(nd.get("name")), hauptname(nd.get("artist"))
    vorhanden = [S.norm(_ohne_zusatz(x.get("title"))) for x in nd.get("song", [])]
    treffer = None
    for x in dz("/search/album", q=f"{kuenstler} {titel}", limit=10).get("data", []):
        if S.ratio(S.norm(_ohne_zusatz(x.get("title"))), S.norm(titel)) >= 0.85 and \
                S.ratio(S.norm((x.get("artist") or {}).get("name")), S.norm(kuenstler)) >= 0.8:
            treffer = x
            break
    auf_server = [song_nd(x) for x in nd.get("song", [])]
    if not treffer:
        return 200, {"deezer_album": None, "anzahl": len(vorhanden), "vorhanden": auf_server, "fehlt": []}
    a = dz(f"/album/{treffer['id']}")
    tracks = (a.get("tracks") or {}).get("data", [])
    idx, offen = bibliothek(user), angefragt(user)
    fehlt = [song_dz(t, idx, offen, album=a) for t in tracks
             if max((S.ratio(S.norm(_ohne_zusatz(_titel(t))), v) for v in vorhanden), default=0) < 0.85]
    return 200, {"deezer_album": {**album_kurz(a), "anzahl": len(tracks)}, "anzahl": max(len(tracks), len(vorhanden)),
                 "vorhanden": auf_server, "fehlt": _filtern(user, fehlt)}


def album(user, aid):
    a = dz(f"/album/{aid}")
    if not a:
        return 404, {"meldung": "Album nicht gefunden."}
    idx, offen = bibliothek(user), angefragt(user)
    songs = [song_dz(t, idx, offen, album=a) for t in (a.get("tracks") or {}).get("data", [])]
    return 200, {"album": {**album_kurz(a), "kuenstler_id": (a.get("artist") or {}).get("id"),
                           "anzahl": len(songs), "in_bibliothek": sum(s["status"] == "bibliothek" for s in songs),
                           "beteiligte": beteiligte(a)},
                 "songs": songs}


def playlist(user, pid):
    p = dz(f"/playlist/{pid}")
    if not p:
        return 404, {"meldung": "Playlist nicht gefunden."}
    idx, offen = bibliothek(user), angefragt(user)
    tracks = [t for t in (p.get("tracks") or {}).get("data", []) if t.get("readable", True)][:150]
    songs = _filtern(user, [song_dz(t, idx, offen) for t in tracks])
    return 200, {"playlist": {**playlist_kurz(p), "anzahl": len(songs),
                              "in_bibliothek": sum(x["status"] == "bibliothek" for x in songs),
                              "beschreibung": p.get("description") or None},
                 "songs": songs}


def sender(user, p):
    anzahl = max(5, min(int(p.get("anzahl", 30)), 60))
    anteil_neu = max(0.0, min(float(p.get("neu", 0.6)), 1.0))
    idx, offen = bibliothek(user), angefragt(user)
    start_song, seed_nd, kid = None, None, p.get("kuenstler")
    if p.get("navidrome"):
        s = S.nd(user, "getSong", id=p["navidrome"]).get("song")
        if not s:
            return 404, {"meldung": "Song nicht in der Bibliothek."}
        start_song, seed_nd = song_nd(s), s["id"]
        t = dz_suche_song(s.get("title"), s.get("artist"))
        kid = kid or (t and t["artist"]["id"]) or dz_kuenstler_id(s.get("artist"))
    elif p.get("song"):
        t = dz(f"/track/{p['song']}")
        if not t:
            return 404, {"meldung": "Song nicht gefunden."}
        start_song = song_dz(t, idx, offen)
        seed_nd, kid = start_song["navidrome_id"], t["artist"]["id"]
    if not kid:
        return 400, {"meldung": "Künstler, Song oder Navidrome-Song angeben."}

    radio = dz(f"/artist/{kid}/radio", ttl=60, limit=100).get("data", [])
    if len(radio) < 40:
        for r in W.dz_verwandte(int(kid), 8, holen=dz):
            radio += W.dz_top(r["id"], r.get("name"), 5, holen=dz)
        radio += W.dz_top(int(kid), None, 10, holen=dz)
    random.shuffle(radio)
    neu, pro = [], defaultdict(int)
    for t in radio:
        x = song_dz(t, idx, offen)
        if x["status"] == "bibliothek" or pro[x["kuenstler_id"]] >= 2 or not x["vorschau"]:
            continue
        if start_song and x["deezer_id"] == start_song.get("deezer_id"):
            continue
        neu.append(x)
        pro[x["kuenstler_id"]] += 1

    eigene_ids = audiomuse_aehnlich(seed_nd) if seed_nd else []
    if not eigene_ids:
        kandidaten = {s["id"] for t in radio for _, s in idx.get(S.norm(t["artist"]["name"]), ())}
        eigene_ids = random.sample(sorted(kandidaten), min(len(kandidaten), 40))
    eigene, server_neu, kennt = [], [], kenntnis(user)
    for i in eigene_ids:
        if i == seed_nd:
            continue
        try:
            s = S.nd(user, "getSong", id=i).get("song")
        except RuntimeError:
            continue
        if s:
            (server_neu if kennt and not kennt.kennt(s) else eigene).append(song_nd(s))
        if len(eigene) + len(server_neu) >= anzahl * 2:
            break
    random.shuffle(eigene)
    random.shuffle(neu)
    neu = [x for paar in zip(server_neu, neu) for x in paar] + server_neu[len(neu):] + neu[len(server_neu):]

    liste = [start_song] if start_song else []
    soll_neu = round((anzahl - len(liste)) * anteil_neu)
    neu, rest = neu[:soll_neu], neu[soll_neu:]
    eigene = (eigene + [x for x in rest if x["typ"] == "bibliothek"])[:anzahl - len(liste) - len(neu)]
    while neu or eigene:
        if neu and (not eigene or len(neu) / (len(neu) + len(eigene)) >= anteil_neu):
            liste.append(neu.pop(0))
        else:
            liste.append(eigene.pop(0))
    a = dz(f"/artist/{kid}")
    liste = liste[:1] + _filtern(user, liste[1:]) if start_song else _filtern(user, liste)
    return 200, {"sender": {"name": f"Sender: {start_song['titel'] if start_song else a.get('name')}",
                            "kuenstler": kuenstler_kurz(a) if a else None},
                 "songs": liste[:anzahl]}


def vorschau(deezer_id):
    if not re.fullmatch(r"\d{1,15}", deezer_id or ""):
        return None
    return dz(f"/track/{deezer_id}", ttl=300).get("preview") or None


def _album_wuenschen(user, a, ziel=None):
    n = 0
    for t in (a.get("tracks") or {}).get("data", []):
        try:
            r = S.handle_wish(user, _titel(t), t["artist"]["name"], grund=GRUND.format(name=user["name"]), ziel=ziel)
            n += r.get("status") == "angefragt"
        except Exception as exc:
            log.warning("Entdecken %s: Albumwunsch %s fehlgeschlagen: %s", user["name"], _titel(t), exc)
    log.info("Entdecken %s: Album «%s» gewünscht, %d Songs angefragt", user["name"], a.get("title"), n)


def wunsch(user, body):
    ziel = "kinder" if body.get("ziel") == "kinder" else None
    if body.get("deezer_id"):
        t = dz(f"/track/{int(body['deezer_id'])}")
        if not t:
            return 404, {"status": "fehler", "meldung": "Song nicht gefunden."}
        return 200, S.handle_wish(user, _titel(t), t["artist"]["name"], grund=GRUND.format(name=user["name"]),
                                  ziel=ziel)
    if body.get("album_id"):
        a = dz(f"/album/{int(body['album_id'])}")
        if not a:
            return 404, {"status": "fehler", "meldung": "Album nicht gefunden."}
        idx = bibliothek(user)
        fehlt = sum(1 for t in (a.get("tracks") or {}).get("data", []) if not treffer(idx, _titel(t), t["artist"]["name"]))
        threading.Thread(target=_album_wuenschen, args=(user, a, ziel), daemon=True).start()
        return 202, {"status": "angefragt", "titel": a.get("title"), "kuenstler": (a.get("artist") or {}).get("name"),
                     "anzahl": fehlt,
                     "meldung": f"{fehlt} Songs gehen an SoulSync." if fehlt else "Das Album ist schon komplett da."}
    if body.get("deezer_ids"):
        ids = [int(i) for i in body["deezer_ids"] if str(i).isdigit()][:MEHRFACH_HOECHSTENS]
        if not ids:
            return 400, {"status": "fehler", "meldung": "Keine Songs angegeben."}
        threading.Thread(target=_songs_wuenschen, args=(user, ids, ziel), daemon=True).start()
        return 202, {"status": "angefragt", "anzahl": len(ids), "meldung": f"{len(ids)} Songs gehen an SoulSync."}
    return 400, {"status": "fehler", "meldung": "deezer_id, deezer_ids oder album_id fehlt."}


MEHRFACH_HOECHSTENS = 50


def _songs_wuenschen(user, ids, ziel=None):
    n = 0
    for i in ids:
        try:
            t = dz(f"/track/{i}")
            if t:
                r = S.handle_wish(user, _titel(t), t["artist"]["name"], grund=GRUND.format(name=user["name"]), ziel=ziel)
                n += r.get("status") == "angefragt"
        except Exception as exc:
            log.warning("Entdecken %s: Wunsch %s fehlgeschlagen: %s", user["name"], i, exc)
    log.info("Entdecken %s: %d von %d Songs gewünscht", user["name"], n, len(ids))


REIHEN_SEKUNDEN = 6 * 3600
NEU_TAGE = 90
_reihen, _reihen_lock = {}, threading.Lock()
_reihen_laeuft = set()


def hoerprofil(user):
    musik = (W.CFG or {}).get("musik_bibliothek_id", 1)
    gew, namen, zuletzt = defaultdict(float), {}, defaultdict(float)
    grenze = time.time() - 30 * 86400
    for s in W.ND(user).songs():
        if s.get("libraryId") != musik:
            continue
        name = hauptname(s.get("albumArtist") or s.get("artist"))
        key = S.norm(name)
        if not key or key in W.KEINE_SEEDS or any(x in key for x in W.GESPERRT):
            continue
        try:
            gespielt = datetime.fromisoformat(s["playDate"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, AttributeError):
            gespielt = 0
        n = s.get("playCount", 0)
        if n:
            gew[key] += math.log1p(n) * (2 if gespielt > grenze else 1)
            zuletzt[key] = max(zuletzt[key], gespielt)
        if s.get("starred"):
            gew[key] += 2
        namen.setdefault(key, name)
    in_mediathek = defaultdict(int)
    for s in mediathek_songs(user):
        name = hauptname(s.get("albumArtist") or s.get("artist"))
        key = S.norm(name)
        if key and key not in W.KEINE_SEEDS and not any(x in key for x in W.GESPERRT):
            in_mediathek[key] += 1
            namen.setdefault(key, name)
    for key, n in in_mediathek.items():
        gew[key] += math.log1p(n)
    return sorted(((namen[k], g, zuletzt[k]) for k, g in gew.items() if g > 0), key=lambda x: -x[1])


def _neu_von_kuenstlern(profil):
    grenze = (date.today() - timedelta(days=NEU_TAGE)).isoformat()
    alben = {}
    for name, _, _ in profil[:30]:
        a = W.dz_kuenstler(name)
        if not a:
            continue
        for x in dz(f"/artist/{a['id']}/albums", ttl=REIHEN_SEKUNDEN, limit=15).get("data", []):
            if (x.get("release_date") or "") >= grenze:
                alben[x["id"]] = {**album_kurz(x), "kuenstler": a["name"], "kuenstler_id": a["id"]}
    return sorted(alben.values(), key=lambda x: x.get("jahr_datum") or "", reverse=True)


def _weil_du(profil):
    vor_kurzem = [p for p in profil[:15] if p[2] > time.time() - 30 * 86400][:8] or profil[:8]
    reihen = []
    for name, _, _ in random.sample(vor_kurzem, min(3, len(vor_kurzem))):
        a = W.dz_kuenstler(name)
        if not a:
            continue
        verwandte = W.dz_verwandte(a["id"], 12, holen=dz)
        tracks = []
        for r in random.sample(verwandte, min(7, len(verwandte))):
            tracks += W.dz_top(r["id"], r.get("name"), 3, holen=dz)
        random.shuffle(tracks)
        if tracks:
            reihen.append({"name": a["name"], "kuenstler_id": a["id"], "tracks": tracks})
    return reihen


def _reihen_rechnen(user):
    t = time.time()
    profil = hoerprofil(user)
    daten = {"neu": _neu_von_kuenstlern(profil), "weil": _weil_du(profil)} if profil else {"neu": [], "weil": []}
    with _reihen_lock:
        _reihen[user["name"]] = (time.time(), daten)
    log.info("Entdecken %s: Reihen berechnet in %.0f s (%d neue Alben, %d «Weil du»)", user["name"],
             time.time() - t, len(daten["neu"]), len(daten["weil"]))
    return daten


def _im_hintergrund(user):
    with _reihen_lock:
        if user["name"] in _reihen_laeuft:
            return
        _reihen_laeuft.add(user["name"])

    def lauf():
        try:
            _reihen_rechnen(user)
        except Exception:
            log.exception("Entdecken: Reihen für %s", user["name"])
        finally:
            with _reihen_lock:
                _reihen_laeuft.discard(user["name"])
    threading.Thread(target=lauf, daemon=True).start()


def _reihen_vorrechnen():
    time.sleep(90)
    while True:
        for user in list(S.USERS.values()):
            try:
                _reihen_rechnen(user)
            except Exception:
                log.exception("Entdecken: Reihen für %s", user["name"])
        time.sleep(REIHEN_SEKUNDEN)


def _kacheln_vorrechnen():
    time.sleep(150)
    _frisch.an = True
    while True:
        try:
            with S.db() as c:
                kacheln = c.execute("SELECT q, playlists, benutzer FROM kachel_gesehen WHERE zuletzt > ?",
                                    (time.time() - 14 * 86400,)).fetchall()
                c.execute("DELETE FROM kachel_gesehen WHERE zuletzt <= ?", (time.time() - 14 * 86400,))
            personen = {u["name"]: u for u in S.USERS.values()}
            beginn = time.time()
            for q, pl, name in kacheln:
                user = personen.get(name) or next(iter(personen.values()), None)
                if not user:
                    break
                try:
                    kategorie(user, q, pl or None)
                except Exception:
                    log.exception("Entdecken: Kachel «%s» auffrischen", q)
            if kacheln:
                log.info("Entdecken: %d Kategorie-Seiten aufgefrischt (%.0f s)", len(kacheln), time.time() - beginn)
        except Exception:
            log.exception("Entdecken: Kategorie-Seiten auffrischen")
        time.sleep(5 * 3600)


def reihen(user):
    with _reihen_lock:
        zeit, daten = _reihen.get(user["name"], (0, None))
    if daten is None:
        daten = _reihen_rechnen(user)
    elif time.time() - zeit > REIHEN_SEKUNDEN:
        _im_hintergrund(user)
    idx, offen = bibliothek(user), angefragt(user)
    ergebnis = []
    if daten["neu"]:
        alben = []
        for a in daten["neu"][:24]:
            da = any(S.norm(s.get("album")) == S.norm(a["titel"]) for _, s in idx.get(S.norm(a["kuenstler"]), ()))
            alben.append({**a, "vorhanden": da})
        ergebnis.append({"typ": "alben", "titel": "Neu von deinen Künstlern",
                         "untertitel": f"Erschienen in den letzten {NEU_TAGE} Tagen", "alben": alben})
    for r in daten["weil"]:
        songs, gesehen = [], set()
        for t in r["tracks"]:
            x = song_dz(t, idx, offen)
            if x["status"] == "bibliothek" or not x["vorschau"] or x["deezer_id"] in gesehen:
                continue
            gesehen.add(x["deezer_id"])
            songs.append(x)
        songs = _filtern(user, songs)
        if songs:
            ergebnis.append({"typ": "songs", "titel": f"Weil du {r['name']} hörst", "kuenstler_id": r["kuenstler_id"],
                             "songs": songs[:12]})
    return 200, {"reihen": ergebnis}


KUENSTLER_AB = 3


def kk(kuenstler):
    return S.norm(hauptname(kuenstler))


def sk(titel, kuenstler):
    return f"{kk(kuenstler)}|{S.norm(_ohne_zusatz(titel))}"


def ablehnungen(name):
    with S.db() as c:
        rows = c.execute("SELECT art, schluessel FROM abgelehnt WHERE benutzer=?", (name,)).fetchall()
    return {r[1] for r in rows if r[0] == "song"}, {r[1] for r in rows if r[0] == "kuenstler"}


def ist_abgelehnt(sperre, titel, kuenstler):
    songs, kuenstler_ = sperre
    return kk(kuenstler) in kuenstler_ or sk(titel, kuenstler) in songs


def _aus_wochenmix_entfernen(user, song_id):
    nd = W.ND(user)
    for p in (S.nd(user, "getPlaylists").get("playlists") or {}).get("playlist", []):
        if p.get("owner") != user["navidrome_user"] or p["name"] not in W.NAMEN.values():
            continue
        r = S.http.get(f"{S.ND_URL}/api/playlist/{p['id']}/tracks", headers=nd.h, params={"_start": 0, "_end": 500})
        weg = [t["id"] for t in r.json() if t.get("mediaFileId") == song_id]
        if weg:
            S.http.delete(f"{S.ND_URL}/api/playlist/{p['id']}/tracks", headers=nd.h, params={"id": weg})
            log.info("Entdecken %s: abgelehnten Song aus «%s» entfernt", user["name"], p["name"])


def ablehnen(user, body):
    titel, kuenstler = (body.get("titel") or "").strip(), (body.get("kuenstler") or "").strip()
    if not titel or not kuenstler:
        return 400, {"meldung": "Titel und Künstler fehlen."}
    name, key, akey = user["name"], sk(titel, kuenstler), kk(kuenstler)
    with S.db() as c:
        if body.get("rueckgaengig"):
            c.execute("DELETE FROM abgelehnt WHERE benutzer=? AND ((art='song' AND schluessel=?) OR "
                      "(art='kuenstler' AND schluessel=?))", (name, key, akey))
            return 200, {"status": "ok", "meldung": "Wieder erlaubt."}
        c.execute("INSERT OR IGNORE INTO abgelehnt VALUES (?,?,?,?,?)",
                  (name, "song", key, f"{hauptname(kuenstler)} – {titel}", time.time()))
        n = c.execute("SELECT COUNT(*) FROM abgelehnt WHERE benutzer=? AND art='song' AND schluessel LIKE ?",
                      (name, akey + "|%")).fetchone()[0]
        gesperrt = n >= KUENSTLER_AB
        if gesperrt:
            c.execute("INSERT OR IGNORE INTO abgelehnt VALUES (?,?,?,?,?)",
                      (name, "kuenstler", akey, hauptname(kuenstler), time.time()))
    if body.get("navidrome_id"):
        try:
            _aus_wochenmix_entfernen(user, body["navidrome_id"])
        except Exception as exc:
            log.warning("Entdecken %s: Entfernen aus dem Wochenmix fehlgeschlagen: %s", name, exc)
    with _reihen_lock:
        _reihen.pop(name, None)
    log.info("Entdecken %s: abgelehnt %s – %s%s", name, kuenstler, titel, " (Künstler gesperrt)" if gesperrt else "")
    return 200, {"status": "ok", "kuenstler_gesperrt": gesperrt,
                 "meldung": f"Kommt nicht mehr. {hauptname(kuenstler)} wird nicht mehr vorgeschlagen."
                 if gesperrt else "Kommt nicht mehr in Vorschlägen und Mixen."}


def abgelehnt_liste(user):
    with S.db() as c:
        rows = c.execute("SELECT art, schluessel, anzeige, erstellt FROM abgelehnt WHERE benutzer=? "
                         "ORDER BY erstellt DESC", (user["name"],)).fetchall()
    return 200, {"eintraege": [{"art": r[0], "schluessel": r[1], "anzeige": r[2], "erstellt": r[3]} for r in rows]}


def abgelehnt_aufheben(user, body):
    with S.db() as c:
        c.execute("DELETE FROM abgelehnt WHERE benutzer=? AND art=? AND schluessel=?",
                  (user["name"], body.get("art"), body.get("schluessel")))
    with _reihen_lock:
        _reihen.pop(user["name"], None)
    return 200, {"status": "ok"}


def _filtern(user, songs):
    sperre = ablehnungen(user["name"])
    if not sperre[0] and not sperre[1]:
        return songs
    return [x for x in songs if not ist_abgelehnt(sperre, x.get("titel"), x.get("kuenstler"))]


_watch = {}


def gefolgt(user, frisch=False):
    zeit, ids = _watch.get(user["name"], (0, None))
    if ids is None or frisch or time.time() - zeit > 120:
        code, d = S.ss("GET", "/watchlist", profile=user.get("soulsync_profile"))
        ids = {str(a.get("deezer_artist_id")) for a in (d or {}).get("artists", []) if a.get("deezer_artist_id")} \
            if code == 200 else set()
        _watch[user["name"]] = (time.time(), ids)
    return ids


def folgen(user, body):
    kid, name = str(body.get("kuenstler_id") or ""), (body.get("name") or "").strip()
    if not kid.isdigit() or not name:
        return 400, {"meldung": "kuenstler_id und name fehlen."}
    profil = user.get("soulsync_profile")
    if body.get("folgen", True):
        code, _ = S.ss("POST", "/watchlist", profile=profil,
                       json={"artist_id": kid, "artist_name": name, "source": "deezer"})
        ok = code in (200, 201, 409)
        meldung = f"Du folgst {name}. Neue Songs kommen automatisch in die Bibliothek." if ok else "Folgen fehlgeschlagen."
    else:
        code, _ = S.ss("DELETE", f"/watchlist/{kid}", profile=profil)
        ok = code in (200, 404)
        meldung = f"Du folgst {name} nicht mehr." if ok else "Entfolgen fehlgeschlagen."
    log.info("Entdecken %s: %s %s -> HTTP %s", user["name"], "folgt" if body.get("folgen", True) else "entfolgt", name, code)
    return (200 if ok else 502), {"status": "ok" if ok else "fehler", "folgt": kid in gefolgt(user, frisch=True),
                                   "meldung": meldung}


def _soulsync_stand(profil):
    liste, seite = {}, 1
    while seite <= 10:
        code, d = S.ss("GET", "/wishlist", profile=profil, params={"page": seite, "limit": 100})
        tracks = (d or {}).get("tracks", []) if code == 200 else []
        for t in tracks:
            liste[str(t.get("spotify_track_id") or t.get("track_id"))] = t
        if len(tracks) < 100:
            break
        seite += 1
    code, d = S.ss("GET", "/downloads", params={"limit": 200})
    return liste, ((d or {}).get("downloads", []) if code == 200 else [])


def _download_zu(downloads, titel, kuenstler):
    nt = S.norm(_ohne_zusatz(titel))
    for d in downloads:
        if S.ratio(S.norm(_ohne_zusatz(d.get("track_name") or "")), nt) >= 0.85 and \
                max((S.ratio(a, b) for a in S.artists(kuenstler) for b in S.artists(d.get("artist_name"))), default=0) >= 0.7:
            return d
    return None


_vorhanden = {}


def _wunsch_pruefen(user, r):
    sid = r["song_id"]
    treffer = _vorhanden.get(sid)
    if not treffer or time.time() - treffer[0] > 600:
        try:
            da = bool(S.nd(user, "getSong", id=sid).get("song"))
        except RuntimeError:
            da = False
        except Exception:
            return
        treffer = _vorhanden[sid] = (time.time(), da)
    if treffer[1]:
        return
    try:
        neu = S.find_song(user, r["titel"], r["kuenstler"]) or (
            r["alt_titel"] and S.find_song(user, r["alt_titel"], r["alt_kuenstler"] or r["kuenstler"]))
    except Exception:
        return
    if neu:
        with S.db() as c:
            c.execute("UPDATE wunsch SET song_id=? WHERE id=?", (neu["id"], r["id"]))
        log.info("Entdecken: Wunsch %s neu zugeordnet: %s -> %s", r["id"], sid, neu["id"])
        _vorhanden[neu["id"]] = (time.time(), True)
        r["song_id"] = neu["id"]
    else:
        r["status"], r["song_id"] = "weg", None


def wuensche(user):
    with S.db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, titel, kuenstler, status, erstellt, song_id, soulsync_id, alt_titel, alt_kuenstler "
            "FROM wunsch WHERE benutzer=? ORDER BY erstellt DESC LIMIT 15", (user["name"],))]
    for r in rows:
        if r["status"] in ("geliefert", "gefunden") and r["song_id"]:
            _wunsch_pruefen(user, r)
    offen = [r for r in rows if r["status"] == "angefragt"]
    liste, downloads = _soulsync_stand(user.get("soulsync_profile")) if offen else ({}, [])
    for r in rows:
        r["fortschritt"] = None
        if r["status"] != "angefragt":
            continue
        dl = _download_zu(downloads, r["alt_titel"] or r["titel"], r["alt_kuenstler"] or r["kuenstler"])
        eintrag = liste.get(str(r["soulsync_id"]))
        alter = (time.time() - r["erstellt"]) / 3600
        if dl and (dl.get("status") or "").lower() in ("downloading", "in progress", "initializing"):
            f = {"phase": "laedt", "text": f"Lädt herunter … {int(dl.get('progress') or 0)} %",
                 "prozent": float(dl.get("progress") or 0) / 100, "andere": False}
        elif dl and (dl.get("status") or "").lower() in ("failed", "errored", "cancelled", "not_found"):
            f = {"phase": "fehler", "text": "Download fehlgeschlagen", "prozent": None, "andere": True}
        elif dl:
            f = {"phase": "wartet", "text": "In der Download-Warteschlange", "prozent": None, "andere": False}
        elif eintrag and (eintrag.get("retry_count") or 0) > 0:
            f = {"phase": "fehler", "text": f"Bisher nicht gefunden ({eintrag['retry_count']} Versuche)",
                 "prozent": None, "andere": True}
        elif eintrag:
            f = {"phase": "wartet", "text": "Wartet auf die Suche", "prozent": None, "andere": alter > 6}
        else:
            f = {"phase": "import", "text": "Wird in die Bibliothek übernommen", "prozent": None, "andere": alter > 2}
        r["fortschritt"] = f
    for r in rows:
        r.pop("soulsync_id", None)
    return 200, {"wuensche": rows}


def mediathek_offen(user):
    with S.db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, song_id, titel, kuenstler, erstellt FROM wunsch WHERE benutzer=? AND song_id IS NOT NULL "
            "AND status IN ('geliefert', 'gefunden') AND in_mediathek IS NULL AND ziel IS NOT 'kinder' "
            "ORDER BY erstellt", (user["name"],))]
    return 200, {"offen": rows}


def mediathek_quittieren(user, body):
    ids = [int(i) for i in body.get("ids") or [] if str(i).isdigit()]
    if not ids:
        return 400, {"status": "fehler", "meldung": "ids fehlt."}
    with S.db() as c:
        n = c.execute(f"UPDATE wunsch SET in_mediathek=? WHERE benutzer=? AND id IN ({','.join('?' * len(ids))})",
                      (time.time(), user["name"], *ids)).rowcount
    log.info("Entdecken %s: %d Wünsche in die Mediathek übernommen", user["name"], n)
    return 200, {"status": "ok", "anzahl": n}


def andere_version(user, body):
    with S.db() as c:
        r = c.execute("SELECT * FROM wunsch WHERE id=? AND benutzer=?", (body.get("id"), user["name"])).fetchone()
    if not r:
        return 404, {"meldung": "Wunsch nicht gefunden."}
    titel, kuenstler, alt_id = r["titel"], r["kuenstler"], str(r["soulsync_id"] or "")
    code, d = S.ss("POST", "/search/tracks", json={"query": f"{kuenstler} {titel}", "limit": 25})
    kandidaten = []
    for tr in (d or {}).get("tracks", []) if code == 200 else []:
        t = S.ratio(S.norm(_ohne_zusatz(tr.get("name"))), S.norm(_ohne_zusatz(titel)))
        a = max((S.ratio(x, y) for x in S.artists(kuenstler) for y in S.artists(", ".join(tr.get("artists", [])))), default=0)
        if t >= 0.8 and a >= 0.6 and str(tr["id"]) != alt_id:
            kandidaten.append((t + a, tr))
    if not kandidaten:
        return 200, {"status": "nicht_gefunden", "meldung": "Keine andere Version gefunden."}
    best = max(kandidaten, key=lambda x: x[0])[1]
    profil = user.get("soulsync_profile")
    if alt_id:
        S.ss("DELETE", f"/wishlist/{alt_id}", profile=profil)
    track_data = {"id": str(best["id"]), "name": best["name"], "artists": [{"name": n} for n in best.get("artists", [])],
                  "album": {"name": best.get("album") or best["name"], "album_type": "album",
                            "images": [{"url": best["image_url"], "height": 1000, "width": 1000}] if best.get("image_url") else [],
                            "artists": [{"name": n} for n in best.get("artists", [])[:1]]},
                  "duration_ms": best.get("duration_ms") or 0, "popularity": best.get("popularity") or 0}
    code, _ = S.ss("POST", "/wishlist", profile=profil, json={"track_data": track_data, "source_type": "api",
                   "failure_reason": f"Andere Version, App-Wunsch von {user['name']}"})
    if code not in (200, 201, 409):
        return 502, {"status": "fehler", "meldung": f"SoulSync-Wunschliste: HTTP {code}"}
    S.ss("POST", "/wishlist/process")
    with S.db() as c:
        c.execute("UPDATE wunsch SET soulsync_id=?, alt_titel=?, alt_kuenstler=?, erstellt=? WHERE id=?",
                  (str(best["id"]), best["name"], ", ".join(best.get("artists", [])), time.time(), r["id"]))
    log.info("Entdecken %s: andere Version für %s – %s: %s (%s)", user["name"], kuenstler, titel, best["name"],
             best.get("album"))
    return 200, {"status": "angefragt", "meldung": f"Neu angefordert: {best['name']} ({best.get('album') or 'Single'})."}


def aehnlich(user, p):
    nid = p.get("navidrome") or ""
    if not re.fullmatch(r"[\w-]{1,64}", nid):
        return 400, {"meldung": "navidrome fehlt."}
    try:
        seed = S.nd(user, "getSong", id=nid).get("song")
    except RuntimeError:
        seed = None
    if not seed:
        return 404, {"meldung": "Song nicht in der Bibliothek."}
    ids = [i for i in audiomuse_aehnlich(nid, 60) if i != nid]
    songs = _filtern(user, _nd_songs(user, ids, 40))
    return 200, {"seed": song_nd(seed), "songs": songs[:30]}


_vek = {"zeit": 0.0, "id": {}, "pfad": {}}
_vek_lock = threading.Lock()
GEWICHT = {"gehoert": 0.3, "stark": 0.8, "skip": -0.4, "weg": -0.9}


def _norm_v(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def vektoren():
    with _vek_lock:
        if time.time() - _vek["zeit"] > 3600:
            import psycopg
            roh_liste = []
            with psycopg.connect(S.CONFIG["audiomuse_dsn"], connect_timeout=10) as c:
                for tid, pfad, roh in c.execute("""SELECT m.provider_track_id, m.file_path, e.embedding FROM embedding e
                                                   JOIN track_server_map m ON m.item_id = e.item_id"""):
                    if roh and not len(roh) % 4:
                        roh_liste.append((tid, pfad, struct.unpack(f"<{len(roh) // 4}f", roh)))
            mitte = [sum(x) / len(roh_liste) for x in zip(*(r[2] for r in roh_liste))] if roh_liste else []
            nach_id, nach_pfad = {}, {}
            for tid, pfad, roh in roh_liste:
                v = _norm_v([a - m for a, m in zip(roh, mitte)])
                if tid:
                    nach_id[tid] = v
                if pfad:
                    nach_pfad[pfad] = v
            _vek.update(zeit=time.time(), id=nach_id, pfad=nach_pfad)
            log.info("Entdecken: %d Klangvektoren geladen", len(nach_id))
        return _vek


def vektor_von(song):
    v = vektoren()
    return v["id"].get(song.get("id")) or W.merkmal_von(v["pfad"], song)


def _kuenstler_vektor(name):
    vs = [vektor_von(s) for _, s in _index["kuenstler"].get(kk(name), ())]
    vs = [v for v in vs if v]
    if not vs:
        return None
    return _norm_v([sum(x) for x in zip(*vs)])


def _signal_vektor(sg):
    song = _index["songs"].get(sg.get("navidrome_id") or "")
    return (song and vektor_von(song)) or (sg.get("kuenstler") and _kuenstler_vektor(sg["kuenstler"]))


def _gewichtet_ziehen(kandidaten, n, pro_kuenstler=2):
    gemischt = sorted(kandidaten, key=lambda k: -(random.random() ** (1.0 / max(k[0], 1e-6))))
    out, pro = [], defaultdict(int)
    for _, k, e in gemischt:
        if pro[k] >= pro_kuenstler:
            continue
        out.append(e)
        pro[k] += 1
        if len(out) >= n:
            break
    return out


def mix(user, body):
    neu_anteil = max(0.0, min(float(body.get("neu", 0.25)), 0.7))
    anzahl = max(5, min(int(body.get("anzahl", 15)), 40))
    seed = body.get("seed") or {}
    art, sid = seed.get("art"), str(seed.get("id") or "")
    gespielt = {str(x) for x in body.get("gespielt") or []}
    signale = body.get("signale") or []
    idx, offen = bibliothek(user), angefragt(user)
    sperre = ablehnungen(user["name"])

    seed_song, seed_kuenstler, ziel = None, None, None
    if art == "navidrome" and sid in _index["songs"]:
        s0 = _index["songs"][sid]
        seed_song, seed_kuenstler = song_nd(s0), hauptname(s0.get("albumArtist") or s0.get("artist"))
        ziel = vektor_von(s0) or _kuenstler_vektor(seed_kuenstler)
    elif art == "song" and sid.isdigit():
        t = dz(f"/track/{sid}")
        if t:
            seed_song, seed_kuenstler = song_dz(t, idx, offen), t["artist"]["name"]
            nd_s = seed_song["navidrome_id"] and _index["songs"].get(seed_song["navidrome_id"])
            ziel = (nd_s and vektor_von(nd_s)) or _kuenstler_vektor(seed_kuenstler)
    elif art == "kuenstler" and sid.isdigit():
        a = dz(f"/artist/{sid}")
        seed_kuenstler = a.get("name") if a else None
        ziel = seed_kuenstler and _kuenstler_vektor(seed_kuenstler)
    if not seed_kuenstler:
        return 400, {"meldung": "Startsong oder Künstler fehlt."}

    kuenstler_punkte = defaultdict(float)
    for sg in signale:
        w = GEWICHT.get(sg.get("art"), 0)
        if sg.get("kuenstler"):
            kuenstler_punkte[kk(sg["kuenstler"])] += w
        v = _signal_vektor(sg)
        if v and ziel:
            ziel = [a + w * b for a, b in zip(ziel, v)]
    if ziel:
        ziel = _norm_v(ziel)
    gemieden = {k for k, p in kuenstler_punkte.items() if p <= -0.6}

    def erlaubt(titel, kuenstler, schluessel):
        return schluessel not in gespielt and kk(kuenstler) not in gemieden and \
            not ist_abgelehnt(sperre, titel, kuenstler)

    n_neu = round(anzahl * neu_anteil)
    eigene_kand, server_neu, quell_kuenstler = [], [], defaultdict(float)
    kennt = kenntnis(user)
    if ziel:
        bewertet = []
        for nid in _index["musik"]:
            s = _index["songs"][nid]
            v = vektor_von(s)
            if not v:
                continue
            a = hauptname(s.get("albumArtist") or s.get("artist"))
            if not erlaubt(s.get("title"), a, nid) or (seed_song and nid == seed_song.get("navidrome_id")):
                continue
            sim = _dot(ziel, v) + 0.03 * max(-1.0, min(kuenstler_punkte.get(kk(a), 0), 1.0))
            bewertet.append((sim, kk(a), a, s))
        bewertet.sort(key=lambda x: -x[0])
        kv = {}
        for sim, k, a, s in bewertet[:160]:
            if kennt and not kennt.kennt(s):
                if len(server_neu) < 80:
                    if k not in kv:
                        av = _kuenstler_vektor(a)
                        kv[k] = _dot(ziel, av) if av else 0.0
                    p = max(sim, kv[k]) * (1 + max(-0.9, min(kuenstler_punkte.get(k, 0), 1.0)))
                    server_neu.append((max(p, 0.05) ** 2 + 1e-4, k, song_nd(s)))
            elif len(eigene_kand) < 80:
                eigene_kand.append(((max(sim, 0) ** 2) + 1e-4, k, song_nd(s)))
        for sim, k, a, s in bewertet[:40]:
            quell_kuenstler[a] = max(quell_kuenstler[a], sim)
    else:
        for _, s in random.sample(list(idx.get(kk(seed_kuenstler), ())), min(10, len(idx.get(kk(seed_kuenstler), ())))):
            if erlaubt(s.get("title"), s.get("artist"), s["id"]):
                eigene_kand.append((1.0, kk(s.get("artist")), song_nd(s)))
        quell_kuenstler[seed_kuenstler] = 1.0
    eigene = _gewichtet_ziehen(eigene_kand, anzahl - n_neu)

    neue, neu_kand = [], list(server_neu)
    if n_neu:
        quellen = sorted(quell_kuenstler.items(), key=lambda x: -x[1])[:3]
        for name, p in sorted(((n, p) for n, p in kuenstler_punkte.items() if p >= 0.6), key=lambda x: -x[1])[:2]:
            treffer_ = [s for _, s in idx.get(name, ())]
            if treffer_:
                quellen.append((hauptname(treffer_[0].get("artist")), 1.0))
        if seed_kuenstler not in dict(quellen):
            quellen.append((seed_kuenstler, 0.9))
        gesehen = set()
        for name, punkte in quellen:
            a = W.dz_kuenstler(name)
            if not a:
                continue
            kreis = [(a, punkte)] + [(r, punkte * 0.8) for r in W.dz_verwandte(a["id"], 5, holen=dz)]
            for art_, p in kreis:
                av = _kuenstler_vektor(art_["name"])
                if av and ziel:
                    p = max(0.05, _dot(ziel, av))
                p *= 1 + max(-0.9, min(kuenstler_punkte.get(kk(art_["name"]), 0), 1.0))
                for t in W.dz_top(art_["id"], art_.get("name"), 4, holen=dz):
                    x = song_dz(t, idx, offen)
                    key = str(x["deezer_id"])
                    if key in gesehen or x["status"] == "bibliothek" or not x["vorschau"] or \
                            not erlaubt(x["titel"], x["kuenstler"], key):
                        continue
                    gesehen.add(key)
                    neu_kand.append((p ** 2 + 1e-4, kk(x["kuenstler"]), x))
        neue = _gewichtet_ziehen(neu_kand, n_neu)
    fehlt = anzahl - len(eigene) - len(neue)
    if fehlt > 0:
        schon = {id(e) for e in eigene + neue}
        rest = [k for k in eigene_kand + server_neu if id(k[2]) not in schon]
        eigene += _gewichtet_ziehen(rest, fehlt)

    random.shuffle(eigene)
    n_neu_ist, n_server = len(neue), sum(x["typ"] == "bibliothek" for x in neue)
    liste = []
    while neue or eigene:
        if neue and (not eigene or len(neue) / (len(neue) + len(eigene)) >= neu_anteil):
            liste.append(neue.pop(0))
        else:
            liste.append(eigene.pop(0))
    log.info("Entdecken %s: Mix ab %s – %d Songs (%d neu, davon %d vom Server), %d Signale, %d gemiedene Künstler, "
             "Klang %s", user["name"], seed_kuenstler, len(liste), n_neu_ist, n_server, len(signale),
             len(gemieden), "ja" if ziel else "nein")
    return 200, {"name": f"Mix ab {seed_song['titel'] if seed_song else seed_kuenstler}",
                 "start": seed_song, "songs": liste, "klang": bool(ziel)}


def anfrage(methode, pfad, params, body, user):
    teile = pfad.strip("/").split("/")
    was = teile[1] if len(teile) > 1 else ""
    ident = teile[2] if len(teile) > 2 else ""
    if methode == "GET":
        if was == "jetzt":
            return jetzt(user)
        if was == "reihen":
            return reihen(user)
        if was == "erkennen":
            return erkennen(user, params)
        if was == "aehnlich":
            return aehnlich(user, params)
        if was == "abgelehnt":
            return abgelehnt_liste(user)
        if was == "wuensche":
            return wuensche(user)
        if was == "mediathek":
            return mediathek_offen(user)
        if was == "suche":
            return suche(user, params.get("q"), kinder=params.get("kinder") == "1")
        if was == "vorschlaege":
            return vorschlaege(user, params.get("q"))
        if was == "kuenstler" and ident.isdigit():
            return kuenstler(user, ident)
        if was == "album" and ident.isdigit():
            return album(user, ident)
        if was == "mitwirkende":
            return mitwirkende(params.get("kuenstler"), params.get("ids"))
        if was == "playlist" and ident.isdigit():
            return playlist(user, ident)
        if was == "album_abgleich":
            return album_abgleich(user, params.get("navidrome") or "")
        if was == "stimmung_mix":
            return stimmung_mix(user, params.get("stimmung") or "")
        if was == "charts":
            return charts(user)
        if was == "kategorie":
            return kategorie(user, params.get("q"), params.get("playlists"))
        if was == "sender":
            return sender(user, params)
    if methode == "POST" and was == "wunsch" and ident == "andere":
        return andere_version(user, body)
    if methode == "POST" and was == "wunsch":
        return wunsch(user, body)
    if methode == "POST" and was == "mediathek" and ident == "quittieren":
        return mediathek_quittieren(user, body)
    if methode == "POST" and was == "mediathek" and ident == "pflegen":
        import mediathek
        nur = body.get("nur") if user["name"] == "admin" else user["name"]
        return 200, {"status": "ok", "ergebnis": mediathek.lauf(nur=nur, warten=True)}
    if methode == "POST" and was == "verschieben":
        import mediathek
        return mediathek.verschieben(user, body)
    if methode == "POST" and was == "ablehnen":
        return ablehnen(user, body)
    if methode == "POST" and was == "abgelehnt":
        return abgelehnt_aufheben(user, body)
    if methode == "POST" and was == "folgen":
        return folgen(user, body)
    if methode == "POST" and was == "mix":
        return mix(user, body)
    return 404, {"meldung": "Unbekannter Pfad."}
