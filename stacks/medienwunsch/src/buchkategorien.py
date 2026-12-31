"""Bücher nach Kategorien durchstöbern."""

import hashlib
import json
import random
import re
import threading
import time
from datetime import date, datetime, timezone

B = None

KATEGORIEN = [
    {"id": "romane", "name": "Romane", "unter": [
        {"id": "gegenwart", "name": "Gegenwart", "cql": "sgt=B and tit=Roman", "claude": "Gegenwartsromane"},
        {"id": "historisch", "name": "Historische Romane", "cql": "tit=Historischer and tit=Roman", "claude": "historische Romane"},
        {"id": "liebe", "name": "Liebesromane", "cql": "(tit=Liebesroman or tit=Romance)", "claude": "Liebesromane"},
        {"id": "humor", "name": "Humor", "cql": "sgt=B and (tit=humorvoller or tit=Komödie or tit=komisch)", "claude": "humorvolle Romane"}]},
    {"id": "krimi", "name": "Krimi & Thriller", "unter": [
        {"id": "krimis", "name": "Krimis", "cql": "(tit=Kriminalroman or tit=Krimi)", "claude": "Kriminalromane"},
        {"id": "thriller", "name": "Thriller", "cql": "tit=Thriller", "claude": "Thriller"},
        {"id": "psychothriller", "name": "Psychothriller", "cql": "tit=Psychothriller", "claude": "Psychothriller"},
        {"id": "regional", "name": "Regionalkrimis", "cql": "(tit=Regionalkrimi or tit=Regiokrimi or tit=Alpenkrimi)",
         "claude": "Regionalkrimis aus Deutschland, Österreich und der Schweiz"}]},
    {"id": "fantasy", "name": "Fantasy & Science-Fiction", "unter": [
        {"id": "fantasy", "name": "Fantasy", "cql": "tit=Fantasy", "claude": "Fantasy-Romane"},
        {"id": "scifi", "name": "Science-Fiction", "cql": "(tit=Science-Fiction or tit=SF-Roman)", "claude": "Science-Fiction"},
        {"id": "dystopie", "name": "Dystopie", "cql": "(tit=Dystopie or tit=dystopischer)", "claude": "dystopische Romane"}]},
    {"id": "sachbuch", "name": "Sachbuch", "unter": [
        {"id": "wirtschaft", "name": "Wirtschaft & Management", "cql": "(sgt=330 or sgt=650)", "claude": "Wirtschafts- und Managementbücher"},
        {"id": "psychologie", "name": "Psychologie", "cql": "sgt=150", "claude": "Psychologie-Sachbücher"},
        {"id": "geschichte", "name": "Geschichte", "cql": "(sgt=900 or sgt=930 or sgt=940 or sgt=943)", "claude": "Geschichtsbücher"},
        {"id": "gesellschaft", "name": "Politik & Gesellschaft", "cql": "(sgt=300 or sgt=320)", "claude": "Sachbücher zu Politik und Gesellschaft"},
        {"id": "wissenschaft", "name": "Natur & Wissenschaft", "cql": "sgt=500", "claude": "populärwissenschaftliche Bücher über Natur und Wissenschaft"},
        {"id": "gesundheit", "name": "Gesundheit", "cql": "sgt=610", "claude": "Gesundheits- und Medizinratgeber"},
        {"id": "philosophie", "name": "Philosophie", "cql": "sgt=100", "claude": "Philosophie-Sachbücher"},
        {"id": "biografien", "name": "Biografien", "cql": "(tit=Biografie or tit=Biographie or tit=Autobiografie or tit=Memoiren)",
         "claude": "Biografien und Memoiren"}]},
    {"id": "ratgeber", "name": "Ratgeber", "unter": [
        {"id": "kochen", "name": "Kochen", "cql": "sgt=640 and (tit=Kochbuch or tit=Rezepte or tit=kochen or tit=Küche or tit=backen)", "claude": "Kochbücher"},
        {"id": "garten", "name": "Garten", "cql": "sgt=630 and (tit=Garten or tit=Gärtnern or tit=Pflanzen)", "claude": "Gartenbücher"},
        {"id": "reisen", "name": "Reisen", "cql": "(sgt=910 or sgt=914.3) and (tit=Reiseführer or tit=Reise or tit=Wandern or tit=entdecken)", "claude": "Reiseführer und Reisebücher"},
        {"id": "lebenshilfe", "name": "Lebenshilfe", "cql": "sgt=150 and (tit=Ratgeber or tit=Achtsamkeit or tit=Glück or tit=Selbstliebe or tit=Gelassenheit)", "claude": "Lebenshilfe und Persönlichkeitsentwicklung"},
        {"id": "familie", "name": "Familie & Erziehung", "cql": "(sgt=640 or sgt=150 or sgt=370) and (tit=Eltern or tit=Erziehung or tit=Familie or tit=Baby or tit=Kinder)", "claude": "Ratgeber zu Familie und Erziehung"}]},
    {"id": "kinder", "name": "Kinder & Jugend", "unter": [
        {"id": "bilderbuch", "name": "Bilderbücher", "cql": "sgt=K and tit=Bilderbuch", "claude": "Bilderbücher für Kleinkinder"},
        {"id": "kinderbuch", "name": "Kinderbücher", "cql": "sgt=K and (tit=Kinderbuch or tit=ab or tit=Abenteuer)",
         "claude": "Kinderbücher zum Vorlesen und Selberlesen (6–11 Jahre)"},
        {"id": "jugendbuch", "name": "Jugendbücher", "cql": "sgt=K and (tit=Jugendroman or tit=Jugendbuch or tit=Young)",
         "claude": "Jugendbücher und Young Adult"}]},
]
UNTER = {u["id"]: dict(u, ober=k["name"]) for k in KATEGORIEN for u in k["unter"]}

SELBSTVERLAG = re.compile(r"\b(BoD|Books on Demand|epubli|tredition|novum|Rediroma|neopubli|Kindle Direct|Independently|"
                          r"Selbstverlag|Eigenverlag|Twentysix|myMorawa|Bookmundo|Nova MD|BookRix|Tolino Media|"
                          r"Wagner Verlag|Romeon|Chawila|Lulu)\b", re.I)
VERLAGE = ["Diogenes", "Ullstein", "Piper", "Goldmann", "Rowohlt", "Fischer", "dtv", "Droemer", "Knaur", "Heyne",
           "Blanvalet", "Hanser", "Suhrkamp", "Penguin", "Aufbau", "Kiepenheuer", "DuMont", "btb", "Limes", "Lübbe",
           "Emons", "Gmeiner", "Kampa", "Insel", "Luchterhand", "Kindler", "Wunderlich", "Tropen", "Klett-Cotta",
           "Hoffmann", "Arche", "Atlantis", "Unionsverlag", "Wagenbach", "Kunstmann", "Eichborn", "Diana", "Rütten",
           "Carlsen", "Oetinger", "Thienemann", "Ravensburger", "Loewe", "Arena", "Magellan", "Beltz", "Kosmos",
           "Coppenrath", "Gräfe", "Dorling", "Christian", "Callwey", "Kailash", "Ariston", "Campus", "Redline",
           "Gabal", "Haufe", "Econ", "Kösel", "Herder", "Zytglogge", "NZZ", "Orell", "Wörterseh", "Giger",
           "Kein", "Baedeker", "Lonely", "Polyglott", "Bucher", "Mairdumont", "Benevento", "Ecowin", "Brandstätter",
           "Residenz", "Zsolnay", "Haymon", "Kremayr", "Blessing", "Siedler", "Propyläen", "Rowohlt", "C.H.Beck",
           "Beck", "Klett", "Mosaik", "Ludwig", "Westend", "Nagel", "Bastei"]
VERLAG_RE = re.compile(r"\b(" + "|".join(re.escape(v) for v in VERLAGE) + r")\b", re.I)

BELIEBT_KAT = """Du empfiehlst Bücher für eine Familie in der Schweiz (privater Server mit Hörbüchern und E-Books).
Nenne 15 viel gelesene, gut bewertete Bücher der Kategorie «{kategorie}» ({beschreibung}){zeit}. Nur Bücher, die auf
Deutsch erschienen sind (deutschsprachige Originale oder deutsche Übersetzungen), keine Klassiker vor 1950, gemischt
aus deutschsprachigen und übersetzten Titeln. "titel": deutscher Haupttitel ohne Untertitel; "autor": Hauptautor;
"ueberschrift": die Kategorie."""
FUER_DICH_KAT = """Du empfiehlst Bücher für eine Familie in der Schweiz. Nenne 10 echte Bücher der Kategorie «{kategorie}»
({beschreibung}), die zu den Büchern passen, die die Person gelesen oder gehört hat, aber nicht diese Bücher selbst.
Nur auf Deutsch erschienene Bücher. "titel": deutscher Haupttitel ohne Untertitel; "autor": Hauptautor;
"ueberschrift": kurze deutsche Überschrift."""


VORRECHNEN_ABSTAND = 20 * 60
VORRECHNEN_ZYKLUS = 3 * 86400
NEUHEITEN_TTL = 4 * 86400


def start():
    def lauf():
        time.sleep(180)
        while True:
            t, fertig = time.time(), 0
            for k in UNTER.values():
                if B.dnb_pause():
                    break
                try:
                    beliebt, neu = _beliebt(k, "alle"), _neuheiten_roh(k, True, "alle")
                    B._covers_pruefen([dict(e) for e in (beliebt + neu[:20])])
                    fertig += not B.dnb_pause()
                except Exception:
                    B.log.exception("Stöbern: Vorrechnen von %s", k["id"])
                time.sleep(VORRECHNEN_ABSTAND)
            if B.dnb_pause():
                B.log.warning("Stöbern: Vorrechnen nach %d von %d Kategorien abgebrochen, die DNB weist ab. "
                              "Nächster Versuch in 3 h; bis dahin zeigt Stöbern die gespeicherten Listen.", fertig, len(UNTER))
                time.sleep(3 * 3600)
                continue
            B.log.info("Stöbern: %d Kategorien vorgerechnet in %.0f s", len(UNTER), time.time() - t)
            time.sleep(VORRECHNEN_ZYKLUS)
    threading.Thread(target=lauf, daemon=True).start()


def _gespeichert(schluessel, ttl, fn, ersatz=None):
    with B.S.db() as c:
        row = c.execute("SELECT daten, zeit FROM buch_cache WHERE schluessel=?", (schluessel,)).fetchone()
    if row and time.time() - row[1] < ttl:
        return json.loads(row[0])
    try:
        daten = fn()
    except B.DnbPause:
        daten = None
    except Exception as exc:
        B.log.warning("Stöbern: %s nicht neu berechnet (%s: %s); das Gespeicherte bleibt.", schluessel, type(exc).__name__, exc)
        daten = None
    if daten:
        with B.S.db() as c:
            c.execute("INSERT OR REPLACE INTO buch_cache VALUES (?,?,?)", (schluessel, json.dumps(daten), time.time()))
        return daten
    if not row and ersatz:
        with B.S.db() as c:
            row = c.execute("SELECT daten, zeit FROM buch_cache WHERE schluessel LIKE ? ORDER BY zeit DESC LIMIT 1", (ersatz,)).fetchone()
    return json.loads(row[0]) if row else daten


def baum():
    return 200, {"status": "ok", "kategorien": [{"id": k["id"], "name": k["name"],
                                                  "unter": [{"id": u["id"], "name": u["name"]} for u in k["unter"]]}
                                                 for k in KATEGORIEN]}


def _woche():
    return datetime.now(timezone.utc).strftime("%G-%V")


def _dnb_seite(cql, start, n):
    def laden():
        r = B.dnb_abruf(B.DNB_SRU, {"version": "1.1", "operation": "searchRetrieve", "query": cql,
                                    "recordSchema": "oai_dc", "maximumRecords": n, "startRecord": start}, timeout=25)
        r.raise_for_status()
        gesamt = re.search(r"<numberOfRecords>(\d+)", r.text)
        return {"gesamt": int(gesamt.group(1)) if gesamt else 0, "eintraege": B._dnb_parsen(r.text)}
    return B._kurz(("dnbseite", cql, start, n), 12 * 3600, laden)


def _neuheiten_roh(k, deutsch, zeitraum):
    return _gespeichert(f"kat-neu:{k['id']}:{int(deutsch)}:{zeitraum}", NEUHEITEN_TTL,
                        lambda: _neuheiten_rechnen(k, deutsch, zeitraum)) or []


def _neuheiten_rechnen(k, deutsch, zeitraum):
    jahr = date.today().year
    basis = f"({k['cql']}) and mat=books and (jhr={jahr} or jhr={jahr - 1})" + (" and spr=ger" if deutsch else "")
    verlage = " or ".join(f"vlg={v}" for v in dict.fromkeys(VERLAGE))
    aus = []
    for cql in (f"{basis} and ({verlage})", basis):
        erste = _dnb_seite(cql, 1, 50)
        gesamt, treffer = erste["gesamt"], list(erste["eintraege"])
        if gesamt > 50:
            for start in sorted({max(1, gesamt * i // 4) for i in (1, 2, 3)}):
                treffer += _dnb_seite(cql, start, 50)["eintraege"]
        aus += [e for e in treffer if not B.SCHROTT.search(e["titel"] or "") and not SELBSTVERLAG.search(e.get("verlag") or "")]
        if len(aus) >= 40:
            break
    gesehen, eindeutig = set(), []
    for e in aus:
        schl = (B._volltitel(e["titel"]), B.norm((e["autor"] or "").split(",")[0]))
        if schl not in gesehen and not B.NEBENWERK.search(e["titel"] or ""):
            gesehen.add(schl)
            eindeutig.append(e)
    zufall = random.Random(hashlib.md5(f"{k['id']}{_woche()}".encode()).hexdigest())
    zufall.shuffle(eindeutig)
    eindeutig.sort(key=lambda e: (0 if VERLAG_RE.search(e.get("verlag") or "") else 1, -(e["jahr"] or 0)))
    return eindeutig


def _beliebt(k, zeitraum):
    zeit = " aus den letzten zwei Jahren" if zeitraum == "neu" else ""
    system = BELIEBT_KAT.format(kategorie=k["name"], beschreibung=k["claude"], zeit=zeit)
    def rechnen():
        d = B._lang(f"kat-beliebt:{k['id']}:{zeitraum}:{_woche()}", lambda: B._claude(system, f"Kategorie: {k['name']}"))
        return B._aufloesen(d["vorschlaege"], n=15) if d else []
    return _gespeichert(f"kat-beliebt-liste:{k['id']}:{zeitraum}:{_woche()}", 7 * 86400, rechnen,
                        ersatz=f"kat-beliebt-liste:{k['id']}:{zeitraum}:%") or []


def _fuer_dich(p, k):
    sigs = [s for s in B.signale(p)[:8] if s["titel"]]
    if not sigs:
        return []
    gelesen = ", ".join(f"«{s['titel']}» von {s['autor']}" for s in sigs)
    system = FUER_DICH_KAT.format(kategorie=k["name"], beschreibung=k["claude"])
    def rechnen():
        d = B._lang(f"kat-fuerdich:{k['id']}:{B.norm(gelesen)[:200]}", lambda: B._claude(system, f"Gelesen: {gelesen}"))
        return B._aufloesen(d["vorschlaege"], n=10) if d else []
    return _gespeichert(f"kat-fuerdich-liste:{k['id']}:{hashlib.md5(gelesen.encode()).hexdigest()}", 7 * 86400,
                        rechnen) or []


def kategorie(p, params):
    k = UNTER.get(params.get("id") or "")
    if not k:
        return 404, {"status": "fehler", "meldung": "Unbekannte Kategorie."}
    zeitraum = "neu" if params.get("zeitraum") == "neu" else "alle"
    deutsch = params.get("sprache", "de") != "alle"
    seite = max(0, int(params.get("seite") or 0)) if str(params.get("seite") or "0").isdigit() else 0
    if seite:
        neu = _neuheiten_roh(k, deutsch, zeitraum)
        return 200, {"status": "ok", "eintraege": B._mit_status(p, neu[seite * 20:(seite + 1) * 20]),
                     "mehr": len(neu) > (seite + 1) * 20}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(3) as pool:
        f_beliebt = pool.submit(_beliebt, k, zeitraum)
        f_neu = pool.submit(_neuheiten_roh, k, deutsch, zeitraum)
        f_fuer = pool.submit(_fuer_dich, p, k)
        beliebt, neu, fuer = f_beliebt.result(), f_neu.result(), f_fuer.result()
    reihen = []
    jahr = date.today().year
    if zeitraum == "neu":
        beliebt = [e for e in beliebt if (e.get("jahr") or 0) >= jahr - 2]
    if beliebt:
        reihen.append({"titel": f"Beliebt in {k['name']}", "eintraege": B._mit_status(p, beliebt)})
    if neu:
        reihen.append({"titel": "Neuheiten", "eintraege": B._mit_status(p, neu[:20]), "mehr": len(neu) > 20,
                       "art": "neuheiten"})
    schon = {B._volltitel(e["titel"]) for e in beliebt}
    fuer = [e for e in fuer if B._volltitel(e["titel"]) not in schon]
    if fuer:
        reihen.append({"titel": f"Für dich in {k['name']}", "eintraege": B._mit_status(p, fuer)})
    return 200, {"status": "ok", "kategorie": {"id": k["id"], "name": k["name"], "ober": k["ober"]},
                 "reihen": [r for r in reihen if r["eintraege"]]}
