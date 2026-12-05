"""Structured exceptions. Every failure mode has a distinct type so callers
never have to guess whether 'nothing found' means 'nothing exists'."""
from __future__ import annotations


class PlaylistSyncError(Exception):
    """Base class for all application errors."""


class TransportError(PlaylistSyncError):
    """A source transport (ADB/MTP/fake) failed."""


class DeviceDisconnected(TransportError):
    """The device went away or is not in a usable state."""


class PathNotFound(TransportError):
    """The path definitively does not exist."""


class AccessDenied(TransportError):
    """The path may exist but cannot be read. NEVER equivalent to 'missing'."""


class UnsupportedCapability(TransportError):
    """The transport cannot do this (e.g. source-side hashing)."""


class TransportTimeout(TransportError):
    """A command exceeded its time limit."""


class UnsafePath(PlaylistSyncError):
    """A relative path failed validation (traversal, absolute, reserved...)."""


class ReadOnlyViolation(PlaylistSyncError):
    """A mutation was attempted through a read-only adapter."""


class DestinationError(PlaylistSyncError):
    """The destination is missing, wrong, or unusable."""


class IncompleteInventoryError(PlaylistSyncError):
    """An incomplete snapshot was requested as a comparison input."""
