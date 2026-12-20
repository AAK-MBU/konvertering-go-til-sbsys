"""Kodelister: oversættelse fra GO-værdier til SBSYS-værdier.

Ejerskabet ligger hos forretningen, ikke hos udviklerne. Derfor:

* Kildeformatet er CSV i mapping/ — kan redigeres i Excel, reviewes i en
  pull request, og har en synlig historik over hvem der besluttede hvad.
* ``konv mapping load`` indlæser CSV'erne i map.kodeliste.
* ``konv mapping mangler`` viser hvad der endnu ikke er taget stilling til.
* En manglende mapping er en BLOKERENDE fejl, ikke en advarsel. Vi gætter
  aldrig på hvilken KLE-kode en børnesag skal ligge under.
"""

from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .db import Database
from .sbsys.errors import ManglerMapping

log = logging.getLogger(__name__)

KOLONNER = ["liste", "go_vaerdi", "go_tekst", "sbsys_vaerdi", "sbsys_tekst",
            "handling", "kommentar", "godkendt_af", "godkendt_dato"]

# Et listenavn bliver til et filnavn. Bevidst snævert: kodelisterne hedder
# kle, afdeling, sagsskabelon — og et navn der ikke kan blive en fil, er en
# fejl i dataene, ikke noget der skal rettes op på i stilhed.
_FILNAVN = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class Opslag:
    sbsys_vaerdi: str | None
    handling: str
    # Læsehjælpen fra CSV'en. Kun få lister bruger den til noget: pnummer_firma
    # har firmaets navn og adresse her (20-12-2026).
    sbsys_tekst: str | None = None


class Kodelister:
    """Læses én gang ved kørslens start og holdes i hukommelsen.

    Kodelisterne er små (tusindvis af rækker), og et databaseopslag pr. felt
    pr. objekt ville koste millioner af roundtrips på en fuld konvertering.
    """

    def __init__(self, poster: dict[tuple[str, str], Opslag],
                 vaerdilister: dict[tuple[str, str], str] | None = None,
                 sagsbehandlere: dict[str, tuple[str, str]] | None = None,
                 vaerdilister_pr_liste: dict[tuple[str, str], str] | None = None) -> None:
        self._poster = poster
        # Samme tabel, men (liste, GO-værdi) -> navn på tværs af GO-kolonner.
        # Kun entydige værdier. Se vaerdiliste_navn_i_liste().
        self._pr_liste = vaerdilister_pr_liste or {}
        # Nøgletabellen (map.vaerdilistemulighed) for de LIS-styrede lister:
        # (GO-kolonne, GO-værdi) -> valgmulighedens navn i SBSYS.
        self._vaerdilister = vaerdilister or {}
        # Sagsbehandler-nøgletabellen: GO-stavemåde -> (AZ-ident, navn).
        self._sagsbehandlere = sagsbehandlere or {}

    def sagsbehandler(self, go_vaerdi: str | None) -> tuple[str, str] | None:
        """(AZ-ident, navn) for GO's stavemåde, eller None hvis den ikke står
        i nøgletabellen (så bruges MBU-systemkontoen)."""
        if go_vaerdi is None:
            return None
        return self._sagsbehandlere.get(str(go_vaerdi).strip())

    @property
    def har_sagsbehandlere(self) -> bool:
        return bool(self._sagsbehandlere)

    @classmethod
    def fra_db(cls, db: Database) -> Kodelister:
        raekker = db.hent_alle(
            "SELECT liste, go_vaerdi, sbsys_vaerdi, sbsys_tekst, handling "
            "FROM map.kodeliste WHERE gyldig = 1"
        )
        poster = {
            (r["liste"], r["go_vaerdi"]): Opslag(r["sbsys_vaerdi"], r["handling"],
                                                 r.get("sbsys_tekst"))
            for r in raekker
        }
        log.info("Indlæste %d mapping-poster", len(poster))
        return cls(poster, laes_vaerdilister(db), laes_sagsbehandlere(db),
                   laes_vaerdilister_pr_liste(db))

    def vaerdiliste_navn(self, go_kolonne: str, go_vaerdi: str | None) -> str | None:
        """Nøgletabellens navn for GO-værdien i en LIS-styret liste, eller None
        hvis kolonnen/værdien ikke står i nøgletabellen."""
        if go_vaerdi is None:
            return None
        return self._vaerdilister.get((go_kolonne, str(go_vaerdi).strip()))

    def vaerdiliste_navn_i_liste(self, liste: str, go_vaerdi: str | None) -> str | None:
        """Nøgletabellens navn for GO-værdien i ``liste``, uanset GO-kolonne.

        Reserve til GO-kolonner der ender i en LIS-liste uden selv at stå i
        nøgletabellen (08-12-2026: Skole, NavnPaaSkole og
        SkoleEllerDagtilbudVedOprettelse -> institution). Samme skole står
        der allerede under Institutionsnavn/SkoleEllerInstitution.
        """
        if go_vaerdi is None:
            return None
        return self._pr_liste.get((liste, str(go_vaerdi).strip()))

    def slaa_op(self, liste: str, go_vaerdi: str | None, *, paakraevet: bool = True) -> str | None:
        """Oversæt én værdi.

        ``paakraevet=False`` bruges til felter hvor tomt er acceptabelt.
        Alt andet kaster ManglerMapping, så objektet lander i afvisnings-
        rapporten frem for i SBSYS med en forkert værdi.
        """
        if go_vaerdi is None or not str(go_vaerdi).strip():
            if paakraevet:
                raise ManglerMapping(liste, "<tom>")
            return None

        post = self._poster.get((liste, str(go_vaerdi)))
        if post is None:
            if paakraevet:
                raise ManglerMapping(liste, str(go_vaerdi))
            return None

        if post.handling == "ignorer":
            return None
        if post.handling == "bloker":
            raise ManglerMapping(liste, str(go_vaerdi))
        if not post.sbsys_vaerdi:
            if paakraevet:
                raise ManglerMapping(liste, str(go_vaerdi))
            return None
        return post.sbsys_vaerdi

    def tekst(self, liste: str, go_vaerdi: str | None) -> str | None:
        """Rækkens sbsys_tekst, eller None. Uden handling-reglerne: det er
        læsehjælp eller data til et opslag, ikke en oversættelse."""
        if go_vaerdi is None:
            return None
        post = self._poster.get((liste, str(go_vaerdi)))
        return post.sbsys_tekst if post is not None else None

    def findes(self, liste: str, go_vaerdi: str) -> bool:
        """Har listen en række med netop denne GO-værdi (uanset handling)?"""
        return (liste, go_vaerdi) in self._poster

    def poster_med_praefiks(self, liste: str, praefiks: str) -> dict[str, Opslag]:
        """Alle poster i listen hvis GO-værdi starter med præfikset —
        nøglet på resten af værdien. Til sammensatte nøgler som
        ``<mappetype>|<GO-kolonne>`` i ``tilbudsfelt``."""
        return {go[len(praefiks):]: post for (lst, go), post in self._poster.items()
                if lst == liste and go.startswith(praefiks)}

    def er_udeladt(self, liste: str, go_vaerdi: str | None) -> bool:
        """Er værdien mappet med ``handling = ignorer``?

        Til objekter der bevidst ikke skal konverteres — fx foranstaltnings-
        typer hvor konverteringsarket siger "data skal IKKE konverteres".
        Det er en beslutning, ikke en fejl, og objektet skal springes over
        frem for at havne i afvisningsrapporten.
        """
        if go_vaerdi is None:
            return False
        post = self._poster.get((liste, str(go_vaerdi)))
        return post is not None and post.handling == "ignorer"

    def __len__(self) -> int:
        return len(self._poster)


# Testmiljøets egne id'er og feltnavne ligger i mapping/testmiljoe/ og
# mærkes med dette i kommentaren, så de kan genkendes i map.kodeliste.
TESTMAPPE = "testmiljoe"
TESTMAERKE = "TESTMILJØ"


# De lister nøgletabellen er SANDHEDEN for (07-12-2026). Konverteringen slår
# GO-kolonne + GO-værdi op her først, uanset status: LIS opretter værdierne
# i SBSYS ud fra tabellen, så navnet her er det SBSYS har (eller får).
# Sagsbehandler og systembruger er ikke med: de er brugere, ikke valgmuligheder.
NOEGLETABEL_LISTER = ("bevillingssted", "institution", "klassetrin", "kommune")


def laes_vaerdilister(db: Database) -> dict[tuple[str, str], str]:
    try:
        raekker = db.hent_alle(
            "SELECT go_feltnavn, go_feltvaerdi, vaerdimulighed_navn FROM map.vaerdilistemulighed "
            f"WHERE liste IN ({', '.join('?' * len(NOEGLETABEL_LISTER))}) "
            "AND vaerdimulighed_navn IS NOT NULL", *NOEGLETABEL_LISTER)
    except Exception as e:  # noqa: BLE001 — tabellen findes ikke i en tom database
        log.warning("Nøgletabellen kunne ikke læses (%s) - værdilisterne slås op som før", e)
        return {}
    ud = {(str(r["go_feltnavn"]).strip(), str(r["go_feltvaerdi"]).strip()):
          str(r["vaerdimulighed_navn"]).strip() for r in raekker}
    log.info("Indlæste %d værdier fra nøgletabellen", len(ud))
    return ud


def laes_vaerdilister_pr_liste(db: Database) -> dict[tuple[str, str], str]:
    """(liste, GO-værdi) -> navn, på tværs af GO-kolonner.

    Peger samme stavemåde på to forskellige navne i samme liste, er den
    tvetydig og udelades — så gættes der ikke.
    """
    try:
        raekker = db.hent_alle(
            "SELECT liste, go_feltvaerdi, vaerdimulighed_navn FROM map.vaerdilistemulighed "
            f"WHERE liste IN ({', '.join('?' * len(NOEGLETABEL_LISTER))}) "
            "AND vaerdimulighed_navn IS NOT NULL", *NOEGLETABEL_LISTER)
    except Exception as e:  # noqa: BLE001 — tabellen findes ikke i en tom database
        log.warning("Nøgletabellen kunne ikke læses pr. liste (%s)", e)
        return {}
    return entydige_pr_liste(raekker)


def entydige_pr_liste(raekker: list[dict]) -> dict[tuple[str, str], str]:
    navne: dict[tuple[str, str], set[str]] = {}
    for r in raekker:
        noegle = (str(r["liste"]).strip(), str(r["go_feltvaerdi"]).strip())
        navne.setdefault(noegle, set()).add(str(r["vaerdimulighed_navn"]).strip())
    return {k: next(iter(v)) for k, v in navne.items() if len(v) == 1}


def laes_sagsbehandlere(db: Database) -> dict[str, tuple[str, str]]:
    """Sagsbehandler-nøgletabellen (liste sagsbehandler): GO-stavemåde ->
    (AZ-ident, navn). Kun løste rækker står i den (27-11-2026)."""
    try:
        raekker = db.hent_alle(
            "SELECT go_feltvaerdi, vaerdimulighed_external_key, vaerdimulighed_navn "
            "FROM map.vaerdilistemulighed WHERE liste = 'sagsbehandler' "
            "AND vaerdimulighed_external_key IS NOT NULL")
    except Exception as e:  # noqa: BLE001
        log.warning("Sagsbehandler-nøgletabellen kunne ikke læses (%s)", e)
        return {}
    return {str(r["go_feltvaerdi"]).strip(): (str(r["vaerdimulighed_external_key"]).strip(),
                                              str(r["vaerdimulighed_navn"] or "").strip())
            for r in raekker}


def indlaes_mapping(db: Database, mappe: Path, miljoe: str) -> int:
    """Indlæs kodelisterne til det miljø kørslen er sat op til (KONV_MILJOE).

    * ``mapping/*.csv`` er PRODUKTIONENS værdier og indlæses altid.
    * ``mapping/testmiljoe/*.csv`` er testmiljøets afvigelser — andre id'er og
      feltnavne (fx "ABA gruppe1" for "ABA gruppe"). De lægges OVENPÅ, men kun
      når miljøet er test.
    * I produktion deaktiveres testrækker der står tilbage (gyldig = 0), så
      ingen test-id kan slippe med i en produktionskørsel.

    Før 18-11-2026 lå testværdierne i SQL-filer man skulle huske at køre
    efter `mapping load` — og huske IKKE at køre før en produktionskørsel.
    """
    antal = indlaes_csv(db, mappe)
    testmappe = mappe / TESTMAPPE
    if miljoe == "test":
        if testmappe.is_dir():
            antal += indlaes_csv(db, testmappe, kommentar_praefiks=TESTMAERKE)
        return antal
    slaaet_fra = db.udfoer(
        "UPDATE map.kodeliste SET gyldig = 0 WHERE gyldig = 1 AND kommentar LIKE ?",
        f"{TESTMAERKE}%",
    )
    if slaaet_fra:
        log.warning("%d testmiljø-rækker deaktiveret (miljø: %s)", slaaet_fra, miljoe)
    return antal


def foraeldede(db: Database, mappe: Path) -> list[dict]:
    """Aktive rækker i map.kodeliste der ikke står i mapping/*.csv.

    `mapping load` tilføjer og opdaterer, men sletter aldrig. En række der er
    fjernet fra en fil, bliver derfor stående — og bruges stadig (set
    07-12-2026: en gammel Hårup-Elev-række overstyrede nøgletabellen).

    Ikke med: extract'ets pladsholdere ("venter på mapping": sbsys_vaerdi
    tom og handling map) og testmiljøets rækker.
    """
    i_filerne: set[tuple[str, str]] = set()
    for fil in sorted(mappe.glob("*.csv")):
        with fil.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f, delimiter=";"):
                i_filerne.add((fil.stem, (r.get("go_vaerdi") or "").strip()))
    raekker = db.hent_alle(
        "SELECT kodeliste_id, liste, go_vaerdi, sbsys_vaerdi, handling FROM map.kodeliste "
        "WHERE gyldig = 1 AND (kommentar IS NULL OR kommentar NOT LIKE ?)", f"{TESTMAERKE}%")
    return [r for r in raekker
            if (r["liste"], (r["go_vaerdi"] or "").strip()) not in i_filerne
            and not (r["sbsys_vaerdi"] is None and (r["handling"] or "map") == "map")]


def ryd_foraeldede(db: Database, mappe: Path) -> list[dict]:
    """Deaktivér (gyldig = 0) de forældede rækker. Intet slettes; kommer en
    række tilbage i en fil, gør næste `mapping load` den aktiv igen."""
    gamle = foraeldede(db, mappe)
    for r in gamle:
        db.udfoer("UPDATE map.kodeliste SET gyldig = 0 WHERE kodeliste_id = ?",
                  r["kodeliste_id"])
    return gamle


def aktive_testvaerdier(db: Database) -> int:
    """Antal aktive kodelisterækker der kommer fra testmiljøet."""
    raekke = db.hent_en(
        "SELECT COUNT(*) AS antal FROM map.kodeliste WHERE gyldig = 1 AND kommentar LIKE ?",
        f"{TESTMAERKE}%",
    )
    return int((raekke or {}).get("antal") or 0)


def indlaes_csv(db: Database, mappe: Path, *, kommentar_praefiks: str | None = None) -> int:
    """Indlæs alle CSV-filer i mappen til map.kodeliste.

    Filnavnet er listenavnet: mapping/kle.csv -> liste='kle'.
    Eksisterende rækker opdateres, nye tilføjes; ingen slettes automatisk —
    en mapping der forsvinder fra CSV'en skal fjernes bevidst.

    ``kommentar_praefiks`` sættes foran hver kommentar (testmiljøets mærke).
    """
    i_alt = 0
    for fil in sorted(mappe.glob("*.csv")):
        liste = fil.stem
        raekker: list[tuple] = []
        with fil.open(encoding="utf-8-sig", newline="") as f:
            for raekke in csv.DictReader(f, delimiter=";"):
                raekker.append(
                    (
                        liste,
                        (raekke.get("go_vaerdi") or "").strip(),
                        (raekke.get("go_tekst") or "").strip() or None,
                        (raekke.get("sbsys_vaerdi") or "").strip() or None,
                        (raekke.get("sbsys_tekst") or "").strip() or None,
                        (raekke.get("handling") or "map").strip(),
                        _kommentar(raekke.get("kommentar"), kommentar_praefiks),
                        (raekke.get("godkendt_af") or "").strip() or None,
                        (raekke.get("godkendt_dato") or "").strip() or None,
                    )
                )
        if not raekker:
            continue
        # hurtig=False: en MERGE med fast_executemany kan matche ingenting
        # uden at fejle. Kodelisterne er små, så prisen er ligegyldig.
        beroert = db.udfoer_mange(
            """
            MERGE map.kodeliste AS t
            USING (SELECT ? AS liste, ? AS go_vaerdi) AS s
              ON t.liste = s.liste AND t.go_vaerdi = s.go_vaerdi
            WHEN MATCHED THEN UPDATE SET
                go_tekst = ?, sbsys_vaerdi = ?, sbsys_tekst = ?,
                handling = ?, kommentar = ?, godkendt_af = ?, godkendt_dato = ?,
                gyldig = 1
            WHEN NOT MATCHED THEN INSERT
                (liste, go_vaerdi, go_tekst, sbsys_vaerdi, sbsys_tekst,
                 handling, kommentar, godkendt_af, godkendt_dato)
                VALUES (s.liste, s.go_vaerdi, ?, ?, ?, ?, ?, ?, ?);
            """,
            [(r[0], r[1], *r[2:], *r[2:]) for r in raekker],
            hurtig=False,
        )
        if beroert < len(raekker):
            log.warning(
                "%s: %d rækker i filen, men kun %d blev skrevet. Tjek "
                "map.kodeliste — en række der hverken fejler eller lander "
                "er næsten altid en tom go_vaerdi eller en forkert separator "
                "(filen skal bruge semikolon)",
                fil.name, len(raekker), beroert,
            )
        log.info("Indlæste %d rækker fra %s (%d skrevet)", len(raekker), fil.name, beroert)
        i_alt += beroert
    return i_alt


def _kommentar(tekst: str | None, praefiks: str | None) -> str | None:
    tekst = (tekst or "").strip()
    if not praefiks:
        return tekst or None
    return tekst if tekst.startswith(praefiks) else f"{praefiks}: {tekst}".rstrip(": ")


def skriv_mappe(db: Database, mappe: Path) -> dict[str, int]:
    """Skriv map.kodeliste tilbage til én CSV pr. liste.

    Modstykket til ``indlaes_csv``. Filerne er kilden, databasen er kopien
    — men kopien overlever, når en fil bliver overskrevet af en udpakning,
    slettet ved en fejl eller aldrig committet. Uden vejen tilbage er en
    fagpersons formiddagsarbejde væk, selv om værdierne står i databasen
    hele tiden.

    Returns:
        Antal rækker pr. liste, så det kan siges højt hvad der blev skrevet.
    """
    raekker = db.hent_alle(
        f"SELECT {', '.join(KOLONNER)} FROM map.kodeliste ORDER BY liste, go_vaerdi"
    )
    pr_liste: dict[str, list[dict]] = {}
    for r in raekker:
        pr_liste.setdefault(str(r["liste"]), []).append(r)

    mappe.mkdir(parents=True, exist_ok=True)
    talt: dict[str, int] = {}
    ugyldige: list[str] = []
    for liste, dens_raekker in pr_liste.items():
        # Filnavnet ER listenavnet — se mapping/README.md. Derfor må navnet
        # kun indeholde det et filnavn kan bære på alle platforme. Windows
        # afviser ? * : < > | " og skråstreger, og et navn der begynder med
        # punktum er skjult. Et navn som "?" er typisk et tabt æøå: en
        # INSERT uden N-præfiks gør 'bølge' til 'b?lge' på en kodeside uden
        # ø. Derfor nævnes den rå værdi — den er selve diagnosen.
        if not _FILNAVN.fullmatch(liste):
            ugyldige.append(liste)
            log.warning(
                "Springer listen %r over: navnet kan ikke blive et filnavn. "
                "Et '?' i navnet er som regel et tabt æ/ø/å fra en INSERT "
                "uden N-præfiks — ret rækken i map.kodeliste", liste)
            continue
        sti = mappe / f"{liste}.csv"
        with sti.open("w", encoding="utf-8-sig", newline="") as f:
            skriver = csv.DictWriter(f, fieldnames=KOLONNER, delimiter=";",
                                     extrasaction="ignore")
            skriver.writeheader()
            for r in dens_raekker:
                skriver.writerow({k: "" if r.get(k) is None else r[k] for k in KOLONNER})
        talt[liste] = len(dens_raekker)

    if ugyldige:
        log.warning("%d listenavn(e) kunne ikke skrives: %s. Find dem med: "
                    "SELECT DISTINCT liste FROM map.kodeliste",
                    len(ugyldige), ", ".join(repr(n) for n in ugyldige))
    return talt


def skriv_mangler_csv(db: Database, sti: Path) -> int:
    """Eksportér uafklarede værdier, så de kan sendes til fagpersonerne."""
    raekker = db.hent_alle(
        "SELECT liste, go_vaerdi, go_tekst, kommentar FROM map.v_mangler ORDER BY liste, go_vaerdi"
    )
    sti.parent.mkdir(parents=True, exist_ok=True)
    with sti.open("w", encoding="utf-8-sig", newline="") as f:
        skriver = csv.DictWriter(f, fieldnames=KOLONNER, delimiter=";")
        skriver.writeheader()
        for r in raekker:
            skriver.writerow({**{k: "" for k in KOLONNER}, **r, "handling": "map"})
    return len(raekker)
