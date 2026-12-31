"""Neue Songs einer YouTube-Music-Playlist auf die SoulSync-Wunschliste setzen."""

import re
import threading
import time

S = None
log = None
_INTERVALL = 3600
_RAUSCHEN = re.compile(r"\s*[\(\[](official|offizielles|lyric|lyrics|audio|video|visualizer|music video|hd|4k|"
                       r"clip officiel|original mix)[^\)\]]*[\)\]]", re.I)


def start(server_modul):
    global S, log
    S, log = server_modul, server_modul.log
    cfg = S.CONFIG.get("inbox") or {}
    if not cfg.get("url"):
        log.info("Inbox: keine Playlist konfiguriert")
        return
    with S.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS inbox_gesehen (video_id TEXT PRIMARY KEY, titel TEXT, kuenstler TEXT,"
                  " status TEXT, zeit REAL)")
    threading.Thread(target=_schleife, args=(cfg,), daemon=True).start()
    log.info("Inbox bereit: %s für %s", cfg["url"].split("&")[0], cfg.get("benutzer", "admin"))


def _kanal(name):
    name = re.sub(r"(?i)\s*-\s*topic$|vevo$|^official|official$|\s+music$|\s+records$", "", (name or "").strip())
    if " " not in name:
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    return name.strip()


def _sauber(titel):
    titel = _RAUSCHEN.sub("", titel or "")
    return re.split(r"\s+\|\s+", titel)[0].strip()


def eintraege(url):
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True, "noprogress": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return [(e["id"], (e.get("title") or "").strip(), (e.get("channel") or e.get("uploader") or "").strip())
            for e in info.get("entries") or [] if e.get("id")]


def bestimmen(video_id, titel, kanal):
    if kanal.endswith(" - Topic"):
        return _sauber(titel), kanal[:-len(" - Topic")]
    try:
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "noprogress": True}) as ydl:
            i = ydl.extract_info(f"https://music.youtube.com/watch?v={video_id}", download=False)
        if i.get("track") and (i.get("artists") or i.get("artist")):
            return _sauber(i["track"]), ", ".join(i.get("artists") or [i["artist"]])
    except Exception:
        pass
    k = _kanal(kanal)
    teile = re.split(r"\s+[-–—]\s+", titel, maxsplit=1)
    if len(teile) == 2 and S.ratio(S.norm(teile[0]), S.norm(k)) > 0.75:
        return _sauber(teile[1]), teile[0].strip()
    return _sauber(titel), k


def durchlauf(cfg):
    user = next((u for u in S.USERS.values() if u["name"] == cfg.get("benutzer", "admin")), None)
    if not user:
        return
    with S.db() as c:
        gesehen = {r[0] for r in c.execute("SELECT video_id FROM inbox_gesehen")}
    neu = [(v, t, k) for v, t, k in eintraege(cfg["url"]) if v not in gesehen]
    for vid, roh_titel, kanal in neu:
        titel, kuenstler = bestimmen(vid, roh_titel, kanal)
        try:
            status = S.handle_wish(user, titel, kuenstler).get("status")
        except Exception as exc:
            log.warning("Inbox: %s - %s fehlgeschlagen (%s), nächster Versuch in einer Stunde", kuenstler, titel, exc)
            continue
        with S.db() as c:
            c.execute("INSERT OR REPLACE INTO inbox_gesehen VALUES (?,?,?,?,?)", (vid, titel, kuenstler, status, time.time()))
        log.info("Inbox: %s - %s -> %s", kuenstler, titel, status)
    return len(neu)


def _schleife(cfg):
    time.sleep(60)
    while True:
        try:
            durchlauf(cfg)
        except Exception:
            log.exception("Inbox-Durchlauf")
        time.sleep(_INTERVALL)
