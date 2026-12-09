"""Kan GO's sagsbehandlere kobles? Sager og indsatser (09-12-2026).

Hver forskellig sagsbehandler-værdi i GOStaging — på sagerne
(Cases.Sagsbehandler, ikke ELM: der oprettes ingen sag) og på indsatserne
(Foranstaltningsdata.Sagsbehandler) — sorteres efter hvordan konverteringen
vil koble den. Trinene er de samme som i konverteringen:

    sag:     BrugerOpslag.find_bruger()       -> SBSYS-bruger
    indsats: tilbudsfelter._sagsbehandler()   -> valgmulighed i LIS' liste

Kategorierne:

    az_i_vaerdien   AZ-identen står i GO-værdien og findes i SBSYS
    noegletabel     GO-stavemåden står i nøgletabellen, og dens AZ findes
    az_ukendt       en AZ kendes (værdien eller tabellen), men SBSYS har den
                    ikke: ingen bruger (sag) / ingen valgmulighed (indsats)
    ukendt          hverken AZ i værdien eller i nøgletabellen

az_ukendt og ukendt ender på MBU-systemkontoen (sag) eller et tomt felt
(indsats). Det er dem der kan mappes bedre.

Persondata: terminalen viser kun antal. Navnene skrives kun i en fil uden
for repoet.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .loaders.brugere import BrugerOpslag, find_az
from .tilbudsfelter import (
    FELT_LISTE,
    SAGSBEHANDLER_KOLONNE,
    TilbudsfeltKatalog,
    _az_ident,
    find_paa_az,
)

log = logging.getLogger(__name__)

AZ_I_VAERDIEN = "az_i_vaerdien"
NOEGLETABEL = "noegletabel"
AZ_UKENDT = "az_ukendt"
UKENDT = "ukendt"
KATEGORIER = (AZ_I_VAERDIEN, NOEGLETABEL, AZ_UKENDT, UKENDT)
KOBLET = frozenset({AZ_I_VAERDIEN, NOEGLETABEL})

SAG = "sag"
INDSATS = "indsats"


# GO's sagsstatus -> åben/lukket (som mapping/sagsstatus.csv: Active/Åben ->
# Åben, Closed/Lukket -> Passiv). Alt andet (Draft, tom) tælles som "andet".
AABEN = "aaben"
LUKKET = "lukket"
ANDET = "andet"
_STATUS = {"active": AABEN, "åben": AABEN, "closed": LUKKET, "lukket": LUKKET}


def status_gruppe(go_status: str | None) -> str:
    return _STATUS.get((go_status or "").strip().casefold(), ANDET)


@dataclass
class Fund:
    kilde: str            # sag | indsats
    go_vaerdi: str
    antal: int
    kategori: str
    az: str = ""
    aabne: int = 0        # heraf på åbne sager
    lukkede: int = 0      # heraf på lukkede sager
    lis: str = ""         # aktiv | inaktiv | ikke i brugerlisten ("" = ikke tjekket)
    organisering: str = ""  # sagernes område (PPR, BOR, EMN), kun for sager


AKTIV = "aktiv"
INAKTIV = "inaktiv"
IKKE_I_LISTEN = "ikke i brugerlisten"


def marker_aktive(fund: list[Fund], personer: dict[str, Any]) -> None:
    """Sæt ``lis`` på fund med en AZ-ident ud fra LIS' brugerhistorik
    (``sagsbehandlere.laes_brugerliste``: AZ -> Person med ``aktiv``)."""
    for f in fund:
        if f.az:
            p = personer.get(f.az.casefold())
            f.lis = IKKE_I_LISTEN if p is None else (AKTIV if p.aktiv else INAKTIV)


def aktive_opsummering(fund: list[Fund]) -> dict[str, dict[str, tuple[int, int, int]]]:
    """kilde -> lis-status -> (personer, i alt, heraf åbne) for AZ_UKENDT."""
    ud: dict[str, dict[str, tuple[int, int, int]]] = {}
    for kilde in (SAG, INDSATS):
        c: dict[str, list] = {k: [set(), 0, 0] for k in (AKTIV, INAKTIV, IKKE_I_LISTEN)}
        for f in fund:
            if f.kilde == kilde and f.kategori == AZ_UKENDT and f.lis in c:
                t = c[f.lis]
                t[0].add(f.az)
                t[1] += f.antal
                t[2] += f.aabne
        ud[kilde] = {k: (len(v[0]), v[1], v[2]) for k, v in c.items()}
    return ud


def klassificer_sag(go: str, noegletabel: dict[str, str], findes: Any) -> tuple[str, str]:
    """Som BrugerOpslag.find_bruger(). ``findes(az) -> bool``."""
    az = find_az(go)
    if az and findes(az):
        return AZ_I_VAERDIEN, az
    tabel_az = noegletabel.get(go.strip())
    if tabel_az and findes(tabel_az):
        return NOEGLETABEL, tabel_az
    if az or tabel_az:
        return AZ_UKENDT, az or tabel_az or ""
    return UKENDT, ""


def klassificer_indsats(go: str, kodelister: Any, i_listen: Any,
                        unikt_navn: Any) -> tuple[str, str]:
    """Som tilbudsfelter._sagsbehandler(). ``i_listen(az) -> bool``,
    ``unikt_navn(navn) -> bool``."""
    go_az = _az_ident(go)
    if go_az and i_listen(go_az):
        return AZ_I_VAERDIEN, go_az
    hit = kodelister.sagsbehandler(go)
    if hit:
        az, navn = hit
        if i_listen(az) or (navn and unikt_navn(navn)):
            return NOEGLETABEL, az
        return AZ_UKENDT, az
    if go_az:
        return AZ_UKENDT, go_az
    return UKENDT, ""


def _sagernes_vaerdier(db: Any) -> list[dict[str, Any]]:
    """Pr. sagsbehandlerværdi og sagsstatus."""
    return db.hent_alle(
        "SELECT LTRIM(RTRIM(Sagsbehandler)) AS vaerdi, Sagsstatus AS status, "
        "Organisering AS organisering, COUNT(*) AS antal "
        "FROM GOStaging.dbo.Cases "
        "WHERE ISNULL(Organisering, N'') <> N'ELM' "
        "AND NULLIF(LTRIM(RTRIM(Sagsbehandler)), N'') IS NOT NULL "
        "GROUP BY LTRIM(RTRIM(Sagsbehandler)), Sagsstatus, Organisering")


def _indsatsernes_vaerdier(db: Any) -> list[dict[str, Any]]:
    """Pr. type, sagsbehandlerværdi og status på indsatsens SAG."""
    return db.hent_alle(
        "SELECT f.Indholdstype AS type, LTRIM(RTRIM(f.Sagsbehandler)) AS vaerdi, "
        "c.Sagsstatus AS status, COUNT(*) AS antal "
        "FROM GOStaging.dbo.Foranstaltningsdata AS f "
        "LEFT JOIN GOStaging.dbo.Cases AS c ON c.GOSagsID = f.SagsId "
        "WHERE NULLIF(LTRIM(RTRIM(f.Sagsbehandler)), N'') IS NOT NULL "
        "GROUP BY f.Indholdstype, LTRIM(RTRIM(f.Sagsbehandler)), c.Sagsstatus")


def _saml(raekker: list[dict[str, Any]], noegle: Any) -> dict[Any, Counter]:
    """Rækker pr. status -> én Counter pr. nøgle med antal pr. statusgruppe."""
    ud: dict[Any, Counter] = defaultdict(Counter)
    for r in raekker:
        n = noegle(r)
        if n is not None:
            ud[n][status_gruppe(r.get("status"))] += int(r["antal"])
    return ud


def _liste_pr_type(k: Any, katalog: Any) -> dict[str, int]:
    """Foranstaltningstype -> id på værdilisten bag dens Sagsbehandler-felt."""
    m = k.kodelister
    ud: dict[str, int] = {}
    for noegle, opslag in m.poster_med_praefiks(FELT_LISTE, "").items():
        if not noegle.endswith(f"|{SAGSBEHANDLER_KOLONNE}") or opslag.handling == "ignorer":
            continue
        mappetype = noegle.rsplit("|", 1)[0]
        tilbud = m.slaa_op("tilbud", mappetype, paakraevet=False)
        feltnavn = (opslag.sbsys_vaerdi or "").strip().casefold()
        if not tilbud or m.er_udeladt("tilbud", mappetype):
            continue
        felter = [f for f in katalog.felter(int(tilbud))
                  if f.navn.strip().casefold() == feltnavn and f.liste_id is not None]
        if len(felter) == 1:
            ud[mappetype] = int(felter[0].liste_id)
    return ud


def koer(k: Any) -> list[Fund]:
    fund: list[Fund] = []

    # Sagerne: SBSYS-brugere.
    brugere = BrugerOpslag(k)
    tabel = brugere.noegletabel()
    sag_raekker = _sagernes_vaerdier(k.db)
    omraader: dict[str, set[str]] = defaultdict(set)
    for r in sag_raekker:
        if r.get("organisering"):
            omraader[str(r["vaerdi"])].add(str(r["organisering"]).strip())
    sager = _saml(sag_raekker, lambda r: str(r["vaerdi"]))
    for i, (go, c) in enumerate(sorted(sager.items()), 1):
        kat, az = klassificer_sag(go, tabel, lambda a: brugere.bruger_id(a) is not None)
        fund.append(Fund(SAG, go, sum(c.values()), kat, az, c[AABEN], c[LUKKET],
                         organisering=", ".join(sorted(omraader[go]))))
        if i % 200 == 0:
            log.info("Sager: %d/%d sagsbehandlerværdier tjekket", i, len(sager))

    # Indsatserne: valgmuligheder i LIS' liste.
    katalog = TilbudsfeltKatalog(k.bu_klient, k.endpoints)
    lister = _liste_pr_type(k, katalog)
    pr_vaerdi = _saml(
        _indsatsernes_vaerdier(k.db),
        lambda r: (lister[str(r["type"])], str(r["vaerdi"])) if str(r["type"]) in lister else None)
    for (liste_id, go), c in sorted(pr_vaerdi.items()):
        muligheder = katalog.muligheder(liste_id)

        def i_listen(az: str, liste_id: int = liste_id, muligheder: list = muligheder) -> bool:
            return bool(find_paa_az(katalog, muligheder, az, liste_id))

        def unikt_navn(navn: str, muligheder: list = muligheder) -> bool:
            n = navn.strip().casefold()
            return sum(1 for m in muligheder
                       if str(m.get("vaerdiMulighed") or "").strip().casefold() == n) == 1

        kat, az = klassificer_indsats(go, k.kodelister, i_listen, unikt_navn)
        fund.append(Fund(INDSATS, go, sum(c.values()), kat, az, c[AABEN], c[LUKKET]))
    return fund


def opsummering(fund: list[Fund]) -> dict[str, dict[str, tuple[int, int, int, int]]]:
    """kilde -> kategori -> (forskellige værdier, i alt, heraf åbne, heraf lukkede)."""
    ud: dict[str, dict[str, tuple[int, int, int, int]]] = {}
    for kilde in (SAG, INDSATS):
        c: dict[str, list[int]] = {kat: [0, 0, 0, 0] for kat in KATEGORIER}
        for f in fund:
            if f.kilde == kilde:
                t = c[f.kategori]
                t[0] += 1
                t[1] += f.antal
                t[2] += f.aabne
                t[3] += f.lukkede
        ud[kilde] = {kat: tuple(v) for kat, v in c.items()}  # type: ignore[misc]
    return ud


def skriv(fund: list[Fund], sti: Path) -> Path:
    """Excel uden for repoet:

    * fanen ``Sagsbehandler``: de ukendte stavemåder, én pr. række — samme
      form som fanen i distinkte_vaerdier.xlsx, så filen kan gives direkte
      til ``konv vaerdier sagsbehandlere``.
    * fanen ``ikke_koblet``: alle der ender på systemkontoen/tomt, med
      kategori, AZ og antal.
    """
    import openpyxl

    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = "Sagsbehandler"
    ark.append(["Sagsbehandler"])
    for go in sorted({f.go_vaerdi for f in fund if f.kategori == UKENDT}, key=str.casefold):
        ark.append([go])
    ikke = bog.create_sheet("ikke_koblet")
    ikke.append(["kilde", "kategori", "go_vaerdi", "az", "lis_brugerliste", "antal",
                 "paa_aabne_sager", "paa_lukkede_sager"])
    for f in sorted((f for f in fund if f.kategori not in KOBLET),
                    key=lambda f: (f.kilde, f.kategori, -f.aabne, -f.antal, f.go_vaerdi)):
        ikke.append([f.kilde, f.kategori, f.go_vaerdi, f.az, f.lis, f.antal, f.aabne,
                     f.lukkede])
    sti.parent.mkdir(parents=True, exist_ok=True)
    bog.save(sti)
    return sti


# --- personer-gennemsyn (09-12-2026) ---------------------------------------
#
# Én række pr. person (AZ-ident) der mangler som bruger i SBSYS og/eller i
# LIS' sagsbehandler-liste på indsatser. Samme form som
# sagsbehandlere-gennemsyn.xlsx, så de eksisterende værktøjer kan læse den:
#
#   sagsbehandlere-gem  tager godkendte rækker med mangler_i_indsatsliste = ja
#   systembrugere       tager godkendte rækker med mangler_bruger_i_sbsys = ja
#
# Status er altid 'forslag': intet kommer med uden et x i 'godkendt'.

PERSON_KOLONNER = [
    "liste", "go_vaerdi", "foreslaaet_az", "foreslaaet_navn", "aktiv", "slutdato",
    "status", "overfoert", "begrundelse", "kandidater", "godkendt", "rettet_vaerdi",
    "kommentar",
    "mangler_bruger_i_sbsys", "mangler_i_indsatsliste", "organisering",
    "sager_aabne", "sager_lukkede", "indsatser_aabne", "indsatser_lukkede",
    "i_systembruger_listen", "i_sagsbehandler_listen"]
MANGLER_BRUGER = "mangler_bruger_i_sbsys"
MANGLER_INDSATSLISTE = "mangler_i_indsatsliste"


@dataclass
class PersonRaekke:
    az: str
    go_vaerdi: str = ""
    navn: str = ""
    aktiv: str = ""
    slutdato: str = ""
    lis: str = ""
    mangler_bruger: bool = False
    mangler_i_listen: bool = False
    organisering: set = None  # type: ignore[assignment]
    sager_aabne: int = 0
    sager_lukkede: int = 0
    indsatser_aabne: int = 0
    indsatser_lukkede: int = 0
    i_systembruger: bool = False
    i_sagsbehandler: bool = False

    def __post_init__(self) -> None:
        if self.organisering is None:
            self.organisering = set()


def personer(fund: list[Fund], lis: dict[str, Any] | None,
             systembruger_az: set[str], sagsbehandler_az: set[str]) -> list[PersonRaekke]:
    """De ikke-koblede med en kendt AZ, samlet pr. person."""
    pr_az: dict[str, PersonRaekke] = {}
    for f in fund:
        if f.kategori != AZ_UKENDT or not f.az:
            continue
        az = f.az.casefold()
        p = pr_az.setdefault(az, PersonRaekke(az))
        # Stavemåden med flest sager/indsatser står som go_vaerdi.
        if not p.go_vaerdi or f.antal > getattr(p, "_bedste", 0):
            p.go_vaerdi = f.go_vaerdi
            p._bedste = f.antal  # type: ignore[attr-defined]
        if f.kilde == SAG:
            p.mangler_bruger = True
            p.sager_aabne += f.aabne
            p.sager_lukkede += f.lukkede
            p.organisering.update(o.strip() for o in f.organisering.split(",") if o.strip())
        else:
            p.mangler_i_listen = True
            p.indsatser_aabne += f.aabne
            p.indsatser_lukkede += f.lukkede
    for p in pr_az.values():
        person = (lis or {}).get(p.az)
        if person is not None:
            p.navn = person.seneste_navn
            p.aktiv = "ja" if person.aktiv else "nej"
            p.slutdato = f"{person.slutdato:%d-%m-%Y}" if person.slutdato else ""
            p.lis = AKTIV if person.aktiv else INAKTIV
        else:
            p.lis = IKKE_I_LISTEN if lis is not None else ""
        p.i_systembruger = p.az in systembruger_az
        p.i_sagsbehandler = p.az in sagsbehandler_az
    return sorted(pr_az.values(), key=lambda p: (
        p.lis != AKTIV, -(p.sager_aabne + p.indsatser_aabne), p.navn.casefold()))


def skriv_personer(raekker: list[PersonRaekke], sti: Path) -> Path:
    import openpyxl
    from openpyxl.styles import Font

    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = "personer"
    ark.append(PERSON_KOLONNER)
    for p in raekker:
        mangler = []
        if p.mangler_bruger:
            mangler.append(f"ingen bruger i SBSYS ({p.sager_aabne} åbne sager)")
        if p.mangler_i_listen:
            mangler.append(f"ikke i indsatslisten ({p.indsatser_aabne} åbne indsatser)")
        lister = [n for n, ja in (("systembruger", p.mangler_bruger),
                                  ("sagsbehandler", p.mangler_i_listen)) if ja]
        ark.append([
            " + ".join(lister), p.go_vaerdi, p.az, p.navn, p.aktiv, p.slutdato,
            "forslag", "", "; ".join(mangler) + (f"; {p.lis}" if p.lis else ""), "",
            "", "", "",
            "ja" if p.mangler_bruger else "nej", "ja" if p.mangler_i_listen else "nej",
            ", ".join(sorted(p.organisering)),
            p.sager_aabne, p.sager_lukkede, p.indsatser_aabne, p.indsatser_lukkede,
            "ja" if p.i_systembruger else "nej", "ja" if p.i_sagsbehandler else "nej"])
    for c in ark[1]:
        c.font = Font(bold=True)
    ark.freeze_panes = "A2"
    ark.auto_filter.ref = ark.dimensions
    sti.parent.mkdir(parents=True, exist_ok=True)
    bog.save(sti)
    return sti
