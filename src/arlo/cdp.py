"""
Everything Arlo does on the Arango Contextual Data Platform, in one place.

Uses the Arango AI Suite SDK where it has a call, and the platform's REST
endpoints through the SDK's signed-in connection where it doesn't yet
(Incremental Graph Updates, orchestration by file ID, strategy edits, file
deletes, the streaming retriever endpoint).

    database `arlo`, project `arlokb`, secret profile `arlokb-openai`
    File Manager scope per document: [arlokb, <category>]
    AutoGraph: one service per project; builds the corpus and knowledge graph
    AutoRAG: one retriever, answers questions
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import requests
from arango_ai_sdk import ArangoAIClient
from arango_ai_sdk.exceptions import (
    AutoGraphBusyError,
    IngestionFailedError,
    ProjectNotFoundError,
    ServiceError,
)
from arango_ai_sdk.models import QueryType

from .settings import Settings, get_settings

Log = Callable[[str], None]

FILES_API = "/_platform/filemanager/_db/{db}/rag-input"
QUERY_TYPES = {"unified": QueryType.UNIFIED, "local": QueryType.LOCAL, "global": QueryType.GLOBAL}


class PlatformError(RuntimeError):
    pass


class Platform:
    def __init__(self, settings: Settings | None = None, log: Log = print):
        self.settings = settings or get_settings()
        self.settings.require_platform()
        self.log = log
        self.ai = ArangoAIClient(
            base_url=self.settings.arango_url,
            username=self.settings.arango_username,
            password=self.settings.arango_password,
            verify=self.settings.verify_tls,
            db_name=self.settings.db_name,
        )
        self.comm = self.ai.communication
        self._project = None
        self._jwt: tuple[str, float] | None = None

    # ------------------------------------------------------------------ names
    @property
    def project_name(self) -> str:
        return self.settings.project

    @property
    def secret_profile_name(self) -> str:
        return f"{self.project_name}-openai"

    def module_name(self, category: str) -> str:
        # AutoGraph escapes "_" inside names as "=u"; Arlo's names avoid "_" so this stays readable.
        return f"{self.project_name.replace('_', '=u')}_{category.replace('_', '=u')}"

    def collection(self, suffix: str) -> str:
        return f"{self.project_name}_{suffix}"

    # ------------------------------------------------------------------ setup
    def project(self, create: bool = False):
        if self._project is not None:
            return self._project
        try:
            self._project = self.ai.project.get(project_name=self.project_name)
        except ProjectNotFoundError:
            if not create:
                raise PlatformError(f"No AI Suite project {self.project_name!r} yet. Run `arlo load` first.")
            self._project = self.ai.project.create(
                project_name=self.project_name,
                project_type="autograph",
                description="Arlo: ArangoDB and CDP documentation for Arango employees",
            )
            self.log(f"+ created AI Suite project `{self.project_name}`")
        return self._project

    def find_secret_profile(self) -> dict | None:
        offset = 0
        while True:
            page = self.comm.send_request("get", "/_platform/acp/v1/secrets", params={"offset": str(offset)})
            for profile in page.get("profiles", []):
                if profile.get("name") == self.secret_profile_name:
                    return profile
            if not page.get("hasMore") or not page.get("profiles"):
                return None
            offset += len(page["profiles"])

    def ensure_secret_profile(self) -> str:
        profile = self.find_secret_profile()
        if profile:
            return profile["profileId"]
        self.settings.require_openai()
        created = self.ai.secret_profile.create(
            name=self.secret_profile_name,
            secret=self.settings.openai_api_key,
            provider="openai",
            description=f"OpenAI key for {self.project_name} (Arlo)",
        )
        self.log(f"+ stored the OpenAI key as secret profile `{self.secret_profile_name}`")
        return created.profile_id

    def ensure_autograph(self, profile_id: str):
        project = self.project(create=True)
        autograph = project.autograph
        project.refresh()
        if not autograph.is_deployed:
            self.log("+ deploying AutoGraph (a new pod; can take a few minutes) ...")
            autograph.deploy(
                chat_api_provider="openai",
                embedding_api_provider="openai",
                chat_secret_profile_id=profile_id,
                embedding_secret_profile_id=profile_id,
                chat_model=self.settings.chat_model,
                embedding_model=self.settings.embedding_model,
                fps_recovery_username=self.settings.arango_username,
            )
        if not autograph.wait_until_ready(timeout=900):
            raise PlatformError("AutoGraph is not ready after 15 minutes. Run again to keep waiting.")
        return autograph

    def retriever(self, deploy: bool = False):
        project = self.project(create=deploy)
        project.refresh()
        retrievers = project.autorag.list()
        if retrievers:
            return retrievers[0]
        if not deploy:
            raise PlatformError("No retriever deployed yet. Run `arlo load` (or `arlo deploy-retriever`) first.")
        profile_id = self.ensure_secret_profile()
        self.log("+ deploying the retriever (AutoRAG; a new pod, can take a few minutes) ...")
        retriever = project.autorag.deploy(
            chat_api_provider="openai",
            embedding_api_provider="openai",
            chat_secret_profile_id=profile_id,
            embedding_secret_profile_id=profile_id,
            chat_model=self.settings.chat_model,
            embedding_model=self.settings.embedding_model,
        ).autorag
        if not retriever.wait_until_ready(timeout=900):
            raise PlatformError("The retriever is not ready after 15 minutes. Run again to keep waiting.")
        return retriever

    # ------------------------------------------------------------------ AutoGraph REST helpers
    @property
    def autograph_path(self) -> str:
        project = self.project()
        project.refresh()
        path = project.autograph.service_path
        if not path:
            raise PlatformError("AutoGraph is not deployed")
        return path.rstrip("/")

    def _autograph(self, method: str, endpoint: str, data=None, params=None, timeout: float | None = None):
        """Call an AutoGraph endpoint, waiting politely while another job holds the write lock."""
        deadline = time.monotonic() + 3 * 3600
        delay = 15
        while True:
            try:
                return self.comm.send_request(
                    method, f"{self.autograph_path}/{endpoint}", data=data, params=params, timeout=timeout
                )
            except ServiceError as exc:
                # 409 is also used for "nothing to import" answers, which waiting never changes.
                final = "nothing to orchestrate" in str(exc).lower() or "NoMatchingFilesError" in str(exc)
                busy = exc.status_code == 409 and not final
                if busy and time.monotonic() < deadline:
                    self.log(f"   . AutoGraph is busy with another job; retrying in {delay}s")
                    time.sleep(delay)
                    delay = min(delay * 2, 120)
                    continue
                raise

    # ------------------------------------------------------------------ files
    def upload(self, path: Path, name: str, category: str, metadata: dict[str, str]) -> str:
        """Upload one file (a new version if the name exists in the scope). Returns its File Manager ID."""
        clean_meta = {k: str(v)[:1000] for k, v in metadata.items() if v not in (None, "")}
        result = self.ai.files.upload_file(
            path, scope=[self.project_name, category], name=name, custom_metadata=clean_meta
        )
        return result.id

    def files_in_scope(self, category: str) -> list[dict]:
        path = FILES_API.format(db=self.settings.db_name)
        files, offset = [], 0
        while True:
            page = self.comm.send_request(
                "get", path, params={"scope": f"{self.project_name},{category}", "limit": "500", "offset": str(offset)}
            )
            batch = page.get("files", [])
            files.extend(batch)
            offset += len(batch)
            if not batch or offset >= page.get("total", 0):
                return files

    def delete_files(self, file_ids: list[str]) -> None:
        """Delete files from the File Manager (only for files that never made it into the graph)."""
        path = FILES_API.format(db=self.settings.db_name)
        for i in range(0, len(file_ids), 100):
            batch = file_ids[i : i + 100]
            self.comm.send_request("post", f"{path}/safe-to-delete", data={"ids": batch, "safe_to_delete": True})
            self.comm.send_request("post", f"{path}/delete", data={"ids": batch})

    # ------------------------------------------------------------------ building categories
    def built_categories(self, db) -> set[str]:
        modules = self.collection("modules")
        if not db.has_collection(modules):
            return set()
        names = set(db.aql.execute(f"FOR m IN {modules} RETURN m.name"))
        prefix = self.module_name("")
        return {n[len(prefix) :].replace("=u", "_") for n in names if n.startswith(prefix)}

    def build_category(self, category: str, incremental: bool) -> None:
        autograph = self.project().autograph
        started = time.monotonic()

        def show(status):
            self.log(f"   . corpus build: {status.status} {status.progress}% ({int(time.monotonic() - started)}s)")

        status = autograph.corpus_build([category], incremental=incremental, poll_interval=10, on_progress=_every(show, 60))
        # The build reports project-wide totals; count this category's own documents and clusters.
        from .store import get_db

        db, module = get_db(self.settings), self.module_name(category)
        documents = next(db.aql.execute(
            f"RETURN LENGTH(FOR s IN {self.collection('sources')} FILTER s.module == @m RETURN 1)", bind_vars={"m": module}
        ))
        clusters = next(db.aql.execute(
            f"RETURN LENGTH(FOR d IN {self.collection('domains')} FILTER d.module == @m RETURN 1)", bind_vars={"m": module}
        ))
        self.log(
            f"   + corpus graph for `{category}`: {documents} documents, {clusters} clusters"
            f" (project: {status.document_count} documents, {status.cluster_count} clusters)"
        )

    def strategize(self, category: str) -> None:
        autograph = self.project().autograph
        autograph.strategize(
            [category],
            poll_interval=10,
            on_progress=_every(lambda s: self.log(f"   . strategizer: {s.status} {s.clusters_done}/{s.clusters_total}"), 60),
        )

    def strategies(self, db, category: str) -> list[dict]:
        rags = self.collection("rags")
        if not db.has_collection(rags):
            return []
        return list(
            db.aql.execute(
                f"FOR r IN {rags} FILTER r.module == @module RETURN r",
                bind_vars={"module": self.module_name(category)},
            )
        )

    def cluster_ids(self) -> dict[str, str]:
        """{rag_partition_id: cluster_id}: the strategy endpoint is addressed by cluster ID."""
        stored = self.project().autograph.strategies()
        return {s.rag_partition_id: s.cluster_id for s in stored.strategies}

    def set_strategy(self, rag: dict, strategy_type: str, entity_types: list[str] | None) -> None:
        cluster_id = self.cluster_ids().get(rag["rag_partition_id"])
        if not cluster_id:
            raise PlatformError(f"No strategy found for partition {rag['rag_partition_id']}")
        payload = {"strategy_type": strategy_type}
        if entity_types:
            payload["entity_types"] = entity_types
        else:
            payload["entity_types"] = rag.get("entity_types") or []
        self._autograph("patch", f"v1/rag-strategizer/strategy/{cluster_id}", data=payload)

    def apply_strategy(
        self, db, category: str, strategy: str, entity_types: list[str] | None, overrides: dict[str, str] | None = None
    ) -> None:
        """
        Replace the strategizer's proposal for every cluster of a category with ours.
        `overrides` ({partition: strategy}) wins for single partitions, e.g. ones too thin for a graph.
        """
        overrides = overrides or {}
        changed = 0
        stuck: list[str] = []
        for rag in self.strategies(db, category):
            partition = rag["rag_partition_id"]
            want_type = overrides.get(partition) or (
                rag.get("strategy_type") if strategy in ("auto", "", None) else strategy
            )
            want_types = entity_types if want_type == "FullGraphRAG" else None
            same_type = rag.get("strategy_type") == want_type
            same_entities = not want_types or list(rag.get("entity_types") or []) == want_types
            if same_type and same_entities:
                continue
            if partition in overrides:
                self.log(f"   . strategy {partition}: {rag.get('strategy_type')} -> {want_type} (override for this partition)")
            else:
                changed += 1
            try:
                self.set_strategy(rag, want_type, want_types)
            except Exception as exc:
                # A reclustered partition (`..._b`) whose cluster the strategizer no longer serves:
                # it keeps its strategy rather than stopping the whole import.
                if "does not exist" not in str(exc):
                    raise
                stuck.append(f"{partition} ({rag.get('strategy_type')})")
                changed -= partition not in overrides
        if stuck:
            self.log(f"   ! strategy cannot be changed on {len(stuck)} partitions of `{category}` (left as they are): "
                     + ", ".join(stuck[:8]) + (" ..." if len(stuck) > 8 else ""))
        if changed:
            what = f"{strategy}" + (f" with {len(entity_types)} entity types" if entity_types and strategy == "FullGraphRAG" else "")
            self.log(f"   . strategy set on {changed} partitions of `{category}`: {what}")

    def orchestrate_categories(self, categories: list[str]) -> dict:
        """
        Import whole categories. Returns the final status (snake/camelCase as the service
        sends it); partitions that failed are in its strategy summary, not raised, so the
        caller can fall back and retry only what is missing.
        """
        autograph = self.project().autograph
        try:
            result = autograph.orchestrate(
                categories,
                poll_interval=20,
                on_progress=_every(
                    lambda s: self.log(f"   . knowledge graph: {s.phase} {s.completed_jobs}/{s.total_jobs} partitions"), 120
                ),
            )
        except IngestionFailedError as exc:
            result = exc.job_status
            if result is None:
                raise
        if result is None:
            return {"status": "up to date"}
        orchestration_id = getattr(result, "orchestration_id", "")
        if orchestration_id:
            try:
                return self._autograph("get", f"v1/orchestrate/{orchestration_id}")
            except ServiceError:
                pass
        return {"status": getattr(result, "status", ""), "failed_jobs": getattr(result, "failed_jobs", 0)}

    @staticmethod
    def strategy_failures(status: dict) -> list[dict]:
        """[{partition, strategy, error}] for the partitions an orchestration could not import."""
        summary = get_field(status or {}, "strategy_summary") or {}
        return [
            {
                "partition": get_field(f, "rag_partition_id", ""),
                "strategy": get_field(f, "strategy_type", ""),
                "error": str(get_field(f, "error_message", "")),
            }
            for f in (get_field(summary, "failures") or [])
        ]

    def imported_file_ids(self, db, file_ids: list[str]) -> set[str]:
        """The given file IDs that are already in the knowledge graph (AutoGraph's Documents)."""
        documents = self.collection("Documents")
        if not file_ids or not db.has_collection(documents):
            return set()
        found: set[str] = set()
        for i in range(0, len(file_ids), 500):
            found.update(db.aql.execute(
                f"FOR d IN {documents} FOR f IN (d.file_ids || []) FILTER f IN @ids RETURN DISTINCT f",
                bind_vars={"ids": file_ids[i : i + 500]},
            ))
        return found

    # ------------------------------------------------------------------ incremental graph updates
    def igu_insert(self, category: str, files: list[tuple[str, str]]) -> list[dict]:
        results = []
        for i in range(0, len(files), 100):
            batch = files[i : i + 100]
            answer = self._autograph(
                "post",
                "v1/graph/insert",
                data={"category": category, "files": [{"doc_name": n, "file_id": f} for n, f in batch]},
                timeout=900,
            )
            results.extend(answer.get("results", []))
        return results

    def igu_delete(self, category: str, file_ids: list[str]) -> dict:
        summary = {"removed": 0, "partitions_needing_recluster": set()}
        for i in range(0, len(file_ids), 100):
            batch = file_ids[i : i + 100]
            answer = self._autograph("post", "v1/graph/delete", data={"category": category, "file_ids": batch}, timeout=900)
            status = get_field(answer, "overall_status", "")
            if status != "DELETE_OVERALL_STATUS_COMMITTED":
                raise PlatformError(f"graph delete ended with {status}: {json.dumps(answer)[:500]}")
            summary["removed"] += len(batch)
            for r in answer.get("results", []):
                if get_field(r, "needs_reclustering") and get_field(r, "rag_partition_id"):
                    summary["partitions_needing_recluster"].add(get_field(r, "rag_partition_id"))
        summary["partitions_needing_recluster"] = sorted(summary["partitions_needing_recluster"])
        return summary

    def igu_update(self, category: str, files: list[tuple[str, str]]) -> list[dict]:
        """Replace documents with their new versions; waits until the replacement is done."""
        # Progress is reported in the project's importerOrchestration entry, which is shared
        # with builds: remember what it said before, and wait for a new "DONE" message.
        before = self._importer_orchestration().get("message") or ""
        answer = self._autograph(
            "post",
            "v1/graph/update",
            data={"category": category, "files": [{"doc_name": n, "file_id": f} for n, f in files]},
            timeout=900,
        )
        if not get_field(answer, "accepted"):
            raise PlatformError(f"graph update not accepted: {answer.get('message')}")
        deadline = time.monotonic() + 3 * 3600
        while time.monotonic() < deadline:
            time.sleep(10)
            message = self._importer_orchestration().get("message") or ""
            if message == before:
                continue
            try:
                parsed = json.loads(message)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, dict) and parsed.get("phase") == "DONE":
                if parsed.get("status") not in ("completed", None):
                    raise PlatformError(f"graph update ended with {parsed.get('status')}: {parsed.get('summary')}")
                return parsed.get("files", [])
        raise PlatformError("graph update did not finish within 3 hours")

    def _importer_orchestration(self) -> dict:
        data = self.comm.send_request(
            "get", f"/_platform/acp/v1/project_by_name/{self.settings.db_name}/{self.project_name}"
        )
        meta = data.get("projectMetadata") or data.get("project", {}).get("projectMetadata") or {}
        service = meta.get("autographService") or {}
        return service.get("importerOrchestration") or {}

    def orchestrate_files(self, file_ids: list[str]) -> dict:
        """Import added/replaced documents into the knowledge graph (only those, in their partitions)."""
        if not file_ids:
            return {}
        project = self.project()
        project.refresh()
        settings = project.model_settings
        replicas = max(1, min(4, len(file_ids) // 25))
        try:
            started = self._autograph(
                "post",
                "v1/orchestrate",
                data={
                    "project": self.project_name,
                    "file_ids": file_ids,
                    "replicas": replicas,
                    "chat_secret_profile_ids": [settings.chat_secret_profile_id],
                    "embedding_secret_profile_id": settings.embedding_secret_profile_id,
                },
                timeout=300,
            )
        except ServiceError as exc:
            if exc.status_code == 409 and "nothing to orchestrate" in str(exc).lower():
                return {"status": "nothing to orchestrate"}
            if exc.status_code == 409 and "NoMatchingFilesError" in str(exc):
                # None of the files is in a clustered partition (e.g. no similar cluster on insert):
                # like a partial unmatch, skip them; they stay pending until a rebuild places them.
                self.log(f"   ! {len(file_ids)} documents are in no cluster yet and were skipped (a rebuild places them)")
                return {"status": "nothing to orchestrate", "unmatched_file_ids": list(file_ids)}
            raise
        orchestration_id = get_field(started, "orchestration_id")
        unmatched = get_field(started, "unmatched_file_ids") or []
        if unmatched:
            self.log(f"   ! {len(unmatched)} documents were not in a partition with a strategy and were skipped")
        last = ""
        while True:
            time.sleep(20)
            status = self._autograph("get", f"v1/orchestrate/{orchestration_id}")
            line = f"{get_field(status, 'phase', '')} {get_field(status, 'completed_jobs', 0)}/{get_field(status, 'total_jobs', 0)}"
            if line != last:
                self.log(f"   . knowledge graph: {line}")
                last = line
            if status.get("status") not in ("running", "pending", "", None):
                status["unmatched_file_ids"] = unmatched
                return status

    def recluster(self, partition_ids: list[str]) -> dict[str, str]:
        """
        Ask for each partition to be reclustered, one request per partition: reclusters run
        one at a time, and a request naming several ran only its first (2026-11-18). A request
        sent while one runs waits (409 busy -> retry). Returns {partition: "accepted" | error}.
        The outcome is on the rags node: needs_reclustering cleared, last_reclustered_at set.
        """
        outcome = {}
        for partition in partition_ids:
            answer = self._autograph("post", "v1/graph/recluster", data={"partition_ids": [partition]}) or {}
            results = answer.get("results") or [{}]
            r = results[0]
            accepted = r.get("accepted", True) if r else True
            outcome[partition] = "accepted" if accepted else (r.get("error_message") or r.get("errorMessage") or "not accepted")
            self.log(f"   . recluster {partition}: {outcome[partition]}")
        return outcome

    def flagged_partitions(self, db) -> list[str]:
        """Partitions AutoGraph flags as changed enough to need new communities (needs_reclustering)."""
        rags = self.collection("rags")
        if not db.has_collection(rags):
            return []
        return list(db.aql.execute(
            f"FOR r IN {rags} FILTER r.needs_reclustering == true AND r.rag_partition_id != null "
            "SORT r.rag_partition_id RETURN r.rag_partition_id"
        ))

    def recluster_and_wait(self, db, partition_ids: list[str], per_partition_hours: float = 3) -> dict[str, str]:
        """
        Recluster one partition at a time and wait for each to finish (its needs_reclustering
        flag cleared or last_reclustered_at changed) before asking for the next.
        Returns {partition: "done" | "timed out" | error}; a failure does not stop the rest.
        """
        rags = self.collection("rags")
        query = f"FOR r IN {rags} FILTER r.rag_partition_id == @p RETURN [r.needs_reclustering, r.last_reclustered_at]"
        state = lambda pid: next(db.aql.execute(query, bind_vars={"p": pid}), [None, None])  # noqa: E731
        outcome = {}
        for i, partition in enumerate(partition_ids, 1):
            started = time.monotonic()
            _, before = state(partition)
            self.log(f"== {i}/{len(partition_ids)} {partition}")
            try:
                sent = self.recluster([partition])[partition]
            except Exception as exc:  # noqa: BLE001 - keep going with the others
                sent = f"{type(exc).__name__}: {exc}"
            if sent != "accepted":
                outcome[partition] = sent
                self.log(f"   ! {partition}: {sent}")
                continue
            outcome[partition] = "timed out"
            while time.monotonic() - started < per_partition_hours * 3600:
                time.sleep(60)
                try:
                    flagged, last = state(partition)
                except Exception:  # noqa: BLE001 - the server can stall for a moment
                    continue
                if not flagged or (last and last != before):
                    outcome[partition] = "done"
                    break
            self.log(f"   + {partition}: {outcome[partition]} after {int((time.monotonic() - started) / 60)} min")
        return outcome

    # ------------------------------------------------------------------ "out of date"
    KG_COLLECTIONS = ("Relations", "Communities", "Entities", "Chunks", "Documents")  # edges first

    def overview(self) -> dict:
        """AutoGraph's project overview: the cards the platform UI shows (staleness computed at read time)."""
        return self.comm.send_request("get", f"{self.autograph_path}/v1/projects/{self.project_name}/overview")

    def kg_orphans(self, db) -> dict[str, dict[str, int]]:
        """
        {collection: {partition: count}} of knowledge-graph records in partitions that no
        strategy (`rags` node) has any more. AutoGraph compares the knowledge graph's
        partitions with the strategies' and calls the graph "out of date" (stale) while any
        such partition is left, though nothing is waiting to import. They are left behind
        by reclusters and partition removals (seen 2026-12-03: 214 communities and 137
        relations of 11 old partitions); no retrieval reaches them.
        """
        rags = self.collection("rags")
        if not db.has_collection(rags):
            return {}
        partitions = list(db.aql.execute(f"FOR r IN {rags} RETURN r.rag_partition_id"))
        found: dict[str, dict[str, int]] = {}
        for suffix in self.KG_COLLECTIONS:
            name = self.collection(suffix)
            if not db.has_collection(name):
                continue
            rows = db.aql.execute(
                f"FOR d IN {name} FILTER d.partition_id NOT IN @p COLLECT p = d.partition_id WITH COUNT INTO n RETURN [p, n]",
                bind_vars={"p": partitions},
            )
            counts = {p: n for p, n in rows}
            if counts:
                found[name] = counts
        return found

    def mark_updated(self, db, backup_dir: Path | None = None) -> bool:
        """
        Clear AutoGraph's "out of date" (stale) knowledge graph flag where nothing real is
        pending, without importing anything (no tokens):
        - removes knowledge-graph records of partitions that no strategy has (see kg_orphans),
          after saving them to backup_dir as JSON;
        - "imports" a category the overview lists as new when all its partitions are already
          in the graph (AutoGraph answers "nothing to do" and the flag clears).
        Real pending work (a partition never imported) is reported and left to `arlo load`.
        Returns True when the overview shows neither the knowledge graph nor the strategies stale.
        """
        orchestration = self._importer_orchestration()
        if orchestration.get("status") in ("running", "pending"):
            self.log("   ! an import is running; not marking the knowledge graph updated now")
            return False
        before = self.overview()
        kg, strategies = before.get("knowledgeGraph") or {}, before.get("strategies") or {}
        if not kg.get("stale") and not strategies.get("stale"):
            self.log("   . knowledge graph and strategies are up to date")
            return True

        orphans = self.kg_orphans(db)
        if orphans:
            from datetime import UTC, datetime

            folder = Path(backup_dir or self.settings.backup_dir)
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"kg-orphans-{datetime.now(UTC):%Y%m%d-%H%M%S}.json"
            records = {
                name: list(db.aql.execute(f"FOR d IN {name} FILTER d.partition_id IN @p RETURN d",
                                          bind_vars={"p": list(counts)}))
                for name, counts in orphans.items()
            }
            path.write_text(json.dumps(records, default=str), encoding="utf-8")
            partitions = sorted({p for counts in orphans.values() for p in counts})
            for name, counts in orphans.items():
                db.aql.execute(f"FOR d IN {name} FILTER d.partition_id IN @p REMOVE d IN {name}",
                               bind_vars={"p": list(counts)})
            self.log(f"   . removed {sum(len(v) for v in records.values())} knowledge-graph records of "
                     f"{len(partitions)} partitions no strategy has any more ({', '.join(partitions[:6])}"
                     f"{' ...' if len(partitions) > 6 else ''}); saved to {path}")

        new = kg.get("newCategories") or []
        if new:
            imported = set(db.aql.execute(
                f"FOR d IN {self.collection('Documents')} COLLECT p = d.partition_id RETURN p"))
            by_category = self.partitions_by_category(db)
            ready = [c for c in new if by_category.get(c) and set(by_category[c]) <= imported]
            pending = [c for c in new if c not in ready]
            if ready:
                status = self.orchestrate_categories(ready)
                self.log(f"   . categories already in the graph, recorded as built: {', '.join(ready)} "
                         f"({get_field(status, 'status', '')})")
            if pending:
                self.log(f"   ! not imported yet (run `arlo load`): {', '.join(pending)}")

        after = self.overview()
        kg, strategies = after.get("knowledgeGraph") or {}, after.get("strategies") or {}
        if not kg.get("stale") and not strategies.get("stale"):
            self.log("   + knowledge graph marked up to date")
            return True
        if kg.get("stale"):
            self.log(f"   ! knowledge graph still out of date (new categories: {kg.get('newCategories') or '-'})")
        if strategies.get("stale"):
            self.log(f"   ! strategies out of date (categories without strategies: "
                     f"{strategies.get('categoriesWithoutStrategies') or '-'})")
        return False

    # ------------------------------------------------------------------ partitions
    def partitions_by_category(self, db) -> dict[str, list[str]]:
        rags = self.collection("rags")
        if not db.has_collection(rags):
            return {}
        prefix = self.module_name("")
        result: dict[str, list[str]] = {}
        for row in db.aql.execute(f"FOR r IN {rags} RETURN {{m: r.module, p: r.rag_partition_id}}"):
            module = row["m"] or ""
            if module.startswith(prefix):
                result.setdefault(module[len(prefix) :].replace("=u", "_"), []).append(row["p"])
        return result

    # ------------------------------------------------------------------ asking
    def _query_payload(self, question: str, mode: str, instructions: str, partition_ids: list[str] | None) -> dict:
        payload = {
            "query": question,
            "query_type": int(QUERY_TYPES.get(mode, QueryType.UNIFIED)),
            "response_instructions": instructions,
            "include_metadata": True,
            "show_citations": True,
        }
        if partition_ids:
            payload["partition_ids"] = partition_ids
            payload["auto_select_partitions"] = False
        return payload

    def ask(self, question: str, mode: str = "unified", instructions: str = "", partition_ids: list[str] | None = None) -> dict:
        retriever = self.retriever()
        payload = self._query_payload(question, mode, instructions, partition_ids)
        answer = self.comm.send_request("post", f"{retriever.service_path.rstrip('/')}/v1/graphrag-query", data=payload, timeout=300)
        if answer.get("error_code") or answer.get("errorCode"):
            raise PlatformError(f"retriever error {answer.get('error_code') or answer.get('errorCode')}: {answer.get('result')}")
        return {"answer": answer.get("result", ""), "metadata": _json(answer.get("metadata")), "run_id": answer.get("run_id") or answer.get("runId")}

    def ask_stream(
        self, question: str, mode: str = "unified", instructions: str = "", partition_ids: list[str] | None = None
    ) -> Iterator[dict]:
        """Yield {"delta": ...} chunks, then one {"final": answer, "metadata": ...}."""
        retriever = self.retriever()
        payload = self._query_payload(question, mode, instructions, partition_ids)
        url = f"{self.settings.arango_url}{retriever.service_path.rstrip('/')}/v1/graphrag-query-stream"
        with requests.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {self._token()}", "Accept": "application/x-ndjson, text/event-stream"},
            verify=self.settings.verify_tls,
            stream=True,
            timeout=300,
        ) as response:
            if response.status_code >= 400:
                raise PlatformError(f"retriever stream -> {response.status_code}: {response.text[:300]}")
            for raw in response.iter_lines(decode_unicode=True):
                if not raw:
                    continue
                line = raw[5:].strip() if raw.startswith("data:") else raw.strip()
                if not line or line == "[DONE]":
                    continue
                try:
                    chunk = json.loads(line)
                except ValueError:
                    continue
                chunk = chunk.get("result", chunk)  # grpc-gateway wraps stream items in {"result": ...}
                error = chunk.get("errorCode") or chunk.get("error_code")
                if error:
                    raise PlatformError(f"retriever error {error}: {chunk.get('finalResult') or chunk.get('delta')}")
                if chunk.get("delta"):
                    yield {"delta": chunk["delta"]}
                metadata = _json(chunk.get("metadata"))
                if metadata and metadata.get("type") == "progress":
                    yield {"progress": metadata.get("message") or metadata.get("stage")}
                if chunk.get("isFinal") or chunk.get("is_final"):
                    yield {
                        "final": chunk.get("finalResult") or chunk.get("final_result") or "",
                        "metadata": metadata,
                        "run_id": chunk.get("runId") or chunk.get("run_id"),
                    }
                    return

    def _token(self) -> str:
        if self._jwt and self._jwt[1] > time.monotonic():
            return self._jwt[0]
        response = requests.post(
            f"{self.settings.arango_url}/_open/auth",
            json={"username": self.settings.arango_username, "password": self.settings.arango_password},
            verify=self.settings.verify_tls,
            timeout=30,
        )
        response.raise_for_status()
        token = response.json()["jwt"]
        self._jwt = (token, time.monotonic() + 45 * 60)
        return token

    # ------------------------------------------------------------------ teardown
    def teardown(self, db_dropper: Callable[[], None]) -> list[str]:
        done = []
        try:
            project = self.project()
        except PlatformError:
            project = None
        if project:
            for retriever in project.autorag.list():
                retriever.undeploy()
                done.append(f"undeployed retriever {retriever.service_id}")
            if project.autograph.is_deployed:
                project.autograph.undeploy()
                done.append("undeployed AutoGraph")
            self.comm.send_request("delete", f"/_platform/acp/v1/project/{self.settings.db_name}/{self.project_name}")
            done.append(f"deleted project {self.project_name}")
        files_api = FILES_API.format(db=self.settings.db_name)
        scope = {"scope": [self.project_name]}
        try:
            self.comm.send_request("post", f"{files_api}/safe-to-delete-scope", data={**scope, "safe_to_delete": True})
            result = self.comm.send_request("post", f"{files_api}/delete-scope", data=scope)
            done.append(f"deleted {result.get('deleted_count', 0)} uploaded files")
        except ServiceError as exc:
            done.append(f"could not delete uploaded files: {exc}")
        db_dropper()
        done.append(f"dropped database {self.settings.db_name}")
        profile = self.find_secret_profile()
        if profile:
            self.comm.send_request("delete", f"/_platform/acp/v1/secrets/{profile['profileId']}")
            done.append(f"deleted secret profile {self.secret_profile_name}")
        return done

    def close(self) -> None:
        self.ai.close()


def get_field(data: dict, name: str, default=None):
    """Read a response field by its snake_case name, or its camelCase spelling."""
    if name in data:
        return data[name]
    head, *rest = name.split("_")
    camel = head + "".join(part.capitalize() for part in rest)
    return data.get(camel, default)


def _json(value):
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {"raw": value}


def _every(fn: Callable, seconds: float) -> Callable:
    """Wrap a progress callback so it prints when the line changes, or every `seconds`."""
    state = {"last": None, "at": 0.0}

    def wrapped(status):
        now = time.monotonic()
        key = repr(status)[:200]
        if key != state["last"] or now - state["at"] >= seconds:
            state["last"], state["at"] = key, now
            fn(status)

    return wrapped


__all__ = ["Platform", "PlatformError", "AutoGraphBusyError"]
