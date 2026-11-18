"""
`arlo backup`: keep the expensive part (the knowledge graph) so it never has to be rebuilt.

One timestamped folder per backup, by default backups/<db>-<YYYYmmdd-HHMMSS>/:

    dump/          arangodump of the whole Arlo database (ARLO_DB_NAME, default `arlo`):
                   AutoGraph's collections (documents, chunks, entities, relations,
                   communities, embeddings, partitions), views, analyzers, graph
                   definitions, and Arlo's own arlo_* collections (load status, file
                   IDs, feature timeline, review queue, sync history)
    corpus.tar.gz  the local corpus that was loaded (data/corpus), so the same
                   files can be uploaded again
    sources.yaml   the source registry at the time
    backup.json    what was backed up: server, version, project, collection counts

Not in the backup: the AI Suite project registration, its AutoGraph and
retriever services, the secret profile, and the uploaded copies of the files
(they live in the platform's file storage; corpus.tar.gz has the same text).
Those are cheap to recreate; the LLM work is in the database.

Uses `arangodump` if it is on PATH, otherwise the same tool from the ArangoDB
Docker image (ARLO_ARANGODUMP_IMAGE, default arangodb:3.12). The password is
handed over in an environment variable, never on the command line.

Restore (into a database of the same name on the target server):

    arangorestore --server.endpoint ssl://HOST:8529 --server.username USER \\
        --server.database arlo --create-database true \\
        --include-system-collections true --input-directory backups/<folder>/dump
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from .settings import Settings, get_settings

Log = Callable[[str], None]

PASSWORD_VAR = "ARLO_DUMP_PASSWORD"
USERNAME_VAR = "ARLO_DUMP_USERNAME"


class BackupError(RuntimeError):
    pass


def endpoint_for(arango_url: str, in_docker: bool = False) -> str:
    """https://host:8529 -> ssl://host:8529 (arangodump's endpoint form)."""
    parts = urlsplit(arango_url)
    scheme = "ssl" if parts.scheme == "https" else "tcp"
    host = parts.hostname or "localhost"
    if in_docker and host in ("127.0.0.1", "localhost", "::1"):
        host = "host.docker.internal"  # the laptop, seen from inside a container
    port = parts.port or (443 if scheme == "ssl" else 80)
    return f"{scheme}://{host}:{port}"


def _dump_command(settings: Settings, target: Path, threads: int) -> tuple[list[str], dict]:
    env = {**os.environ, PASSWORD_VAR: settings.arango_password, USERNAME_VAR: settings.arango_username}
    native = shutil.which("arangodump")
    options = [
        "--server.username", f"@{USERNAME_VAR}@",  # ArangoDB tools substitute @VAR@ from the environment
        "--server.password", f"@{PASSWORD_VAR}@",
        "--server.database", settings.db_name,
        "--include-system-collections", "true",   # graph definitions, analyzers
        "--dump-views", "true",
        "--compress-output", "true",
        "--overwrite", "true",
        "--threads", str(threads),
    ]
    if native:
        return [native, "--server.endpoint", endpoint_for(settings.arango_url), *options,
                "--output-directory", str(target)], env
    if not shutil.which("docker"):
        raise BackupError("Neither arangodump nor docker is installed. Install either one (arangodump comes with ArangoDB).")
    image = os.environ.get("ARLO_ARANGODUMP_IMAGE", "arangodb:3.12")
    command = [
        "docker", "run", "--rm",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "-e", PASSWORD_VAR, "-e", USERNAME_VAR,  # values come from this process's environment
        "--add-host", "host.docker.internal:host-gateway",
        "-v", f"{target.parent.resolve()}:/backup",
        "--entrypoint", "arangodump", image,
        "--server.endpoint", endpoint_for(settings.arango_url, in_docker=True), *options,
        "--output-directory", f"/backup/{target.name}",
    ]
    return command, env


def _describe_database(settings: Settings) -> dict:
    from .store import get_db, system_db

    sys_db = system_db(settings)
    if not sys_db.has_database(settings.db_name):
        raise BackupError(f"There is no database {settings.db_name!r} on {settings.arango_url} to back up.")
    db = get_db(settings, create=False)
    collections = {
        c["name"]: db.collection(c["name"]).count()
        for c in sorted(db.collections(), key=lambda c: c["name"])
        if not c["name"].startswith("_")
    }
    loaded = list(db.aql.execute(
        "FOR d IN arlo_documents COLLECT category = d.category, status = d.status WITH COUNT INTO n RETURN {category, status, n}"
    )) if "arlo_documents" in collections else []
    return {
        "server_version": sys_db.version(),
        "collections": collections,
        "graphs": [g["name"] for g in db.graphs()],
        "views": [v["name"] for v in db.views()],
        "loaded_documents": loaded,
    }


def run_backup(out_dir: str | None = None, include_corpus: bool = True, threads: int = 4,
               settings: Settings | None = None, log: Log = print) -> Path:
    settings = settings or get_settings()
    settings.require_platform()
    description = _describe_database(settings)
    total = sum(description["collections"].values())
    log(f"Backing up database {settings.db_name!r} from {settings.arango_url}: "
        f"{len(description['collections'])} collections, {total:,} documents")

    root = Path(out_dir).expanduser() if out_dir else settings.backup_dir
    root.mkdir(parents=True, exist_ok=True)
    folder = root / f"{settings.db_name}-{time.strftime('%Y%m%d-%H%M%S')}"
    folder.mkdir()
    dump = folder / "dump"

    command, env = _dump_command(settings, dump, threads)
    log(f". arangodump ({'docker ' + command[command.index('--entrypoint') + 2] if command[0] == 'docker' else command[0]}) ...")
    started = time.time()
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    output = (result.stdout + result.stderr).strip()
    (folder / "arangodump.log").write_text(output + "\n", encoding="utf-8")
    if result.returncode != 0:
        errors = [line for line in output.splitlines() if " ERROR " in line or "FATAL" in line]
        raise BackupError(f"arangodump failed ({result.returncode}): {(errors or output.splitlines() or ['no output'])[-1]}\n"
                          f"Full log: {folder / 'arangodump.log'}")
    log(f"  + dump done in {time.time() - started:.0f}s")

    if include_corpus and settings.corpus_dir.is_dir():
        with tarfile.open(folder / "corpus.tar.gz", "w:gz") as tar:
            tar.add(settings.corpus_dir, arcname="corpus")
        log("  + corpus.tar.gz")
    if settings.sources_file.is_file():
        shutil.copy2(settings.sources_file, folder / "sources.yaml")

    size = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
    manifest = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "server": settings.arango_url,
        "database": settings.db_name,
        "project": settings.project,
        "chat_model": settings.chat_model,
        "embedding_model": settings.embedding_model,
        "bytes": size,
        **description,
        "restore": (
            f"arangorestore --server.endpoint {endpoint_for(settings.arango_url)} --server.username USER "
            f"--server.database {settings.db_name} --create-database true --include-system-collections true "
            f"--input-directory {dump}"
        ),
    }
    (folder / "backup.json").write_text(json.dumps(manifest, indent=1, default=str) + "\n", encoding="utf-8")
    log(f"Backup: {folder} ({size / 1e6:.1f} MB)")
    return folder
