(() => {
  if (window.__filmwunsch) return;
  window.__filmwunsch = true;
  const BASIS = location.port ? `${location.protocol}//${location.hostname}:30370` : location.origin;
  const STATUS = { neu: '', angefragt: 'Gewünscht', vorhanden: 'Schon da' };

  const css = `
  .fw-seite { position: fixed; inset: 0; z-index: 1100; overflow-y: auto; background: #101010; color: #eee;
    font-family: inherit; padding: 0 0 4em; -webkit-overflow-scrolling: touch; }
  .fw-kopf { position: sticky; top: 0; z-index: 2; display: flex; gap: .8em; align-items: center;
    padding: max(.8em, env(safe-area-inset-top)) 1em .8em; background: rgba(16,16,16,.96); border-bottom: 1px solid #222; }
  .fw-kopf h1 { font-size: 1.4em; margin: 0; white-space: nowrap; font-weight: 600; }
  .fw-kopf form { flex: 1; display: flex; min-width: 0; }
  .fw-kopf input { flex: 1; min-width: 0; font: inherit; font-size: 1em; padding: .55em .8em; border-radius: 8px;
    border: 1px solid #333; background: #1c1c1c; color: #eee; }
  .fw-zu { background: none; border: 0; color: #eee; font-size: 1.8em; cursor: pointer; padding: 0 .2em; line-height: 1; }
  .fw-reihe { margin: 1.4em 0 0; }
  .fw-reihe h2 { font-size: 1.15em; margin: 0 1em .5em; font-weight: 600; }
  .fw-band { display: flex; gap: .8em; overflow-x: auto; padding: 0 1em .4em; scroll-snap-type: x proximity; }
  .fw-karte { flex: 0 0 9.5em; scroll-snap-align: start; display: flex; flex-direction: column; }
  .fw-bild { position: relative; aspect-ratio: 2/3; border-radius: 8px; overflow: hidden; background: #222; cursor: pointer; }
  .fw-bild img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .fw-marke { position: absolute; top: .4em; left: .4em; font-size: .72em; padding: .15em .5em; border-radius: 99px;
    background: rgba(0,0,0,.75); }
  .fw-marke.vorhanden { background: #2e7d32; } .fw-marke.angefragt { background: #8a6d00; }
  .fw-weg { position: absolute; top: .3em; right: .3em; width: 1.7em; height: 1.7em; border-radius: 50%; border: 0;
    background: rgba(0,0,0,.6); color: #ddd; cursor: pointer; font-size: .85em; }
  .fw-titel { font-size: .9em; margin: .4em 0 0; line-height: 1.25; min-height: 2.5em; display: -webkit-box;
    -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .fw-jahr { font-size: .78em; color: #999; min-height: 1.25em; }
  .fw-aktion { margin-top: .45em; width: 100%; font: inherit; font-size: .8em; padding: .35em; border-radius: 6px;
    cursor: pointer; background: rgba(255,255,255,.06); color: #4fc3f7; border: 1px solid rgba(79,195,247,.45);
    transition: background .15s, color .15s; }
  .fw-aktion:hover:not(:disabled) { background: #00a4dc; color: #fff; border-color: #00a4dc; }
  .fw-aktion.zweit { background: transparent; color: #aaa; border-color: #333; }
  .fw-aktion:disabled { opacity: .6; cursor: default; }
  .fw-hinweis { margin: 2em 1em; color: #aaa; }
  .fw-umschalter { display: flex; margin: 1em 1em 0; background: #1c1c1c; border-radius: 10px; padding: 3px; max-width: 32em; }
  .fw-umschalter button { flex: 1; font: inherit; padding: .5em; border: 0; border-radius: 8px; background: none;
    color: #999; cursor: pointer; }
  .fw-umschalter button.an { background: #333; color: #fff; }
  .fw-chips { display: flex; gap: .5em; overflow-x: auto; padding: .8em 1em 0; scrollbar-width: none; }
  .fw-chips::-webkit-scrollbar { display: none; }
  .fw-chip { flex: 0 0 auto; font: inherit; font-size: .88em; padding: .4em .9em; border-radius: 99px; cursor: pointer;
    border: 1px solid #3a3a3a; background: transparent; color: #bbb; white-space: nowrap; }
  .fw-chip.an { background: #eee; color: #111; border-color: #eee; }
  .fw-chips.klein .fw-chip { font-size: .8em; padding: .3em .8em; }
  .fw-mehr { flex: 0 0 7em; align-self: center; font: inherit; font-size: .85em; padding: .6em; border-radius: 8px;
    border: 1px solid #333; background: #1c1c1c; color: #ccc; cursor: pointer; }
  .fw-meldung { position: fixed; left: 50%; bottom: 2em; transform: translateX(-50%); z-index: 1200; background: #333;
    color: #fff; padding: .7em 1.1em; border-radius: 8px; max-width: 90vw; }`;
  const stil = document.createElement('style');
  stil.textContent = css;
  document.head.appendChild(stil);

  const el = (tag, attr = {}, ...kinder) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attr)) {
      if (k === 'on') for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
      else if (k === 'text') e.textContent = v;
      else e.setAttribute(k, v);
    }
    kinder.flat().forEach(k => k && e.append(k));
    return e;
  };

  function token() {
    try { return window.ApiClient && window.ApiClient.accessToken(); } catch (e) { return null; }
  }

  async function api(pfad, daten) {
    const r = await fetch(BASIS + pfad, {
      method: daten ? 'POST' : 'GET',
      headers: Object.assign({ 'X-Jellyfin-Token': token() || '' }, daten ? { 'Content-Type': 'application/json' } : {}),
      body: daten ? JSON.stringify(daten) : undefined,
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.meldung || `Fehler ${r.status}`);
    return j;
  }

  function melden(text) {
    const m = el('div', { class: 'fw-meldung', text });
    document.body.append(m);
    setTimeout(() => m.remove(), 3500);
  }

  let seite = null, inhalt = null;

  function karte(x, reiheId) {
    const bildUrl = x.poster || (x.jellyfin_id ? `/Items/${x.jellyfin_id}/Images/Primary?maxHeight=450` : null);
    const titel = x.staffel ? `${x.titel} – Staffel ${x.staffel}` : x.titel;
    const oeffnen = () => {
      if (x.jellyfin_id && x.status === 'vorhanden' && !x.staffel) return zuJellyfin(x.jellyfin_id);
      details(x);
    };
    const k = el('div', { class: 'fw-karte' });
    const bild = el('div', { class: 'fw-bild', title: titel, on: { click: oeffnen } },
      bildUrl ? el('img', { src: bildUrl, alt: '', loading: 'lazy' }) : null,
      STATUS[x.status] && !x.staffel ? el('span', { class: `fw-marke ${x.status}`, text: STATUS[x.status] }) : null);
    if (reiheId === 'wuensche') {
      bild.append(el('button', { class: 'fw-weg', title: 'Aus «Deine Wünsche» entfernen', text: '✕', on: { click: async ev => {
        ev.stopPropagation();
        try { await api('/filme/wunsch-ausblenden', { art: x.art, tmdb: x.tmdb }); k.remove(); }
        catch (e) { melden(e.message); }
      } } }));
    } else if (x.status !== 'vorhanden' || x.staffel) {
      bild.append(el('button', { class: 'fw-weg', title: 'Nicht mein Ding', text: '✕', on: { click: async ev => {
        ev.stopPropagation();
        try { await api('/filme/ablehnen', { art: x.art, tmdb: x.tmdb, titel: x.titel }); k.remove(); melden(`«${x.titel}» kommt nicht mehr.`); }
        catch (e) { melden(e.message); }
      } } }));
    }
    k.append(bild, el('div', { class: 'fw-titel', text: titel }), el('div', { class: 'fw-jahr', text: x.jahr || '' }));
    if (x.status === 'vorhanden' && !x.staffel) {
      k.append(el('button', { class: 'fw-aktion zweit', text: 'Ansehen', on: { click: oeffnen } }));
    } else if (x.status === 'angefragt') {
      k.append(el('button', { class: 'fw-aktion zweit', text: 'Ist gewünscht', disabled: '' }));
    } else {
      const knopf = el('button', { class: 'fw-aktion', text: x.staffel ? `Staffel ${x.staffel} wünschen` : 'Wünschen' });
      knopf.addEventListener('click', async () => {
        const was = x.staffel ? `Staffel ${x.staffel} von «${x.titel}»` : x.art === 'tv' ? `«${x.titel}» (Staffel 1)` : `«${x.titel}»`;
        if (!confirm(`${was} wünschen? Es wird gleich heruntergeladen.`)) return;
        knopf.disabled = true;
        try {
          const r = await api('/filme/wunsch', { art: x.art, tmdb: x.tmdb, staffeln: x.staffel ? [x.staffel] : undefined });
          knopf.textContent = 'Ist gewünscht'; knopf.classList.add('zweit'); melden(r.meldung);
        } catch (e) { knopf.disabled = false; melden(e.message); }
      });
      k.append(knopf);
    }
    return k;
  }

  function details(x) {
    const je = window.JellyfinEnhanced && window.JellyfinEnhanced.jellyseerrMoreInfo;
    if (je && je.open) return je.open(x.tmdb, x.art);
    location.href = location.port
      ? `${location.protocol}//${location.hostname}:30357/${x.art}/${x.tmdb}`
      : `https://filmwunsch.example.com/${x.art}/${x.tmdb}`;
  }

  let ziel = null;
  function zuJellyfin(id) {
    ziel = id;
    history.back();
  }

  function reihe(titel, eintraege, id, mehr) {
    const band = el('div', { class: 'fw-band' }, eintraege.map(x => karte(x, id)));
    if (mehr) {
      let seiteNr = 1;
      const knopf = el('button', { class: 'fw-mehr', text: 'Mehr', on: { click: async () => {
        knopf.disabled = true; knopf.textContent = 'Lädt …';
        try {
          const r = await mehr(++seiteNr);
          const neu = (r.reihen[0] || {}).eintraege || [];
          neu.forEach(x => knopf.before(karte(x, id)));
          if (neu.length) { knopf.disabled = false; knopf.textContent = 'Mehr'; } else knopf.remove();
        } catch (e) { knopf.disabled = false; knopf.textContent = 'Mehr'; melden(e.message); }
      } } });
      band.append(knopf);
    }
    return el('section', { class: 'fw-reihe' }, el('h2', { text: titel }), band);
  }

  const merken = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* privat */ } };
  const gemerkt = (k, std) => { try { return JSON.parse(localStorage.getItem(k)) ?? std; } catch (e) { return std; } };
  let ansicht = gemerkt('fw-ansicht', 'fuerdich');
  const wahl = Object.assign({ art: 'movie', genre: null, zeitraum: 'alle', sprache: 'alle' }, gemerkt('fw-stoebern', {}));
  let kategorienCache = null, umschalter = null, stand = 0;

  function chips(werte, aktiv, wenn, klein) {
    return el('div', { class: 'fw-chips' + (klein ? ' klein' : '') }, werte.map(([w, text]) =>
      el('button', { class: 'fw-chip' + (String(w) === String(aktiv) ? ' an' : ''), text, on: { click: () => wenn(w) } })));
  }

  async function laden(q) {
    const nr = ++stand;
    const zeigen = (...k) => { if (nr === stand) inhalt.replaceChildren(...k); };
    umschalter.style.display = q ? 'none' : '';
    zeigen(el('p', { class: 'fw-hinweis', text: q ? 'Suche läuft …' : 'Lädt …' }));
    try {
      if (q) {
        const r = await api('/filme/suche?q=' + encodeURIComponent(q));
        zeigen(r.eintraege.length ? reihe(r.titel, r.eintraege) : el('p', { class: 'fw-hinweis', text: 'Nichts gefunden.' }));
      } else if (ansicht === 'stoebern') {
        await stoebern(nr, zeigen);
      } else {
        const r = await api('/filme/seite');
        zeigen(...(r.reihen.length ? r.reihen.map(x => reihe(x.titel, x.eintraege, x.id))
          : [el('p', { class: 'fw-hinweis', text: 'Noch keine Empfehlungen. Schau ein paar Filme oder Serien, dann lernt die Seite dazu.' })]));
      }
    } catch (e) {
      zeigen(el('p', { class: 'fw-hinweis', text: e.message }));
    }
  }

  async function stoebern(nr, zeigen) {
    kategorienCache = kategorienCache || await api('/filme/kategorien');
    const genres = kategorienCache[wahl.art] || [];
    if (!genres.some(g => String(g.id) === String(wahl.genre))) wahl.genre = genres.length ? genres[0].id : null;
    merken('fw-stoebern', wahl);
    const neu = (k, v) => { wahl[k] = v; laden(''); };
    const auswahl = el('div', {},
      chips([['movie', 'Filme'], ['tv', 'Serien']], wahl.art, v => neu('art', v)),
      chips(genres.map(g => [g.id, g.name]), wahl.genre, v => neu('genre', v)),
      el('div', { style: 'display:flex;flex-wrap:wrap' },
        chips([['alle', 'Alle Jahre'], ['neu', 'Letzte 2 Jahre']], wahl.zeitraum, v => neu('zeitraum', v), true),
        chips([['alle', 'Alle Sprachen'], ['de', 'Deutschsprachig']], wahl.sprache, v => neu('sprache', v), true)));
    zeigen(auswahl, el('p', { class: 'fw-hinweis', text: 'Lädt …' }));
    if (!wahl.genre) return;
    const abfrage = seiteNr => api(`/filme/kategorie?art=${wahl.art}&genre=${wahl.genre}&zeitraum=${wahl.zeitraum}`
      + `&sprache=${wahl.sprache}&seite=${seiteNr}`);
    const r = await abfrage(1);
    zeigen(auswahl, ...(r.reihen.length ? r.reihen.map(x => reihe(x.titel, x.eintraege, x.id, x.mehr ? abfrage : null))
      : [el('p', { class: 'fw-hinweis', text: 'In dieser Auswahl gibt es nichts. Probier «Alle Jahre» oder «Alle Sprachen».' })]));
  }

  function oeffnen() {
    if (seite) return;
    const feld = el('input', { type: 'search', placeholder: 'Wunsch, z. B. «lustiger Familienfilm für Sonntag»', enterkeyhint: 'search' });
    const form = el('form', { on: { submit: ev => { ev.preventDefault(); feld.blur(); laden(feld.value.trim()); } } }, feld);
    feld.addEventListener('search', () => { if (!feld.value) laden(''); });
    inhalt = el('div');
    const knoepfe = [['fuerdich', 'Für dich'], ['stoebern', 'Stöbern']].map(([w, text]) =>
      el('button', { class: ansicht === w ? 'an' : '', text, on: { click: () => {
        ansicht = w; merken('fw-ansicht', w);
        knoepfe.forEach(b => b.classList.toggle('an', b.textContent === text));
        feld.value = ''; laden('');
      } } }));
    umschalter = el('div', { class: 'fw-umschalter' }, knoepfe);
    seite = el('div', { class: 'fw-seite', role: 'dialog', 'aria-label': 'Entdecken' },
      el('div', { class: 'fw-kopf' }, el('h1', { text: 'Entdecken' }), form,
        el('button', { class: 'fw-zu', title: 'Schliessen', text: '×', on: { click: () => history.back() } })),
      umschalter, inhalt);
    document.body.append(seite);
    document.documentElement.style.overflow = 'hidden';
    history.pushState({ filmwunsch: true }, '');
    laden('');
  }

  function schliessen() {
    if (!seite) return;
    seite.remove(); seite = null;
    document.documentElement.style.overflow = '';
  }

  window.addEventListener('popstate', () => {
    schliessen();
    if (ziel) {
      const id = ziel;
      ziel = null;
      setTimeout(() => { location.hash = `#/details?id=${id}`; }, 50);
    }
  });
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Escape' && seite && !document.querySelector('.je-more-info-modal')) history.back();
  });

  const SYMBOL = '<svg viewBox="0 0 24 24" width="24" height="24" fill="currentColor" aria-hidden="true"><path d="M18 4l2 3h-3l-2-3h-2l2 3h-3l-2-3H8l2 3H7L5 4H4c-1.1 0-1.99.9-1.99 2L2 18c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V4h-4zm-6.75 11.25L10 18l-1.25-2.75L6 14l2.75-1.25L10 10l1.25 2.75L14 14l-2.75 1.25zm5.69-3.31L16 14l-.94-2.06L13 11l2.06-.94L16 8l.94 2.06L19 11l-2.06.94z"/></svg>';
  const sichtbar = e => e && e.getBoundingClientRect().width > 0;

  function knopfEinsetzen() {
    if (!token()) return;
    const alt = document.querySelector('.fw-knopf');
    if (alt && sichtbar(alt)) return;
    const suche = [...document.querySelectorAll('.MuiToolbar-root a[href*="search"], .MuiToolbar-root [aria-label="Suche"], .MuiToolbar-root [aria-label="Search"]')].find(sichtbar);
    const rechts = [...document.querySelectorAll('.headerRight')].find(sichtbar);
    if (!suche && !rechts) return;
    alt && alt.remove();
    const knopf = el('button', { type: 'button', title: 'Entdecken', 'aria-label': 'Entdecken', on: { click: oeffnen } });
    knopf.innerHTML = SYMBOL;
    if (suche) {
      knopf.className = suche.className.replace(/\bMui-focusVisible\b/g, '') + ' fw-knopf';
      suche.before(knopf);
    } else {
      knopf.className = 'headerButton headerButtonRight paper-icon-button-light fw-knopf';
      rechts.prepend(knopf);
    }
  }
  new MutationObserver(knopfEinsetzen).observe(document.body, { childList: true, subtree: true });
  knopfEinsetzen();
})();
