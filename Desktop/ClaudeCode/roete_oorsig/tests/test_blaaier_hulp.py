"""
Browser help (services/geocoding.py, "Browser help"): when Nominatim refuses
the server, the visitor's browser looks places up and the server uses its
answers, uncached.  Network calls are mocked; the cache is a temporary file.
"""
import os
import json
import tempfile
import unittest
from unittest import mock

import requests

from services import kas, geocoding


def _antwoord(status, data=None, html=None):
    resp = mock.Mock(status_code=status, text=html or "")
    if html is not None:   # a web page where JSON was expected
        resp.json.side_effect = json.JSONDecodeError("Expecting value", "\n" + html, 1)
    else:
        resp.json.return_value = data
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{status} Error", response=resp)
    else:
        resp.raise_for_status.return_value = None
    return resp


class BasisToets(unittest.TestCase):
    def setUp(self):
        self.gids = tempfile.TemporaryDirectory()
        self.addCleanup(self.gids.cleanup)
        for naam, waarde in (("DB_PAD", os.path.join(self.gids.name, "kas.db")),
                             ("SAAD_PAD", os.path.join(self.gids.name, "geen.db.gz"))):
            patcher = mock.patch.object(kas, naam, waarde)
            patcher.start()
            self.addCleanup(patcher.stop)
        kas._plaaslik.con = None
        self.addCleanup(lambda: setattr(kas._plaaslik, "con", None))
        geocoding._toestand.update(geblokkeer_tot=None, gesmoor_tot=None)
        geocoding._laaste_oproep[0] = 0.0
        slaap = mock.patch("time.sleep")
        slaap.start()
        self.addCleanup(slaap.stop)

    def kry(self, *antwoorde):
        patcher = mock.patch.object(geocoding.requests, "get", side_effect=list(antwoorde))
        self.addCleanup(patcher.stop)
        return patcher.start()


class ToestandToetse(BasisToets):
    def test_403_beteken_geblokkeer_en_hulp(self):
        get = self.kry(_antwoord(403))
        self.assertTrue(geocoding.nominatim_hulp_nodig())
        self.assertEqual(geocoding.nominatim_stand(), "geblokkeer")
        self.assertEqual(get.call_count, 1)

    def test_geen_verbinding_beteken_geblokkeer(self):
        self.kry(requests.ConnectionError("weg"))
        self.assertTrue(geocoding.nominatim_hulp_nodig())
        self.assertEqual(geocoding.nominatim_stand(), "geblokkeer")

    def test_bereikbaar_vra_net_een_keer(self):
        get = self.kry(_antwoord(200, {"status": 0}))
        self.assertFalse(geocoding.nominatim_hulp_nodig())
        self.assertFalse(geocoding.nominatim_hulp_nodig())
        self.assertEqual(get.call_count, 1)
        self.assertEqual(geocoding.nominatim_stand(), "bereikbaar")

    def test_webblad_met_200_is_geblokkeer(self):
        # What Render got on 2026-12-07: "200 OK" with a web page instead of JSON
        self.kry(_antwoord(200, html="<html><title>Access blocked</title></html>"))
        self.assertTrue(geocoding.nominatim_hulp_nodig())
        self.assertEqual(geocoding.nominatim_stand(), "geblokkeer")
        self.assertEqual(geocoding.laaste_fout["status"], 200)
        self.assertIn("Access blocked", geocoding.laaste_fout["rede"])

    def test_webblad_by_soektog_laat_blaaier_help(self):
        get = self.kry(_antwoord(200, html="<html>nee</html>"))
        self.assertIsNone(geocoding.geocodeer("Mosselbaai"))
        self.assertEqual(get.call_count, 1)   # no second try: refused, not flaky
        self.assertTrue(geocoding.nominatim_hulp_nodig())

    def test_bedienerfout_help_maar_bediener_probeer_steeds(self):
        self.kry(_antwoord(502))
        self.assertTrue(geocoding.nominatim_hulp_nodig())
        self.assertEqual(geocoding.nominatim_stand(), "gesmoor")

    def test_429_help_maar_bediener_probeer_steeds(self):
        self.kry(_antwoord(429))
        self.assertTrue(geocoding.nominatim_hulp_nodig())
        self.assertEqual(geocoding.nominatim_stand(), "gesmoor")
        self.assertFalse(geocoding._is_geblokkeer())


class PlekToetse(BasisToets):
    def test_net_ongekaste_plekke_vir_blaaier(self):
        kas.stoor("geocode", geocoding._geocode_sleutel("Kaapstad"), [-33.9, 18.4])
        self.kry(_antwoord(403))
        self.assertEqual(geocoding.plekke_vir_blaaier(["Kaapstad", "Mosselbaai", "Mosselbaai"]),
                         ["Mosselbaai"])

    def test_niks_vir_blaaier_as_bediener_self_kan(self):
        self.kry(_antwoord(200, {"status": 0}))
        self.assertEqual(geocoding.plekke_vir_blaaier(["Mosselbaai"]), [])

    def test_blaaier_koord_gebruik_maar_nie_gekas(self):
        get = self.kry()
        self.assertEqual(geocoding.geocodeer("Mosselbaai", (-34.18, 22.15)), (-34.18, 22.15))
        get.assert_not_called()
        self.assertIsNone(kas.kry("geocode", geocoding._geocode_sleutel("Mosselbaai")))

    def test_kas_wen_bo_blaaier(self):
        kas.stoor("geocode", geocoding._geocode_sleutel("George"), [-33.96, 22.46])
        self.assertEqual(geocoding.geocodeer("George", (-20.0, 30.0)), (-33.96, 22.46))

    def test_geblokkeer_sonder_blaaier_vra_nie_weer_nie(self):
        get = self.kry(_antwoord(403))
        geocoding.nominatim_hulp_nodig()
        self.assertIsNone(geocoding.geocodeer("Fransmanshoek"))
        self.assertEqual(get.call_count, 1)   # only the status probe

    def test_bediener_soek_en_kas_soos_voorheen(self):
        self.kry(_antwoord(200, [{"lat": "-34.1832022", "lon": "22.1536248"}]))
        self.assertEqual(geocoding.geocodeer("Mosselbaai"), (-34.1832022, 22.1536248))
        self.assertIsNotNone(kas.kry("geocode", geocoding._geocode_sleutel("Mosselbaai")))


class OmgekeerdToetse(BasisToets):
    ADRES = {"state": "Wes-Kaap", "county": "Garden Route District Municipality",
             "municipality": "Mossel Bay Local Municipality", "town": "Mossel Bay"}

    def test_blaaier_adres_gebruik_maar_nie_gekas(self):
        get = self.kry()
        sleutel = geocoding.omgekeerde_sleutel(-34.18, 22.15)
        with geocoding.blaaier_adresse({sleutel: self.ADRES}):
            uitslag = geocoding.reverse_areas(-34.18, 22.15)
        self.assertEqual(uitslag, ("Wes-Kaap", "Mossel Bay Local Municipality", "Mosselbaai", "town"))
        get.assert_not_called()
        self.assertIsNone(kas.kry("omgekeerd", sleutel))

    def test_selle_een_punt_per_ongekaste_sel(self):
        self.kry(_antwoord(403))
        gekas = geocoding.omgekeerde_sleutel(-33.0, 20.0)
        kas.stoor("omgekeerd", gekas, self.ADRES)
        punte = [(-34.185, 22.155), (-34.189, 22.159), (-33.0, 20.0)]   # first two: same cell
        self.assertEqual([s["sleutel"] for s in geocoding.selle_vir_blaaier(punte)],
                         [geocoding.omgekeerde_sleutel(-34.185, 22.155)])

    def test_geblokkeer_sonder_blaaier_is_onbekend(self):
        get = self.kry(_antwoord(403))
        geocoding.nominatim_hulp_nodig()
        self.assertEqual(geocoding.reverse_areas(-34.18, 22.15), ("Onbekend", "Onbekend", "", ""))
        self.assertEqual(get.call_count, 1)


class InsetToetse(unittest.TestCase):
    def test_lees_koord(self):
        self.assertEqual(geocoding.lees_koord("-34.1832022,22.1536248"), (-34.1832022, 22.1536248))
        self.assertIsNone(geocoding.lees_koord("51.5,-0.1"))   # London: outside the search area
        self.assertIsNone(geocoding.lees_koord("nonsens"))
        self.assertIsNone(geocoding.lees_koord(""))

    def test_skoon_adresse(self):
        rou = {"1,2": {"state": "Wes-Kaap", "x": 5, "lys": ["a"]}, "3,4": "nie 'n dict nie", 7: {}}
        self.assertEqual(geocoding.skoon_adresse(rou), {"1,2": {"state": "Wes-Kaap"}})
        self.assertEqual(geocoding.skoon_adresse(["lys"]), {})
        self.assertEqual(geocoding.skoon_adresse(None), {})


if __name__ == "__main__":
    unittest.main()
