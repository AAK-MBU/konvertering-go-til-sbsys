"""`konv kontroller` — alle id'er og navne konverteringen bruger, mod SBSYS (07-12-2026).

Kun læsning. Lavet efter at SBSYS blev nulstillet: alle id'er i
``map.kodeliste`` og ``map.vaerdilistemulighed`` blev slået op FØR
nulstillingen, og et id der nu peger på noget andet, ville give sager på
den forkerte skabelon uden en eneste fejl.

Kilden er det kørslen faktisk bruger: ``map.kodeliste`` (gyldig = 1) og
``map.vaerdilistemulighed``. Afviger ``mapping/*.csv`` fra databasen, siges
det — så er ``konv mapping load`` ikke kørt efter en pull.

PERSONDATA: brugerkontrollen giver kun antal. Rapporten rummer skabelon-,
felt- og listenavne, aldrig AZ-identer eller navne på personer.
"""

from __future__ import annotations

import csv
import logging
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .hashing import maskér
from .loaders.elm import mappetype
from .mapping import TESTMAERKE
from .tilbudsfelter import FELT_LISTE, VAERDI_LISTE, TilbudsfeltKatalog

log = logging.getLogger(__name__)

OK, AFVIGER, MANGLER, FEJL, INFO = "ok", "afviger", "mangler", "fejl", "info"
DM_TYPER = ("skole", "dagtilbud", "klub", "specialskole", "specialdagtilbud", "specialklub")
KOLONNER = ["omraade", "noegle", "forventet", "fundet", "status", "bemaerkning"]


@dataclass
class Raekke:
    omraade: str
    noegle: str
    forventet: str
    fundet: str
    status: str
    bemaerkning: str = ""


def norm(t: Any) -> str:
    s = str(t or "").replace("–", "-").replace("—", "-").casefold()
    return re.sub(r"\s+", " ", s).strip()


def _id(r: dict[str, Any]) -> Any:
    return next((r[n] for n in ("Id", "id", "ID") if r.get(n) is not None), None)


def _navn(r: dict[str, Any]) -> str:
    return str(next((r[n] for n in ("Navn", "navn", "Titel", "vaerdiMulighed")
                     if r.get(n) is not None), ""))


def navn_passer(sbsys_navn: str, forventet: str) -> bool:
    """Ens, eller forventet er "Navn (ekstra)" — fx "PPR ... (1813)"."""
    a, b = norm(sbsys_navn), norm(forventet)
    return bool(a) and (a == b or b.startswith(a + " ("))


class Kontrol:
    def __init__(self, k: Any) -> None:
        self.k = k
        self.raekker: list[Raekke] = []
        self._kode: dict[str, list[dict[str, Any]]] = {}
        self._katalog: TilbudsfeltKatalog | None = None

    # --- hjælpere -----------------------------------------------------------

    def tilfoej(self, omraade: str, noegle: str, forventet: Any, fundet: Any, status: str,
                bemaerkning: str = "") -> None:
        self.raekker.append(Raekke(omraade, noegle, str(forventet or ""), str(fundet or ""),
                                   status, bemaerkning))

    def kodeliste(self, liste: str) -> list[dict[str, Any]]:
        if liste not in self._kode:
            self._kode[liste] = self.k.db.hent_alle(
                "SELECT go_vaerdi, sbsys_vaerdi, sbsys_tekst, handling FROM map.kodeliste "
                "WHERE gyldig = 1 AND liste = ? ORDER BY go_vaerdi", liste)
        return [r for r in self._kode[liste] if r.get("handling") == "map"]

    def hent(self, operation: str, klient: Any = None, json: Any = None, **sti: Any) -> Any:
        op = self.k.endpoints.operation(operation, **sti)
        if op.sti.startswith("/bu_api") and klient is None:
            raise RuntimeError("SBSYS_BU_BASE_URL er ikke sat i .env")
        svar = (klient or self.k.klient).kald(op.metode, op.sti, operation=operation, json=json,
                                              forventede_status=op.forventede_status)
        return svar.krop

    def liste(self, operation: str, klient: Any = None) -> list[dict[str, Any]]:
        krop = self.hent(operation, klient, json={} if operation.startswith("soeg") else None)
        return [r for r in self.k.endpoints.soegningstraef(krop) if isinstance(r, dict)]

    @property
    def katalog(self) -> TilbudsfeltKatalog:
        if self._katalog is None:
            self._katalog = TilbudsfeltKatalog(self.k.bu_klient, self.k.endpoints)
        return self._katalog

    def koer(self, omraade: str, funktion: Any) -> None:
        """Ét område. Fejler det, noteres det, og de øvrige køres stadig."""
        try:
            funktion()
        except Exception as e:  # noqa: BLE001 — et område må ikke stoppe resten
            self.tilfoej(omraade, "", "", "", FEJL, maskér(str(e))[:300])

    # --- 0. databasens låse (flere workers) -------------------------------------

    def applaas(self) -> None:
        """Kan workerne koordinere i databasen? Tager og slipper en
        applikationslås (sp_getapplock) - samme mekanisme som sikrer at to
        workers ikke opretter samme barn. Rører ingen data (11-12-2026)."""
        try:
            with self.k.db.applaas("konv-kontrol", ventetid_ms=5_000):
                pass
            self.tilfoej("database", "applikationslås (flere workers)", "tages og slippes",
                         "ok", OK)
        except Exception as e:  # noqa: BLE001 - vises i rapporten
            self.tilfoej("database", "applikationslås (flere workers)", "tages og slippes",
                         type(e).__name__, FEJL,
                         f"{e} - kør IKKE med flere workers før dette er løst")

    # --- 1. værter og login --------------------------------------------------

    def vaerter(self) -> None:
        def maal(navn: str, klient: Any, metode: str, sti: str, gyldige: tuple[int, ...]) -> None:
            if klient is None:
                self.tilfoej("vaert", navn, "sat i .env", "ikke sat", MANGLER)
                return
            try:
                svar = klient.kald(metode, sti, operation="kontroller",
                                   forventede_status=tuple(range(100, 600)))
                status = OK if svar.status in gyldige else AFVIGER
                self.tilfoej("vaert", navn, f"HTTP {'/'.join(map(str, gyldige))}",
                             f"HTTP {svar.status}", status)
            except Exception as e:  # noqa: BLE001
                self.tilfoej("vaert", navn, "svar", "", FEJL, maskér(str(e))[:300])

        try:
            # Samme opslag som konverteringen: SBSYS_USERNAME, /me kun som reserve
            # (/me svarede HTTP 500 i prod, 07-12-2026).
            from .loaders.brugere import BrugerOpslag
            self.tilfoej("vaert", "webapi + systemkonto", "bruger-id",
                         str(BrugerOpslag(self.k).systemkonto()), OK,
                         "MBU-systemkontoen (fallback-behandler), fundet på SBSYS_USERNAME")
        except Exception as e:  # noqa: BLE001
            self.tilfoej("vaert", "webapi + systemkonto", "bruger-id", "", FEJL,
                         maskér(str(e))[:300])
        maal("boern og unge-api", self.k.bu_klient, "GET", "/bu_api/tilbudfelttype", (200,))
        maal("core-api", getattr(self.k, "core_klient", None), "GET", "/api/kommune", (200,))
        # 404 med JSON = gatewayen kendte stien og svarede selv (kontrolleret 01-12-2026).
        maal("sbsip-gateway", getattr(self.k, "sbsip_klient", None), "GET",
             "/resources/address/ejendom/1", (200, 404))

    # --- 2-6. id + navn mod en liste i SBSYS ----------------------------------

    def id_og_navn(self, omraade: str, liste: str, operation: str) -> None:
        sbsys = {str(_id(r)): _navn(r) for r in self.liste(operation)}
        for r in self.kodeliste(liste):
            sid = str(r.get("sbsys_vaerdi") or "").strip()
            forventet = r.get("sbsys_tekst") or ""
            if sid not in sbsys:
                self.tilfoej(omraade, r["go_vaerdi"], f"{sid} {forventet}", "", MANGLER,
                             "id'et findes ikke i SBSYS")
            elif forventet and not navn_passer(sbsys[sid], forventet):
                self.tilfoej(omraade, r["go_vaerdi"], f"{sid} {forventet}",
                             f"{sid} {sbsys[sid]}", AFVIGER, "id'et har et andet navn")
            else:
                self.tilfoej(omraade, r["go_vaerdi"], f"{sid} {forventet}",
                             f"{sid} {sbsys[sid]}", OK)

    def dm_skabeloner(self) -> None:
        fundne = Counter(t for t in (mappetype(_navn(r)) for r in self.liste("hent_skabeloner"))
                         if t)
        for t in DM_TYPER:
            n = fundne.get(t, 0)
            self.tilfoej("elm_skabelon", t, "1 skabelon", f"{n} skabeloner",
                         OK if n == 1 else (MANGLER if n == 0 else AFVIGER))

    # --- 7. kataloget: paragraf / foranstaltning / tilbud --------------------

    def katalog_tripler(self) -> None:
        tripler: set[tuple[str, str, str]] = set()
        navne: dict[tuple[str, str], str] = {}
        for p in self.hent("hent_katalog", self.k.bu_klient) or []:
            for f in (p or {}).get("foranstaltninger") or []:
                navne[("foranstaltning", str(f.get("id")))] = str(f.get("navn") or "")
                for t in f.get("tilbuds") or []:
                    tripler.add((str(p.get("id")), str(f.get("id")), str(t.get("id"))))
                    navne[("tilbud", str(t.get("id")))] = str(t.get("navn") or "")
        p_ = {r["go_vaerdi"]: str(r["sbsys_vaerdi"]) for r in self.kodeliste("paragraf")}
        f_ = {r["go_vaerdi"]: str(r["sbsys_vaerdi"]) for r in self.kodeliste("foranstaltning")}
        t_ = {r["go_vaerdi"]: (str(r["sbsys_vaerdi"]), r.get("sbsys_tekst") or "")
              for r in self.kodeliste("tilbud")}
        for typen in sorted(set(p_) | set(f_) | set(t_)):
            if typen not in p_ or typen not in f_ or typen not in t_:
                self.tilfoej("katalog", typen, "paragraf+foranstaltning+tilbud",
                             "kun delvist mappet", AFVIGER)
                continue
            tid, ttekst = t_[typen]
            tripel = (p_[typen], f_[typen], tid)
            if tripel not in tripler:
                self.tilfoej("katalog", typen, "/".join(tripel), "", MANGLER,
                             "kombinationen findes ikke i kataloget")
            elif ttekst and not navn_passer(navne.get(("tilbud", tid), ""), ttekst):
                self.tilfoej("katalog", typen, f"{'/'.join(tripel)} {ttekst}",
                             navne.get(("tilbud", tid)), AFVIGER, "tilbuddet har et andet navn")
            else:
                self.tilfoej("katalog", typen, "/".join(tripel),
                             navne.get(("tilbud", tid)), OK)

    def udslagsgivende(self) -> None:
        sbsys = {str(_id(r)): _navn(r) for r in self.hent("hent_udslagsgivende",
                                                          self.k.bu_klient) or []
                 if isinstance(r, dict)}
        for r in self.kodeliste("udslagsgivende_forhold"):
            sid = str(r["sbsys_vaerdi"])
            self.tilfoej("udslagsgivende", r["go_vaerdi"] or "<tom>", f"{sid} {r['sbsys_tekst']}",
                         f"{sid} {sbsys.get(sid, '')}" if sid in sbsys else "",
                         OK if sid in sbsys else MANGLER)

    # --- 9-10. tilbudsfelter og deres værdier ---------------------------------

    def _tilbud_id(self, typen: str) -> int | None:
        r = next((r for r in self.kodeliste("tilbud") if r["go_vaerdi"] == typen), None)
        return int(r["sbsys_vaerdi"]) if r and str(r["sbsys_vaerdi"]).isdigit() else None

    def tilbudsfelter(self) -> None:
        for r in self.kodeliste(FELT_LISTE):
            typen, _, _kolonne = r["go_vaerdi"].partition("|")
            feltnavn = str(r["sbsys_vaerdi"] or "").strip()
            tid = self._tilbud_id(typen)
            if tid is None:
                self.tilfoej("tilbudsfelt", r["go_vaerdi"], feltnavn, "", AFVIGER,
                             f"typen '{typen}' har intet tilbud i mappingen")
                continue
            felter = self.katalog.felter(tid)
            traef = [f for f in felter if norm(f.navn) == norm(feltnavn)]
            # Mangler feltet, vises tilbuddets faktiske felter, så et nyt navn
            # (fx "Sagsbehandler" i stedet for "Sagsbehandler_") kan ses direkte.
            self.tilfoej("tilbudsfelt", r["go_vaerdi"], feltnavn,
                         f"{len(traef)} aktive felter" if traef else "",
                         OK if len(traef) == 1 else (MANGLER if not traef else AFVIGER),
                         "" if traef else f"tilbud {tid} har intet aktivt felt med det navn. "
                         f"Tilbuddets felter: {', '.join(sorted(f.navn for f in felter))}")

    def tilbudsfeltvaerdier(self) -> None:
        # GO-kolonne -> de lister feltet (på tværs af typer) peger på.
        lister: dict[str, set[int]] = {}
        for r in self.kodeliste(FELT_LISTE):
            typen, _, kolonne = r["go_vaerdi"].partition("|")
            tid = self._tilbud_id(typen)
            if tid is None:
                continue
            for f in self.katalog.felter(tid):
                if norm(f.navn) == norm(r["sbsys_vaerdi"]) and f.liste_id is not None:
                    lister.setdefault(kolonne, set()).add(int(f.liste_id))
        for r in self.kodeliste(VAERDI_LISTE):
            kolonne, _, _ = r["go_vaerdi"].partition("|")
            tekst = str(r["sbsys_vaerdi"] or "").strip()
            ids = lister.get(kolonne)
            if not ids:
                self.tilfoej("tilbudsfeltvaerdi", r["go_vaerdi"], tekst, "", INFO,
                             "kolonnen har intet listefelt i mappingen")
                continue
            aktive = [m for lid in sorted(ids) for m in self.katalog.muligheder(lid)
                      if norm(m.get("vaerdiMulighed")) == norm(tekst)]
            if not aktive:
                self.tilfoej("tilbudsfeltvaerdi", r["go_vaerdi"], tekst, "", MANGLER,
                             f"findes ikke i liste {', '.join(map(str, sorted(ids)))}")
            elif not any(m.get("aktiv", True) for m in aktive):
                self.tilfoej("tilbudsfeltvaerdi", r["go_vaerdi"], tekst, "inaktiv", AFVIGER)
            else:
                self.tilfoej("tilbudsfeltvaerdi", r["go_vaerdi"], tekst, tekst, OK)

    # --- 11. værdilisterne (LIS) ----------------------------------------------

    def vaerdilister(self) -> None:
        from .vaerdimapning import SBSYS_LISTE_ID

        brugt_af: dict[int, list[str]] = {}
        for t in self.hent("hent_tilbudfelttyper", self.k.bu_klient) or []:
            if isinstance(t, dict) and t.get("tilbudFeltVaerdiListeId") is not None \
                    and t.get("aktiv", True):
                brugt_af.setdefault(int(t["tilbudFeltVaerdiListeId"]), []).append(
                    str(t.get("navn") or ""))
        for liste, lid in sorted(SBSYS_LISTE_ID.items()):
            felter = brugt_af.get(lid, [])
            self.tilfoej("vaerdiliste", f"{liste} = liste {lid}", "brugt af et aktivt felt",
                         ", ".join(sorted(felter)), OK if felter else AFVIGER,
                         "" if felter else "intet aktivt felt peger på listen")
            muligheder = self.katalog.muligheder(lid)
            aktive = {norm(m.get("vaerdiMulighed")) for m in muligheder if m.get("aktiv", True)}
            alle = {norm(m.get("vaerdiMulighed")) for m in muligheder}
            # ALLE rækker, ikke kun de klare (07-12-2026): konverteringen slår
            # nøgletabellens navn op uanset status, så en værdi LIS endnu ikke
            # har oprettet, skal ses her.
            raekker = self.k.db.hent_alle(
                "SELECT vaerdimulighed_navn, MAX(status) AS status "
                "FROM map.vaerdilistemulighed WHERE liste = ? "
                "AND vaerdimulighed_navn IS NOT NULL GROUP BY vaerdimulighed_navn", liste)
            for r in raekker:
                n = norm(r["vaerdimulighed_navn"])
                status = OK if n in aktive else (AFVIGER if n in alle else MANGLER)
                self.tilfoej("vaerdiliste", f"{liste}: {r['vaerdimulighed_navn']}",
                             f"{r['status']} i nøgletabellen",
                             "aktiv i SBSYS" if status == OK else status, status,
                             {AFVIGER: "inaktiv i SBSYS",
                              MANGLER: "findes ikke i SBSYS - LIS har ikke oprettet den endnu"
                              }.get(status, ""))

    # --- 11b. sagsbehandler-listen (indsatsens felt; kun antal) -------------------

    def sagsbehandlerliste(self) -> None:
        """Hvor mange af nøgletabellens sagsbehandlere LIS har oprettet i
        indsatsens Sagsbehandler-liste. Kun antal."""
        ider = sorted({int(t["tilbudFeltVaerdiListeId"])
                       for t in self.hent("hent_tilbudfelttyper", self.k.bu_klient) or []
                       if isinstance(t, dict) and t.get("aktiv", True)
                       and norm(t.get("navn")) == "sagsbehandler"
                       and t.get("tilbudFeltVaerdiListeId") is not None})
        if len(ider) != 1:
            self.tilfoej("sagsbehandlerliste", "feltet Sagsbehandler", "1 liste",
                         f"{len(ider)} lister", AFVIGER)
            return
        lid = ider[0]
        muligheder = self.katalog.muligheder(lid)
        # Vores egen bruger er fallback når GO's sagsbehandler ikke findes. Den
        # står ikke i nøgletabellen, så den slås op i SBSYS' liste.
        from .tilbudsfelter import systemkonto_valg
        egen = systemkonto_valg(self.katalog, muligheder)
        self.tilfoej("sagsbehandlerliste", f"liste {lid}: vores egen bruger (fallback)",
                     "præcis 1 valgmulighed", str(len(egen)),
                     OK if len(egen) == 1 else MANGLER,
                     "" if len(egen) == 1 else "findes den ikke, bliver feltet tomt for ukendte "
                     "sagsbehandlere. Findes den under et andet navn: KONV_SYSTEMKONTO_NAVN")
        from .tilbudsfelter import az_i_navn
        noegler = {v for v in self.katalog.eksterne_noegler().values() if v}
        noegler |= {a for m in muligheder for a in az_i_navn(m.get("vaerdiMulighed"))}
        navne = Counter(norm(m.get("vaerdiMulighed")) for m in muligheder)
        raekker = self.k.db.hent_alle(
            "SELECT DISTINCT vaerdimulighed_external_key, vaerdimulighed_navn "
            "FROM map.vaerdilistemulighed WHERE liste = 'sagsbehandler'")
        paa_az = sum(1 for r in raekker
                     if str(r["vaerdimulighed_external_key"] or "").casefold() in noegler)
        paa_navn = sum(1 for r in raekker
                       if str(r["vaerdimulighed_external_key"] or "").casefold() not in noegler
                       and navne.get(norm(r["vaerdimulighed_navn"])) == 1)
        mangler = len(raekker) - paa_az - paa_navn
        self.tilfoej("sagsbehandlerliste", f"liste {lid}: nøgletabellens personer",
                     f"{len(raekker)} personer", f"{paa_az} på AZ, {paa_navn} på navn",
                     OK if not mangler else MANGLER,
                     f"{mangler} findes ikke - feltet bliver tomt på deres indsatser "
                     "(eller vores egen bruger, hvis den er i listen)"
                     if mangler else "")

    # --- 12. brugere (kun antal) -----------------------------------------------

    def brugere(self) -> None:
        from .loaders.brugere import BrugerOpslag

        opslag = BrugerOpslag(self.k)
        for liste in ("sagsbehandler", "systembruger"):
            azer = {str(r["vaerdimulighed_external_key"]).strip()
                    for r in self.k.db.hent_alle(
                        "SELECT DISTINCT vaerdimulighed_external_key FROM "
                        "map.vaerdilistemulighed WHERE liste = ? AND status = 'klar'", liste)
                    if r.get("vaerdimulighed_external_key")}
            fundet = sum(1 for az in azer if opslag.bruger_id(az) is not None)
            mangler = len(azer) - fundet
            self.tilfoej("brugere", liste, f"{len(azer)} AZ-identer",
                         f"{fundet} findes som bruger", OK if not mangler else MANGLER,
                         f"{mangler} findes ikke - de falder tilbage til MBU-systemkontoen"
                         if mangler else "")

    # --- mapping-filerne mod databasen -----------------------------------------

    def filer_mod_db(self, mappe: Path) -> None:
        db_raekker = {(r["liste"], r["go_vaerdi"]): (str(r["sbsys_vaerdi"] or ""), r["handling"])
                      for r in self.k.db.hent_alle(
                          "SELECT liste, go_vaerdi, sbsys_vaerdi, handling FROM map.kodeliste "
                          "WHERE gyldig = 1 AND (kommentar IS NULL OR kommentar NOT LIKE ?)",
                          f"{TESTMAERKE}%")}
        afvig = 0
        for fil in sorted(mappe.glob("*.csv")):
            with fil.open(encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f, delimiter=";"):
                    if not (r.get("liste") and r.get("go_vaerdi") is not None):
                        continue
                    if not (r.get("go_vaerdi") or r.get("sbsys_vaerdi")):
                        continue
                    noegle = (r["liste"], r["go_vaerdi"])
                    if db_raekker.get(noegle) != (r.get("sbsys_vaerdi") or "", r.get("handling")):
                        afvig += 1
        self.tilfoej("mapping", "mapping/*.csv mod map.kodeliste", "ens",
                     f"{afvig} rækker afviger", OK if not afvig else AFVIGER,
                     "kør `konv mapping load`" if afvig else "")
        # Omvendt: rækker i databasen der ikke (længere) står i filerne.
        from .mapping import foraeldede
        gamle = foraeldede(self.k.db, mappe)
        self.tilfoej("mapping", "map.kodeliste mod mapping/*.csv", "ingen forældede rækker",
                     f"{len(gamle)} forældede rækker", OK if not gamle else AFVIGER,
                     "kør `konv mapping load --ryd`" if gamle else "")

    # --- samlet ----------------------------------------------------------------

    def alt(self, mappe: Path, brugere: bool = False) -> list[Raekke]:
        self.koer("mapping", lambda: self.filer_mod_db(mappe))
        self.koer("database", self.applaas)
        self.koer("vaert", self.vaerter)
        self.koer("sagsskabelon", lambda: self.id_og_navn("sagsskabelon", "sagsskabelon",
                                                          "hent_skabeloner"))
        self.koer("elm_skabelon", self.dm_skabeloner)
        self.koer("sagsstatus", lambda: self.id_og_navn("sagsstatus", "sagsstatus",
                                                        "hent_statusser"))
        self.koer("dokumentkategori", lambda: self.id_og_navn(
            "dokumentkategori", "dokumentkategori", "hent_dokumentarter"))
        self.koer("afdeling", lambda: self.id_og_navn("afdeling", "afdeling", "hent_afdelinger"))
        self.koer("katalog", self.katalog_tripler)
        self.koer("udslagsgivende", self.udslagsgivende)
        self.koer("tilbudsfelt", self.tilbudsfelter)
        self.koer("tilbudsfeltvaerdi", self.tilbudsfeltvaerdier)
        self.koer("vaerdiliste", self.vaerdilister)
        self.koer("sagsbehandlerliste", self.sagsbehandlerliste)
        if brugere:
            self.koer("brugere", self.brugere)
        return self.raekker


def skriv(raekker: list[Raekke], sti: Path) -> Path:
    sti.parent.mkdir(parents=True, exist_ok=True)
    with sti.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(KOLONNER)
        orden = {FEJL: 0, MANGLER: 1, AFVIGER: 2, INFO: 3, OK: 4}
        for r in sorted(raekker, key=lambda r: (orden.get(r.status, 9), r.omraade, r.noegle)):
            w.writerow([r.omraade, r.noegle, r.forventet, r.fundet, r.status, r.bemaerkning])
    return sti


def opsummering(raekker: list[Raekke]) -> dict[str, Counter]:
    ud: dict[str, Counter] = {}
    for r in raekker:
        ud.setdefault(r.omraade, Counter())[r.status] += 1
    return ud


# --- `konv kontroller --forslag`: nye id'er ud fra navnene (07-12-2026) ----------
#
# Efter nulstillingen har SBSYS de samme navne under nye id'er. Mapningens
# BESLUTNINGER (hvilken GO-værdi -> hvilket SBSYS-navn) gælder stadig; kun
# id'erne skal findes igen. Et id skrives KUN når navnet findes præcis én
# gang i SBSYS. Alt andet står urørt og listes, så et menneske afgør det.

AENDRET, UAENDRET, IKKE_FUNDET, TVETYDIG = "aendret", "uaendret", "ikke_fundet", "tvetydig"

# Værdilisterne findes via det felt der bruger dem (tilbudsfelt.csv's navne).
LISTE_FELT = {"bevillingssted": "Bevillingssted", "institution": "Skole eller institution",
              "klassetrin": "Klassetrin", "kommune": "Betalingskommune"}


@dataclass
class Forslag:
    fil: str
    go_vaerdi: str
    gammel: str
    ny: str
    navn: str
    status: str
    bemaerkning: str = ""


def _vaelg(kandidater: list[str], gammel: str) -> tuple[str, str]:
    unikke = sorted(set(kandidater))
    if not unikke:
        return gammel, IKKE_FUNDET
    if len(unikke) > 1:
        return gammel, TVETYDIG
    return unikke[0], (UAENDRET if unikke[0] == gammel else AENDRET)


def forslag(kontrol: Kontrol, mappe: Path) -> tuple[list[Forslag], dict[str, Forslag]]:
    """(rækkeforslag til mapping/*.csv, forslag til værdilisternes id'er)."""
    ud: list[Forslag] = []

    def efter_navn(fil: str, operation: str) -> None:
        sbsys = [(str(_id(r)), _navn(r)) for r in kontrol.liste(operation)]
        for r in _laes(mappe / f"{fil}.csv"):
            if r.get("handling") != "map" or not (r.get("sbsys_tekst") or "").strip():
                continue
            ny, status = _vaelg([i for i, n in sbsys if navn_passer(n, r["sbsys_tekst"])],
                                r["sbsys_vaerdi"])
            ud.append(Forslag(fil, r["go_vaerdi"], r["sbsys_vaerdi"], ny, r["sbsys_tekst"],
                              status))

    efter_navn("sagsskabelon", "hent_skabeloner")
    efter_navn("sagsstatus", "hent_statusser")
    efter_navn("dokumentkategori", "hent_dokumentarter")
    efter_navn("afdeling", "hent_afdelinger")

    # Kataloget: tilbuddet findes på navn, og paragraf og foranstaltning tages
    # fra dets plads i træet, så de tre altid passer sammen.
    stier: dict[str, list[tuple[str, str, str]]] = {}
    for p in kontrol.hent("hent_katalog", kontrol.k.bu_klient) or []:
        for f in (p or {}).get("foranstaltninger") or []:
            for t in f.get("tilbuds") or []:
                stier.setdefault(norm(t.get("navn")), []).append(
                    (str(p.get("id")), str(f.get("id")), str(t.get("id"))))
    tilbud = {r["go_vaerdi"]: r for r in _laes(mappe / "tilbud.csv") if r.get("handling") == "map"}
    andre = {fil: {r["go_vaerdi"]: r for r in _laes(mappe / f"{fil}.csv")}
             for fil in ("paragraf", "foranstaltning")}
    for typen, r in sorted(tilbud.items()):
        traef = sorted(set(stier.get(norm(r["sbsys_tekst"]), [])))
        for nr, fil in enumerate(("paragraf", "foranstaltning", "tilbud")):
            raekke = r if fil == "tilbud" else andre[fil].get(typen)
            if raekke is None:
                continue
            gammel = raekke["sbsys_vaerdi"]
            ny, status = _vaelg([t[nr] for t in traef], gammel) if len(traef) <= 1 \
                else (gammel, TVETYDIG)
            ud.append(Forslag(fil, typen, gammel, ny, r["sbsys_tekst"], status,
                              "fra tilbuddets plads i kataloget"))

    # Værdilisternes id'er (konstanten SBSYS_LISTE_ID i vaerdimapning.py).
    from .vaerdimapning import SBSYS_LISTE_ID

    typer = [t for t in kontrol.hent("hent_tilbudfelttyper", kontrol.k.bu_klient) or []
             if isinstance(t, dict) and t.get("aktiv", True)]
    lister: dict[str, Forslag] = {}
    for liste, feltnavn in LISTE_FELT.items():
        gammel = str(SBSYS_LISTE_ID.get(liste, ""))
        ny, status = _vaelg([str(t["tilbudFeltVaerdiListeId"]) for t in typer
                             if norm(t.get("navn")) == norm(feltnavn)
                             and t.get("tilbudFeltVaerdiListeId") is not None], gammel)
        lister[liste] = Forslag("vaerdimapning.SBSYS_LISTE_ID", liste, gammel, ny,
                                f"feltet '{feltnavn}'", status)
    return ud, lister


def _laes(sti: Path) -> list[dict[str, str]]:
    if not sti.exists():
        return []
    with sti.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def skriv_forslag(forslagene: list[Forslag], mappe: Path) -> dict[str, int]:
    """Ret sbsys_vaerdi i mapping/*.csv for de ÆNDREDE rækker. Andre linjer
    skrives byte for byte som de var, med filens egne linjeskift."""
    import io

    aendringer: dict[str, dict[str, str]] = {}
    for f in forslagene:
        if f.status == AENDRET:
            aendringer.setdefault(f.fil, {})[f.go_vaerdi] = f.ny
    talt: dict[str, int] = {}
    for fil, nye in aendringer.items():
        sti = mappe / f"{fil}.csv"
        raw = sti.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        tekst = raw.decode("utf-8-sig")
        linjer = tekst.splitlines(keepends=True)
        hoved = next(csv.reader([linjer[0]], delimiter=";"))
        i_go, i_sbsys = hoved.index("go_vaerdi"), hoved.index("sbsys_vaerdi")
        ud, antal = [linjer[0]], 0
        for linje in linjer[1:]:
            indhold = linje.rstrip("\r\n")
            slut = linje[len(indhold):]
            felter = next(csv.reader([indhold], delimiter=";")) if indhold else []
            if len(felter) > i_sbsys and felter[i_go] in nye:
                felter[i_sbsys] = nye[felter[i_go]]
                buf = io.StringIO()
                csv.writer(buf, delimiter=";", lineterminator="").writerow(felter)
                ud.append(buf.getvalue() + slut)
                antal += 1
            else:
                ud.append(linje)
        sti.write_bytes((b"\xef\xbb\xbf" if bom else b"") + "".join(ud).encode("utf-8"))
        talt[fil] = antal
    return talt
