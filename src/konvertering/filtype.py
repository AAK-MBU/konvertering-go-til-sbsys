"""Filtypen ud fra filens første bytes (21-12-2026).

GO har filer uden filendelse i navnet. En kladde i SBSYS skal have en
endelse ("FileExtension can not be empty", HTTP 400), ellers ved SBSYS ikke
hvilket program der åbner den. 4 kladder i Børneterapien-bølgen 20-12-2026
manglede den; alle fire var PDF'er.

Kun typer med en fast signatur, eller en zip med Office' egne mapper. Det
gamle Office-format og Outlook .msg (OLE) er bevidst udeladt (besluttet
21-12-2026): typen kan kun gættes ud fra strømnavne i filen, og en fil kan
indeholde en anden types navn (fx et Word-dokument indlejret i Excel).
Er vi i tvivl, gættes der ikke: så returneres None, og kladden afvises med
en regel, der kan ses.
"""

from __future__ import annotations

import io
import re
import zipfile

_ENDELSE = re.compile(r"\.([A-Za-z0-9]{1,5})$")


def har_endelse(navn: str | None) -> bool:
    """Ender navnet på en rigtig filendelse (1-5 bogstaver/tal efter et punktum)?"""
    return bool(_ENDELSE.search((navn or "").strip()))


def endelse_fra_indhold(indhold: bytes) -> str | None:
    """Filendelsen (uden punktum) ud fra indholdet, eller None hvis ukendt."""
    hoved = indhold[:32]
    if hoved.startswith(b"%PDF"):
        return "pdf"
    if hoved.startswith(b"PK\x03\x04"):
        return _office_zip(indhold)
    if hoved.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if hoved.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if hoved.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if hoved.startswith(b"{\\rtf"):
        return "rtf"
    if hoved.lstrip(b"\xef\xbb\xbf").startswith(b"[InternetShortcut]"):
        return "url"
    return None


def _office_zip(indhold: bytes) -> str | None:
    """docx/xlsx/pptx er zip-filer; mappen indeni afgør hvilken."""
    try:
        with zipfile.ZipFile(io.BytesIO(indhold)) as z:
            navne = z.namelist()
    except (zipfile.BadZipFile, ValueError):
        return None
    for mappe, endelse in (("word/", "docx"), ("xl/", "xlsx"), ("ppt/", "pptx")):
        if any(n.startswith(mappe) for n in navne):
            return endelse
    return None

