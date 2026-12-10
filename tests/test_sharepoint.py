"""Upload af oversigten til SharePoint (sharepoint.py) og oversigten som bytes."""

from __future__ import annotations

import pytest

from konvertering import oversigt, sharepoint


def test_maalet_er_mburpa_og_mappen():
    m = sharepoint.Maal()
    assert m.site == "https://aarhuskommune.sharepoint.com/teams/MBURPA"
    assert m.mappe_sti == "/teams/MBURPA/Delte dokumenter/Konvertering GO - SBSYS"


def test_manglende_legitimation_siges_tydeligt(monkeypatch):
    for n in sharepoint.MILJOE:
        monkeypatch.delenv(n, raising=False)
    with pytest.raises(sharepoint.SharePointFejl, match="TENANT"):
        sharepoint.legitimation()


def test_oversigten_kan_laves_som_bytes():
    import io

    import openpyxl
    data = oversigt.som_bytes([{k: "" for k in oversigt.KOLONNER}])
    ark = openpyxl.load_workbook(io.BytesIO(data)).active
    assert [c.value for c in ark[1]] == oversigt.KOLONNER and ark.max_row == 2
