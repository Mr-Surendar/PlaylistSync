"""Destination contract. In Milestones 1-3 there are NO mutating methods on
the contract at all; the only implementation is read-only."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..models import Inventory
from ..source.base import CancelToken, ProgressCallback


@dataclass
class DestinationStatus:
    ok: bool
    root: str
    problems: list[str] = field(default_factory=list)
    volume_identity: str | None = None


class DestinationAdapter(ABC):
    @abstractmethod
    def validate(self) -> DestinationStatus: ...

    @abstractmethod
    def enumerate(self, cancel: CancelToken | None = None,
                  progress: ProgressCallback | None = None) -> Inventory: ...
