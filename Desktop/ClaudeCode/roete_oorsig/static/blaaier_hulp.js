// Browser help (services/geocoding.py, "Browser help"): when Nominatim refuses
// the server (it blocks Render's shared addresses), this browser asks Nominatim
// itself and sends the answers to the server.  Used by index.html and kaart.html.
const BlaaierHulp = (function () {
  const SLEUTEL = 'roete-oorsig:nominatim-laaste';

  // fetch() that gives up after ms (default 10 s)
  function haal(url, opsies, ms) {
    const beheer = new AbortController();
    const klok = setTimeout(() => beheer.abort(), ms || 10000);
    return fetch(url, Object.assign({signal: beheer.signal}, opsies))
      .finally(() => clearTimeout(klok));
  }

  // GET a Nominatim URL at least spasieringMs after this tab's previous call.
  // Nominatim allows one request a second; the time is kept across pages, so
  // the form's searches and the route samples on the map page never crowd.
  async function nominatim(url, spasieringMs) {
    let laaste = 0;
    try { laaste = Number(sessionStorage.getItem(SLEUTEL)) || 0; } catch (e) {}
    const wag = laaste + spasieringMs - Date.now();
    if (wag > 0) await new Promise(r => setTimeout(r, wag));
    try { sessionStorage.setItem(SLEUTEL, String(Date.now())); } catch (e) {}
    return haal(url);
  }

  return {haal, nominatim};
})();
