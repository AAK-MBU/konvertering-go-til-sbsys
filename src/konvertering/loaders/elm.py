"""Digitale mapper (ELM) — dokumenter til EKSISTERENDE mapper (30-11-2026).

En ELM-række i GO (``ELM-2022-123456-005``) er en UNDERMAPPE med et CPR.
Barnet har allerede en digital mappe i SBSYS pr. institution, oprettet af en
af skabelonerne "Digital mappe - skole/dagtilbud/klub/specialskole/
specialdagtilbud/specialklub", og mappens delforløb findes allerede.

Det gælder de ÅBNE. Er alle barnets undermapper på institutionen lukkede i GO,
har SBSYS ingen mappe, og sagstrinnet opretter den (16-12-2026) - se
SagLoader._opret_digital_mappe. Den registreres bagefter i core-API'et
(barn, institution, gruppe), når den lukkes - ellers er den ingen rigtig DM.
Tomme undermapper springes over, MEDMINDRE hele barnets mappe er lukket og
tom: så oprettes den alligevel, for overblikkets skyld (besluttet 21-12-2026),
af den første undermappe.

For de åbne oprettes der INGEN sag. Sagstrinnet finder mappen og skriver dens id
i konv.id_map som ELM-rækkens "sag"; dokumenttrinnet lægger dokumenterne i
det delforløb undermappen svarer til.

Mappen findes på:
  1. barnets CPR (PrimaerPerson) og de digitale mappers skabeloner,
  2. titlen, der ender på " – <institution>" — præcis GO's Institutionsnavn
     (set i prod 30-11-2026: "DM – <barn> – Tranbjergskolen"). Ansættelses-
     stedet kan IKKE bruges: på klubmapper er det området, ikke klubben.

Delforløbet findes på: mappens type (fra skabelonen) + GO's undermappe
(Sagsnavn) -> kodelisten ``elm_delforloeb`` -> delforløbets navn i SBSYS ->
mappens eget delforløb med det navn.

Intet gættes: ingen mappe, flere mapper, en ukendt undermappe eller et
delforløb mappen ikke har -> afvisning med egen regel.
"""

from __future__ import annotations

import re
from typing import Any

from ..sbsys.errors import ValideringsFejl

ELM = "ELM"
SKABELON_PRAEFIKS = "digital mappe -"
DELFORLOEB_LISTE = "elm_delforloeb"
# GO's institutionsnummer -> navnet i mappens titel, skabelonens id og
# institutionens systembruger. Hentet fra SBSYS' egne mapper 16-12-2026.
INSTITUTION_LISTE = "elm_institution"
SKABELON_LISTE = "elm_skabelon"
BEHANDLER_LISTE = "elm_behandler"
# GO's institutionsnummer -> SBSYS' egen institution (sbsys_vaerdi = id, sbsys_tekst =
# institutionType). Fra SbsysNetDrift_BoernOgUnge External*Reference.ExternalKey
# (LIS' nøgler = GO's numre), 21-12-2026. Bruges til at registrere de mapper vi opretter.
INSTITUTION_ID_LISTE = "elm_institution_id"
# Institutioner der IKKE findes i SBSYS' institutionsregister, men hvis lukkede
# mapper alligevel oprettes (29-12-2026): oprettet, lukket og med LÅST adgang,
# men ikke registreret som digital mappe. Kun numre der står her - ét ja pr.
# institution. Registrering og adgang afventer en beslutning.
UREGISTRERET_LISTE = "elm_uregistreret"
# Skabelonens type -> institutionType i core-API'et (DigitalMappe.InstitutionType 0/1/2).
DM_INSTITUTIONSTYPE = {"1": "Uddannelse", "4": "Uddannelse", "2": "DagtilbudAfdeling",
                       "5": "DagtilbudAfdeling", "3": "Klub", "6": "Klub"}
SKABELON_TYPER = {"1": "skole", "2": "dagtilbud", "3": "klub", "4": "specialskole",
                  "5": "specialdagtilbud", "6": "specialklub"}
# konv.id_map.sbsys_nummer på de mapper konverteringen selv har oprettet.
OPRETTET = "OPRETTET digital mappe"


def mappe_praefiks(go_sags_id: str) -> str:
    """"ELM-2024-007577-003" -> "ELM-2024-007577-": undermapperne i GO deler
    alt undtagen den sidste del."""
    return go_sags_id.rpartition("-")[0] + "-"


def mappe_titel(barn: str, institution: str) -> str:
    """Som SBSYS' egne (57.932 mapper, 16-12-2026). Kan IKKE rettes bagefter."""
    return f"DM – {barn.strip()} – {institution.strip()}"


def norm(tekst: str | None) -> str:
    """Til sammenligning: små bogstaver, lige bindestreg, ét mellemrum."""
    t = (tekst or "").replace("–", "-").replace("—", "-").casefold()
    return re.sub(r"\s+", " ", t).strip()


def mappetype(skabelon_navn: str | None) -> str | None:
    """"Digital mappe - specialskole " -> "specialskole". Ellers None."""
    n = norm(skabelon_navn)
    if not n.startswith(SKABELON_PRAEFIKS):
        return None
    return n[len(SKABELON_PRAEFIKS):].strip() or None


def titel_slutter_paa(titel: str | None, institution: str | None) -> bool:
    """Ender titlen på " - <institution>"? Kun efter en bindestreg, så
    "Klubben Tranbjerg" ikke rammer "… - Tranbjerg"."""
    inst = norm(institution)
    return bool(inst) and norm(titel).endswith(f"- {inst}")


class DigitalMapper:
    """Opslag mod SBSYS. Alt huskes for kørslen. Kun læsning."""

    def __init__(self, k: Any) -> None:
        self.k = k
        self._skabelon_ider: list[int] | None = None
        self._mappe: dict[int, dict[str, Any]] = {}
        self._delforloeb: dict[int, dict[str, int]] = {}

    # --- mappen -------------------------------------------------------------

    def skabelon_ider(self) -> list[int]:
        if self._skabelon_ider is None:
            op = self.k.endpoints.operation("hent_skabeloner")
            svar = self.k.klient.kald(op.metode, op.sti, operation="hent_skabeloner",
                                      forventede_status=op.forventede_status)
            raekker = svar.krop if isinstance(svar.krop, list) else \
                self.k.endpoints.soegningstraef(svar.krop)
            self._skabelon_ider = sorted(
                int(r["Id"]) for r in raekker
                if isinstance(r, dict) and r.get("Id") is not None
                and mappetype(r.get("Navn")))
            if not self._skabelon_ider:
                raise ValideringsFejl("SBSYS har ingen 'Digital mappe - …'-skabeloner",
                                      regel="dm_ingen_skabeloner", felt="skabelon")
        return self._skabelon_ider

    def find(self, cpr: str, institution: str | None) -> dict[str, Any]:
        """Barnets digitale mappe på institutionen: {"Id", "Nummer", "type"}."""
        if not (institution or "").strip():
            raise ValideringsFejl("ELM-rækken har intet Institutionsnavn - mappen kan ikke "
                                  "vælges", regel="dm_uden_institution", felt="institution")
        e = self.k.endpoints
        op = e.operation("soeg_sag")
        kriterier = e.byg_payload("sagssoegning", {"primaer_person": cpr})
        kriterier["SagsSkabeloner"] = self.skabelon_ider()
        svar = self.k.klient.kald(op.metode, op.sti, operation="soeg_sag",
                                  json=e.soegningskrop(kriterier),
                                  forventede_status=(200, 204, 404))
        mapper = [r for r in e.soegningstraef(svar.krop if svar.status == 200 else None)
                  if isinstance(r, dict)]
        traef = [r for r in mapper
                 if titel_slutter_paa(r.get("SagsTitel") or r.get("Titel"), institution)]
        if not traef:
            raise ValideringsFejl(
                f"Barnet har {len(mapper)} digitale mapper, men ingen på institutionen",
                regel="dm_ikke_fundet", felt="institution")
        if len(traef) > 1:
            raise ValideringsFejl(f"{len(traef)} digitale mapper på samme institution",
                                  regel="dm_tvetydig", felt="institution")
        r = traef[0]
        sag_id = int(r.get("Id") or r.get("id"))
        skabelon = (r.get("SagSkabelon") or {}).get("Navn") if isinstance(
            r.get("SagSkabelon"), dict) else None
        info = {"Id": sag_id, "Nummer": r.get("Nummer"),
                "type": mappetype(skabelon) if skabelon else None}
        self._mappe[sag_id] = info
        return info

    def type_for(self, sag_id: int) -> str:
        """Mappens type, ud fra skabelonen. Slås op i SBSYS hvis ikke kendt."""
        info = self._mappe.get(sag_id)
        if not info or not info.get("type"):
            op = self.k.endpoints.operation("hent_sag", sag_id=sag_id)
            krop = self.k.klient.kald(op.metode, op.sti, operation="hent_sag",
                                      forventede_status=op.forventede_status).krop or {}
            skabelon = (krop.get("SagSkabelon") or {}).get("Navn") if isinstance(krop, dict) \
                else None
            info = {**(info or {}), "Id": sag_id, "type": mappetype(skabelon)}
            self._mappe[sag_id] = info
        if not info["type"]:
            raise ValideringsFejl("Sagen er ikke en digital mappe", regel="dm_ikke_mappe",
                                  felt="skabelon")
        return info["type"]

    def husk(self, sag_id: int, skabelon_id: str) -> None:
        """En mappe vi selv har oprettet: typen kendes fra skabelonen."""
        self._mappe[sag_id] = {"Id": sag_id, "type": SKABELON_TYPER.get(str(skabelon_id))}

    # --- delforløbet --------------------------------------------------------

    def delforloeb(self, sag_id: int) -> dict[str, int]:
        """Mappens delforløb: normaliseret titel -> delforløbets id."""
        if sag_id not in self._delforloeb:
            op = self.k.endpoints.operation("hent_delforloeb", sag_id=sag_id)
            krop = self.k.klient.kald(op.metode, op.sti, operation="hent_delforloeb",
                                      forventede_status=op.forventede_status).krop
            self._delforloeb[sag_id] = {
                norm(d.get("Titel")): int(d.get("ID") or d.get("Id"))
                for d in (krop if isinstance(krop, list) else []) if isinstance(d, dict)}
        return self._delforloeb[sag_id]

    def delforloeb_id(self, sag_id: int, undermappe: str | None, kodelister: Any) -> int:
        """GO's undermappe -> id på det rigtige delforløb i mappen."""
        type_ = self.type_for(sag_id)
        noegle = f"{type_}|{(undermappe or '').strip()}"
        navn = kodelister.slaa_op(DELFORLOEB_LISTE, noegle, paakraevet=False)
        if not navn:
            raise ValideringsFejl(
                f"Undermappen har intet delforløb i elm_delforloeb ({type_})",
                regel="delforloeb_ukendt", felt="undermappe", vaerdi=noegle)
        return self.delforloeb_med_navn(sag_id, navn)

    def delforloeb_med_navn(self, sag_id: int, navn: str) -> int:
        """Sagens eget delforløb med det navn. Findes det ikke: afvisning."""
        did = self.delforloeb(sag_id).get(norm(navn))
        if did is None:
            raise ValideringsFejl(f"Sagen har intet delforløb '{navn}'",
                                  regel="delforloeb_mangler_i_mappen", felt="delforloeb",
                                  vaerdi=navn)
        return did
