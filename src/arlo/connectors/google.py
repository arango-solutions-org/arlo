"""
Google Drive, for specific files and folders only (never the whole drive).

Authentication: a service account key file (GOOGLE_SERVICE_ACCOUNT_FILE). Share
each file or folder with the service account's email address, read-only.
Needs the optional dependency: pip install "arlo[gdrive]".
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import requests

from ..documents import file_to_markdown, tidy_markdown
from ..settings import Settings

API = "https://www.googleapis.com/drive/v3"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

# Google-native types and what to export them as.
EXPORTS = {
    "application/vnd.google-apps.document": ("text/markdown", ".md"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".txt"),
}
DOWNLOADABLE = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/markdown": ".md",
    "text/plain": ".txt",
    "text/html": ".html",
}


class DriveClient:
    def __init__(self, settings: Settings):
        if not settings.google_service_account_file:
            raise RuntimeError("Google Drive needs GOOGLE_SERVICE_ACCOUNT_FILE in .env")
        try:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError('Google Drive needs: pip install "arlo[gdrive]"') from exc
        creds = service_account.Credentials.from_service_account_file(
            settings.google_service_account_file, scopes=SCOPES
        )
        creds.refresh(Request())
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {creds.token}"

    def get(self, path: str, **params):
        response = self.session.get(API + path, params={"supportsAllDrives": "true", **params}, timeout=120)
        if response.status_code >= 400:
            raise RuntimeError(f"Drive GET {path} -> {response.status_code}: {response.text[:300]}")
        return response

    def file(self, file_id: str) -> dict:
        return self.get(f"/files/{file_id}", fields="id,name,mimeType,modifiedTime,webViewLink,trashed").json()

    def children(self, folder_id: str) -> list[dict]:
        files, token = [], None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,webViewLink)",
                "pageSize": 200,
                "includeItemsFromAllDrives": "true",
            }
            if token:
                params["pageToken"] = token
            data = self.get("/files", **params).json()
            files.extend(data.get("files", []))
            token = data.get("nextPageToken")
            if not token:
                return files

    def markdown(self, meta: dict) -> tuple[str, str]:
        """(title, Markdown) for a Drive file."""
        mime = meta["mimeType"]
        title = Path(meta["name"]).stem
        if mime in EXPORTS:
            export_mime, _ = EXPORTS[mime]
            text = self.get(f"/files/{meta['id']}/export", mimeType=export_mime).text
            return title, tidy_markdown(text)
        if mime in DOWNLOADABLE:
            content = self.get(f"/files/{meta['id']}", alt="media").content
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"file{DOWNLOADABLE[mime]}"
                path.write_bytes(content)
                file_title, body = file_to_markdown(path)
            return title or file_title, body
        raise RuntimeError(f"unsupported Drive file type {mime}")
