"""The claim ledger: every atomic claim, where it came from, who wrote it, and what the reviewers decided."""

from __future__ import annotations

from collections.abc import Iterable

from .models import Claim, ClaimStatus, ClaimType


class ClaimLedger:
    def __init__(self, claims: Iterable[Claim] = ()):
        self._claims: dict[str, Claim] = {c.id: c for c in claims}
        self._next = len(self._claims) + 1

    def new_id(self) -> str:
        cid = f"c{self._next}"
        self._next += 1
        return cid

    def add(self, claim: Claim) -> Claim:
        self._claims[claim.id] = claim
        return claim

    def get(self, cid: str) -> Claim | None:
        return self._claims.get(cid)

    def all(self) -> list[Claim]:
        return list(self._claims.values())

    def by_status(self, *statuses: ClaimStatus) -> list[Claim]:
        return [c for c in self._claims.values() if c.status in statuses]

    def by_author(self, author: str, *statuses: ClaimStatus) -> list[Claim]:
        return [c for c in self._claims.values() if c.author == author and (not statuses or c.status in statuses)]

    def supported(self) -> list[Claim]:
        return self.by_status(ClaimStatus.SUPPORTED)

    def set_status(self, cid: str, status: ClaimStatus, note: str | None = None) -> None:
        c = self._claims[cid]
        c.status = status
        if note:
            c.review_notes.append(note)

    def withdraw_author(self, author: str) -> list[str]:
        """Before a worker revises, its non-supported claims are withdrawn; the revision replaces them."""
        ids = []
        for c in self.by_author(author, ClaimStatus.PENDING, ClaimStatus.REJECTED, ClaimStatus.DISPUTED):
            c.status = ClaimStatus.WITHDRAWN
            ids.append(c.id)
        return ids

    def stats(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for c in self._claims.values():
            out[c.status.value] = out.get(c.status.value, 0) + 1
        return out

    @staticmethod
    def needs_evidence(c: Claim) -> bool:
        return c.type == ClaimType.FACTUAL
