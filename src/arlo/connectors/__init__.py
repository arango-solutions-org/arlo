"""Source connectors. Add a new source type by writing a Connector and listing it here."""
from __future__ import annotations

from .base import CollectResult, Connector
from .git import GitConnector
from .simple import DropFolderConnector, LinksConnector, WebConnector
from .systems import ConfluenceConnector, DriveConnector, JiraConnector

CONNECTORS: dict[str, type[Connector]] = {
    c.type_name: c
    for c in (
        GitConnector,
        WebConnector,
        DropFolderConnector,
        LinksConnector,
        JiraConnector,
        ConfluenceConnector,
        DriveConnector,
    )
}

__all__ = ["CONNECTORS", "CollectResult", "Connector"]
