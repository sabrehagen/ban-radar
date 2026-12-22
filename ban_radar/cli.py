"""Command-line interface.

    run.py ingest      fetch -> normalise -> dedupe -> classify
    run.py classify    re-run the LLM stage over stored posts
    run.py serve       start the dashboard
    run.py run          one full cycle then serve (the default)
    run.py status       show counts, last run, source health
    run.py stats        print aggregate stats as JSON
    run.py export       dump posts to JSON/CSV/Markdown
    run.py report       print or save a Markdown refusal/ban report with post links
    run.py import       ingest tweets/posts from a JSONL file
    run.py doctor       check credentials, gateway and connectivity
    run.py install-timer  install the systemd user timer
    run.py install-web    install the dashboard as a supervised service
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any

from . import models
from .classify import Classifier
from .config import PROJECT_ROOT, as_list, data_path, load_config
from .db import Database
from .llm import LLMClient
from .pipeline import CycleBusy, run_cycle
from .server import serve
from .sources.base import SourceError, http_json


def _open(cfg: dict[str, Any]) -> Database:
    return Database(data_path(cfg, "ban_radar.db"))


def _print_kv(rows: list[tuple[str, Any]]) -> None:
    width = max((len(k) for k, _ in rows), default=0)
    for key, value in rows:
        print(f"  {key.ljust(width)}  {value}")


# ---------------------------------------------------------------------------
def cmd_ingest(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _open(cfg)
    sources = as_list(args.source) or None
    print(f"[ban-radar] cycle start (sources={sources or 'all'}, backfill={args.backfill})")
    try:
        result = run_cycle(
            cfg,
            db,
            sources=sources,
            classify=not args.no_classify,
            backfill=args.backfill,
            force=args.force,
        )
    except CycleBusy as exc:
        print(f"[ban-radar] {exc}")
        return 1
    stats = result["stats"]
    print(f"[ban-radar] status={result['status']} duration={stats.get('duration_s')}s")
    for name, report in (stats.get("sources") or {}).items():
        flag = "ok" if report.get("ok", not report.get("error")) else "ERR"
        detail = report.get("error") or f"mode={report.get('mode')} scopes={len(report.get('scopes') or {})}"
        print(f"  - {name:<8} {flag}  fetched={report.get('fetched', 0)}  {detail}")
    print(
        f"  stored={stats.get('ingested', 0)} duplicates={stats.get('duplicates', 0)} "
        f"skipped={stats.get('skipped', 0)}"
    )
    classify = stats.get("classify") or {}
    if classify:
        print(
            f"  classify: llm={classify.get('llm_classified', 0)} cached={classify.get('llm_cached', 0)} "
            f"low_signal={classify.get('skipped_low_signal', 0)} no_llm={classify.get('skipped_no_llm', 0)} "
            f"errors={classify.get('errors', 0)} model={classify.get('model') or '-'}"
        )
    return 0 if result["status"] != models.RUN_STATUS_ERROR else 1


def cmd_classify(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _open(cfg)
    classifier = Classifier(cfg, db, LLMClient.from_config(cfg))
    model = classifier.resolve_model()
    if not model:
        print("[ban-radar] no usable LLM model (gateway unreachable or model not loaded).")
        print("            deterministic keyword scores remain in place.")
        return 1
    print(f"[ban-radar] reclassifying with {model} (limit {args.limit}, all={args.all})")
    result = classifier.reclassify_stored(limit=args.limit, include_classified=args.all)
    print(f"[ban-radar] classified={result['classified']} errors={result['errors']} seconds={result.get('seconds')}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _open(cfg)
    serve(cfg, db, host=args.host, port=args.port, verbose=args.verbose)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """One cycle, then serve. With --daemon, loop forever."""
    cfg = load_config(args.config)
    db = _open(cfg)
    interval = max(args.interval, 1) * 60

    if args.daemon:
        print(f"[ban-radar] daemon mode: every {interval // 60}m (ctrl-c to stop)")
        while True:
            try:
                run_cycle(cfg, db, backfill=not args.no_backfill)
            except CycleBusy as exc:
                print(f"[ban-radar] {exc}")
            except Exception as exc:  # pragma: no cover
                print(f"[ban-radar] cycle error: {type(exc).__name__}: {exc}")
            time.sleep(interval)
    else:
        code = cmd_ingest(args)
        if args.no_serve:
            return code
        serve(cfg, db, host=args.host, port=args.port, verbose=args.verbose)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _open(cfg)
    stats = db.stats(days=args.days)
    totals = stats["totals"]
    last = stats.get("last_run") or {}
    print("Ban Radar status")
    _print_kv(
        [
            ("posts", totals["posts"]),
            ("last 7 days", totals["last_7d"]),
            ("research-relevant", totals["research_relevant"]),
            ("duplicates", totals["duplicates"]),
            ("marked irrelevant", totals["irrelevant"]),
            ("by platform", json.dumps(totals["by_platform"])),
            ("database", str(db.path)),
            ("last run", f"#{last.get('id')} {last.get('ts_utc')} {last.get('status')}"),
        ]
    )
    if last.get("stats"):
        print("  sources:")
        for name, report in (last["stats"].get("sources") or {}).items():
            print(f"    - {name}: fetched={report.get('fetched')} ok={report.get('ok')} {report.get('error') or ''}")
    print("  top categories:")
    for row in stats["by_category"][:8]:
        print(f"    - {models.category_label(cfg, row['slug'])}: {row['count']}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _open(cfg)
    print(json.dumps(db.stats(days=args.days), indent=2, default=str))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _open(cfg)
    rows = db.iter_recent(limit=args.limit)
    if not rows:
        print("[ban-radar] nothing stored yet — run `run.py ingest` first")
        return 1
    overrides = db.get_overrides([int(r["id"]) for r in rows])
    target = Path(args.output) if args.output else data_path(cfg, "export.json")
    if target.suffix == ".md":
        from .report import render_markdown_report

        payloads = _payloads_with_refs(cfg, db, rows, overrides)
        target.write_text(render_markdown_report(cfg, payloads), encoding="utf-8")
    elif target.suffix == ".csv":
        with target.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "id", "platform", "provider", "categories", "ban_type", "created_ts",
                    "title", "snippet", "url", "reason_summary", "irrelevant",
                ],
            )
            writer.writeheader()
            for row in rows:
                payload = _payload(cfg, db, row, overrides)
                writer.writerow(
                    {
                        "id": payload["id"],
                        "platform": payload["platform"],
                        "provider": payload["provider"],
                        "categories": "|".join(payload["categories"]),
                        "ban_type": payload["ban_type"],
                        "created_ts": payload["created_ts"],
                        "title": payload["title"],
                        "snippet": payload["snippet"],
                        "url": payload["url"],
                        "reason_summary": payload["reason_summary"],
                        "irrelevant": payload["irrelevant"],
                    }
                )
    else:
        target.write_text(
            json.dumps([_payload(cfg, db, r, overrides) for r in rows], indent=2, default=str),
            encoding="utf-8",
        )
    print(f"[ban-radar] exported {len(rows)} posts → {target}")
    return 0


def _payload(cfg: dict[str, Any], db: Database, row: dict[str, Any], overrides: dict[int, Any]) -> dict[str, Any]:
    from .serialize import post_payload

    return post_payload(cfg, row, overrides.get(int(row["id"])))


def _payloads_with_refs(
    cfg: dict[str, Any],
    db: Database,
    rows: list[dict[str, Any]],
    overrides: dict[int, Any],
) -> list[dict[str, Any]]:
    from .serialize import post_payload

    dup_counts = db.duplicate_counts()
    canonical_keys = [
        f"{r['platform']}:{r['external_id']}" for r in rows if not r.get("duplicate_of")
    ]
    dup_groups = db.duplicate_groups(canonical_keys)
    dup_of_keys = [str(r.get("duplicate_of") or "") for r in rows if r.get("duplicate_of")]
    dup_of_map = db.posts_by_keys(dup_of_keys)
    return [
        post_payload(
            cfg,
            row,
            overrides.get(int(row["id"])),
            dup_counts.get(f"{row['platform']}:{row['external_id']}", 0),
            dup_of_post=dup_of_map.get(str(row.get("duplicate_of") or "")),
            duplicates=dup_groups.get(f"{row['platform']}:{row['external_id']}", []),
        )
        for row in rows
    ]


def cmd_report(args: argparse.Namespace) -> int:
    """Render a Markdown refusal/ban report with direct links to every referenced post."""
    from .report import render_markdown_report
    from .serialize import policy_source_url, post_ref

    cfg = load_config(args.config)
    db = _open(cfg)
    rows = db.iter_recent(limit=max(args.limit * 5, 2000))
    overrides = db.get_overrides([int(r["id"]) for r in rows])
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if not args.include_duplicates and row.get("duplicate_of"):
            continue
        ov = overrides.get(int(row["id"]))
        if not args.include_irrelevant:
            if ov and ov.get("irrelevant") is True:
                continue
            if (not ov or ov.get("irrelevant") is not False) and (
                not row.get("is_ban_report")
                or '"false_positive"' in str(row.get("det_categories_json") or "")
            ):
                continue
        if not args.include_samples:
            ext = str(row.get("external_id") or "").lower()
            if ext.startswith(("t3_demo", "19demo")):
                continue
        filtered.append(row)
        if len(filtered) >= args.limit:
            break

    payloads = _payloads_with_refs(cfg, db, filtered, overrides)

    # Group matched policy clauses across the filtered posts
    rules = [r for r in (cfg.get("policy_rules") or []) if isinstance(r, dict) and r.get("id")]
    known = {str(r["id"]) for r in rules}
    by_rule: dict[str, list[dict[str, Any]]] = {rid: [] for rid in known}
    for row in filtered:
        ov = overrides.get(int(row["id"]))
        seen: set[str] = set()
        named = str(
            (ov.get("policy_rule") if ov else "")
            or row.get("det_policy_rule")
            or row.get("policy_rule")
            or ""
        )
        if named:
            seen.add(named)
        try:
            for rid in json.loads(row.get("policy_rules_json") or "[]"):
                if rid:
                    seen.add(str(rid))
        except (TypeError, ValueError):
            pass
        matched = seen & known
        if matched:
            ref = post_ref(cfg, row, ov)
            for rid in matched:
                by_rule[rid].append(ref)

    policy_items = []
    for rule in rules:
        rid = str(rule["id"])
        source = str(rule.get("source") or "")
        matched = by_rule.get(rid, [])
        policy_items.append(
            {
                "id": rid,
                "provider": str(rule.get("provider") or ""),
                "provider_label": models.provider_display(cfg, str(rule.get("provider") or "")),
                "label": str(rule.get("label") or rid),
                "quote": str(rule.get("quote") or "").strip(),
                "source": source,
                "source_url": policy_source_url(source),
                "count": len(matched),
                "posts": matched,
            }
        )
    policy_items.sort(key=lambda item: (-item["count"], item["id"]))

    md = render_markdown_report(cfg, payloads, policy_items=policy_items)
    if args.output:
        target = Path(args.output)
        target.write_text(md, encoding="utf-8")
        print(f"[ban-radar] wrote report ({len(payloads)} posts) → {target}")
    else:
        print(md)
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    """Import posts from a JSONL file (X API dumps, scrapers, manual exports)."""
    from .normalize import build_matchers, normalize_post
    from .sources.x import parse_records

    cfg = load_config(args.config)
    db = _open(cfg)
    path = Path(args.file)
    if not path.is_file():
        print(f"[ban-radar] file not found: {path}")
        return 1
    matcher, providers, scorer = build_matchers(cfg)
    imported = skipped = rejected = 0
    stored: list[models.Post] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                skipped += 1
                continue
            for post in parse_records(payload):
                if args.platform:
                    post.platform = args.platform
                if not normalize_post(cfg, post, matcher, providers, scorer):
                    # Failed the relevance gate (no ban/refusal language).
                    rejected += 1
                    continue
                if db.upsert_post(post):
                    imported += 1
                    stored.append(post)
                else:
                    skipped += 1
    from .dedupe import dedupe_new_posts

    dedupe_stats = dedupe_new_posts(db, cfg, stored)
    classified = 0
    if not args.no_classify and stored:
        classifier = Classifier(cfg, db, LLMClient.from_config(cfg))
        stats = classifier.classify_posts(stored)
        for post in stored:
            if post.classifier == models.CLASSIFIER_LLM and post.id:
                db.upsert_post(post)
        classified = stats.llm_classified
    db.record_run(models.RUN_KIND_IMPORT, models.RUN_STATUS_OK, 0.0, {
        "file": str(path), "imported": imported, "skipped": skipped,
        "duplicates": dedupe_stats.exact + dedupe_stats.near, "classified": classified,
    })
    print(
        f"[ban-radar] imported={imported} skipped={skipped} "
        f"no_ban_signal={rejected} duplicates={dedupe_stats.exact + dedupe_stats.near} classified={classified}"
    )
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Verify credentials, gateway and source reachability."""
    cfg = load_config(args.config)
    import os

    from .config import env

    print("Ban Radar doctor")
    checks: list[tuple[str, bool, str]] = []

    client_id, client_secret = env("REDDIT_CLIENT_ID"), env("REDDIT_CLIENT_SECRET")
    checks.append(
        (
            "reddit oauth",
            bool(client_id and client_secret),
            "credentials found — using the official API"
            if client_id and client_secret
            else "missing REDDIT_CLIENT_ID/SECRET → using Arctic-Shift + PullPush (credential-free, slower)",
        )
    )
    bearer = env("X_BEARER_TOKEN") or env("TWITTER_BEARER_TOKEN")
    checks.append(
        (
            "x api",
            bool(bearer),
            "X_BEARER_TOKEN found — using api.x.com v2 recent search"
            if bearer
            else "missing X_BEARER_TOKEN → X disabled (Nitter fallback / `run.py import` only)",
        )
    )

    # LLM gateway
    gateway = (cfg.get("classify", {}).get("llm") or {}).get("gateway_url", "http://127.0.0.1:8100")
    try:
        client = LLMClient.from_config(cfg)
        model = client.pick_model()
        checks.append(
            (
                "llm gateway",
                bool(model),
                f"{gateway} → model '{model}' ready" if model else f"{gateway} reachable but no usable loaded model",
            )
        )
    except Exception as exc:
        checks.append(("llm gateway", False, f"{gateway} unreachable: {exc}"))

    # Reddit fallback reachability. Arctic-Shift is the fast primary; PullPush is
    # the slow but durable last resort. Probe both so the operator knows which
    # credential-free path will actually carry the load.
    arctic = (cfg.get("sources", {}).get("reddit", {}).get("arctic_shift") or {})
    try:
        payload = http_json(
            f"{arctic.get('base_url', 'https://arctic-shift.photon-reddit.com/api')}/posts/search",
            params={"subreddit": "LocalLLaMA", "limit": 5, "sort": "desc"},
            timeout=25,
            retries=0,
        )
        items = (payload or {}).get("data") or []
        checks.append(
            (
                "arctic-shift fallback",
                bool(items),
                f"responding ({len(items)} posts)" if items else "no data returned",
            )
        )
    except Exception as exc:
        checks.append(("arctic-shift fallback", False, str(exc)[:120]))

    try:
        payload = http_json(
            "https://api.pullpush.io/reddit/search/submission/",
            params={"subreddit": "LocalLLaMA", "size": 1},
            timeout=90,
            retries=1,
        )
        ok = bool((payload or {}).get("data"))
        checks.append(("pullpush fallback", ok, "responding" if ok else "no data returned"))
    except SourceError as exc:
        checks.append(("pullpush fallback", False, str(exc)[:120]))

    for name, ok, detail in checks:
        print(f"  [{'ok ' if ok else 'WARN'}] {name:<20} {detail}")

    db = _open(cfg)
    print(f"  database: {db.path} ({db.count_posts()} posts)")
    missing = [name for name, ok, _ in checks if not ok]
    if missing:
        print(f"\n  notes: {', '.join(missing)} are optional — the tool still runs.")
    return 0


def calendar_spec(raw: str) -> tuple[str, str]:
    """Translate a human schedule into a valid systemd `OnCalendar=` value.

    `*/30`  -> `*:0/30`   (every 30 minutes)
    `07:30` -> `*-*-* 07:30:00` (daily at 07:30)
    Anything systemd already accepts verbatim is passed through unchanged.
    """
    value = (raw or "").strip()
    if value.startswith("*/") and value[2:].isdigit():
        step = int(value[2:])
        if 1 <= step <= 59:
            return f"*:0/{step}", f"every {step} minutes"
        raise SystemExit(f"[ban-radar] interval must be 1-59 minutes, got {step}")
    parts = value.split(":")
    if len(parts) == 2 and all(x.isdigit() for x in parts):
        return f"*-*-* {int(parts[0]):02d}:{int(parts[1]):02d}:00", f"daily at {value}"
    if len(parts) == 3 and all(x.isdigit() for x in parts):
        hour, minute, second = (int(x) for x in parts)
        return f"*-*-* {hour:02d}:{minute:02d}:{second:02d}", f"daily at {value}"
    if value in {"hourly", "daily", "weekly", "monthly"}:
        return value, value
    # Already a full OnCalendar expression (e.g. Mon..Fri 08:00).
    return value, "custom schedule"


def cmd_install_timer(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    source = PROJECT_ROOT / "systemd"
    installed: list[str] = []
    on_calendar, human = calendar_spec(args.time)
    for name in ("ban-radar.service", "ban-radar.timer"):
        written = _write_unit(unit_dir, name, {
            "__TIME__": on_calendar,
            "__HUMAN__": human,
        })
        if written is None:
            return 1
        installed.append(written)
    _reload_user_systemd()
    import subprocess

    subprocess.run(["systemctl", "--user", "enable", "--now", "ban-radar.timer"], check=False)
    print("[ban-radar] installed:")
    for path in installed:
        print(f"  - {path}")
    print(f"  schedule: {human} (OnCalendar={on_calendar})")
    print(f"  logs: {data_path(cfg, 'ban_radar.log')}")
    return 0


def _write_unit(unit_dir: Path, name: str, replacements: dict[str, str]) -> str | None:
    """Render a systemd template into ~/.config/systemd/user/ and return its path."""
    source = PROJECT_ROOT / "systemd"
    src = source / name
    if not src.is_file():
        print(f"[ban-radar] missing {src}")
        return None
    text = src.read_text(encoding="utf-8").replace("__PROJECT__", str(PROJECT_ROOT))
    for placeholder, value in replacements.items():
        text = text.replace(placeholder, value)
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / name).write_text(text, encoding="utf-8")
    return str(unit_dir / name)


def cmd_install_web(args: argparse.Namespace) -> int:
    """Install the dashboard as a supervised systemd user service.

    A `nohup` server is not good enough: it dies silently on any crash or logout
    and the dashboard just stops responding. This one is restarted automatically.

    The unit name deliberately matches the transient `ban-radar-web.service` that
    the T3 Code preview supervisor runs (same command). Whoever owns it, the
    dashboard behaves identically, and this file adds Restart=always on top.
    """
    cfg = load_config(args.config)
    server_cfg = cfg.get("server") or {}
    host = args.host or str(server_cfg.get("host") or "0.0.0.0")
    port = args.port or int(server_cfg.get("port") or 8137)
    unit_dir = Path.home() / ".config" / "systemd" / "user"

    written = _write_unit(
        unit_dir,
        "ban-radar-web.service",
        {"__HOST__": host, "__PORT__": str(port)},
    )
    if written is None:
        return 1
    _reload_user_systemd()
    import subprocess

    subprocess.run(
        ["systemctl", "--user", "enable", "--now", "ban-radar-web.service"], check=False
    )
    print("[ban-radar] dashboard service installed:")
    print(f"  - {written}")
    print(f"  binds {host}:{port} (Restart=always, survives logout via linger)")
    print(f"  logs: {data_path(cfg, 'ban_radar_web.log')}")
    print("  enable after reboot:  loginctl enable-linger $USER")
    return 0


def _reload_user_systemd() -> None:
    import subprocess

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)


# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ban-radar", description="Monitor Reddit & X for AI-provider ban/refusal reports."
    )
    parser.add_argument("--config", default=None, help="path to config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser("ingest", help="run one fetch → classify cycle")
    ingest.add_argument("--source", action="append", help="limit to reddit and/or x (repeatable)")
    ingest.add_argument("--backfill", action="store_true", help="also run targeted search queries")
    ingest.add_argument("--no-classify", action="store_true", help="skip the LLM stage")
    ingest.add_argument("--force", action="store_true", help="ignore the single-flight lock")
    ingest.set_defaults(func=cmd_ingest)

    classify = sub.add_parser("classify", help="re-run LLM classification over stored posts")
    classify.add_argument("--limit", type=int, default=200)
    classify.add_argument("--all", action="store_true", help="reclassify all non-duplicate posts, not only keyword-only")
    classify.set_defaults(func=cmd_classify)

    serve_cmd = sub.add_parser("serve", help="serve the dashboard only")
    _add_serve_common(serve_cmd)
    serve_cmd.set_defaults(func=cmd_serve)

    run = sub.add_parser("run", help="one cycle then serve (default)")
    run.add_argument("--daemon", action="store_true", help="loop forever instead of serving")
    run.add_argument("--interval", type=int, default=30, help="minutes between cycles in daemon mode")
    run.add_argument("--no-serve", action="store_true", help="cycle only, do not start the server")
    run.add_argument("--no-backfill", action="store_true", help="skip targeted searches on the first cycle")
    run.add_argument("--source", action="append")
    run.add_argument("--no-classify", action="store_true")
    run.add_argument("--backfill", action="store_true")
    run.add_argument("--force", action="store_true")
    _add_serve_common(run)
    run.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="show counts and last run")
    status.add_argument("--days", type=int, default=30)
    status.set_defaults(func=cmd_status)

    stats = sub.add_parser("stats", help="dump aggregate stats as JSON")
    stats.add_argument("--days", type=int, default=30)
    stats.set_defaults(func=cmd_stats)

    export = sub.add_parser("export", help="export posts to JSON, CSV or Markdown")
    export.add_argument("--limit", type=int, default=5000)
    export.add_argument("--output", default=None, help=".json, .csv, or .md")
    export.set_defaults(func=cmd_export)

    report_cmd = sub.add_parser("report", help="generate a Markdown refusal/ban report with post links")
    report_cmd.add_argument("--limit", type=int, default=200)
    report_cmd.add_argument("--output", default=None, help="write report to file instead of stdout")
    report_cmd.add_argument("--include-irrelevant", action="store_true", help="include false positives")
    report_cmd.add_argument("--include-duplicates", action="store_true", help="include duplicate posts")
    report_cmd.add_argument("--include-samples", action="store_true", help="include bundled sample fixtures")
    report_cmd.set_defaults(func=cmd_report)

    importer = sub.add_parser("import", help="import posts from a JSONL file")
    importer.add_argument("file")
    importer.add_argument("--platform", default=None, help="force platform (default: x)")
    importer.add_argument("--no-classify", action="store_true")
    importer.set_defaults(func=cmd_import)

    doctor = sub.add_parser("doctor", help="check credentials, gateway and sources")
    doctor.set_defaults(func=cmd_doctor)

    timer = sub.add_parser("install-timer", help="install the systemd user timer")
    timer.add_argument("--time", default="*/30", help="OnCalendar minute spec, e.g. */30 or 07:30")
    timer.set_defaults(func=cmd_install_timer)

    web = sub.add_parser("install-web", help="install the dashboard as a systemd user service")
    web.add_argument("--host", default=None, help="bind address (default: config server.host)")
    web.add_argument("--port", type=int, default=None, help="port (default: config server.port)")
    web.set_defaults(func=cmd_install_web)

    return parser


def _add_serve_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--verbose", action="store_true", help="log HTTP requests")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except FileNotFoundError as exc:
        print(f"[ban-radar] {exc}", file=sys.stderr)
        return 2