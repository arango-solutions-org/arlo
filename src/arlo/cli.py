"""
The `arlo` command.

    arlo sync [--source NAME] [--full] [--no-load]   pull changes from the sources and load them (cron runs this)
    arlo collect [--source NAME] [--full]            only collect into the local corpus
    arlo load [--category C] [--dry-run] [--max-new N] [--no-smoke]
    arlo status                                      corpus, CDP and timeline status
    arlo ask "QUESTION" [--version 3.11] [--mode local] [--json]
    arlo timeline [--full]                           (re)build the feature timeline, release dates, capabilities
    arlo capabilities [--product cdp] [--json]       the capability groups, their features and status
    arlo smoke                                       ask the known smoke-test questions
    arlo corpus-state status|save|restore            the corpus folder kept in the database
    arlo setup-user [--write-env]                    create Arlo's own database user (administrator login)
    arlo serve [--host H] [--port P]                 query service + UI + admin page
    arlo mcp                                         MCP server (stdio) for Claude
    arlo recluster PARTITION... | --flagged          rebuild communities of partitions that changed a lot, then mark_updated
    arlo mark_updated                                clear the platform's "out of date" knowledge graph flag (no import)
    arlo resume                                      finish imports interrupted by a crash
    arlo backup [--out DIR] [--no-corpus]           arangodump the Arlo database (the built graph) to this machine
    arlo teardown [--yes]                            remove everything Arlo created on the platform
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _err(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def cmd_sync(args) -> int:
    from .sync import run_sync

    load_options = {"smoke": not args.no_smoke}
    if args.max_new is not None:
        load_options["max_new_per_category"] = args.max_new
    run = run_sync(
        sources=args.source or None, full=args.full, load=not args.no_load, timeline=not args.no_timeline,
        trigger=args.trigger, log=_err, load_options=load_options,
    )
    _err(f"sync {run['status']} ({run['started_at']} -> {run['finished_at']})")
    return 0 if run["status"].startswith("ok") else 1


def cmd_collect(args) -> int:
    from .sync import run_sync

    run = run_sync(sources=args.source or None, full=args.full, load=False, timeline=False, trigger="cli", log=_err)
    return 0 if run["status"].startswith("ok") else 1


def cmd_load(args) -> int:
    import uuid
    from contextlib import nullcontext

    from .loader import load
    from .sync import db_lock

    db = None
    if not args.dry_run:
        from .store import get_db

        db = get_db()
    # The same lock as `arlo sync`: a scheduled sync must not load at the same time.
    with db_lock(db, "load-" + uuid.uuid4().hex[:8]) if db is not None else nullcontext():
        summary = load(
            log=_err, categories=args.category or None, dry_run=args.dry_run,
            max_new_per_category=args.max_new, smoke=not args.no_smoke,
        )
    if args.json:
        print(json.dumps(summary, indent=1, default=str))
    return 0


def cmd_status(args) -> int:
    from .corpus import Corpus
    from .settings import get_settings

    settings = get_settings()
    stats = Corpus(settings.corpus_dir).stats()
    print(f"Corpus: {stats['documents']} documents, {stats['bytes'] / 1e6:.1f} MB (~{stats['approx_tokens']:,} tokens)")
    for cat, n in stats["by_category"].items():
        print(f"  {cat:<14} {n:>6}")
    try:
        from .cdp import Platform
        from .store import get_db

        db = get_db(settings, create=False)  # status never creates anything on the server
        print("\nLoaded into CDP (category: status x count):")
        for row in db.aql.execute(
            "FOR d IN arlo_documents COLLECT c = d.category, s = d.status WITH COUNT INTO n SORT c RETURN {c, s, n}"
        ):
            print(f"  {row['c']:<14} {row['s']:<9} {row['n']:>6}")
        platform = Platform(settings, log=lambda _m: None)
        print(f"\nBuilt categories: {', '.join(sorted(platform.built_categories(db))) or '-'}")
        try:
            print(f"Retriever: {platform.retriever().service_id}")
        except Exception as exc:  # noqa: BLE001
            print(f"Retriever: {exc}")
        print(f"Timeline: {db.collection('arlo_features').count()} features, {db.collection('arlo_feature_events').count()} events")
    except (Exception, SystemExit) as exc:
        print(f"\nPlatform ({settings.arango_url}): {exc}")
    return 0


def cmd_ask(args) -> int:
    from .query import QueryService

    service = QueryService()
    if args.json:
        print(json.dumps(service.ask(args.question, args.version, args.mode), indent=1, default=str))
        return 0
    result = None
    for event in service.ask_stream(args.question, args.version, args.mode):
        if event["type"] == "delta":
            print(event["text"], end="", flush=True)
        elif event["type"] == "final":
            result = event
    if result:
        print()
        version = result["version"]
        if version.get("used"):
            _err(f"\n[{'latest stable' if version.get('default') else 'version'}: {', '.join(version['used'])}]")
        for fact in result["timeline"]:
            _err(f"  timeline: {fact}")
        for s in result["sources"]:
            _err(f"  source: {s['title']} ({s.get('version') or '-'}, updated {(s.get('last_modified') or '-')[:10]}) {s.get('url', '')}")
    return 0


def cmd_timeline(args) -> int:
    from .timeline import update_timeline

    print(json.dumps(update_timeline(full=args.full, changed_doc_ids=None, log=_err), indent=1, default=str))
    return 0


def cmd_capabilities(args) -> int:
    from .groups import capabilities
    from .store import get_db

    caps = capabilities(get_db(create=False), args.product)
    if args.json:
        print(json.dumps(caps, indent=1))
        return 0
    current = [c for c in caps if c["current"]]
    print(f"{args.product}: {len(current)} current capabilities, {len(caps) - len(current)} no longer current")
    for c in caps:
        print(f"  {'  ' if c['current'] else 'x '}{c['name']:<50} {c['features']:>4} features  since {c.get('since') or '?'}")
    return 0


def cmd_corpus_state(args) -> int:
    from .settings import get_settings
    from .state import corpus_status, restore_corpus, save_corpus
    from .store import get_db

    settings = get_settings()
    db = get_db(settings)
    if args.action == "save":
        result = save_corpus(db, settings, _err)
    elif args.action == "restore":
        result = restore_corpus(db, settings, _err, force=args.force)
    else:
        result = corpus_status(db, settings)
    print(json.dumps(result, indent=1))
    return 0


def cmd_smoke(args) -> int:
    from .smoke import run_smoke_tests

    result = run_smoke_tests(log=_err)
    return 0 if not result.get("failed") else 1


def cmd_serve(args) -> int:
    import uvicorn

    uvicorn.run("arlo.api:app", host=args.host, port=args.port, log_level="info")
    return 0


def cmd_mcp(args) -> int:
    from .mcp_server import main

    main()
    return 0


def cmd_recluster(args) -> int:
    from .cdp import Platform
    from .store import get_db

    platform = Platform(log=_err)
    db = get_db()
    if args.flagged:
        partitions = platform.flagged_partitions(db)
        _err(f"{len(partitions)} partitions flagged for reclustering; one at a time, waiting for each")
    elif args.partitions:
        partitions = args.partitions
    else:
        _err("name partitions, or use --flagged")
        return 2
    outcome = platform.recluster_and_wait(db, partitions) if partitions else {}
    done = sum(v == "done" for v in outcome.values())
    _err(f"reclustered {done}/{len(outcome)}; not done: {[p for p, v in outcome.items() if v != 'done']}")
    clean = platform.mark_updated(db)
    return 0 if done == len(outcome) and clean else 1


def cmd_mark_updated(args) -> int:
    from .cdp import Platform
    from .store import get_db

    return 0 if Platform(log=_err).mark_updated(get_db()) else 1


def cmd_resume(args) -> int:
    from .loader import resume_categories

    resume_categories(log=_err)
    return 0


def cmd_deploy_retriever(args) -> int:
    from .cdp import Platform

    retriever = Platform(log=_err).retriever(deploy=True)
    _err(f"retriever: {retriever.service_id}")
    return 0


def cmd_backup(args) -> int:
    from .backup import BackupError, run_backup

    try:
        run_backup(out_dir=args.out, include_corpus=not args.no_corpus, threads=args.threads, log=_err)
    except BackupError as exc:
        _err(f"! {exc}")
        return 1
    return 0


def cmd_setup_user(args) -> int:
    """Create Arlo's own database user; with --write-env, switch .env to it (the old login becomes the admin login)."""
    from .settings import get_settings
    from .store import setup_user

    settings = get_settings()
    if not settings.admin_username and settings.arango_username == args.name:
        _err(f"ARANGO_USERNAME is already {args.name!r}: set ARANGO_ADMIN_USERNAME / ARANGO_ADMIN_PASSWORD to manage it.")
        return 1
    result = setup_user(settings, args.name, reset_password=args.reset_password)
    _err(f"user {result['user']!r}: read/write on database {result['database']!r} only")
    if result["password"] is None:
        _err("the user existed already; its password is unchanged (use --reset-password for a new one)")
        return 0
    if args.write_env:
        env_file = Path(args.env_file)
        admin = {"ARANGO_ADMIN_USERNAME": settings.admin_username or settings.arango_username,
                 "ARANGO_ADMIN_PASSWORD": settings.admin_password or settings.arango_password}
        _write_env(env_file, {"ARANGO_USERNAME": result["user"], "ARANGO_PASSWORD": result["password"]} | admin)
        _err(f"{env_file}: ARANGO_USERNAME is now {result['user']!r}; the previous login is ARANGO_ADMIN_USERNAME")
    else:
        print(json.dumps(result, indent=1))  # the only time the password is shown
    return 0


def _write_env(path: Path, values: dict[str, str]) -> None:
    """Set KEY=value lines in an env file, keeping everything else (comments, order)."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in values and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={values[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in values.items() if k not in done]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def cmd_teardown(args) -> int:
    from .cdp import Platform
    from .settings import get_settings
    from .store import system_db

    settings = get_settings()
    if not args.yes:
        answer = input(
            f"Delete database {settings.db_name!r}, project {settings.project!r}, its services, uploaded files and "
            "secret profile? The local corpus stays. [y/N] "
        )
        if answer.strip().lower() not in ("y", "yes"):
            return 1

    def drop():
        sys_db = system_db(settings, admin=True)
        if sys_db.has_database(settings.db_name):
            sys_db.delete_database(settings.db_name)

    for line in Platform(settings, log=_err).teardown(drop):
        _err(f"- {line}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="arlo", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("sync", help="collect changes and load them into CDP")
    p.add_argument("--source", action="append", help="only this source (repeatable)")
    p.add_argument("--full", action="store_true", help="re-scan everything instead of only changes")
    p.add_argument("--no-load", action="store_true", help="collect only")
    p.add_argument("--no-timeline", action="store_true", help="do not update the feature timeline")
    p.add_argument("--no-smoke", action="store_true", help="skip the smoke test after loading")
    p.add_argument("--max-new", type=int, help="load at most N new documents per category (testing)")
    p.add_argument("--trigger", default="cli", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("collect", help="collect into the local corpus only")
    p.add_argument("--source", action="append")
    p.add_argument("--full", action="store_true")
    p.set_defaults(fn=cmd_collect)

    p = sub.add_parser("load", help="load the corpus into CDP")
    p.add_argument("--category", action="append", help="only this category (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="show what would change, and the token volume")
    p.add_argument("--max-new", type=int, help="at most N new documents per category (testing)")
    p.add_argument("--no-smoke", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_load)

    sub.add_parser("status", help="corpus and platform status").set_defaults(fn=cmd_status)

    p = sub.add_parser("ask", help="ask a question")
    p.add_argument("question")
    p.add_argument("--version")
    p.add_argument("--mode", default=None, choices=["local", "unified", "global"], help="default: ARLO_QUERY_MODE (local)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("timeline", help="update the feature timeline")
    p.add_argument("--full", action="store_true", help="re-read every release-notes page")
    p.set_defaults(fn=cmd_timeline)

    p = sub.add_parser("capabilities", help="list the capability groups of a product")
    p.add_argument("--product", default="arangodb", choices=["arangodb", "cdp"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_capabilities)

    sub.add_parser("smoke", help="run the smoke-test questions").set_defaults(fn=cmd_smoke)

    p = sub.add_parser("setup-user", help="create Arlo's own database user (needs an administrator login)")
    p.add_argument("--name", default="arlo_user")
    p.add_argument("--write-env", action="store_true", help="switch .env to the new user; the old login becomes ARANGO_ADMIN_*")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--reset-password", action="store_true", help="give an existing user a new password")
    p.set_defaults(fn=cmd_setup_user)

    p = sub.add_parser("corpus-state", help="the corpus folder kept in the database (for ephemeral sync containers)")
    p.add_argument("action", choices=["status", "save", "restore"])
    p.add_argument("--force", action="store_true", help="restore even when the local copy looks current")
    p.set_defaults(fn=cmd_corpus_state)

    p = sub.add_parser("serve", help="run the query service, UI and admin page")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(fn=cmd_serve)

    sub.add_parser("mcp", help="run the MCP server (stdio)").set_defaults(fn=cmd_mcp)

    p = sub.add_parser("recluster", help="rebuild the communities of partitions, one at a time, waiting for each; then mark_updated")
    p.add_argument("partitions", nargs="*")
    p.add_argument("--flagged", action="store_true", help="every partition AutoGraph flags")
    p.set_defaults(fn=cmd_recluster)

    sub.add_parser(
        "mark_updated", aliases=["mark-updated"],
        help="clear the platform's \"out of date\" knowledge graph flag where nothing is waiting to import (no tokens)",
    ).set_defaults(fn=cmd_mark_updated)

    sub.add_parser("resume", help="finish interrupted imports").set_defaults(fn=cmd_resume)
    sub.add_parser("deploy-retriever", help="deploy the retriever if missing").set_defaults(fn=cmd_deploy_retriever)

    p = sub.add_parser("backup", help="dump the Arlo database (knowledge graph included) to a local folder")
    p.add_argument("--out", help="folder for backups (default: ARLO_BACKUP_DIR or ./backups)")
    p.add_argument("--no-corpus", action="store_true", help="do not add a copy of the local corpus")
    p.add_argument("--threads", type=int, default=4)
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("teardown", help="remove everything Arlo created on the platform")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=cmd_teardown)

    args = parser.parse_args(argv)
    try:
        return args.fn(args) or 0
    except KeyboardInterrupt:
        _err("interrupted (work already started on the platform keeps running; `arlo resume` finishes it)")
        return 130


if __name__ == "__main__":
    sys.exit(main())
