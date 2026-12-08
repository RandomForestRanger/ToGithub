import re
import math
import time
import threading
import contextlib
import contextvars
import requests
import logging
from config import USER_AGENT
from services import kas

logger = logging.getLogger(__name__)

NOMINATIM_URL = "https://nominatim.openstreetmap.org"
HEADERS = {"User-Agent": USER_AGENT}

# Restrict place search to South Africa and its road-trip neighbours; without
# this "Worcester", "Middelburg" and "Wellington" resolve to the USA, the
# Netherlands and New Zealand.
SOEK_LANDE = "za,na,bw,ls,sz,zw,mz"
# Box around those countries; coordinates the visitor's browser sends must lie inside it.
SOEK_GEBIED = {"lat": (-35.5, -8.0), "lon": (11.0, 41.5)}

# The exact queries, shared with the visitor's browser (see "Browser help" below)
# so both sides ask Nominatim the same question.
SOEK_PARAMS      = {"format": "json", "limit": 1, "countrycodes": SOEK_LANDE,
                    "accept-language": "af"}
OMGEKEERD_PARAMS = {"format": "json", "accept-language": "af"}

# Nominatim usage policy: max 1 request/s.  Reverse lookups (the 20-sample loop)
# keep the wider 3 s spacing that avoided 429s in practice.
SOEK_INTERVAL_S    = 1.1
OMGEKEERD_INTERVAL_S = 3.0

# Reverse lookups are cached per grid cell of this size (~2 km): close enough
# for province / municipality / nearest town, and lets overlapping routes share.
OMGEKEERD_SEL_GRAAD = 0.02

_nominatim_slot = threading.Lock()
_laaste_oproep = [0.0]


# ---------------------------------------------------------------------------
# Browser help
#
# Nominatim can refuse this server outright: Render's free tier sends traffic
# out through IP addresses shared with many other apps, and Nominatim blocks
# (403) or throttles (429) such addresses.  While it does, the visitor's
# browser — on its own connection — does the lookups instead and sends the
# answers along (app.py, /api/hulp/...).  While Nominatim answers this server,
# nothing changes: the server looks up and caches as before.
#
# Browser answers are used for that one request only and never cached: anyone
# can send them, and the cache is shared by every visitor.
# ---------------------------------------------------------------------------

GEBLOKKEER_S = 10 * 60   # refused (403 etc., a web page instead of JSON, no connection): server skips its own calls
GESMOOR_S    = 5 * 60    # throttled or struggling (429, 5xx, timeout): server keeps trying, but the browser helps

# None until the first call answers; then the monotonic time until which the
# state holds (0 = reachable).
_toestand = {"geblokkeer_tot": None, "gesmoor_tot": None}
_blaaier_adresse = contextvars.ContextVar("blaaier_adresse", default=None)

# The latest Nominatim failure, shown on /api/stand.
laaste_fout = {}


def _onthou_uitslag(fout=None, resp=None):
    """
    Record what Nominatim's latest answer to this server says about access.
    Only a JSON answer counts as reachable: on Render, Nominatim answered
    "200 OK" with a web page instead (2026-12-07), so a status code alone says
    nothing.
    """
    nou = time.monotonic()
    if fout is None:
        _toestand["geblokkeer_tot"] = _toestand["gesmoor_tot"] = 0
        return
    resp = resp if resp is not None else getattr(fout, "response", None)
    status = getattr(resp, "status_code", None)
    lyf = " ".join((getattr(resp, "text", "") or "").split())[:200]
    laaste_fout.clear()
    laaste_fout.update(tyd=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), status=status,
                       rede=lyf or f"{type(fout).__name__}: {fout}"[:200])
    if status == 429 or (status or 0) >= 500 or isinstance(fout, requests.Timeout):
        _toestand["gesmoor_tot"] = nou + GESMOOR_S
    else:
        _toestand["geblokkeer_tot"] = nou + GEBLOKKEER_S
        logger.warning("Nominatim weier hierdie bediener (%s: %s): die blaaier help vir %d min",
                       status or type(fout).__name__, laaste_fout["rede"][:80], GEBLOKKEER_S // 60)


def _is_geblokkeer():
    """True while Nominatim is known to refuse this server (no network call)."""
    tot = _toestand["geblokkeer_tot"]
    return bool(tot) and time.monotonic() < tot


def nominatim_hulp_nodig():
    """
    True if the visitor's browser should do the Nominatim lookups because
    Nominatim refuses or throttles this server.  When nothing is known yet (or
    an earlier block may have lifted), asks Nominatim's cheap status page once.
    """
    nou = time.monotonic()
    tye = [t for t in _toestand.values() if t is not None]
    if not tye or (max(tye) and nou >= max(tye)):
        try:
            _nominatim("status", {"format": "json"})
        except Exception:
            pass   # _nominatim has recorded what the failure means
    return any(t and time.monotonic() < t for t in _toestand.values())


def nominatim_stand():
    """'bereikbaar', 'geblokkeer', 'gesmoor' or 'onbekend' (no network call)."""
    nou = time.monotonic()
    if _is_geblokkeer():
        return "geblokkeer"
    if _toestand["gesmoor_tot"] and nou < _toestand["gesmoor_tot"]:
        return "gesmoor"
    return "onbekend" if _toestand["geblokkeer_tot"] is None else "bereikbaar"


def lees_koord(teks):
    """'lat,lon' from the visitor's browser → (lat, lon) inside SOEK_GEBIED, else None."""
    try:
        lat, lon = (float(d) for d in str(teks).split(","))
    except (TypeError, ValueError):
        return None
    (lat_min, lat_maks), (lon_min, lon_maks) = SOEK_GEBIED["lat"], SOEK_GEBIED["lon"]
    if lat_min <= lat <= lat_maks and lon_min <= lon <= lon_maks:
        return lat, lon
    return None


def skoon_adresse(rou, maks=60):
    """
    Nominatim `address` dicts from the visitor's browser, keyed by reverse-cache
    cell: keep only string fields of sensible size; anything else is dropped.
    """
    if not isinstance(rou, dict):
        return {}
    skoon = {}
    for sleutel, adres in list(rou.items())[:maks]:
        if not (isinstance(sleutel, str) and len(sleutel) <= 40 and isinstance(adres, dict)):
            continue
        skoon[sleutel] = {str(k)[:40]: v[:200] for k, v in list(adres.items())[:40]
                          if isinstance(v, str)}
    return skoon


@contextlib.contextmanager
def blaaier_adresse(adresse):
    """Within this block, reverse lookups use these browser answers (cell → address) before the network."""
    teken = _blaaier_adresse.set(adresse or None)
    try:
        yield
    finally:
        _blaaier_adresse.reset(teken)


def _nominatim(pad, params, interval_s=SOEK_INTERVAL_S):
    """
    GET a Nominatim endpoint, waiting first so that consecutive *network* calls
    are at least interval_s apart (cache hits never reach here, so they never
    wait).  Raises for HTTP errors and non-JSON answers; returns the parsed
    JSON.  Every answer (or failure to get one) updates the browser-help state.
    """
    with _nominatim_slot:
        wag = _laaste_oproep[0] + interval_s - time.monotonic()
        if wag > 0:
            time.sleep(wag)
        try:
            resp = requests.get(f"{NOMINATIM_URL}/{pad}", params=params,
                                headers={**HEADERS, "Accept-Language": "af"}, timeout=10)
        except requests.RequestException as e:
            _onthou_uitslag(e)
            raise
        finally:
            _laaste_oproep[0] = time.monotonic()
    try:
        resp.raise_for_status()
        data = resp.json()
    except ValueError as e:   # requests' JSONDecodeError is a ValueError too
        _onthou_uitslag(e, resp)
        raise
    except requests.HTTPError as e:
        _onthou_uitslag(e, resp)
        raise
    _onthou_uitslag()
    return data

AFRIKAANS_KORREKSIES = {
    "Cape Town": "Kaapstad",
    "Somerset West": "Somerset-Wes",
    "George": "George",
    "Johannesburg": "Johannesburg",
    "Pretoria": "Pretoria",
    "Stellenbosch": "Stellenbosch",
    "Paarl": "Paarl",
    "Worcester": "Worcester",
    "Mossel Bay": "Mosselbaai",
    "Knysna": "Knysna",
    "Port Elizabeth": "Gqeberha",
    "Gqeberha": "Gqeberha",
    "East London": "Oos-Londen",
    "Bloemfontein": "Bloemfontein",
    "Durban": "Durban",
    "Pietermaritzburg": "Pietermaritzburg",
    "Beaufort West": "Beaufort-Wes",
    "Caledon": "Caledon",
    "Swellendam": "Swellendam",
    "Oudtshoorn": "Oudtshoorn",
    "De Doorns": "De Doorns",
    "Hex River": "Hexrivier",
    "Three Sisters": "Drie Susters",
    "Touws River": "Touwsrivier",
    "Matjiesfontein": "Matjiesfontein",
    "Salt River": "Soutrivier",
}


# Whole-word, case-insensitive; longest names first so "Hex River" wins over any shorter key.
_KORREKSIE_PATROON = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(AFRIKAANS_KORREKSIES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_KORREKSIE_OPSOEK = {k.lower(): v for k, v in AFRIKAANS_KORREKSIES.items()}


def pas_korreksies_toe(naam):
    return _KORREKSIE_PATROON.sub(lambda m: _KORREKSIE_OPSOEK[m.group(0).lower()], naam)


def _geocode_sleutel(plek):
    return f"{' '.join(plek.lower().split())}|{SOEK_LANDE}"


def plekke_vir_blaaier(plekke):
    """
    The place names the visitor's browser should look up before submitting:
    none while Nominatim answers this server, otherwise those not cached.
    """
    if not nominatim_hulp_nodig():
        return []
    return [p for p in dict.fromkeys(plekke) if not kas.kry("geocode", _geocode_sleutel(p))]


def geocodeer(plek, blaaier_koord=None):
    """
    Resolve a place name to (lat, lon). Cached.  On a cache miss, coordinates
    the visitor's browser found (blaaier_koord, see "Browser help") are used as
    they are, uncached; otherwise Nominatim is asked, retrying once after 2 s.
    """
    sleutel = _geocode_sleutel(plek)
    gekas = kas.kry("geocode", sleutel)
    if gekas:
        return tuple(gekas)
    if blaaier_koord:
        return tuple(blaaier_koord)
    for poging in range(2):
        if _is_geblokkeer():
            break
        try:
            results = _nominatim("search", {**SOEK_PARAMS, "q": plek})
            if results:
                koord = (float(results[0]["lat"]), float(results[0]["lon"]))
                kas.stoor("geocode", sleutel, koord)
                return koord
        except Exception as e:
            logger.warning("Geocoding poging %d misluk vir '%s': %s", poging + 1, plek, e)
        if poging == 0:
            time.sleep(2)
    logger.error("Geocoding finaal misluk vir '%s'", plek)
    return None


def geocodeer_naby(plek, lat, lon, radius_graad=0.4):
    """
    Resolve a place name to (lat, lon), searching only within ±radius_graad of
    a known point (~45 km) so that a common name like "Richmond" finds the town
    on the route, not its namesake in another province.  Returns None if not
    found or on failure.  Cached per name and 0.1° cell, including "not found"
    (a definite answer); failures are not cached.
    """
    sleutel = f"{plek.lower()}|{math.floor(lat * 10)},{math.floor(lon * 10)}"
    gekas = kas.kry("geocode_naby", sleutel)
    if gekas is not None:
        return tuple(gekas["koord"]) if gekas["koord"] else None
    if _is_geblokkeer():
        return None
    try:
        results = _nominatim("search", {
            "q": plek, "format": "json", "limit": 1,
            "countrycodes": SOEK_LANDE, "bounded": 1,
            # settlements only: "Gariep Dam" must find the town, not the
            # reservoir whose centre lies 30 km away in the middle of the lake
            "featureType": "settlement",
            "viewbox": f"{lon - radius_graad},{lat + radius_graad},"
                       f"{lon + radius_graad},{lat - radius_graad}",
        })
    except Exception as e:
        logger.warning("Naby-geocoding misluk vir '%s': %s", plek, e)
        return None
    koord = (float(results[0]["lat"]), float(results[0]["lon"])) if results else None
    kas.stoor("geocode_naby", sleutel, {"koord": koord})
    return koord


def _is_distrik(naam):
    """Return True if the name is a district municipality.
    Catches both English ('District Municipality') and Afrikaans variants
    ('Distriksmunisipaliteit', 'Distrikmunisipaliteit', bare 'Distrik').
    """
    lower = naam.lower()
    return (
        "district municipality" in lower
        or "distriksmunisipaliteit" in lower
        or "distrikmunisipaliteit" in lower
        or " distrik" in lower
        or lower.startswith("distrik")
    )


def _is_nedersetting(naam):
    """Return True if the name looks like an actual settlement, not an admin area."""
    lower = naam.lower()
    return not any(k in lower for k in (
        "municipality", "metropolitan", "district", "local council",
        "munisipaliteit", "metropolitaans", "distrik",
    ))


def _is_muni_naam(naam):
    """Return True if the name looks like a local or metro municipality (not a district)."""
    lower = naam.lower()
    return (
        ("municipality" in lower or "munisipaliteit" in lower)
        and not _is_distrik(naam)
    )


# SA ward names in OSM follow "<Municipality> Ward <n>" (e.g. "Drakenstein Ward 25").
_WYK_PATROON = re.compile(r"^(.*\S)\s+(?:Ward|Wyk)\s+\d+$", re.IGNORECASE)


def _munisipaliteit_uit_adres(address):
    """
    Extract the local or metropolitan municipality from a Nominatim address dict.
    Returns "Onbekend" if none can be determined.

      Phase 1 — known fields (municipality, city_district, county) for a name
                containing "municipality"/"munisipaliteit" that is not a district.
      Phase 2 — the same test on every address value.
      Phase 3 — metro by elimination: `county` is admin_level 6, which in SA is
                either a district or a metro.  A non-district county is therefore
                a metro, even when its name lacks the word "municipality"
                ("Stad Kaapstad", "City of Tshwane", "eThekwini").
      Phase 4 — ward fallback: Nominatim sometimes omits the local municipality
                entirely but keeps the ward ("Drakenstein Ward 25").  The ward
                prefix names the municipality; metros were caught in phase 3, so
                it is reported as "<naam> Local Municipality" to match the names
                Nominatim returns elsewhere along the route.
    """
    for veld in ("municipality", "city_district", "county"):
        waarde = address.get(veld, "").strip()
        if waarde and _is_muni_naam(waarde):
            return waarde

    for waarde in address.values():
        if isinstance(waarde, str) and _is_muni_naam(waarde.strip()):
            return waarde.strip()

    county = address.get("county", "").strip()
    if county and not _is_distrik(county):
        return county

    for waarde in address.values():
        if isinstance(waarde, str):
            m = _WYK_PATROON.match(waarde.strip())
            if m:
                naam = m.group(1)
                if naam.lower().startswith(("city of", "stad ")):
                    return naam
                return f"{naam} Local Municipality"

    return "Onbekend"


def omgekeerde_sleutel(lat, lon):
    """Reverse-cache cell of (lat, lon)."""
    return f"{math.floor(lat / OMGEKEERD_SEL_GRAAD)},{math.floor(lon / OMGEKEERD_SEL_GRAAD)}"


def selle_vir_blaaier(punte):
    """
    The reverse lookups the visitor's browser should do for these (lat, lon)
    points: none while Nominatim answers this server, otherwise one point per
    uncached cell, as [{"sleutel", "lat", "lon"}].
    """
    if not nominatim_hulp_nodig():
        return []
    selle = {}
    for lat, lon in punte:
        sleutel = omgekeerde_sleutel(lat, lon)
        if sleutel not in selle and kas.kry("omgekeerd", sleutel) is None:
            selle[sleutel] = {"sleutel": sleutel, "lat": lat, "lon": lon}
    return list(selle.values())


def _omgekeerde_adres(lat, lon):
    """
    Raw Nominatim reverse `address` dict for (lat, lon), cached per
    OMGEKEERD_SEL_GRAAD cell.  The raw address is cached (not the derived
    province/municipality), so changes to the derivation apply to cached data.
    On a cache miss the browser's answer for the cell is used if there is one
    (uncached, see "Browser help").  Retries with backoff on 429.  Returns None
    on failure (not cached).
    """
    sleutel = omgekeerde_sleutel(lat, lon)
    gekas = kas.kry("omgekeerd", sleutel)
    if gekas is not None:
        return gekas
    blaaier = (_blaaier_adresse.get() or {}).get(sleutel)
    if blaaier is not None:
        return blaaier
    if _is_geblokkeer():
        return None
    for poging in range(3):
        try:
            address = _nominatim("reverse", {"lat": lat, "lon": lon, "format": "json"},
                                 OMGEKEERD_INTERVAL_S).get("address", {})
            kas.stoor("omgekeerd", sleutel, address)
            return address
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 429:
                wag = 10 * (poging + 1)
                logger.warning("Nominatim 429, wag %ds (poging %d)…", wag, poging + 1)
                time.sleep(wag)
            else:
                logger.exception("Area lookup misluk vir (%s, %s): %s", lat, lon, e)
                return None
        except Exception as e:
            logger.exception("Area lookup misluk vir (%s, %s): %s", lat, lon, e)
            return None
    return None


def reverse_areas(lat, lon):
    """Reverse geocode → (provinsie, munisipaliteit, dorpnaam, dorptipe).
    All four fields come from a single (cached) Nominatim call.

    SA OSM admin-level structure:
      admin_level=4  → province            → address.state
      admin_level=6  → district OR metro   → address.county
      admin_level=7  → local municipality  → address.municipality OR
                                             address.city_district OR
                                             other fields (varies by area)

    Local municipalities land in different address fields depending on how each
    area's OSM data is structured, and metros often lack the word "municipality";
    see _munisipaliteit_uit_adres for the four-phase search."""
    address = _omgekeerde_adres(lat, lon)
    if address is None:
        return "Onbekend", "Onbekend", "", ""

    provinsie = address.get("state", "Onbekend")
    munisipaliteit = _munisipaliteit_uit_adres(address)
    logger.info("Muni (%.4f,%.4f): %s | adres-velde: %s",
                lat, lon, munisipaliteit,
                {k: v for k, v in address.items()
                 if k in ("municipality", "city_district", "county", "suburb", "state")})

    # Town name: skip any value that looks like an admin-area name
    dorpnaam, dorptipe = "", ""
    for tipe in ("city", "town", "village", "hamlet"):
        kandidaat = address.get(tipe, "")
        if kandidaat and _is_nedersetting(kandidaat):
            dorpnaam = pas_korreksies_toe(kandidaat)
            dorptipe = tipe
            break

    return provinsie, munisipaliteit, dorpnaam, dorptipe
