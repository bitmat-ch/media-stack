"""Medienwunsch: Wünsche und Entdecken für Musik, Filme, Serien und Bücher. Konfiguration: config.example.json."""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import sqlite3
import threading
import time
import unicodedata
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import httpx

CONFIG_PATH = os.environ.get("MEDIENWUNSCH_CONFIG", "/config/config.json")
DB_PATH = os.environ.get("MEDIENWUNSCH_DB", "/data/medienwunsch.db")
PORT = int(os.environ.get("PORT", "8000"))
POLL_SECONDS = 120
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
PENDING_MAX_HOURS = 48

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("medienwunsch")
logging.getLogger("httpx").setLevel(logging.WARNING)

with open(CONFIG_PATH, encoding="utf-8") as f:
    CONFIG = json.load(f)
USERS = {tok: u for tok, u in CONFIG["users"].items() if u.get("navidrome_password")}
ND_URL = CONFIG["navidrome_url"].rstrip("/")
EINRICHTUNG_URL = CONFIG.get("einrichtung_url", "http://einrichtung:8000").rstrip("/")
SS_URL = CONFIG["soulsync_url"].rstrip("/")
SS_KEY = CONFIG["soulsync_api_key"]
http = httpx.Client(timeout=20)
db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS wunsch (
        id INTEGER PRIMARY KEY, benutzer TEXT, titel TEXT, kuenstler TEXT, schluessel TEXT,
        status TEXT, song_id TEXT, soulsync_id TEXT, erstellt REAL, erledigt REAL)""")
    cols = {r[1] for r in c.execute("PRAGMA table_info(wunsch)")}
    for col in ("alt_titel", "alt_kuenstler"):
        if col not in cols:
            c.execute(f"ALTER TABLE wunsch ADD COLUMN {col} TEXT")
    if "ziel" not in cols:
        c.execute("ALTER TABLE wunsch ADD COLUMN ziel TEXT")
    if "in_mediathek" not in cols:
        c.execute("ALTER TABLE wunsch ADD COLUMN in_mediathek REAL")


_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(feat\.?|ft\.?|featuring|with|remaster(ed)?|radio edit|single version|"
    r"album version|explicit|clean|mono|stereo|bonus track)\b[^\)\]]*[\)\]]", re.I)
_DASH_NOISE = re.compile(r"\s+-\s+.*\b(remaster(ed)?|radio edit|single version|album version|edit)\b.*$", re.I)


def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _NOISE.sub("", text)
    text = _DASH_NOISE.sub("", text)
    text = re.sub(r"\b(feat\.?|ft\.?|featuring)\b.*$", "", text, flags=re.I)
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def artists(text):
    parts = re.split(r",|&|;| x | and | und | feat\.? | ft\.? | featuring | with ", (text or "").lower())
    return {norm(p) for p in parts if norm(p)}


def ratio(a, b):
    return SequenceMatcher(None, a, b).ratio()


def score(song, titel, kuenstler):
    t = ratio(norm(song.get("title")), norm(titel))
    wanted, have = artists(kuenstler), artists(song.get("artist")) | artists(song.get("displayArtist"))
    a = max((ratio(w, h) for w in wanted for h in have), default=0.0)
    return t, a


def nd(user, endpoint, **params):
    salt = secrets.token_hex(8)
    token = hashlib.md5((user["navidrome_password"] + salt).encode()).hexdigest()
    params.update(u=user["navidrome_user"], t=token, s=salt, v="1.16.1", c="medienwunsch", f="json")
    r = http.get(f"{ND_URL}/rest/{endpoint}", params=params)
    r.raise_for_status()
    body = r.json()["subsonic-response"]
    if body.get("status") != "ok":
        raise RuntimeError(f"Navidrome {endpoint}: {body.get('error')}")
    return body


def find_song(user, titel, kuenstler):
    candidates = {}
    for query in (f"{kuenstler} {titel}", titel, norm(titel)):
        res = nd(user, "search3", query=query, songCount=25, artistCount=0, albumCount=0)
        for s in res.get("searchResult3", {}).get("song", []):
            candidates[s["id"]] = s
    best, best_score = None, 0.0
    for s in candidates.values():
        t, a = score(s, titel, kuenstler)
        if t >= 0.85 and a >= 0.8 and t + a > best_score:
            best, best_score = s, t + a
    return best


def ss(method, path, profile=None, **kwargs):
    headers = {"Authorization": f"Bearer {SS_KEY}"}
    if profile:
        headers["X-Profile-Id"] = str(profile)
    r = http.request(method, f"{SS_URL}/api/v1{path}", headers=headers, **kwargs)
    return r.status_code, (r.json().get("data") if r.content else None)


def soulsync_wish(user, titel, kuenstler, grund=None):
    code, data = ss("POST", "/search/tracks", json={"query": f"{kuenstler} {titel}", "limit": 15})
    if code != 200 or not data:
        raise RuntimeError(f"SoulSync-Suche: HTTP {code}")
    best, best_score = None, 0.0
    for tr in data.get("tracks", []):
        t = ratio(norm(tr.get("name")), norm(titel))
        a = max((ratio(w, h) for w in artists(kuenstler) for h in artists(", ".join(tr.get("artists", [])))), default=0.0)
        if t >= 0.85 and t + a / 2 > best_score:
            best, best_score = tr, t + a / 2
    if not best:
        return None
    track_data = {
        "id": str(best["id"]),
        "name": best["name"],
        "artists": [{"name": n} for n in best.get("artists", [])],
        "album": {"name": best.get("album") or best["name"], "album_type": "album",
                  "images": [{"url": best["image_url"], "height": 1000, "width": 1000}] if best.get("image_url") else [],
                  "artists": [{"name": n} for n in best.get("artists", [])[:1]]},
        "duration_ms": best.get("duration_ms") or 0,
        "popularity": best.get("popularity") or 0,
    }
    code, _ = ss("POST", "/wishlist", profile=user.get("soulsync_profile"),
                 json={"track_data": track_data, "source_type": "api",
                       "failure_reason": grund or f"Shazam-Wunsch von {user['name']} (medienwunsch)"})
    if code not in (200, 201, 409):
        raise RuntimeError(f"SoulSync-Wunschliste: HTTP {code}")
    ss("POST", "/wishlist/process")
    return best


def handle_wish(user, titel, kuenstler, grund=None, ziel=None):
    name = user["name"]
    key = f"{norm(kuenstler)}|{norm(titel)}"
    song = find_song(user, titel, kuenstler)
    if song:
        with db_lock, db() as c:
            c.execute("INSERT INTO wunsch (benutzer,titel,kuenstler,schluessel,status,song_id,erstellt,erledigt,ziel) "
                      "VALUES (?,?,?,?,?,?,?,?,?)",
                      (name, titel, kuenstler, key, "gefunden", song["id"], time.time(), time.time(), ziel))
        log.info("%s: gefunden %s - %s", name, song.get("artist"), song.get("title"))
        return {"status": "gefunden", "titel": song.get("title"), "kuenstler": song.get("artist"),
                "album": song.get("album"), "song_id": song.get("id"), "meldung": "Ist in der Bibliothek."}

    with db_lock, db() as c:
        dup = c.execute("SELECT 1 FROM wunsch WHERE benutzer=? AND schluessel=? AND status='angefragt' "
                        "AND erstellt > ?", (name, key, time.time() - PENDING_MAX_HOURS * 3600)).fetchone()
    if dup:
        return {"status": "angefragt", "titel": titel, "kuenstler": kuenstler,
                "meldung": "Ist bereits zum Download übergeben und kommt bald in die Bibliothek."}

    match = soulsync_wish(user, titel, kuenstler, grund)
    if not match:
        with db_lock, db() as c:
            c.execute("INSERT INTO wunsch (benutzer,titel,kuenstler,schluessel,status,erstellt,erledigt,ziel) "
                      "VALUES (?,?,?,?,?,?,?,?)",
                      (name, titel, kuenstler, key, "nicht_gefunden", time.time(), time.time(), ziel))
        log.info("%s: nicht im Katalog %s - %s", name, kuenstler, titel)
        return {"status": "nicht_gefunden", "titel": titel, "kuenstler": kuenstler,
                "meldung": "Nicht in der Bibliothek, und SoulSync kennt den Titel nicht. "
                           "Bitte in SoulSync von Hand suchen."}
    alt_kuenstler = ", ".join(match.get("artists", []))
    with db_lock, db() as c:
        c.execute("INSERT INTO wunsch (benutzer,titel,kuenstler,schluessel,status,soulsync_id,erstellt,alt_titel,"
                  "alt_kuenstler,ziel) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (name, titel, kuenstler, key, "angefragt", str(match["id"]), time.time(), match["name"], alt_kuenstler,
                   ziel))
    log.info("%s: auf Wunschliste %s - %s (Katalog: %s - %s)", name, kuenstler, titel, alt_kuenstler, match["name"])
    return {"status": "angefragt", "titel": titel, "kuenstler": kuenstler,
            "meldung": "Nicht in der Bibliothek. Zum Download an SoulSync übergeben, "
                       "in ein paar Minuten ist er da."}


WAECHTER_STUNDEN = 3
STAU_STUNDEN = 2
STAU_MINDESTENS = 3
NACHSTOSSEN_STUNDEN = 2
HC_TAKT = 600
HC_URL = CONFIG.get("soulsync_waechter_hc", "").rstrip("/")
takt = {"anzahl": None, "geaendert": 0.0, "gesunken": time.time(), "laeuft_seit": None, "hc": 0.0, "alarm": False, "haengt": False}


def wunschliste_anzahl():
    summe = 0
    for profil in {u.get("soulsync_profile") for u in CONFIG["users"].values() if u.get("soulsync_profile")}:
        r = http.get(f"{SS_URL}/api/v1/wishlist", params={"page": 1, "limit": 1},
                     headers={"Authorization": f"Bearer {SS_KEY}", "X-Profile-Id": str(profil)})
        if r.status_code != 200:
            return None
        summe += ((r.json().get("pagination") or {}).get("total") or 0)
    return summe


def wunsch_stau():
    jetzt = time.time()
    with db_lock, db() as c:
        wartend = c.execute("SELECT COUNT(*), MIN(erstellt) FROM wunsch WHERE status='angefragt' AND erstellt BETWEEN ? AND ?",
                            (jetzt - 24 * 3600, jetzt - STAU_STUNDEN * 3600)).fetchone()
        zuletzt = c.execute("SELECT MAX(erledigt) FROM wunsch WHERE status='geliefert'").fetchone()[0] or 0
    if wartend[0] < STAU_MINDESTENS or jetzt - zuletzt < STAU_STUNDEN * 3600:
        return None
    return wartend[0], (jetzt - max(zuletzt, wartend[1])) / 3600


def wunschliste_gruende():
    gruende = {}
    for profil in {u.get("soulsync_profile") for u in CONFIG["users"].values() if u.get("soulsync_profile")}:
        try:
            r = http.get(f"{SS_URL}/api/v1/wishlist", params={"page": 1, "limit": 100},
                         headers={"Authorization": f"Bearer {SS_KEY}", "X-Profile-Id": str(profil)})
            daten = r.json().get("data") if r.status_code == 200 else None
            if isinstance(daten, dict):
                daten = daten.get("tracks") or daten.get("items") or []
            for t in daten or []:
                g = (t.get("failure_reason") or "").strip()
                if g and not g.startswith(("Shazam-Wunsch", "App-Wunsch", "Wochenmix")):
                    gruende[g[:160]] = gruende.get(g[:160], 0) + 1
        except Exception:
            pass
    return sorted(gruende.items(), key=lambda x: -x[1])


def stau_text(anzahl, stunden, laeuft_h, wartend):
    gruende = wunschliste_gruende()
    zeilen = [f"Musikwünsche stocken: {wartend[0]} Wünsche warten seit über {STAU_STUNDEN} h, seit {wartend[1]:.1f} h "
              f"nichts geliefert, {anzahl} Songs auf der SoulSync-Wunschliste.", "", "Abhilfe, der Reihe nach:"]
    rechte = [g for g, _ in gruende if "Permission denied" in g]
    zeilen.append("1. slskd verbunden? Auf der Docker-VM: docker logs slskd --since 30m | grep -c 'must be connected'"
                  " – mehr als 0 heisst getrennt: docker restart slskd")
    zeilen.append("2. Ordnerrechte: find /srv/media/data/music -maxdepth 2 -type d ! -perm -g+w – gefundene "
                  "Ordner als Besitzer gruppenbeschreibbar machen (chmod g+w, Ablauf in docs/dienste/medien.md, "
                  "«Wunsch bleibt hängen»)" + (f"; SoulSync meldet {len(rechte)}× «Permission denied»" if rechte else ""))
    zeilen.append(f"3. SoulSync hängt{f' (Durchlauf seit {laeuft_h:.1f} h aktiv)' if laeuft_h else ''}: "
                  "docker restart soulsync")
    if gruende:
        zeilen += ["", "Fehlergründe auf der Wunschliste:"] + [f"- {n}× {g}" for g, n in gruende[:6]]
    return "\n".join(zeilen)


def soulsync_takt(offene_junge):
    jetzt = time.time()
    anzahl = wunschliste_anzahl()
    if anzahl is None:
        return
    if anzahl != takt["anzahl"]:
        if takt["anzahl"] is None or anzahl < takt["anzahl"]:
            takt["gesunken"] = jetzt
        takt["anzahl"], takt["geaendert"] = anzahl, jetzt
    if anzahl == 0:
        takt["gesunken"], takt["laeuft_seit"] = jetzt, None
    elif offene_junge or jetzt - takt["geaendert"] < NACHSTOSSEN_STUNDEN * 3600 or takt["laeuft_seit"]:
        code, _ = ss("POST", "/wishlist/process")
        if code == 409:
            takt["laeuft_seit"] = takt["laeuft_seit"] or jetzt
        elif code == 200:
            takt["laeuft_seit"] = None
    grenze = WAECHTER_STUNDEN * 3600
    haengt = bool(takt["laeuft_seit"]) and jetzt - takt["laeuft_seit"] > grenze and jetzt - takt["gesunken"] > grenze
    stau = wunsch_stau()
    steht = haengt or bool(stau)
    if haengt != takt["haengt"]:
        log.warning("SoulSync-Durchlauf %s", "hängt" if haengt else "hängt nicht mehr")
        takt["haengt"] = haengt
    if steht and not takt["alarm"]:
        log.warning("Musikwünsche stocken: %s, %d Songs auf der Wunschliste",
                    f"{stau[0]} warten, seit {stau[1]:.1f} h nichts geliefert" if stau else "Durchlauf hängt", anzahl)
    if not steht and takt["alarm"]:
        log.info("SoulSync-Wunschliste läuft wieder")
    if HC_URL and (steht != takt["alarm"] or jetzt - takt["hc"] > HC_TAKT):
        laeuft_h = (jetzt - takt["laeuft_seit"]) / 3600 if takt["laeuft_seit"] else 0
        text = (stau_text(anzahl, 0, laeuft_h, stau or (0, (jetzt - takt["gesunken"]) / 3600))
                if steht else f"ok: {anzahl} Songs auf der Wunschliste")
        try:
            http.post(HC_URL + ("/fail" if steht else ""), content=text.encode())
            takt["hc"] = jetzt
        except Exception:
            log.warning("Healthchecks nicht erreichbar")
    takt["alarm"] = steht


def poll_pending():
    by_name = {u["name"]: u for u in USERS.values()}
    while True:
        time.sleep(POLL_SECONDS)
        try:
            with db_lock, db() as c:
                junge = c.execute("SELECT COUNT(*) FROM wunsch WHERE status='angefragt' AND erstellt>?",
                                  (time.time() - 24 * 3600,)).fetchone()[0]
            soulsync_takt(junge > 0)
        except Exception:
            log.exception("Fehler beim Nachstossen von SoulSync")
        try:
            with db_lock, db() as c:
                rows = c.execute("SELECT * FROM wunsch WHERE status='angefragt'").fetchall()
            for row in rows:
                user = by_name.get(row["benutzer"])
                if not user:
                    continue
                if time.time() - row["erstellt"] > PENDING_MAX_HOURS * 3600:
                    new, song_id = "nicht_gefunden", None
                else:
                    song = find_song(user, row["titel"], row["kuenstler"])
                    if not song and row["alt_titel"]:
                        song = find_song(user, row["alt_titel"], row["alt_kuenstler"])
                    if song:
                        new, song_id = "geliefert", song["id"]
                        log.info("%s: geliefert %s - %s", row["benutzer"], row["kuenstler"], row["titel"])
                    else:
                        continue
                with db_lock, db() as c:
                    c.execute("UPDATE wunsch SET status=?, song_id=?, erledigt=? WHERE id=?",
                              (new, song_id, time.time(), row["id"]))
                if new == "geliefert" and row["ziel"] == "kinder" and sys.modules.get("wochenmix"):
                    try:
                        sys.modules["wochenmix"].wunsch_nach_kinder(song_id, row["benutzer"])
                    except Exception:
                        log.exception("Kinder-Wunsch %s: Verschieben fehlgeschlagen", row["id"])
        except Exception:
            log.exception("Fehler im Hintergrundlauf")


UEBERSCHRIFT = {
    "gefunden": "✅ In der Bibliothek",
    "angefragt": "📥 Zum Download übergeben",
    "nicht_gefunden": "🤷 Nicht gefunden",
    "fehler": "⚠️ Fehler",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "medienwunsch"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, payload):
        if "status" in payload and "ueberschrift" not in payload:
            song = " – ".join(x for x in (payload.get("titel"), payload.get("kuenstler")) if x)
            payload["ueberschrift"] = UEBERSCHRIFT.get(payload["status"], "Musikwunsch")
            album = f"Album: {payload['album']}" if payload.get("album") else None
            payload["text"] = "\n\n".join(x for x in (song, album, payload.get("meldung")) if x)
        user = getattr(self, "_who", None) or "unbekannt"
        if self.path != "/health":
            log.info("%s %s von %s (%s) -> %s %s", self.command, self.path.split("?")[0],
                     self.client_address[0], user, code, payload.get("status", ""))
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _user(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if not token:
            for teil in self.headers.get("Cookie", "").split(";"):
                k, _, v = teil.strip().partition("=")
                if k == "mw_token":
                    token = v.strip()
        for tok, user in USERS.items():
            if token and hmac.compare_digest(token, tok):
                self._who = user["name"]
                return user
        self._who = "Token ungültig" if token else "ohne Token"
        return None

    def _datei(self, pfad, typ):
        try:
            daten = open(pfad, "rb").read()
        except OSError:
            return self._send(404, {"meldung": "Nicht gefunden."})
        self.send_response(200)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(daten)
        return None

    def _durchreichen(self, user, endpoint, params):
        salt = secrets.token_hex(8)
        token = hashlib.md5((user["navidrome_password"] + salt).encode()).hexdigest()
        params.update(u=user["navidrome_user"], t=token, s=salt, v="1.16.1", c="medienwunsch")
        kopf = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
        try:
            with http.stream("GET", f"{ND_URL}/rest/{endpoint}", params=params, headers=kopf,
                             timeout=httpx.Timeout(20, read=120)) as r:
                if r.status_code not in (200, 206) or r.headers.get("content-type", "").startswith(("application/json", "text/xml")):
                    return self._send(404, {"meldung": "Nicht gefunden."})
                self.send_response(r.status_code)
                for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control", "ETag"):
                    if r.headers.get(h):
                        self.send_header(h, r.headers[h])
                self.end_headers()
                for teil in r.iter_bytes(65536):
                    self.wfile.write(teil)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return None

    def _anmelden(self):
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            geraet = str(d.get("geraet") or "")
            if not geraet:
                u, t, salz = str(d["u"]), str(d["t"]), str(d["s"])
        except (ValueError, KeyError, AttributeError):
            return self._send(400, {"status": "fehler", "meldung": "u, t und s fehlen."})
        if geraet:
            try:
                r = http.get(f"{EINRICHTUNG_URL}/intern/navidrome", headers={"x-homelab-geraet": geraet[:200]}, timeout=5)
                u = r.headers.get("remote-user", "") if r.status_code == 200 else ""
            except Exception:
                u = ""
            ok = bool(u)
            if not ok:
                self._who = "Anmeldung mit Gerätetoken abgelehnt"
                return self._send(401, {"status": "fehler", "meldung": "Gerät unbekannt oder abgemeldet."})
        else:
            try:
                r = http.get(f"{ND_URL}/rest/ping", params={"u": u, "t": t, "s": salz, "v": "1.16.1",
                                                              "c": "homelabmusic", "f": "json"})
                ok = r.json()["subsonic-response"]["status"] == "ok"
            except Exception:
                ok = False
        if not ok:
            self._who = f"Anmeldung {u[:30]} abgelehnt"
            return self._send(401, {"status": "fehler", "meldung": "Navidrome-Anmeldung ungültig."})
        for tok, user in USERS.items():
            if user["navidrome_user"].lower() == u.lower():
                self._who = user["name"]
                return self._send(200, {"token": tok, "name": user["name"]})
        return self._send(403, {"status": "fehler", "meldung": "Für dieses Konto ist der Medienwunsch-Dienst nicht eingerichtet."})

    def _entdecken(self, methode):
        pfad, _, q = self.path.partition("?")
        params = {k: v[0] for k, v in parse_qs(q).items()}
        if methode == "GET" and pfad.startswith("/entdecken/vorschau/"):
            url = entdecken.vorschau(pfad.rsplit("/", 1)[1])
            if not url:
                return self._send(404, {"meldung": "Keine Vorschau."})
            kopf = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
            try:
                with http.stream("GET", url, headers=kopf, timeout=httpx.Timeout(20, read=60)) as r:
                    self.send_response(r.status_code)
                    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                        if r.headers.get(h):
                            self.send_header(h, r.headers[h])
                    self.send_header("Cache-Control", "private, max-age=600")
                    self.end_headers()
                    for teil in r.iter_bytes(65536):
                        self.wfile.write(teil)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return None
        if methode == "POST" and pfad == "/entdecken/anmelden":
            return self._anmelden()
        user = self._user()
        if not user:
            return self._send(401, {"status": "fehler", "meldung": "Unbekanntes Token."})
        ident = pfad.rsplit("/", 1)[1]
        if methode == "GET" and pfad.startswith("/entdecken/stream/") and re.fullmatch(r"[\w-]{1,64}", ident):
            return self._durchreichen(user, "stream", {"id": ident, "format": "mp3", "maxBitRate": "192"})
        if methode == "GET" and pfad.startswith("/entdecken/cover/") and re.fullmatch(r"[\w-]{1,96}", ident):
            return self._durchreichen(user, "getCoverArt", {"id": ident, "size": params.get("size", "300")})
        body = {}
        if methode == "POST":
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except ValueError:
                return self._send(400, {"status": "fehler", "meldung": "Ungültige Anfrage."})
        try:
            code, payload = entdecken.anfrage(methode, pfad, params, body, user)
        except Exception as exc:
            log.exception("Entdecken %s %s von %s fehlgeschlagen", methode, pfad, user["name"])
            code, payload = 502, {"status": "fehler", "meldung": f"Server-Fehler: {exc}"}
        return self._send(code, payload)

    def _cors(self):
        herkunft = self.headers.get("Origin", "")
        if self.path.startswith("/filme/") and herkunft.endswith(":30013"):
            self.send_header("Access-Control-Allow-Origin", herkunft)
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "X-Jellyfin-Token, Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def _filme(self, methode):
        pfad, _, q = self.path.partition("?")
        if methode == "GET" and pfad == "/filme/tab.js":
            log.info("GET /filme/tab.js von %s (%s)", self.client_address[0], self.headers.get("User-Agent", "")[:80])
            return self._datei(os.path.join(WEB, "filme-tab.js"), "text/javascript; charset=utf-8")
        if not filmwunsch.bereit():
            return self._send(503, {"status": "fehler", "meldung": "Jellyfin oder Seerr nicht konfiguriert."})
        token = self.headers.get("X-Jellyfin-Token", "").strip()
        user = filmwunsch.jellyfin_person(token) if token else self._user()
        if not user:
            self._who = getattr(self, "_who", None) or "Jellyfin-Token ungültig"
            return self._send(401, {"status": "fehler", "meldung": "Nicht angemeldet."})
        self._who = user["name"]
        body = {}
        if methode == "POST":
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except ValueError:
                return self._send(400, {"status": "fehler", "meldung": "Ungültige Anfrage."})
        params = {k: v[0] for k, v in parse_qs(q).items()}
        try:
            code, payload = filmwunsch.anfrage(methode, pfad, params, body, user)
        except Exception as exc:
            log.exception("Filmwunsch %s %s von %s fehlgeschlagen", methode, pfad, user["name"])
            code, payload = 502, {"status": "fehler", "meldung": f"Server-Fehler: {exc}"}
        return self._send(code, payload)

    def _lesen(self, methode):
        if not lesen.bereit():
            return self._send(503, {"status": "fehler", "meldung": "Audiobookshelf nicht konfiguriert."})
        token = self.headers.get("X-ABS-Token", "").strip()
        p = lesen.person(token) if token else None
        if not p:
            self._who = "ABS-Token ungültig" if token else "ohne Token"
            return self._send(401, {"status": "fehler", "meldung": "Nicht angemeldet."})
        self._who = p["name"]
        pfad, _, q = self.path.partition("?")
        body = {}
        if methode == "POST":
            laenge = int(self.headers.get("Content-Length", 0))
            if laenge > 64 << 20:
                return self._send(413, {"status": "fehler", "meldung": "Zu gross."})
            try:
                body = json.loads(self.rfile.read(laenge) or b"{}")
            except ValueError:
                return self._send(400, {"status": "fehler", "meldung": "Ungültige Anfrage."})
        try:
            code, payload = lesen.anfrage(methode, pfad, {k: v[0] for k, v in parse_qs(q).items()}, body, p)
        except Exception as exc:
            log.exception("Lesen %s %s von %s fehlgeschlagen", methode, pfad, p["name"])
            code, payload = 502, {"status": "fehler", "meldung": f"Server-Fehler: {exc}"}
        if code == "datei":
            return self._pdf_senden(*payload)
        if code == 304:
            self.send_response(304)
            self.end_headers()
            return None
        return self._send(code, payload)

    def _pdf_senden(self, pfad, fassung):
        try:
            groesse = os.path.getsize(pfad)
            f = open(pfad, "rb")
        except OSError:
            return self._send(404, {"status": "fehler", "meldung": "PDF fehlt."})
        with f:
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(groesse))
            self.send_header("X-PDF-Fassung", fassung)
            self.end_headers()
            while True:
                stueck = f.read(1 << 20)
                if not stueck:
                    break
                self.wfile.write(stueck)
        return None

    def _hochladen(self, token):
        p = buchwunsch.person(token) if token else None
        if not p:
            self._who = "ABS-Token ungültig" if token else "ohne Token"
            return self._send(401, {"status": "fehler", "meldung": "Nicht angemeldet."})
        self._who = p["name"]
        import buchupload
        buchupload.B = buchwunsch
        try:
            code, payload = buchupload.hochladen(p, self.headers, self.rfile, int(self.headers.get("Content-Length", 0)))
        except Exception as exc:
            log.exception("Hochladen von %s fehlgeschlagen", p["name"])
            code, payload = 502, {"status": "fehler", "meldung": f"Server-Fehler: {exc}"}
        return self._send(code, payload)

    def _buecher(self, methode):
        if methode == "POST" and self.path.split("?")[0] == "/buecher/hochladen":
            return self._hochladen(self.headers.get("X-ABS-Token", "").strip())
        if lesen.zustaendig(self.path.partition("?")[0]):
            return self._lesen(methode)
        if not buchwunsch.bereit():
            return self._send(503, {"status": "fehler", "meldung": "Audiobookshelf oder Shelfmark nicht konfiguriert."})
        if methode == "GET" and self.path.startswith("/buecher/cover/"):
            daten = buchwunsch.cover_datei(self.path.split("?")[0].rsplit("/", 1)[1])
            if not daten:
                return self._send(404, {"meldung": "Kein Cover."})
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(daten)))
            self.send_header("Cache-Control", "public, max-age=2592000")
            self.end_headers()
            self.wfile.write(daten)
            return None
        token = self.headers.get("X-ABS-Token", "").strip()
        p = buchwunsch.person(token) if token else None
        if not p:
            self._who = "ABS-Token ungültig" if token else "ohne Token"
            return self._send(401, {"status": "fehler", "meldung": "Nicht angemeldet."})
        self._who = p["name"]
        pfad, _, q = self.path.partition("?")
        body = {}
        if methode == "POST":
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except ValueError:
                return self._send(400, {"status": "fehler", "meldung": "Ungültige Anfrage."})
        try:
            code, payload = buchwunsch.anfrage(methode, pfad, {k: v[0] for k, v in parse_qs(q).items()}, body, p)
        except Exception as exc:
            log.exception("Buchwunsch %s %s von %s fehlgeschlagen", methode, pfad, p["name"])
            code, payload = 502, {"status": "fehler", "meldung": f"Server-Fehler: {exc}"}
        return self._send(code, payload)

    def do_GET(self):
        if self.path.startswith("/buecher/"):
            return self._buecher("GET")
        if self.path.startswith("/entdecken/"):
            return self._entdecken("GET")
        if self.path.startswith("/filme/"):
            return self._filme("GET")
        if self.path.split("?")[0] in ("/app", "/app/"):
            return self._datei(os.path.join(WEB, "index.html"), "text/html; charset=utf-8")
        if self.path == "/app/manifest.json":
            return self._datei(os.path.join(WEB, "manifest.json"), "application/manifest+json")
        if self.path == "/app/icon.jpg":
            return self._datei(os.path.join(WEB, "icon.jpg"), "image/jpeg")
        if self.path == "/health":
            return self._send(200, {"status": "ok"})
        if self.path.startswith("/wuensche"):
            user = self._user()
            if not user:
                return self._send(401, {"status": "fehler", "meldung": "Unbekanntes Token."})
            with db() as c:
                rows = c.execute("SELECT titel,kuenstler,status,erstellt,song_id FROM wunsch WHERE benutzer=? "
                                 "ORDER BY erstellt DESC LIMIT 15", (user["name"],)).fetchall()
            return self._send(200, {"wuensche": [dict(r) for r in rows]})
        if self.path.startswith("/wochenmix"):
            user = self._user()
            if not user:
                return self._send(401, {"status": "fehler", "meldung": "Unbekanntes Token."})
            return self._send(200, {"status": "ok", **wochenmix.status(user["name"])})
        self._send(404, {"status": "fehler", "meldung": "Unbekannter Pfad."})

    def do_POST(self):
        if self.path.startswith("/buecher/"):
            return self._buecher("POST")
        if self.path.startswith("/entdecken/"):
            return self._entdecken("POST")
        if self.path.startswith("/filme/"):
            return self._filme("POST")
        if self.path.startswith("/wochenmix"):
            user = self._user()
            if not user:
                return self._send(401, {"status": "fehler", "meldung": "Unbekanntes Token."})
            q = self.path.partition("?")[2]
            alle = user["name"] == "admin" and "alle=1" in q
            threading.Thread(target=wochenmix.lauf, daemon=True,
                             kwargs={"nur": None if alle else user["name"], "sortieren": "sortieren=1" in q}).start()
            return self._send(202, {"status": "gestartet", "meldung": "Wochenmix wird berechnet, das dauert einige Minuten."})
        if self.path != "/wunsch":
            return self._send(404, {"status": "fehler", "meldung": "Unbekannter Pfad."})
        user = self._user()
        if not user:
            return self._send(401, {"status": "fehler", "meldung": "Unbekanntes Token."})
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self._send(400, {"status": "fehler", "meldung": "Ungültige Anfrage."})
        titel = (data.get("titel") or data.get("title") or "").strip()
        kuenstler = (data.get("kuenstler") or data.get("artist") or "").strip()
        if not titel or not kuenstler:
            log.info("Leerer Wunsch von %s, empfangen: %s", user["name"],
                     json.dumps(data, ensure_ascii=False)[:300])
            return self._send(400, {"status": "fehler", "meldung": "Titel und Künstler fehlen. Wurde ein Song erkannt?"})
        ziel = "kinder" if data.get("ziel") == "kinder" else None
        try:
            self._send(200, handle_wish(user, titel, kuenstler, ziel=ziel))
        except Exception as exc:
            log.exception("Wunsch von %s fehlgeschlagen", user["name"])
            self._send(502, {"status": "fehler", "meldung": f"Server-Fehler: {exc}"})


if __name__ == "__main__":
    log.info("Medienwunsch startet, %d Benutzer aktiv", len(USERS))
    threading.Thread(target=poll_pending, daemon=True).start()
    import wochenmix
    wochenmix.start(sys.modules[__name__])
    import inbox
    inbox.start(sys.modules[__name__])
    import entdecken
    entdecken.start(sys.modules[__name__])
    import mediathek
    mediathek.start(sys.modules[__name__])
    import filmwunsch
    filmwunsch.start(sys.modules[__name__])
    import buchwunsch
    buchwunsch.start(sys.modules[__name__])
    import lesen
    lesen.start(sys.modules[__name__])
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
