"""Bücher entdecken und wünschen."""

import base64
import json
import re
import sys
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from difflib import SequenceMatcher

import httpx

S = None
log = None
ABS_URL = SM_URL = None
CACHE_TTL = 7 * 86400
_token_cache = {}
_cache, _cache_lock = {}, threading.Lock()
_sm, _sm_lock = None, threading.Lock()


def start(server_modul):
    global S, log, ABS_URL, SM_URL
    S, log = server_modul, server_modul.log
    cfg = S.CONFIG
    if not cfg.get("abs_url") or not cfg.get("shelfmark_url"):
        log.info("Buchwunsch: Audiobookshelf oder Shelfmark nicht konfiguriert")
        return
    ABS_URL, SM_URL = cfg["abs_url"].rstrip("/"), cfg["shelfmark_url"].rstrip("/")
    with S.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS buch_cache (schluessel TEXT PRIMARY KEY, daten TEXT, zeit REAL)")
        c.execute("""CREATE TABLE IF NOT EXISTS buch_wunsch (id INTEGER PRIMARY KEY, benutzer TEXT, provider TEXT,
                     book_id TEXT, titel TEXT, autor TEXT, cover TEXT, art TEXT, status TEXT, ausgabe TEXT,
                     erstellt REAL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS buch_abgelehnt (benutzer TEXT, schluessel TEXT, titel TEXT,
                     erstellt REAL, PRIMARY KEY (benutzer, schluessel))""")
        if "sprache" not in {r[1] for r in c.execute("PRAGMA table_info(buch_wunsch)")}:
            c.execute("ALTER TABLE buch_wunsch ADD COLUMN sprache TEXT")
    log.info("Buchwunsch bereit%s", "" if cfg.get("shelfmark_password") else " (ohne Shelfmark-Dienstkonto: kein Wünschen)")
    import buchkategorien
    buchkategorien.B = sys.modules[__name__]
    buchkategorien.start()
    threading.Thread(target=_fortsetzen, daemon=True).start()


def bereit():
    return ABS_URL is not None


def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"\s*[\(\[].*?[\)\]]", "", text)
    text = re.split(r"[:\-–—]\s", text)[0]
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text)).strip()


def aehnlich(a, b):
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


def autor_passt(bib_autor, wunsch_autor):
    if not bib_autor or not wunsch_autor:
        return True
    if aehnlich(bib_autor.split(",")[0], wunsch_autor.split(",")[0]) >= 0.6:
        return True
    teile = lambda x: [w for w in norm(x.replace(",", " ")).split() if len(w) > 1]
    drin = lambda kleine, grosse: bool(kleine) and all(
        any(SequenceMatcher(None, k, g).ratio() >= 0.8 for g in grosse) for k in kleine)
    return drin(teile(wunsch_autor.split(",")[0]), teile(bib_autor)) or drin(teile(bib_autor), teile(wunsch_autor))


def _kurz(schluessel, ttl, fn):
    with _cache_lock:
        zeit, daten = _cache.get(schluessel, (0, None))
    if daten is not None and time.time() - zeit < ttl:
        return daten
    daten = fn()
    with _cache_lock:
        if len(_cache) > 300:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:150]:
                del _cache[k]
        _cache[schluessel] = (time.time(), daten)
    return daten


def _lang(schluessel, fn):
    with S.db() as c:
        row = c.execute("SELECT daten, zeit FROM buch_cache WHERE schluessel=?", (schluessel,)).fetchone()
    if row and time.time() - row[1] < CACHE_TTL:
        return json.loads(row[0])
    daten = fn()
    if daten is not None:
        with S.db() as c:
            c.execute("INSERT OR REPLACE INTO buch_cache VALUES (?,?,?)", (schluessel, json.dumps(daten), time.time()))
    return daten


def person(token):
    zeit, p = _token_cache.get(token, (0, None))
    if p and time.time() - zeit < 600:
        return p
    try:
        r = S.http.get(f"{ABS_URL}/api/me", headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return None
        me = r.json()
    except Exception:
        return None
    p = {"name": me["username"], "token": token, "me": me}
    if len(_token_cache) > 200:
        _token_cache.clear()
    _token_cache[token] = (time.time(), p)
    return p


def abs_get(p, pfad, **params):
    r = S.http.get(f"{ABS_URL}{pfad}", headers={"Authorization": f"Bearer {p['token']}"}, params=params)
    r.raise_for_status()
    return r.json()


def bibliothek(p):
    def laden():
        aus = []
        for lib in abs_get(p, "/api/libraries")["libraries"]:
            if lib.get("mediaType") != "book":
                continue
            art = "E-Book" if "book" in lib["name"].lower() and "hör" not in lib["name"].lower() else "Hörbuch"
            for it in abs_get(p, f"/api/libraries/{lib['id']}/items", limit=0, minified=1).get("results", []):
                m = it["media"]["metadata"]
                autor = m.get("authorName") or ""
                if autor and norm(autor) == norm(m.get("publisher") or ""):
                    autor = ""
                aus.append((m.get("title") or "", autor, it["id"], art))
        return aus
    return _kurz(("bib", p["name"]), 300, laden)


def im_bestand(bib, titel, autor):
    treffer = [(i, art) for t, a, i, art in bib
               if aehnlich(t, titel) >= 0.85 and autor_passt(a, autor)]
    if not treffer:
        return None, []
    formate = sorted({art for _, art in treffer}, reverse=True)
    abs_id = next((i for i, art in treffer if art == "Hörbuch"), treffer[0][0])
    return abs_id, formate


def signale(p):
    jetzt = time.time() * 1000
    aus = []
    for mp in (p["me"].get("mediaProgress") or [])[:40]:
        if mp.get("mediaItemType") not in (None, "book"):
            continue
        w = 1.0 if mp.get("isFinished") else 0.3 + 0.7 * float(mp.get("progress") or 0)
        alter = max(0.0, (jetzt - (mp.get("lastUpdate") or jetzt)) / 86400000)
        w *= 0.5 ** (alter / 90)
        try:
            it = _kurz(("item", mp["libraryItemId"]), 3600, lambda: abs_get(p, f"/api/items/{mp['libraryItemId']}"))
        except Exception:
            continue
        m = it["media"]["metadata"]
        reihe = (m.get("series") or [{}])[0] if isinstance(m.get("series"), list) else {}
        aus.append({"titel": m.get("title"), "autor": m.get("authorName") or ", ".join(a["name"] for a in m.get("authors", [])),
                    "reihe": reihe.get("name"), "band": reihe.get("sequence"), "gewicht": w,
                    "art": "gelesen" if it["media"].get("ebookFile") and not it["media"].get("audioFiles") else "gehört"})
    return sorted(aus, key=lambda x: -x["gewicht"])


def _sm_client():
    global _sm
    with _sm_lock:
        if _sm is not None:
            return _sm
        if not S.CONFIG.get("shelfmark_password"):
            return None
        c = httpx.Client(base_url=SM_URL, timeout=30)
        r = c.post("/api/auth/login", json={"username": S.CONFIG.get("shelfmark_user", "homelabbooks"),
                                            "password": S.CONFIG["shelfmark_password"], "remember_me": True})
        if r.status_code != 200:
            log.warning("Buchwunsch: Shelfmark-Anmeldung fehlgeschlagen (%s)", r.status_code)
            return None
        _sm = c
        return _sm


def sm(methode, pfad, **kwargs):
    global _sm
    for versuch in (1, 2):
        c = _sm_client()
        if c is None:
            raise RuntimeError("Shelfmark-Dienstkonto fehlt (shelfmark_user/shelfmark_password in config.json)")
        r = c.request(methode, pfad, **kwargs)
        if r.status_code == 401 and versuch == 1:
            with _sm_lock:
                _sm = None
            continue
        return r
    return r


def _cover(url):
    if url and url.startswith("/api/covers/") and "url=" in url:
        try:
            roh = url.split("url=", 1)[1].split("&")[0]
            return base64.urlsafe_b64decode(roh + "=" * (-len(roh) % 4)).decode()
        except Exception:
            return None
    return url


def _eintrag(b):
    autoren = b.get("authors") or []
    deutsch = (b.get("titles_by_language") or {}).get("de") if isinstance(b.get("titles_by_language"), dict) else None
    return {"provider": b.get("provider"), "book_id": str(b.get("provider_id")), "titel": deutsch or b.get("title"),
            "autor": ", ".join(autoren[:2]) if isinstance(autoren, list) else str(autoren),
            "jahr": b.get("publish_year"), "cover": _cover(b.get("cover_url")),
            "beschreibung": (b.get("description") or "")[:1200], "reihe": b.get("series_name"),
            "band": b.get("series_position")}


def suchen(query="", n=10, **felder):
    n = min(n, 15)
    params = {"query": query, "content_type": "ebook", "limit": n, **felder}
    def laden():
        r = sm("GET", "/api/metadata/search", params=params)
        r.raise_for_status()
        return [_eintrag(b) for b in r.json().get("books", [])]
    return _kurz(("suche", tuple(sorted(params.items()))), 3600, laden)


SCHROTT = re.compile(r"\b(summary|zusammenfassung|study guide|analysis of|workbook|lektürehilfe|interpretation|day workbook|"
                     r"erläuterungen|sparknotes|cliffsnotes|book summary)\b", re.I)


def _autor_passt(e, autor):
    if not autor:
        return 1.0
    wunsch = norm(autor.split(",")[0])
    return max((aehnlich(a, wunsch) for a in (e["autor"] or "").split(",")), default=0.0)


DNB_SRU = "https://services.dnb.de/sru/dnb"

DNB_KENNUNG = "Medienwunsch/1.0 (privater Familienserver, einzelne Katalogabfragen)"
DNB_ABSTAND = 0.3
DNB_PAUSE = 30 * 60
_dnb_lock = threading.Lock()
_dnb_stand = {"zuletzt": 0.0, "pause_bis": 0.0}


class DnbPause(Exception):
    pass


def dnb_pause():
    return max(0.0, _dnb_stand["pause_bis"] - time.time())


def dnb_abruf(url, params=None, timeout=20):
    with _dnb_lock:
        if dnb_pause():
            raise DnbPause(f"Pause nach Abweisung, noch {dnb_pause() / 60:.0f} min")
        warten = _dnb_stand["zuletzt"] + DNB_ABSTAND - time.time()
        if warten > 0:
            time.sleep(warten)
        try:
            r = S.http.get(url, params=params, timeout=timeout, follow_redirects=True, headers={"User-Agent": DNB_KENNUNG})
        finally:
            _dnb_stand["zuletzt"] = time.time()
        if r.status_code in (403, 429):
            _dnb_stand["pause_bis"] = time.time() + DNB_PAUSE
            log.warning("DNB weist ab (HTTP %s): %d min keine Abfragen an den Katalog. Buchsuche «Nur Deutsch» und neue "
                        "Stöbern-Listen fallen so lange aus, Gespeichertes wird weiter gezeigt. Abhilfe: abwarten; hält es "
                        "Tage an, bei der DNB nachfragen (metadatendienste@dnb.de).", r.status_code, DNB_PAUSE // 60)
            raise DnbPause(f"HTTP {r.status_code}")
        return r
_DC = "{http://purl.org/dc/elements/1.1/}"
_XSI = "{http://www.w3.org/2001/XMLSchema-instance}type"


def _dnb_cover(isbn):
    return f"https://portal.dnb.de/opac/mvb/cover?isbn={isbn}"


def _ol_cover(isbn):
    return f"https://covers.openlibrary.org/b/isbn/{isbn}-M.jpg?default=false"


def _isbn10(isbn13):
    if len(isbn13) != 13 or not isbn13.startswith("978"):
        return None
    s = isbn13[3:12]
    c = (11 - sum((10 - k) * int(d) for k, d in enumerate(s)) % 11) % 11
    return s + ("X" if c == 10 else str(c))


def _cover_merken(isbn, url, nur_wenn_leer=False):
    schluessel = f"cover:{isbn}"
    with S.db() as c:
        if nur_wenn_leer:
            row = c.execute("SELECT daten FROM buch_cache WHERE schluessel=?", (schluessel,)).fetchone()
            if row and json.loads(row[0]):
                return
        c.execute("INSERT OR REPLACE INTO buch_cache VALUES (?,?,?)", (schluessel, json.dumps(url), time.time()))


def _ol_cover_suche(titel, autor):
    try:
        r = S.http.get("https://openlibrary.org/search.json", timeout=8,
                       params={"title": _haupttitel(titel), "author": (autor or "").split(",")[0], "limit": 5,
                               "fields": "cover_i,title"})
        for d in r.json().get("docs", []) if r.status_code == 200 else []:
            if d.get("cover_i") and aehnlich(d.get("title") or "", _haupttitel(titel)) >= 0.7:
                return f"https://covers.openlibrary.org/b/id/{d['cover_i']}-M.jpg"
    except Exception:
        pass
    return None


def _cover_waehlen(isbn, titel="", autor=""):
    schluessel = f"cover:{isbn}"
    with S.db() as c:
        row = c.execute("SELECT daten, zeit FROM buch_cache WHERE schluessel=?", (schluessel,)).fetchone()
    if row and time.time() - row[1] < (30 if json.loads(row[0]) else 3) * 86400:
        return json.loads(row[0])
    kandidaten = [_dnb_cover(isbn), _ol_cover(isbn)]
    if _isbn10(isbn):
        kandidaten.append(f"https://images-na.ssl-images-amazon.com/images/P/{_isbn10(isbn)}.01.LZZZZZZZ.jpg")
    gefunden = None
    for url in kandidaten:
        try:
            r = S.http.get(url, timeout=8, follow_redirects=True)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image") and len(r.content) > 1500:
                gefunden = url
                break
        except Exception:
            continue
    if not gefunden and titel:
        gefunden = _ol_cover_suche(titel, autor)
    _cover_merken(isbn, gefunden)
    return gefunden


def _covers_pruefen(eintraege):
    dnb_e = [e for e in eintraege if e.get("provider") == "dnb" and e.get("book_id")]
    with ThreadPoolExecutor(3) as pool:
        for e, url in zip(dnb_e, pool.map(lambda e: _cover_waehlen(e["book_id"], e.get("titel"), e.get("autor")), dnb_e)):
            pfad = f"/buecher/cover/{e['book_id']}" if url else None
            e["cover"], e["covers"] = pfad, [pfad] if pfad else []
    return eintraege


COVER_ORDNER = "/data/buchcover"


def cover_datei(isbn):
    if not re.fullmatch(r"[0-9X]{10,13}", isbn or ""):
        return None
    import os
    pfad = f"{COVER_ORDNER}/{isbn}.jpg"
    if os.path.exists(pfad):
        return open(pfad, "rb").read()
    url = _cover_waehlen(isbn)
    if not url:
        return None
    try:
        r = S.http.get(url, timeout=10, follow_redirects=True)
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image"):
            return None
        os.makedirs(COVER_ORDNER, exist_ok=True)
        with open(pfad, "wb") as f:
            f.write(r.content)
        return r.content
    except Exception:
        return None


def _haupttitel(titel):
    return re.split(r"\s*[:–—!?]\s|\s-\s|!$", titel or "")[0].strip()


def _cql_woerter(text):
    return [w for w in re.findall(r"[0-9A-Za-zÄÖÜäöüßÀ-ÿ]+", text or "") if len(w) > 2][:6]


def _dnb_parsen(xml):
    aus = []
    for dc in ET.fromstring(xml).iter("{http://www.openarchives.org/OAI/2.0/oai_dc/}dc"):
        titel = (dc.findtext(f"{_DC}title") or "").strip()
        titel = re.sub(r"^\[[^\]]*\]\s*;\s*", "", titel)
        titel = titel.split(" / ")[0].replace(" : ", ": ").strip()
        isbn = next((re.sub(r"[^0-9X]", "", (i.text or "").split()[0]) for i in dc.findall(f"{_DC}identifier")
                     if (i.get(_XSI) or "").endswith("ISBN") and i.text), "")
        if not titel or not isbn or SCHROTT.search(titel):
            continue
        autoren = []
        for c in dc.findall(f"{_DC}creator"):
            roh = c.text or ""
            rolle = re.search(r"\[?\s*([A-Za-zÄÖÜäöü]+)\s*\]", roh)
            if rolle and rolle.group(1) not in ("Verfasser", "Autor", "Verfasserin", "Autorin"):
                continue
            name = re.sub(r"\s*\[?\s*[A-Za-zÄÖÜäöü]+\s*\]\s*", " ", roh).strip()
            if "," in name:
                nach, vor = [x.strip() for x in name.split(",", 1)]
                name = f"{vor} {nach}"
            if name:
                autoren.append(name)
        jahr = int(m.group()) if (m := re.search(r"\d{4}", dc.findtext(f"{_DC}date") or "")) else None
        verlag = (dc.findtext(f"{_DC}publisher") or "").split(":")[-1].strip()
        umfang = (dc.findtext(f"{_DC}format") or "").strip()
        idn = next((i.text for i in dc.findall(f"{_DC}identifier") if (i.get(_XSI) or "").endswith("IDN")), None)
        themen = [re.sub(r"^[\dB]+\s+", "", s.text or "").strip() for s in dc.findall(f"{_DC}subject")]
        aus.append({"provider": "dnb", "book_id": isbn, "idn": idn, "titel": titel, "autor": ", ".join(autoren[:2]),
                    "jahr": jahr, "cover": _dnb_cover(isbn), "covers": [_dnb_cover(isbn), _ol_cover(isbn)],
                    "beschreibung": "", "info": " · ".join(x for x in (verlag, str(jahr or ""), umfang) if x), "verlag": verlag,
                    "themen": [x for x in themen if x][:2], "reihe": None, "band": None,
                    "sprache": dc.findtext(f"{_DC}language")})
    return aus


def dnb(titel="", autor="", stichworte="", deutsch=True, n=40):
    teile = [f"tit={w}" for w in _cql_woerter(titel)] + _cql_woerter(stichworte)
    nachname = _cql_woerter((autor or "").split(",")[0])[-1:]
    teile += [f"per={w}" for w in nachname]
    if not teile:
        return []
    cql = " and ".join(teile + ["mat=books"] + (["spr=ger"] if deutsch else []))
    def laden():
        r = dnb_abruf(DNB_SRU, {"version": "1.1", "operation": "searchRetrieve", "query": cql,
                                "recordSchema": "oai_dc", "maximumRecords": n})
        r.raise_for_status()
        return _dnb_parsen(r.text)
    try:
        res = _kurz(("dnb", cql, n), 3600, laden)
    except DnbPause:
        return []
    except Exception as exc:
        log.warning("Buchwunsch: DNB «%s» fehlgeschlagen: %s", cql, exc)
        return []
    gesehen, aus = set(), []
    for e in sorted(res, key=lambda e: -(e["jahr"] or 0)):
        k = (_volltitel(e["titel"]), norm((e["autor"] or "").split(",")[0]))
        if k not in gesehen:
            gesehen.add(k)
            aus.append(e)
    return aus


NEBENWERK = re.compile(r"\b(journal|erfolgsjournal|arbeitsbuch|workbook|übungsbuch|notizbuch|kalender|schmuckausgabe|"
                       r"box|sammelband|leseprobe|großdruck|grossdruck|lernhilfe)\b", re.I)


def _volltitel(titel):
    return re.sub(r"\W+", " ", (titel or "").lower()).strip()


def _passt_titel(e, wunsch):
    p = SequenceMatcher(None, _volltitel(e["titel"]), _volltitel(wunsch)).ratio()
    p += 0.5 * aehnlich(_haupttitel(e["titel"]), _haupttitel(wunsch))
    if NEBENWERK.search(e["titel"] or "") and not NEBENWERK.search(wunsch or ""):
        p -= 0.6
    return p


def nachschlagen(v, deutsch=True):
    schluessel = f"nach3-{'de' if deutsch else 'alle'}:{norm(v['titel'])}:{norm(v.get('autor', ''))}"
    with S.db() as c:
        row = c.execute("SELECT daten, zeit FROM buch_cache WHERE schluessel=?", (schluessel,)).fetchone()
    if row and time.time() - row[1] < CACHE_TTL:
        return json.loads(row[0])
    e = None if deutsch else _nachschlagen(v)
    if not e:
        e = _in_dnb(v, deutsch)
    if not e and deutsch and dnb_pause():
        return _nachschlagen(v)
    if e:
        with S.db() as c:
            c.execute("INSERT OR REPLACE INTO buch_cache VALUES (?,?,?)", (schluessel, json.dumps(e), time.time()))
    return e


def _in_dnb(v, deutsch=True):
    haupt = _haupttitel(v["titel"])
    res = dnb(titel=haupt, autor=v.get("autor", ""), deutsch=deutsch)
    if not res and v.get("autor"):
        res = dnb(titel=" ".join(_cql_woerter(haupt)[:1]), autor=v["autor"], deutsch=deutsch)
    passend = [e for e in res if aehnlich(_haupttitel(e["titel"]), haupt) >= 0.7 and _autor_passt(e, v.get("autor")) >= 0.6]
    return max(passend, key=lambda e: _passt_titel(e, v["titel"])) if passend else None


def _nachschlagen(v):
    res = []
    for query in (f"{v['titel']} {v.get('autor', '')}".strip(), v["titel"]):
        try:
            res = suchen(query, n=10)
        except Exception:
            res = []
        if res:
            break
    gut = [e for e in res if not SCHROTT.search(e["titel"] or "") and _autor_passt(e, v.get("autor")) >= 0.6]
    passend = [e for e in gut if aehnlich(e["titel"], v["titel"]) >= 0.6]
    if passend:
        return max(passend, key=lambda e: aehnlich(e["titel"], v["titel"]) + 0.5 * _autor_passt(e, v.get("autor"))
                   + (0.2 if e.get("cover") else 0))
    sicher = [e for e in gut if _autor_passt(e, v.get("autor")) >= 0.85] if v.get("autor") else []
    return dict(sicher[0], titel=v["titel"]) if sicher else None


def angefragt_titel():
    def laden():
        try:
            r = sm("GET", "/api/admin/requests", params={"status": "pending", "limit": 200})
            rows = r.json() if r.status_code == 200 else []
        except Exception:
            rows = []
        if isinstance(rows, dict):
            rows = rows.get("requests") or rows.get("items") or []
        return [norm((row.get("book_data") or {}).get("title") or row.get("title") or "") for row in rows]
    return _kurz(("angefragt",), 60, laden)


AEHNLICH_BUCH = """Du empfiehlst Bücher für eine Familie in der Schweiz (privater Server mit Hörbüchern und E-Books).
Nenne 10 echte, bekannte Bücher, die Leserinnen und Leser des genannten Buches ebenfalls mögen (ähnliche Stimmung,
Genre, Erzählweise), nicht vom gleichen Autor und nicht aus derselben Reihe. Nur Bücher, die auf Deutsch erschienen sind
(deutschsprachige Originale oder deutsche Übersetzungen). "titel": der deutsche Titel; "autor": Hauptautor."""
BELIEBT_BUCH = """Du empfiehlst Bücher für eine Familie in der Schweiz (privater Server mit Hörbüchern und E-Books).
Nenne 12 aktuell beliebte, gut bewertete Bücher der letzten Jahre, gemischt: Romane, Krimis/Thriller, Sachbuch,
ein bis zwei Jugendbücher. Nur Bücher, die auf Deutsch erschienen sind (deutschsprachige Originale oder deutsche
Übersetzungen). "titel": der deutsche Titel; "autor": Hauptautor."""
DEUTEN_BUCH = """Du übersetzt einen Bücherwunsch einer Familie in der Schweiz in Abfragen für einen Bibliothekskatalog
(Deutsche Nationalbibliothek bzw. Hardcover). Angezeigt wird nur, was der Katalog findet; erfinde nichts.
Gib 6 bis 12 Abfragen in "vorschlaege", zwei Arten sind möglich:
- ein bestimmtes, real existierendes Buch: "titel" = Haupttitel ohne Untertitel, "autor" = Hauptautor. Für Wünsche nach
  Genre, Stimmung oder Vorbildern («spannender Krimi», «wie Der Schwarm»). Bei Vorbildern ähnliche Bücher, nicht die
  Vorbilder selbst. Ist nur ein Autor genannt: nur seine Bücher, keine Themenabfragen.
- ein Thema (Sach- und Fachbuch): "titel" = 1 bis 3 Wörter, wie sie in deutschen Buchtiteln vorkommen, "autor" = "".
  Mehrere Varianten und Fachbegriffe, z. B. für «Gemüse Balkon»: «Balkongemüse», «Gemüse Balkon»,
  «Balkongarten», «Urban Gardening», «Gemüse Topf». Schweizer Begriffe (Rüebli) auch in der in Deutschland
  üblichen Form (Karotte, Möhre).
Der Geschmack der Person (Titel, die sie mag) ist nur Hintergrund. {sprache}
"ueberschrift": kurze deutsche Überschrift, höchstens 6 Wörter."""
SPRACHE_DE = 'Nur auf Deutsch erschienene Bücher, Titel deutsch.'
SPRACHE_ALLE = 'Deutsche und englische Bücher; Titel in der Sprache der Ausgabe.'
_VORSCHLAG = {"type": "object", "properties": {"titel": {"type": "string"}, "autor": {"type": "string"}},
              "required": ["titel", "autor"], "additionalProperties": False}
SCHEMA = {"type": "object", "properties": {"ueberschrift": {"type": "string"},
                                           "vorschlaege": {"type": "array", "items": _VORSCHLAG}},
          "required": ["ueberschrift", "vorschlaege"], "additionalProperties": False}


def _claude(system, text):
    import entdecken
    client = entdecken._client()
    if client is None:
        return None
    t = time.time()
    try:
        r = client.beta.messages.create(
            model=S.CONFIG.get("claude_modell", "claude-opus-5-5"), max_tokens=3000,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            system=system, messages=[{"role": "user", "content": text}])
        if r.stop_reason != "end_turn":
            raise ValueError(f"stop_reason {r.stop_reason}")
        d = json.loads(next(b.text for b in r.content if b.type == "text"))
    except Exception as exc:
        log.warning("Buchwunsch: Claude «%s» fehlgeschlagen (%.1f s): %s", text[:60], time.time() - t, exc)
        return None
    log.info("Buchwunsch: Claude «%s» in %.1f s (%d/%d Tokens): %d Vorschläge", text[:60], time.time() - t,
             r.usage.input_tokens, r.usage.output_tokens, len(d["vorschlaege"]))
    return d


def _aufloesen(vorschlaege, n=15, deutsch=True):
    def eins(v):
        if (v.get("autor") or "").strip():
            x = nachschlagen(v, deutsch)
            return [x] if x else []
        return dnb(titel=v["titel"], deutsch=deutsch)[:5]
    with ThreadPoolExecutor(3) as pool:
        treffer = [x for liste in pool.map(eins, vorschlaege[:n]) for x in liste]
    gesehen, aus = set(), []
    for x in treffer:
        k = (x["provider"], x["book_id"])
        if k not in gesehen:
            gesehen.add(k)
            aus.append(x)
    return aus


def _abgelehnt(name):
    with S.db() as c:
        return {r[0] for r in c.execute("SELECT schluessel FROM buch_abgelehnt WHERE benutzer=?", (name,))}


def _laufend():
    laufend = {}
    with S.db() as c:
        for titel, art in c.execute("SELECT titel, art FROM buch_wunsch WHERE status IN ('sucht','laedt') AND erstellt>?",
                                    (time.time() - 3 * 86400,)):
            laufend.setdefault(norm(titel), set()).add(art)
    return laufend


def _mit_status(p, eintraege, kennt=()):
    bib, offen, weg, laufend = bibliothek(p), set(angefragt_titel()), _abgelehnt(p["name"]), _laufend()
    kennt = {norm(t) for t in kennt}
    aus = []
    for e in eintraege:
        if f"{e['provider']}:{e['book_id']}" in weg or norm(e["titel"]) in kennt:
            continue
        abs_id, formate = im_bestand(bib, e["titel"], e["autor"])
        gewuenscht = sorted(laufend.get(norm(e["titel"]), ()))
        e = dict(e, abs_id=abs_id, formate=formate, gewuenscht=gewuenscht,
                 status="vorhanden" if abs_id else "angefragt" if gewuenscht or norm(e["titel"]) in offen else "neu")
        aus.append(e)
    return _covers_pruefen(aus)


def _weil_du(sig):
    titel = f"{sig['titel']} von {sig['autor']}"
    d = _lang(f"aehnlich-de:{norm(titel)}", lambda: _claude(AEHNLICH_BUCH, f"Buch: {titel}"))
    return _aufloesen(d["vorschlaege"]) if d else []


def _naechster_band(sigs):
    aus = []
    for s in sigs:
        if not s["reihe"] or not s["band"]:
            continue
        try:
            band = float(str(s["band"]).replace(",", "."))
            res = suchen(s["reihe"], n=15, series=s["reihe"])
        except (ValueError, Exception):
            continue
        for e in res:
            try:
                pos = float(str(e["band"]).replace(",", "."))
            except (TypeError, ValueError):
                continue
            if pos == band + 1 and aehnlich(e["reihe"] or "", s["reihe"]) >= 0.7:
                aus.append(dict(e, weil=s["titel"]))
                break
    return aus


def _neu_von_autoren(sigs):
    autoren, aus, jahr = [], [], date.today().year
    for s in sigs:
        a = (s["autor"] or "").split(",")[0].strip()
        if a and a not in autoren:
            autoren.append(a)
    for a in autoren[:5]:
        res = dnb(autor=a, n=30)
        aus += [e for e in res if (e["jahr"] or 0) >= jahr - 2 and _autor_passt(e, a) >= 0.7][:3]
    return aus


def seite(p):
    sigs = signale(p)
    kennt = [s["titel"] for s in sigs]
    reihen = []
    eigene = meine_wuensche(p)
    if eigene:
        reihen.append({"titel": "Deine Wünsche", "eintraege": eigene})
    for s in sigs[:2]:
        liste = _mit_status(p, _weil_du(s), kennt)
        if len(liste) >= 3:
            reihen.append({"titel": f"Weil du «{s['titel']}» {s['art']} hast", "eintraege": liste})
    naechste = _mit_status(p, _naechster_band(sigs[:10]), kennt)
    if naechste:
        reihen.append({"titel": "Nächster Band deiner Reihe", "eintraege": naechste})
    neu = _mit_status(p, _neu_von_autoren(sigs[:10]), kennt)
    if neu:
        reihen.append({"titel": "Neu von deinen Autoren", "eintraege": neu})
    woche = datetime.now(timezone.utc).strftime("%G-%V")
    beliebt = _lang(f"beliebt-de:{woche}", lambda: _claude(BELIEBT_BUCH, "Aktuell beliebte Bücher"))
    if beliebt:
        reihen.append({"titel": "Beliebt", "eintraege": _mit_status(p, _aufloesen(beliebt["vorschlaege"]), kennt)})
    return 200, {"status": "ok", "name": p["name"], "reihen": [r for r in reihen if r["eintraege"]]}


def suche(p, q, sprache="de"):
    q = (q or "").strip()[:200]
    if not q:
        return 400, {"status": "fehler", "meldung": "Suchtext fehlt."}
    deutsch = sprache != "alle"
    mag = [s["titel"] for s in signale(p)[:8] if s["titel"]]
    system = DEUTEN_BUCH.replace("{sprache}", SPRACHE_DE if deutsch else SPRACHE_ALLE)
    d = _lang(f"abfragen2-{'de' if deutsch else 'alle'}:{norm(q)}:{','.join(mag)}",
              lambda: _claude(system, f"Wunsch: {q}" + (f"\nDie Person mag: {', '.join(mag)}" if mag else "")))
    treffer = _aufloesen(d["vorschlaege"], n=12, deutsch=deutsch) if d else []
    treffer += dnb(titel=q, deutsch=deutsch)[:10]
    if 2 <= len(q.split()) <= 3:
        treffer += [e for e in dnb(autor=q, deutsch=deutsch) if _autor_passt(e, q) >= 0.8][:15]
    if not deutsch or dnb_pause():
        try:
            treffer += [e for e in suchen(q, n=15) if not SCHROTT.search(e["titel"] or "")]
        except Exception as exc:
            log.warning("Buchwunsch: Hardcover «%s» fehlgeschlagen: %s", q, exc)
    gesehen, eindeutig = set(), []
    for e in treffer:
        k = (_volltitel(e["titel"]), norm((e["autor"] or "").split(",")[0]))
        if k not in gesehen:
            gesehen.add(k)
            eindeutig.append(e)
    return 200, {"status": "ok", "titel": d["ueberschrift"] if d else f"Suche «{q}»", "ki": bool(d),
                 "eintraege": _mit_status(p, eindeutig[:30])}


def _sm_benutzer_id(name):
    def laden():
        r = sm("GET", "/api/admin/users")
        return {u["username"].lower(): u["id"] for u in r.json()} if r.status_code == 200 else {}
    return _kurz(("sm_users",), 600, laden).get(name.lower())


SPRACHEN = {"de": 3, "deu": 3, "ger": 3, "german": 3, "en": 1, "eng": 1, "english": 1}
FORMATE = {"ebook": {"epub": 3, "azw3": 2, "mobi": 1, "pdf": 0.5},
           "audiobook": {"m4b": 3, "mp3": 2, "m4a": 2, "zip": 1, "rar": 1}}


def _woerter(text):
    return {w for w in norm(text).split() if len(w) > 2}


def _beste_ausgabe(releases, buch, art):
    titel_w = _woerter(buch.get("title"))
    nachname = norm((buch.get("author") or "").split(",")[0]).split()[-1:] or [""]
    beste, punkte = None, 0.0
    for r in releases:
        rt = r.get("title") or ""
        rw = _woerter(rt)
        if not titel_w or len(titel_w & rw) / len(titel_w) < 0.75:
            continue
        if r.get("source") != "direct_download" and nachname[0] and nachname[0] not in norm(rt):
            continue
        fmt = (r.get("format") or "").lower()
        f = FORMATE[art].get(fmt)
        if f is None and art == "audiobook" and r.get("source") != "direct_download":
            f = 1.0
        if f is None:
            continue
        mb = (r.get("size_bytes") or 0) / 1e6
        if art == "audiobook" and mb and not 20 <= mb <= 6000:
            continue
        if r.get("protocol") == "torrent" and not (r.get("seeders") or 0):
            continue
        sprache = SPRACHEN.get((r.get("language") or "").lower(), 0)
        if not sprache and re.search(r"\b(german|deutsch|ger)\b", rt, re.I):
            sprache = 3
        p = sprache * 2 + f + (1 if r.get("protocol") == "nzb" else 0) + len(titel_w & rw) / len(titel_w)
        if p > punkte:
            beste, punkte = r, p
    return beste


def _ausgaben(provider, book_id, art, buch=None, **extra):
    if provider == "dnb":
        provider = "manual"
    params = {"provider": provider, "book_id": book_id, "content_type": art, "languages": "de,en"}
    if provider == "manual" and buch:
        autor = (buch.get("author") or "").split(",")[0]
        params.update(title=buch.get("title"), author=autor, manual_query=f"{buch.get('title')} {autor}".strip())
    params.update(extra)
    r = sm("GET", "/api/releases", params=params, timeout=360)
    return r.json() if r.status_code == 200 else {}


def _deutsch(r):
    return SPRACHEN.get((r.get("language") or "").lower(), 0) == 3 or bool(
        re.search(r"\b(german|deutsch|ger)\b", r.get("title") or "", re.I))


def _laden(wid, name, uid, provider, book_id, art, buch, anzeige=None, nur_deutsch=True):
    status, ausgabe = "nicht_gefunden", None
    try:
        d = _ausgaben(provider, book_id, art, buch)
        wahl = _beste_ausgabe(d.get("releases") or [], buch, art)
        if not wahl and buch.get("isbn"):
            d = _ausgaben(provider, book_id, art, buch, manual_query=buch["isbn"])
            wahl = _beste_ausgabe(d.get("releases") or [], buch, art)
        if not (wahl and _deutsch(wahl)):
            titel = buch.get("title") if provider == "dnb" else (anzeige or buch.get("title"))
            d2 = _ausgaben(provider, book_id, art, languages="de",
                           manual_query=f"{titel} {(buch.get('author') or '').split(',')[0]}".strip())
            wahl2 = _beste_ausgabe(d2.get("releases") or [], dict(buch, title=titel), art)
            if wahl2 and (_deutsch(wahl2) or not wahl):
                wahl, d = wahl2, d2
        if nur_deutsch and wahl and not _deutsch(wahl) and (wahl.get("language") or "").strip():
            log.info("Buchwunsch %s: «%s» nur auf %s gefunden, gewünscht war Deutsch", name, buch.get("title"),
                     wahl.get("language") or "?")
            wahl = None
        if wahl:
            daten = dict(wahl, book=d.get("book") or buch)
            if uid:
                daten["on_behalf_of_user_id"] = uid
            r = sm("POST", "/api/releases/download", json=daten)
            if r.status_code in (200, 201):
                status, ausgabe = "laedt", wahl.get("title")
            else:
                log.warning("Buchwunsch %s: Laden von «%s» abgelehnt: %s %s", name, buch.get("title"), r.status_code, r.text[:200])
    except Exception:
        log.exception("Buchwunsch %s: Wunsch «%s»", name, buch.get("title"))
    with S.db() as c:
        c.execute("UPDATE buch_wunsch SET status=?, ausgabe=? WHERE id=?", (status, ausgabe, wid))
    log.info("Buchwunsch %s: %s «%s» -> %s%s", name, art, buch.get("title"), status, f" ({ausgabe})" if ausgabe else "")


def _buch(provider, book_id, titel, autor):
    if provider in ("manual", "dnb"):
        haupt = re.split(r"\s*[:–—!?]\s|\s-\s|!$", titel or "")[0].strip()
        buch = {"title": haupt, "authors": [a.strip() for a in (autor or "").split(",") if a.strip()],
                "isbn": book_id if provider == "dnb" else None}
        if not buch["title"]:
            return None
    else:
        r = sm("GET", f"/api/metadata/book/{provider}/{book_id}")
        if r.status_code != 200:
            return None
        buch = r.json()
        buch = buch.get("book", buch) if isinstance(buch, dict) else buch
    autoren = buch.get("authors") or []
    buch.setdefault("author", ", ".join(autoren) if isinstance(autoren, list) else str(autoren))
    buch.setdefault("provider", provider)
    buch.setdefault("provider_id", book_id)
    return buch


def _fortsetzen():
    time.sleep(60)
    with S.db() as c:
        rows = c.execute("SELECT * FROM buch_wunsch WHERE status='sucht' AND erstellt>?",
                         (time.time() - 3 * 86400,)).fetchall()
    for w in rows:
        buch = _buch(w["provider"], w["book_id"], w["titel"], w["autor"])
        if not buch:
            with S.db() as c:
                c.execute("UPDATE buch_wunsch SET status='nicht_gefunden' WHERE id=?", (w["id"],))
            continue
        log.info("Buchwunsch %s: abgebrochene Suche «%s» (%s) wieder aufgenommen", w["benutzer"], w["titel"], w["art"])
        _laden(w["id"], w["benutzer"], _sm_benutzer_id(w["benutzer"]), w["provider"], w["book_id"], w["art"], buch,
               w["titel"], w["sprache"] != "alle")


def wunsch(p, body):
    provider, book_id, art = body.get("provider"), str(body.get("book_id") or ""), body.get("content_type")
    if not provider or not book_id or art not in ("ebook", "audiobook"):
        return 400, {"status": "fehler", "meldung": "provider, book_id und content_type fehlen."}
    buch = _buch(provider, book_id, body.get("titel"), body.get("autor"))
    if not buch:
        return (400, {"status": "fehler", "meldung": "Titel fehlt."}) if provider in ("manual", "dnb") else \
            (404, {"status": "fehler", "meldung": "Buch bei Hardcover nicht gefunden."})
    e = _eintrag(buch)
    sprache = "alle" if body.get("sprache", "de") == "alle" else "de"
    with S.db() as c:
        wid = c.execute("INSERT INTO buch_wunsch (benutzer, provider, book_id, titel, autor, cover, art, status, erstellt, "
                        "sprache) VALUES (?,?,?,?,?,?,?,?,?,?)", (p["name"], provider, book_id,
                        body.get("titel") or e["titel"], e["autor"], e["cover"], art, "sucht", time.time(),
                        sprache)).lastrowid
    threading.Thread(target=_laden, args=(wid, p["name"], _sm_benutzer_id(p["name"]), provider, book_id, art, buch,
                                          body.get("titel") or e["titel"], sprache != "alle"),
                     daemon=True).start()
    was = "Hörbuch" if art == "audiobook" else "E-Book"
    log.info("Buchwunsch %s: gewünscht %s «%s»", p["name"], was, buch.get("title"))
    return 200, {"status": "angefragt", "meldung": f"{was} wird gesucht und geladen. In ein paar Minuten steht es in der Bibliothek."}


def meine_wuensche(p):
    with S.db() as c:
        rows = c.execute("SELECT * FROM buch_wunsch WHERE benutzer=? AND erstellt>? ORDER BY erstellt DESC LIMIT 15",
                         (p["name"], time.time() - 21 * 86400)).fetchall()
    bib, aus, gesehen, laufend, weg = bibliothek(p), [], set(), _laufend(), _abgelehnt(p["name"])
    for w in rows:
        if (w["provider"], w["book_id"]) in gesehen or f"{w['provider']}:{w['book_id']}" in weg:
            continue
        gesehen.add((w["provider"], w["book_id"]))
        abs_id, formate = im_bestand(bib, w["titel"], w["autor"])
        e = {"provider": w["provider"], "book_id": w["book_id"], "titel": w["titel"], "autor": w["autor"],
             "cover": w["cover"], "abs_id": abs_id, "formate": formate, "jahr": None, "beschreibung": "",
             "reihe": None, "band": None, "gewuenscht": sorted(laufend.get(norm(w["titel"]), ()))}
        if abs_id:
            e["status"] = "vorhanden"
        elif w["status"] in ("sucht", "laedt") or e["gewuenscht"]:
            e["status"] = "angefragt"
        else:
            e.update(status="neu", autor=f"Nicht gefunden – {w['autor']}",
                     beschreibung="Keine passende Ausgabe gefunden (bei «Nur Deutsch» keine deutsche). Du kannst es "
                                  "nochmals versuchen, als Hörbuch statt als E-Book oder umgekehrt, oder mit "
                                  "«Deutsch + Englisch».")
        aus.append(e)
    return aus


def ablehnen(p, body):
    k = f"{body.get('provider')}:{body.get('book_id')}"
    with S.db() as c:
        if body.get("rueckgaengig"):
            c.execute("DELETE FROM buch_abgelehnt WHERE benutzer=? AND schluessel=?", (p["name"], k))
            return 200, {"status": "ok", "meldung": "Wieder erlaubt."}
        c.execute("INSERT OR REPLACE INTO buch_abgelehnt VALUES (?,?,?,?)",
                  (p["name"], k, (body.get("titel") or "")[:200], time.time()))
        c.execute("DELETE FROM buch_wunsch WHERE benutzer=? AND provider=? AND book_id=?",
                  (p["name"], body.get("provider"), str(body.get("book_id"))))
    return 200, {"status": "ok", "meldung": "Kommt nicht mehr."}


def _text(html_text):
    import html as _html
    body = re.search(r"<body[^>]*>(.*)</body>", html_text, re.S)
    text = re.sub(r"<br\s*/?>|</p>", "\n", body.group(1) if body else html_text)
    text = _html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def _dnb_klappentext(idn):
    try:
        r = dnb_abruf(f"https://services.dnb.de/plus/idn/{idn}/blurb/", timeout=10)
        if r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
            text = _text(r.text)
            if len(text) > 40 and "KEIN OBJEKT" not in text:
                return text
    except Exception:
        pass
    return None


def _ol_beschreibung(isbn):
    try:
        r = S.http.get(f"https://openlibrary.org/isbn/{isbn}.json", timeout=10, follow_redirects=True)
        works = r.json().get("works") if r.status_code == 200 else None
        if works:
            w = S.http.get(f"https://openlibrary.org{works[0]['key']}.json", timeout=10).json()
            d = w.get("description")
            return (d.get("value") if isinstance(d, dict) else d) or None
    except Exception:
        pass
    return None


ENGLISCH = re.compile(r"\b(the|and|of|with|his|her|is|was|to|for|that|this|from|who|when)\b", re.I)


def _ist_englisch(text):
    woerter = re.findall(r"[A-Za-zÄÖÜäöüß]+", text or "")
    return len(woerter) > 15 and len(ENGLISCH.findall(text)) / len(woerter) > 0.08


UEBERSETZEN = """Übersetze den Klappentext eines Buches ins Deutsche (Schweizer Rechtschreibung: ss statt ß).
Sachlich und flüssig, wie ein deutscher Verlagstext; Buch- und Personennamen beibehalten, deutsche Buchtitel verwenden,
wenn sie bekannt sind. Reiner Text ohne Markdown (keine Sternchen, keine Überschriften). Gib nur die Übersetzung zurück."""


def _uebersetzen(text):
    import entdecken
    client = entdecken._client()
    if client is None:
        return None
    try:
        r = client.beta.messages.create(
            model=S.CONFIG.get("claude_modell", "claude-opus-5-5"), max_tokens=3000,
            output_config={"effort": "low"}, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            system=UEBERSETZEN, messages=[{"role": "user", "content": text[:4000]}])
        if r.stop_reason != "end_turn":
            return None
        aus = re.sub(r"\*\*|__|^#+\s*", "", "".join(b.text for b in r.content if b.type == "text"), flags=re.M).strip()
        log.info("Buchwunsch: Beschreibung übersetzt (%d/%d Tokens)", r.usage.input_tokens, r.usage.output_tokens)
        return aus or None
    except Exception as exc:
        log.warning("Buchwunsch: Übersetzung fehlgeschlagen: %s", exc)
        return None


def details(params):
    provider, book_id = params.get("provider") or "", params.get("book_id") or ""
    titel, autor, idn = params.get("titel") or "", params.get("autor") or "", params.get("idn") or ""
    schluessel = f"details:{provider}:{book_id}"
    with S.db() as c:
        row = c.execute("SELECT daten, zeit FROM buch_cache WHERE schluessel=?", (schluessel,)).fetchone()
    if row and time.time() - row[1] < 30 * 86400:
        return 200, dict(json.loads(row[0]), status="ok")
    aus = {"beschreibung": None, "quelle": None, "reihe": None, "band": None, "cover": None}
    if provider == "dnb" and idn:
        aus["beschreibung"] = _dnb_klappentext(idn)
        aus["quelle"] = "Verlag (DNB)" if aus["beschreibung"] else None
    hc = None
    try:
        if provider == "hardcover":
            hc_id = book_id
        else:
            haupt, a1 = _haupttitel(titel), autor.split(",")[0]
            res = suchen(f"{haupt} {a1}".strip(), n=10) if haupt and a1 else []
            hc_id = next((e["book_id"] for e in res if not SCHROTT.search(e["titel"] or "")
                          and _autor_passt(e, a1) >= 0.85 and aehnlich(_haupttitel(e["titel"]), haupt) >= 0.8), None)
        if hc_id:
            r = sm("GET", f"/api/metadata/book/hardcover/{hc_id}")
            hc = r.json() if r.status_code == 200 else None
            hc = hc.get("book", hc) if isinstance(hc, dict) else None
    except Exception:
        hc = None
    if hc:
        aus["reihe"], aus["band"] = hc.get("series_name"), hc.get("series_position")
        aus["cover"] = _cover(hc.get("cover_url"))
        if not aus["beschreibung"] and hc.get("description"):
            aus["beschreibung"], aus["quelle"] = hc["description"][:2000], "Hardcover"
    if not aus["beschreibung"] and provider == "dnb":
        aus["beschreibung"] = _ol_beschreibung(book_id)
        aus["quelle"] = "Open Library" if aus["beschreibung"] else None
    if hc and aus["cover"] and provider == "dnb":
        _cover_merken(book_id, aus["cover"], nur_wenn_leer=True)
    with S.db() as c:
        c.execute("INSERT OR REPLACE INTO buch_cache VALUES (?,?,?)", (schluessel, json.dumps(aus), time.time()))
    return 200, dict(aus, status="ok")


def _details_deutsch(code, d, params):
    if params.get("sprache", "de") == "alle" or not _ist_englisch(d.get("beschreibung")):
        return code, d
    schluessel = f"uebersetzt:{params.get('provider')}:{params.get('book_id')}"
    with S.db() as c:
        row = c.execute("SELECT daten FROM buch_cache WHERE schluessel=?", (schluessel,)).fetchone()
    deutsch = json.loads(row[0]) if row else _uebersetzen(d["beschreibung"])
    if deutsch and not row:
        with S.db() as c:
            c.execute("INSERT OR REPLACE INTO buch_cache VALUES (?,?,?)", (schluessel, json.dumps(deutsch), time.time()))
    if deutsch:
        d = dict(d, beschreibung=deutsch, quelle=f"{d.get('quelle')}, übersetzt")
    return code, d


def anfrage(methode, pfad, params, body, p):
    if methode == "GET" and pfad == "/buecher/seite":
        return seite(p)
    if methode == "GET" and pfad == "/buecher/suche":
        return suche(p, params.get("q"), params.get("sprache", "de"))
    if methode == "GET" and pfad == "/buecher/details":
        return _details_deutsch(*details(params), params)
    if methode == "GET" and pfad in ("/buecher/kategorien", "/buecher/kategorie"):
        import buchkategorien
        buchkategorien.B = sys.modules[__name__]
        return buchkategorien.baum() if pfad == "/buecher/kategorien" else buchkategorien.kategorie(p, params)
    if pfad == "/buecher/mediathek":
        import buchmediathek
        buchmediathek.B = sys.modules[__name__]
        return buchmediathek.stand(p) if methode == "GET" else buchmediathek.aendern(p, body)
    if methode == "POST" and pfad == "/buecher/wunsch":
        return wunsch(p, body)
    if methode == "POST" and pfad == "/buecher/ablehnen":
        return ablehnen(p, body)
    return 404, {"status": "fehler", "meldung": "Unbekannter Pfad."}
