# Media Stack: Filme, Serien, Live TV, Musik und «Entdecken»

Vorlage aus einem Heimserver (eine Docker-VM, Medien auf einem NAS). Kein Ein-Klick-Paket, sondern etwas zum
Abschauen und Anpassen. Nutzt Quellen und Downloader nur für Inhalte, die ihr nutzen dürft.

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

```mermaid
flowchart LR
  U((Ihr))

  subgraph schauen[Schauen und Hören]
    JF[Jellyfin]
    ND[Navidrome]
  end

  subgraph wuensche[Wünschen und Entdecken]
    MW[Medienwunsch]
    SE[Seerr]
  end

  subgraph holen[Beschaffen]
    AR[Sonarr / Radarr]
    PR[Prowlarr]
    DL[SABnzbd / qBittorrent]
    SS[SoulSync]
    SL[slskd]
  end

  DATA[("/data")]
  DI[Dispatcharr]
  AM[AudioMuse]

  U --> JF & ND
  U --> MW & SE
  MW -- "Filme, Serien" --> SE
  MW -- Musik --> SS
  MW -- Empfehlungen --> JF
  MW <--> ND
  MW -- "ähnliche Songs" --> AM
  SE --> AR
  AR -- suchen --> PR
  AR -- laden --> DL
  SS --> SL
  DL & SL --> DATA
  DATA --> JF & ND
  DI -- "Live TV" --> JF
```

Downloader, Prowlarr und slskd laufen durchs VPN (Gluetun). Bücher und «Sofort schauen» sind im Bild weggelassen.

## Medienwunsch

Eigener kleiner Python-Dienst, der alles zusammenbindet:

- **Musik:** Reinhören, Sender, Wochenmix, Wünschen. Fehlende Songs gehen an SoulSync.
  Auch per iPhone-Kurzbefehl nach Shazam: `POST /wunsch`.
- **Filme und Serien:** persönliche Empfehlungen als Jellyfin-Playlists und eine Seite «Entdecken» in Jellyfin-Web.
  Wünsche gehen an Seerr.
- **Bücher:** dasselbe für Audiobookshelf und Shelfmark.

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

## Start

1. `cp .env.example .env` und ausfüllen. Ordner unter `DATA_DIR` und `CONFIG_DIR` anlegen, Besitzer `PUID:PGID`.
2. Netze anlegen:
   ```sh
   docker network create proxy
   docker network create sofort
   ```
3. Stacks einzeln starten, immer mit der gemeinsamen `.env`:
   ```sh
   docker compose --env-file .env -f stacks/jellyfin/compose.yaml up -d
   ```
   Reihenfolge: Downloader, *arr, Jellyfin/Navidrome, SoulSync und AudioMuse, zuletzt `medienwunsch`
   (es braucht das Netz von AudioMuse) und Live TV.
4. In jeder Oberfläche die Verbindungen und API-Schlüssel setzen.
5. `example.com` und `192.168.1.10` suchen und durch eure Werte ersetzen. Proxy-Beispiel: `stacks/proxy/`.

## Was wir gelernt haben

- Alle *arr und Downloader sehen denselben `/data`-Ordner, sonst wird kopiert statt verschoben.
- SQLite-Datenbanken gehören auf die lokale Platte, nicht auf NFS.
- Downloader laufen mit `network_mode: service:gluetun`, also nur durchs VPN.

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

## Lizenz

MIT, siehe `LICENSE`. Die eingebundenen Programme haben ihre eigenen Lizenzen.

## Nicht enthalten

Unsere iOS- und tvOS-Apps, Anmeldedienst, Überwachung und Sicherung.
