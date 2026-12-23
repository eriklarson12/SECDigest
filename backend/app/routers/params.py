"""Path-parameter validation and EDGAR error mapping shared by the routers (roadmap 19.9).

A client-supplied CIK or accession reaches EDGAR URLs, so every `{cik}` route takes `CikPath`;
`tests/test_security.py` fails on one that does not."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

import httpx
from fastapi import Depends, HTTPException

from app.models.schemas import ACCESSION_RE, CIK_RE
from app.services import edgar


def valid_cik(cik: str) -> str:
    """The unpadded CIK, so both spellings share one cache entry; 422 on a malformed one."""
    if not CIK_RE.match(cik):
        raise HTTPException(status_code=422, detail="Invalid CIK format")
    return edgar.unpad_cik(cik)


def valid_accession(accession: str) -> str:
    """The dashless accession number; 422 on a malformed one."""
    if not ACCESSION_RE.match(accession):
        raise HTTPException(status_code=422, detail="Invalid accession number format")
    return accession.replace("-", "")


CikPath = Annotated[str, Depends(valid_cik)]
AccessionPath = Annotated[str, Depends(valid_accession)]


@contextmanager
def edgar_errors(not_found: str | None = None) -> Iterator[None]:
    """Map a failed EDGAR filings read to 502, or an EDGAR 404 to a 404 `not_found` when given."""
    try:
        yield
    except httpx.HTTPError as exc:
        if (
            not_found is not None
            and isinstance(exc, httpx.HTTPStatusError)
            and exc.response.status_code == 404
        ):
            raise HTTPException(status_code=404, detail=not_found)
        raise HTTPException(status_code=502, detail="Failed to fetch filings from EDGAR")
