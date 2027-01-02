<p align="center">
  <img src="assets/logo.svg" alt="Media Stack-Logo" width="112" height="112">
</p>

<h1 align="center">Media Stack</h1>

<p align="center">
  <strong>Filme, Serien, Live TV, Musik und «Entdecken» auf dem eigenen Server.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/Lizenz-MIT-blue" alt="MIT-Lizenz"></a>
  <a href="#start"><img src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" alt="Läuft mit Docker Compose"></a>
</p>

<p align="center">
  <a href="#was-tut-was">Was tut was</a> ·
  <a href="#medienwunsch">Medienwunsch</a> ·
  <a href="#start">Start</a> ·
  <a href="#adressen">Adressen</a> ·
  <a href="#zusätze">Zusätze</a>
</p>

Vorlage aus einem Heimserver (eine Docker-VM, Medien auf einem NAS). Kein Ein-Klick-Paket, sondern etwas zum
Abschauen und Anpassen. Nutzt Quellen und Downloader nur für Inhalte, die ihr nutzen dürft.

> **Diese Anleitung wurde noch nie auf einem frischen Rechner durchgespielt.** Rechnet damit, dass ihr etwas anpassen müsst.

## Überblick

- **Alles an einem Ort:** schauen in Jellyfin, Musik hören mit Navidrome, Filme und Serien wünschen mit Seerr
- **Persönliche Empfehlungen:** der eigene Dienst Medienwunsch schlägt Musik, Filme, Serien und Bücher vor und nimmt Wünsche entgegen
- **Torrents und Soulseek nur durchs VPN:** qBittorrent, Prowlarr und slskd nutzen das Netz von Gluetun. SABnzbd (Usenet) läuft ohne VPN
- **Einzeln nutzbar:** ein Ordner mit eigener `compose.yaml` je Programm, also nehmt nur, was ihr braucht

## Was tut was

| Bereich | Stacks |
|---|---|
| Schauen | `jellyfin` |
| Wünschen Filme/Serien | `seerr` |
| Beschaffen | `sonarr`, `radarr`, `lidarr`, `sabnzbd`, `gluetun-qbittorrent` (VPN, qBittorrent, Prowlarr, slskd) |
| Musik | `navidrome`, `soulsync`, `audiomuse-ai` (Ähnlichkeit), `musicassistant`, `volumenormalizer` |
| Live TV | `dispatcharr` (eigene Senderliste) |
| Entdecken | `medienwunsch` (eigener Dienst) |
| Optional: sofort streamen | `altmount`, `radarr-sofort`, `sonarr-sofort` |
| Optional: Bücher | `audiobookshelf`, `shelfmark` |

## So hängt es zusammen

**Filme, Serien und Live TV**

```mermaid
flowchart LR
  W[Seerr<br/>Medienwunsch] --> A[Sonarr<br/>Radarr]
  A --> L[SABnzbd<br/>qBittorrent]
  L --> J[Jellyfin]
  D[Dispatcharr<br/>Live TV] --> J
```

**Musik**

```mermaid
flowchart LR
  M[Medienwunsch] --> S[SoulSync]
  S --> L[slskd]
  L --> N[Navidrome]
  A[AudioMuse<br/>ähnliche Songs] --> M
```

Prowlarr sucht für Sonarr und Radarr. qBittorrent, Prowlarr und slskd laufen durchs VPN (Gluetun), SABnzbd
nicht. Alle teilen sich `/data`. Bücher und «Sofort schauen» sind in den Bildern weggelassen.

## Medienwunsch

Eigener kleiner Python-Dienst, der alles zusammenbindet:

- **Musik:** Reinhören, Sender, Wochenmix, Wünschen. Fehlende Songs gehen an SoulSync.
  Auch per iPhone-Kurzbefehl nach Shazam: `POST /wunsch`.
- **Filme und Serien:** persönliche Empfehlungen als Jellyfin-Playlists und eine Seite «Entdecken» in Jellyfin-Web.
  Wünsche gehen an Seerr.
- **Bücher:** dasselbe für Audiobookshelf und Shelfmark.
- **Wochenmix:** vier Playlists pro Person, jeden Montag neu: «Neu für dich», «Favoriten», «Power» und «Entspannung».

Konfiguration: `stacks/medienwunsch/config.example.json` nach `${CONFIG_DIR}/medienwunsch/config.json` kopieren,
`chown 10001`, `chmod 600`. Die Claude-API für die Suche in Alltagssprache ist freiwillig.

Ein paar Funktionen erwarten eine Person namens `admin` (alle neu berechnen, Freigaben). Nennt euren
Hauptbenutzer so oder sucht im Code nach `"admin"`.

Für die Seite in Jellyfin das Plugin «JavaScript Injector» installieren und diesen Schnipsel eintragen:

```js
(() => { const s = document.createElement('script');
  s.src = (location.port ? location.protocol + '//' + location.hostname + ':30370' : '') + '/filme/tab.js';
  document.head.appendChild(s); })();
```

## Welche Konten man braucht

| Wofür | Was wir verwenden | Wo eintragen |
|---|---|---|
| Usenet-Zugang | Eweka (bezahlt) | SABnzbd, für «Sofort schauen» auch AltMount |
| Usenet-Indexer | ein Usenet-Indexer | Prowlarr |
| VPN für die Downloader | AirVPN (bezahlt) | `.env`: `VPN_SERVICE_PROVIDER=airvpn` und die WireGuard-Werte |
| Musik über Soulseek | Soulseek-Konto (kostenlos) | slskd |
| Suche in Alltagssprache (freiwillig) | Claude-API-Schlüssel (nach Verbrauch bezahlt) | `config.json` von Medienwunsch |

Andere Anbieter gehen auch. Gluetun unterstützt viele VPN, die Werte heissen dort je nach Anbieter anders.

## Start

Nötig sind ein Linux-Rechner mit Docker und Compose und genug RAM (allein AudioMuse darf bis 6 GB nehmen).

**1. Holen und ausfüllen**

```sh
git clone https://github.com/bitmat-ch/media-stack.git && cd media-stack && cp .env.example .env
```

In `.env` gehören die VPN-Daten, zwei zufällige Passwörter für AudioMuse und `PUID`/`PGID` (Ausgabe von `id`).

**2. Ordner und Netze anlegen** (in bash; bei anderen Pfaden oder IDs anpassen)

```sh
sudo mkdir -p /srv/media/config/{gluetun,prowlarr,qbittorrent,sabnzbd,sonarr,radarr,lidarr,seerr,jellyfin,jellyfin-cache,navidrome/data,navidrome/plugins,soulsync/config,slskd/config/incomplete,audiomuse-ai/temp_audio,senderlisten,medienwunsch} /srv/media/data/{music,hoerspiele,downloads/aurral,_slskd-downloads,aufnahmen}
sudo chown -R 1000:1000 /srv/media
docker network create proxy
docker network create sofort
```

**3. Grunddienste starten**

```sh
for s in gluetun-qbittorrent sabnzbd sonarr radarr lidarr seerr jellyfin navidrome soulsync audiomuse-ai dispatcharr; do
  docker compose --env-file .env -f stacks/$s/compose.yaml up -d
done
```

**4. In den Oberflächen einrichten**

- Prowlarr mit Sonarr, Radarr und Lidarr verbinden, Downloader eintragen
- Bibliotheken in Jellyfin und Navidrome anlegen
- Seerr mit Jellyfin verbinden, SoulSync mit slskd und Navidrome

**5. Medienwunsch zuletzt**, weil er die API-Schlüssel aus Schritt 4 braucht:

```sh
sudo cp stacks/medienwunsch/config.example.json /srv/media/config/medienwunsch/config.json
```

Darin Adressen, Schlüssel und Benutzer eintragen. Danach:

```sh
sudo chown 10001 /srv/media/config/medienwunsch/config.json
sudo chmod 600 /srv/media/config/medienwunsch/config.json
docker compose --env-file .env -f stacks/medienwunsch/compose.yaml up -d --build
```

Für den Zugriff über eigene Namen: `example.com` und `192.168.1.10` suchen und durch eure Werte ersetzen.
Proxy-Beispiel: `stacks/proxy/`. Bücher, Music Assistant und «Sofort schauen» lassen sich später dazunehmen.

## Adressen

So erreicht ihr die Oberflächen nach dem Start, jeweils unter `http://<rechner>:<port>`:

| Programm | Port | Programm | Port |
|---|---|---|---|
| Jellyfin | 30013 | Navidrome | 30043 |
| Seerr | 30357 | SoulSync | 30360 |
| Sonarr | 30113 | slskd | 5030 |
| Radarr | 7878 | AudioMuse | 30431 |
| Lidarr | 30071 | Dispatcharr | 9191 |
| Prowlarr | 9696 | Medienwunsch | 30370 (`/app`) |
| SABnzbd | 8090 | Audiobookshelf | 30383 |
| qBittorrent | 8080 | Shelfmark | 30384 |

## Was wir gelernt haben

- Alle *arr und Downloader sehen denselben `/data`-Ordner, sonst wird kopiert statt verschoben.
- SQLite-Datenbanken gehören auf die lokale Platte, nicht auf NFS.
- qBittorrent, Prowlarr und slskd laufen mit `network_mode: service:gluetun`, also nur durchs VPN.

## Zusätze

- Nvidia: `-f stacks/jellyfin/compose.yaml -f stacks/jellyfin/compose.gpu.yaml`
- Sofort schauen: zusätzlich `compose.sofort.yaml`. AltMount wird in `${CONFIG_DIR}/altmount/config.yaml`
  eingerichtet: Usenet-Anbieter, `mount_type rclone`, `mount_path /srv/sofort/laufwerk`,
  `import.import_strategy SYMLINK`, `import.import_dir /srv/sofort/eingang`, `sabnzbd.enabled true`.
- `musicassistant` braucht ein macvlan-Netz (Netzkarte und Adressen anpassen):

  ```sh
  docker network create -d macvlan --subnet=192.168.1.0/24 --gateway=192.168.1.1 -o parent=eth0 musicassistant-macvlan
  ```

## Live TV

Dispatcharr liest Senderlisten und Programmdaten aus `${CONFIG_DIR}/senderlisten`. `stacks/dispatcharr/beispiel.m3u`
zeigt das Format. Quellen sind keine dabei. In Jellyfin wird Dispatcharr als HDHomeRun-Tuner eingetragen.

## Nicht enthalten

Unsere iOS- und tvOS-Apps, Anmeldedienst, Überwachung und Sicherung.

## Lizenz

[MIT](LICENSE). Die eingebundenen Programme haben ihre eigenen Lizenzen.
