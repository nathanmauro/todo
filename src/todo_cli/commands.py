"""Subcommand handlers — one per CLI verb."""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import io
import json
import os
import re
import secrets as _secrets
import subprocess
import sys
from pathlib import Path

from . import (
    actions,
    backlog,
    config,
    gtasks,
    linear,
    logseq,
    obsidian,
    plan,
    slack,
    todoist,
)
from . import (
    transcribe as _transcribe_mod,
)
from .config import (
    LOGSEQ_GRAPH,
    LOGSEQ_SYNC_ENABLED,
    TODO_DIR,
    TODOIST_PROJECT_ID,
    TODOS_FILE,
    mirror_policy,
)
from .formatting import human_ago, sync_badges
from .models import LinearSync, TodoEntry, now_iso
from .storage import (
    append,
    ensure_store,
    file_lock,
    find_by_prefix,
    load_all,
    log,
    write_all,
)


def _run_quiet(func, *args, quiet: bool = False, **kwargs):
    if not quiet:
        return func(*args, **kwargs)
    with contextlib.redirect_stdout(io.StringIO()):
        return func(*args, **kwargs)


def _sync_outbound(entries: list[TodoEntry], *, quiet: bool = False) -> int:
    """Push eligible local-origin task state to Logseq and the task backend."""
    rc = 0
    rc |= _run_quiet(logseq.sync, entries, quiet=quiet)
    try:
        backend = config.require_backend()
    except ValueError as exc:
        log(str(exc))
        if not quiet:
            print(f"todo: {exc}", file=sys.stderr)
        return 1
    if backend == "linear":
        rc |= _run_quiet(linear.sync, entries, quiet=quiet)
    elif backend == "gtasks":
        rc |= _run_quiet(gtasks.sync, entries, quiet=quiet)
    else:
        rc |= _run_quiet(todoist.sync, entries, quiet=quiet)
    return rc


def _refresh_task_state(
    entries: list[TodoEntry], *, dry_run: bool = False, quiet: bool = False
) -> int:
    """Converge the task backend, local JSONL, and curated Logseq task blocks.

    Linear backend (2026-09-17): Todoist is a frozen read-only source, so the
    Todoist mirror/reconcile legs are skipped entirely — refresh only drains the
    local queue to Linear (creates + completions). Nothing is pulled back.
    """
    if config.task_backend() == "linear":
        if dry_run:
            print(
                "refresh dry-run (linear): would create "
                f"{len(linear.create_candidates(entries))} Linear issue(s), "
                f"close {len(linear.completion_candidates(entries))} Linear issue(s); "
                "Todoist mirror/reconcile skipped (frozen source)"
            )
            return 0
        rc = _sync_outbound(entries, quiet=quiet)
        write_all(entries)
        return rc
    if dry_run:
        scratch = [e.model_copy(deep=True) for e in entries]
        rc = 0
        covered: set[str] = set()
        rc |= todoist.mirror(scratch, dry_run=True, covered=covered)
        rc |= logseq.reconcile(scratch)
        rc |= todoist.reconcile(scratch, skip_project_ids=covered)
        print(
            "refresh dry-run: would sync "
            f"{len(logseq.sync_candidates(scratch))} task(s) to Logseq, "
            f"create {len(todoist.create_candidates(scratch))} Todoist task(s), "
            f"close {len(todoist.completion_candidates(scratch))} Todoist task(s)"
        )
        return rc

    rc = 0
    # `covered` = the project ids mirror's absence sweep actually judged;
    # reconcile's per-task fetch then skips only mirrored rows in those
    # projects. Out-of-scope mirrored rows (archived/shared/excluded project)
    # and everything local-origin still get fetched.
    covered: set[str] = set()
    rc |= _run_quiet(todoist.mirror, entries, quiet=quiet, covered=covered)
    rc |= _run_quiet(logseq.reconcile, entries, quiet=quiet)
    rc |= _run_quiet(todoist.reconcile, entries, quiet=quiet, skip_project_ids=covered)
    write_all(entries)
    rc |= _sync_outbound(entries, quiet=quiet)
    write_all(entries)
    return rc


def _audit_counts(entries: list[TodoEntry]) -> dict[str, int]:
    open_rows = [e for e in entries if e.status == "open"]
    done_rows = [e for e in entries if e.status == "done"]
    local_open = [e for e in open_rows if e.origin != "todoist"]
    mirrored_open = [e for e in open_rows if e.origin == "todoist"]
    return {
        "total": len(entries),
        "open": len(open_rows),
        "done": len(done_rows),
        "origin_todoist": len([e for e in entries if e.origin == "todoist"]),
        "open_local_missing_todoist": len([e for e in local_open if e.sync.todoist is None]),
        "open_local_missing_logseq": len([e for e in local_open if e.sync.logseq is None]),
        "open_mirrored_missing_logseq_expected": len(
            [e for e in mirrored_open if e.sync.logseq is None]
        ),
    }


def cmd_add(args: argparse.Namespace) -> int:
    text = " ".join(args.text).strip()
    if not text:
        sys.exit("empty todo")
    row_id = (getattr(args, "row_id", None) or "").strip()
    if row_id and not re.fullmatch(r"[A-Za-z0-9._-]{8,64}", row_id):
        sys.exit("todo add: --id must be 8-64 chars of [A-Za-z0-9._-]")
    fields = dict(
        text=text,
        source=args.source,
        due=args.due,
        project=args.project,
        priority=getattr(args, "priority", None),
        dest=getattr(args, "dest", None),
        notes=getattr(args, "notes", None),
    )
    entry = TodoEntry(id=row_id, **fields) if row_id else TodoEntry(**fields)
    with file_lock():
        if row_id:
            existing = next((e for e in load_all() if e.id == row_id), None)
            if existing is not None:
                # Same queue identity delivered twice (checkpoint retry): keep the first row.
                entry = existing
                log(f"add: --id {row_id} already present; not appended (idempotent redelivery)")
            else:
                append(entry)
        else:
            append(entry)
    if not getattr(args, "no_sync", False):
        try:
            with file_lock():
                entries = load_all()
                _sync_outbound(entries)
                write_all(entries)
        except Exception as exc:  # noqa: BLE001 - capture already persisted
            log(f"add sync best-effort failed id={entry.id}: {exc}")
    print(f"+ {entry.short_id}  {entry.text}")
    return 0


def pending_delivery(entries: list[TodoEntry]) -> list[TodoEntry]:
    """Open local-origin rows that have not reached Linear yet (the capture queue)."""
    return linear.create_candidates(entries)


def cmd_ls(args: argparse.Namespace) -> int:
    entries = load_all()
    if config.task_backend() == "linear":
        queued = len(pending_delivery(entries))
        print(
            "todo ls: local capture store — Linear is the board (linear.app/nathanmauro). "
            f"{queued} row(s) pending delivery; legacy Todoist rows are a frozen 2026-09-17 mirror.",
            file=sys.stderr,
        )
    if getattr(args, "filter", None) == "pending":
        entries = pending_delivery(entries)
    elif args.filter == "open":
        entries = [e for e in entries if e.status == "open"]
    elif args.filter == "done":
        entries = [e for e in entries if e.status == "done"]
    if not entries:
        print("(no todos)")
        return 0
    entries.sort(key=lambda e: e.ts)
    proj_w = max((len(e.project or "-") for e in entries), default=1)
    proj_w = min(max(proj_w, 4), 16)
    src_w = max((len(e.source or "-") for e in entries), default=1)
    src_w = min(max(src_w, 4), 12)
    for e in entries:
        mark = "x" if e.status == "done" else " "
        badges = sync_badges(e)
        ago = human_ago(e.ts)
        proj = (e.project or "-")[:proj_w]
        src = (e.source or "-")[:src_w]
        line = f"{e.short_id}  [{mark}]  {ago:>10}  {proj:<{proj_w}}  {src:<{src_w}}  {e.text}"
        if e.due:
            line += f"  [due {e.due}]"
        if badges:
            line += f"  {badges}"
        print(line)
    return 0


def cmd_backlog(args: argparse.Namespace) -> int:
    """Per-project pull: backlog / planned / in-flight across Obsidian + Todoist.

    Retired under the Linear backend (2026-09-17): returns an empty, well-formed result
    (JSON when `--json`) so dashboard callers degrade gracefully instead of reading the
    frozen Todoist board.

    Defaults the project to the current directory name, so running it inside
    ~/Developer/proj/<name> just works. `--if-project` is the near-free guard
    for a global SessionStart hook (silent unless cwd is a known project label).
    """
    if config.task_backend() == "linear":
        note = "todo backlog: Todoist board retired 2026-09-17 — use Linear project views (linear.app/nathanmauro)"
        project = getattr(args, "name", None) or getattr(args, "project", None)
        if getattr(args, "json_output", False) or getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "project": project,
                        "retired": True,
                        "note": note,
                        "backlog": [],
                        "planned": [],
                        "in_flight": [],
                        "tasks": [],
                        "plans": [],
                    }
                )
            )
        else:
            print(note)
        return 0
    name = (args.name or Path.cwd().name).strip()
    return backlog.run(
        name,
        if_project=getattr(args, "if_project", False),
        offline=getattr(args, "offline", False),
        json_output=getattr(args, "json_output", False),
        history=getattr(args, "history", False),
    )


def _parse_tags(values: list[str]) -> list[str]:
    tags: list[str] = []
    for value in values:
        for part in value.split(","):
            tag = part.strip()
            if tag and tag not in tags:
                tags.append(tag)
    return tags


def cmd_plan(args: argparse.Namespace) -> int:
    """Handle the plan gate plus execution-plan records.

    Legacy shape remains `todo plan <idea> --project <project>`. New execution
    plan records live under `todo plan create|execute|status`.
    """
    argv = list(getattr(args, "plan_args", []))
    if not argv:
        print("todo plan: expected an idea query or create|execute|status", file=sys.stderr)
        return 2

    command = argv[0]
    if command in {"create", "execute", "status"}:
        parser = argparse.ArgumentParser(prog=f"todo plan {command}")
        if command == "create":
            parser.add_argument("--id", required=True)
            parser.add_argument("--title", required=True)
            parser.add_argument("--summary", required=True)
            parser.add_argument("--project", required=True)
            parser.add_argument("--priority", choices=["high", "med", "low"], default="med")
            parser.add_argument("--source", default="codex")
            parser.add_argument("--created")
            parser.add_argument("--tag", action="append", default=[])
            parser.add_argument("--google-drive-url", default="pending")
            parser.add_argument("--drive-query")
            parser.add_argument("--plan-file")
            parser.add_argument("--force", action="store_true")
            parsed = parser.parse_args(argv[1:])
            return plan.create_execution_plan(
                plan_id=parsed.id,
                title=parsed.title,
                summary=parsed.summary,
                project=parsed.project,
                priority=parsed.priority,
                source=parsed.source,
                created=parsed.created,
                tags=_parse_tags(parsed.tag),
                google_drive_url=parsed.google_drive_url,
                drive_query=parsed.drive_query,
                plan_file=parsed.plan_file,
                force=parsed.force,
            )
        if command == "execute":
            parser.add_argument("id")
            parser.add_argument("--summary", required=True)
            parser.add_argument("--executed-at")
            parser.add_argument("--google-drive-url")
            parsed = parser.parse_args(argv[1:])
            return plan.execute_plan(
                parsed.id,
                summary=parsed.summary,
                executed_at=parsed.executed_at,
                google_drive_url=parsed.google_drive_url,
            )
        parser.add_argument("id")
        parsed = parser.parse_args(argv[1:])
        return plan.execution_plan_status(parsed.id)

    parser = argparse.ArgumentParser(prog="todo plan")
    parser.add_argument("query", nargs="+", help="idea slug or title substring")
    parser.add_argument(
        "--project",
        required=True,
        help="project label this plan belongs to (the home it graduates into)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the change without writing the file",
    )
    parsed = parser.parse_args(argv)
    return plan.shape(
        " ".join(parsed.query),
        parsed.project,
        dry_run=getattr(parsed, "dry_run", False),
    )


def cmd_done(args: argparse.Namespace) -> int:
    with file_lock():
        entries = load_all()
        target = find_by_prefix(entries, args.id_prefix)
        if not target:
            sys.exit(f"no todo matches '{args.id_prefix}'")
        target.status = "done"
        target.done_ts = now_iso()
        target.done_source = target.done_source or "local"
        # Persist the local completion before touching the network: a remote
        # that is down or stalls must never cost us the local "done".
        write_all(entries)
        # Done here -> done there: propagate to Todoist + Logseq right away.
        # Best-effort (push_completions swallows network errors); whatever
        # doesn't land is flushed by the next `todo sync`. Re-persist to
        # capture closed_ts.
        try:
            backend = config.require_backend()
        except ValueError as exc:
            print(f"done {target.short_id}  {target.text}  (local only: {exc})")
            return 1
        unlinked = False
        if backend == "linear":
            if target.sync.linear is None:
                unlinked = True
                closed = 0
            else:
                closed, _ = linear.push_completions([target])
            where_name = "linear"
        else:
            closed, _ = todoist.push_completions([target])
            where_name = "todoist"
        ls_flipped = logseq.complete([target])
        write_all(entries)
    where = [w for w, hit in ((where_name, closed), ("logseq", ls_flipped)) if hit]
    suffix = f"  → {', '.join(where)}" if where else ""
    if unlinked:
        suffix += "  (no Linear issue linked — not closed in Linear; run `todo linear-adopt` for migrated rows)"
    print(f"done {target.short_id}  {target.text}{suffix}")
    return 0


def cmd_linear_adopt(args: argparse.Namespace) -> int:
    """Stamp migrated local rows with their Linear issue from the migration map.

    The 2026-09-17 migration created Linear issues for the Todoist corpus outside this
    CLI; local rows mirrored from Todoist carry only `sync.todoist`. Adopting the
    mapping (source-to-linear-map.json: `todoist:<id>` -> identifier/uuid/url) lets
    `todo done` and the digest buttons close the right Linear issue. Local file only —
    no network, no Todoist/Linear writes.
    """
    path = Path(args.map).expanduser()
    try:
        mapping = json.loads(path.read_text()).get("issues", {})
    except (OSError, ValueError) as exc:
        sys.exit(f"todo linear-adopt: cannot read map {path}: {exc}")
    by_todoist = {k.split(":", 1)[1]: v for k, v in mapping.items() if k.startswith("todoist:")}
    adopted = skipped = unmapped = stale_done = 0
    with file_lock():
        entries = load_all()
        for e in entries:
            if e.sync.linear is not None:
                skipped += 1
                continue
            tid = e.sync.todoist.task_id if e.sync.todoist else None
            hit = by_todoist.get(tid or "")
            if not hit:
                if e.status == "open" and e.origin == "todoist":
                    unmapped += 1
                continue
            e.sync.linear = LinearSync(
                issue_id=str(hit.get("uuid") or hit.get("identifier") or ""),
                identifier=hit.get("identifier"),
                url=hit.get("url"),
                ts=now_iso(),
                # Linear's state as migrated is authoritative. A row that is already `done`
                # locally (a stale completion that never reached Todoist, or one Todoist later
                # reopened) must NOT be replayed as a fresh completion by the next refresh, so
                # it is adopted as already-reconciled (closed_ts set). Close it in Linear
                # deliberately if that is really wanted.
                closed_ts=now_iso() if e.status == "done" else None,
            )
            adopted += 1
            if e.status == "done":
                stale_done += 1
        if not args.dry_run:
            write_all(entries)
    print(
        f"linear-adopt{' (dry-run)' if args.dry_run else ''}: adopted {adopted} "
        f"(of which {stale_done} locally-done rows marked already-reconciled, not replayed), "
        f"already linked {skipped}, open mirrored rows without a mapping {unmapped}"
    )
    return 0


def cmd_rm(args: argparse.Namespace) -> int:
    with file_lock():
        entries = load_all()
        target = find_by_prefix(entries, args.id_prefix)
        if not target:
            sys.exit(f"no todo matches '{args.id_prefix}'")
        entries = [e for e in entries if e.id != target.id]
        write_all(entries)
    print(f"rm {target.short_id}  {target.text}")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    ensure_store()
    editor = os.environ.get("EDITOR", "vi")
    subprocess.call([editor, str(TODOS_FILE)])
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    with file_lock():
        entries = load_all()
        rc = 0
        if args.target in ("all", "logseq"):
            rc |= logseq.sync(entries)
        try:
            backend = config.require_backend()
        except ValueError as exc:
            print(f"todo sync: {exc}", file=sys.stderr)
            return 2
        if args.target in ("todoist", "gtasks", "linear") and args.target != backend:
            print(
                f"todo sync: --target {args.target} is retired under backend={backend}; nothing sent",
                file=sys.stderr,
            )
            return 2
        if args.target in ("all", "linear") and backend == "linear":
            rc |= linear.sync(entries)
        elif args.target in ("all", "gtasks") and backend == "gtasks":
            rc |= gtasks.sync(entries)
        elif args.target in ("all", "todoist") and backend == "todoist":
            rc |= todoist.sync(entries)
        write_all(entries)
    return rc


def cmd_pull(args: argparse.Namespace) -> int:
    if config.task_backend() == "linear":
        # `pull` mirrors Todoist into the local store; with Linear as the backend
        # Todoist is frozen, so there is nothing to pull and nothing to write.
        print("todo pull: backend is linear — Todoist mirror skipped (frozen source)")
        return 0
    if args.dry_run:
        return todoist.mirror(load_all(), dry_run=True)
    with file_lock():
        entries = load_all()
        rc = todoist.mirror(entries)
        write_all(entries)
    return rc


def cmd_refresh(args: argparse.Namespace) -> int:
    if args.dry_run:
        return _refresh_task_state(load_all(), dry_run=True)
    with file_lock():
        entries = load_all()
        return _refresh_task_state(entries)


def cmd_reconcile(args: argparse.Namespace) -> int:
    with file_lock():
        entries = load_all()
        rc = 0
        if args.target in ("all", "logseq"):
            rc |= logseq.reconcile(entries)
        try:
            backend = config.require_backend()
        except ValueError as exc:
            print(f"todo reconcile: {exc}", file=sys.stderr)
            return 2
        if args.target == "todoist" and backend != "todoist":
            print(
                f"todo reconcile: --target todoist is retired under backend={backend}; nothing sent",
                file=sys.stderr,
            )
            return 2
        if args.target in ("all", "todoist") and backend == "todoist":
            rc |= todoist.reconcile(entries)
        write_all(entries)
    return rc


def cmd_audit(args: argparse.Namespace) -> int:
    counts = _audit_counts(load_all())
    print("todo audit:")
    print(f"  total: {counts['total']}")
    print(f"  open: {counts['open']}")
    print(f"  done: {counts['done']}")
    print(f"  origin_todoist: {counts['origin_todoist']}")
    print(f"  open_local_missing_todoist: {counts['open_local_missing_todoist']}")
    print(f"  open_local_missing_logseq: {counts['open_local_missing_logseq']}")
    print(
        "  open_mirrored_missing_logseq_expected: "
        f"{counts['open_mirrored_missing_logseq_expected']}"
    )
    return 0


def cmd_note(args: argparse.Namespace) -> int:
    """Capture a free-form note into the Obsidian vault (canonical store).

    Writes one Markdown file under <vault>/captures/YYYY-MM-DD/ — the same lane
    the Slack listener uses — instead of the (now frozen) Logseq journal.
    """
    text = " ".join(args.text).strip()
    if not text:
        sys.exit("empty note")
    path = obsidian.write_capture(text, kind="note", source="cli")
    print(f"note → {path}")
    return 0


def _parse_button(spec: str) -> tuple[str, str, str]:
    """Parse one --button spec: 'Label=verb[:payload]' (closed verb set)."""
    label, sep, rest = spec.partition("=")
    verb, _, payload = rest.partition(":")
    if not sep or not label.strip() or not actions.valid_verb(verb):
        sys.exit(
            f"bad --button {spec!r}; expected 'Label=verb[:payload]' with verb in "
            f"{sorted(actions.ACTION_VERBS)} or starting with 'agent-'"
        )
    return (label.strip(), verb, payload)


def _notify(text: str, route: str, buttons: list[tuple[str, str, str]], thread: str | None) -> int:
    """Post to the route's Slack channel. Exit 0 only when Slack accepted it.

    Producers treat exit 0 as delivered and keep their own queue and dedupe.
    """
    result = slack.send(text, route=route, buttons=buttons or None, thread_ts=thread)
    if not result:
        print(f"slack: not sent to route {route} — run `todo slack-doctor`")
        return 1
    print(f"slack: sent to route {route} ts {result.get('ts')}")
    return 0


def _route_has_channel(route: str) -> bool:
    routes = slack.load_routes()
    if route == "default":
        return bool(slack.resolve_channel(route, routes))

    table = routes.get("routes") or {}
    return bool(table.get(route))


def _notify_check(route: str) -> int:
    """Preflight without sending: exit 0 only if `route` reaches its own channel.

    A send still falls back to the default channel; the check does not, so an
    unmapped route is reported instead of silently sharing another room.
    """
    problems: list[str] = []
    if not slack.bot_token():
        problems.append("slack-token-missing")
    elif not _route_has_channel(route):
        problems.append("slack-route-unmapped")
    print(" ".join(problems) if problems else "ready")
    return 1 if problems else 0


def cmd_notify(args: argparse.Namespace) -> int:
    """Send a notification to the Slack channel mapped to --route.

    The only send verb. --button attaches action buttons that the Slack
    listener executes on click.
    """
    route = args.route
    if args.check:
        return _notify_check(route)
    text = " ".join(args.text).strip()
    if not text:
        sys.exit("empty message")
    if _held_for_call(text, route, args):
        return 0
    buttons = [_parse_button(spec) for spec in (getattr(args, "button", None) or [])]
    return _notify(text, route, buttons, getattr(args, "thread", None))


ONCALL = Path.home() / ".local" / "bin" / "oncall"


def _held_for_call(text: str, route: str, args: argparse.Namespace) -> bool:
    """True when cockpit's oncall held this notice until Nathan's video call ends.

    Nathan, 2026-12-01: nothing interrupts a video call. oncall sends one digest per route
    after the call. Any failure sends as normal: a broken check must not drop notices.
    """
    if os.environ.get("ONCALL_BYPASS") == "1":
        return False
    command = [str(ONCALL), "hold-notify", "--route", route]
    for spec in getattr(args, "button", None) or []:
        command += ["--button", spec]
    if getattr(args, "thread", None):
        command += ["--thread", args.thread]
    try:
        result = subprocess.run(
            command + [text], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    print(result.stdout.strip() or "held until the call ends")
    return True


def cmd_slack_listen(args: argparse.Namespace) -> int:
    """Run the Slack Socket Mode capture daemon (launchd KeepAlive)."""
    if not config.SLACK_ENABLED:
        print("slack: disabled (TODO_SLACK=0)")
        return 0
    return slack.listen_forever()


def cmd_slack_doctor(args: argparse.Namespace) -> int:
    """Read-only Slack readiness report; exit 1 when a required check fails."""
    checks = slack.doctor()
    required = {"bot token (xoxb)", "app token (xapp)", "routes file", "auth.test"}
    failed = False
    for name, ok, detail in checks:
        print(f"{'OK  ' if ok else 'FAIL'} {name}: {detail}")
        failed = failed or (not ok and name in required)
    return 1 if failed else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    ok = True
    print(f"store dir: {TODO_DIR}  {'OK' if TODO_DIR.exists() else 'MISSING'}")
    print(f"todos file: {TODOS_FILE}  {'OK' if TODOS_FILE.exists() else 'MISSING'}")
    vault = obsidian.captures_root()
    print(
        f"obsidian captures: {vault}  "
        f"{'OK' if vault.parent.exists() else 'MISSING (vault root absent)'}"
    )
    if not vault.parent.exists():
        ok = False
    # Logseq is a frozen archive (2026-06-01) — writes are gated off by default.
    print(
        f"logseq sync: {'ENABLED (TODO_LOGSEQ_SYNC=1)' if LOGSEQ_SYNC_ENABLED else 'FROZEN (off; archive)'}"
        f"  graph={LOGSEQ_GRAPH}"
    )
    tok = todoist.token()
    print(f"todoist token: {'OK (keychain or env)' if tok else 'MISSING'}")
    if not tok:
        ok = False
    print(f"todoist project: {TODOIST_PROJECT_ID}")
    # Presence only; `todo slack-doctor` checks token type, routes and auth.
    stok = slack.bot_token()
    print(
        f"slack bot token: {'OK (keychain or env)' if stok else 'MISSING (notify and capture idle)'}"
        "  (details: todo slack-doctor)"
    )
    print(f"actions dir: {actions.ACTIONS_DIR}")
    pol = mirror_policy()
    print(
        f"mirror policy: exclude_shared={pol['exclude_shared']} "
        f"exclude_ids={pol['exclude_project_ids'] or '[]'}"
    )
    return 0 if ok else 1


def cmd_transcribe(args: argparse.Namespace) -> int:
    """Transcribe audio files to Markdown captures in the Obsidian vault.

    Runs ffmpeg + Parakeet (whisper.cpp fallback) over each FILE and writes one
    capture per input under --dest (default: captures/YYYY-MM-DD/ in the vault).
    Uses the audio file's mtime for the 'created' frontmatter field. --model
    forces whisper.cpp with that model; on the whisper path ggml-small.en is
    auto-selected for recordings longer than 10 minutes when present. --srt
    additionally writes a .srt file alongside each .md.
    """
    files = [Path(f) for f in args.files]
    dest = Path(args.dest) if args.dest else _transcribe_mod.default_dest()
    model_override = getattr(args, "model", None) or None
    want_srt = getattr(args, "srt", False)

    rc = 0
    for audio in files:
        if not audio.exists():
            print(f"transcribe: file not found: {audio}", file=sys.stderr)
            rc = 1
            continue

        if not model_override and not _transcribe_mod.engine_available():
            print(
                "transcribe: no engine configured — install parakeet-mlx "
                "(uv tool install parakeet-mlx), set TODO_WHISPER_MODEL, "
                "or place ggml-base.en.bin at ~/.cache/whisper/",
                file=sys.stderr,
            )
            return 1

        # Derive id8 and created timestamp here so SRT and .md share the same stem.
        mtime = audio.stat().st_mtime
        created_dt = _dt.datetime.fromtimestamp(mtime).astimezone()
        id8 = _secrets.token_hex(4)
        dest.mkdir(parents=True, exist_ok=True)
        md_name = f"{created_dt.strftime('%H%M%S')}-transcribe-{id8}.md"
        md_path = dest / md_name
        srt_path = dest / (md_name[:-3] + ".srt") if want_srt else None

        text = _transcribe_mod.transcribe(
            audio,
            model=model_override,
            srt_dest=srt_path,
        )
        if text is None:
            print(f"transcribe: failed for {audio}", file=sys.stderr)
            rc = 1
            continue

        # Write capture with the pre-computed id8 and created timestamp
        frontmatter = (
            "---\n"
            f"id: {id8}\n"
            f"created: {created_dt.isoformat(timespec='seconds')}\n"
            "source: transcribe\n"
            "type: note\n"
            "status: open\n"
            "tags: [voice]\n"
            f"audio: {audio.name}\n"
            "---\n"
        )
        md_path.write_text(frontmatter + "\n" + text + "\n")

        msg = f"transcribe → {md_path}"
        if srt_path and srt_path.exists():
            msg += f"  srt → {srt_path}"
        elif want_srt and srt_path and not srt_path.exists():
            msg += "  (srt: no subtitle output for this file)"
        print(msg)

    return rc
