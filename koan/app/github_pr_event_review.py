"""Review on PR events — queue /review when a PR is opened or pushed.

Opt-in per project via ``github.pr_event_review.enabled`` (resolved by
``github_config.get_pr_event_review_config``). Runs inside the GitHub poll
(``loop_manager.process_github_notifications``) right after the
requested-review scan. "Webhook for latency, poll for reliability": the
webhook receiver only forces this scan sooner; it never queues missions.

Per enabled repo, one ``gh pr list`` per scan; ``/review <url>`` is queued
for each open PR that:

- was updated after the repo's first scan (no backlog burst on enable) and
  within ``github.max_age_hours``;
- is not a draft (unless ``include_drafts``), has no ``review_pause_label``,
  was not authored by the bot nor opened from a branch-prefix branch
  (Kōan PRs belong to ``autoreview``), and its author passes
  ``github.authorized_users``;
- has a head SHA this scan never handled (``on_push: false`` → only the
  first eligible head), no active mission for its URL, and no review
  cooldown (a cooldown defers rather than consumes the SHA).
"""

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from app.github_command_handler import (
    _active_mission_exists_for_url,
    _project_review_scan_repos,
    validate_command,
)
from app.github_config import (
    get_github_authorized_users,
    get_github_max_age_hours,
    get_github_nickname,
    get_github_parallel_workers,
    get_pr_event_review_config,
)
from app.github_notifications import check_user_permission
from app.skills import SkillRegistry

log = logging.getLogger(__name__)

_PR_FIELDS = "number,url,headRefOid,headRefName,isDraft,author,labels,updatedAt"
_PR_LIST_LIMIT = 100

# Repos whose last fetch failed: warn once per failure streak, not every poll.
_failing_repos: set = set()
# Repos whose seed could not be persisted: same once-per-streak warning.
_seed_failing_repos: set = set()
# Set once the "enabled but prerequisites missing" warning has been logged.
_warned_missing_prereqs = False


@dataclass(frozen=True)
class _ScanContext:
    config: dict
    projects_config: Optional[dict]
    tracker_dir: str
    missions_path: Path
    max_age_hours: int
    bot_logins: frozenset
    branch_prefix: str
    pause_label: str


def _throttle_key(repo_slug: str) -> str:
    # Own prefix in the shared scan-throttle file: never shares state with
    # the requested-review scan's bare ``owner/repo`` keys.
    return f"pr_event:{repo_slug}"


def _head_key(repo_slug: str, pr: dict) -> str:
    return f"pr_event_review:{repo_slug}#{pr.get('number')}:{pr.get('headRefOid') or ''}"


def _first_key(repo_slug: str, pr: dict) -> str:
    return f"pr_event_review:{repo_slug}#{pr.get('number')}:first"


def _is_handled(ctx: _ScanContext, repo_slug: str, pr: dict,
                on_push: bool) -> bool:
    """True when this head (or, without ``on_push``, this PR) was handled."""
    from app.github_notification_tracker import is_thread_tracked

    if is_thread_tracked(ctx.tracker_dir, _head_key(repo_slug, pr)):
        return True
    return not on_push and is_thread_tracked(ctx.tracker_dir,
                                             _first_key(repo_slug, pr))


def _mark_handled(ctx: _ScanContext, repo_slug: str, pr: dict) -> bool:
    """Track both keys whatever ``on_push`` is now, so flipping it later
    never re-queues a head this scan already handled. False on a write error.
    """
    from app.github_notification_tracker import track_thread

    head_ok = track_thread(ctx.tracker_dir, _head_key(repo_slug, pr))
    first_ok = track_thread(ctx.tracker_dir, _first_key(repo_slug, pr))
    return head_ok and first_ok


def _fetch_open_prs(repo_slug: str) -> Optional[List[dict]]:
    """List open PRs of ``repo_slug``; ``None`` on any fetch failure.

    ``None`` (not ``[]``) leaves the repo un-throttled so a transient
    failure retries on the next poll. Most recently updated PRs come first,
    so a push to an old PR in a repo with more than the limit still shows up.
    """
    from app.github import SSOAuthRequired, run_gh
    from app.github_notifications import _record_sso_failure

    try:
        raw = run_gh(
            "pr", "list", "--repo", repo_slug, "--state", "open",
            "--search", "sort:updated-desc",
            "--limit", str(_PR_LIST_LIMIT), "--json", _PR_FIELDS, timeout=30,
        )
    except SSOAuthRequired:
        _record_sso_failure(f"pr_event_review_scan {repo_slug}")
        return None
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        _log_fetch_failure(repo_slug, f"failed to list PRs: {exc}")
        return None
    try:
        prs = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        _log_fetch_failure(repo_slug, "invalid PR list JSON")
        return None
    if not isinstance(prs, list):
        _log_fetch_failure(repo_slug, "PR list JSON is not a list")
        return None
    _failing_repos.discard(repo_slug)
    if len(prs) >= _PR_LIST_LIMIT:
        log.warning("PR-event review: %s has %d+ open PRs; only the %d most "
                    "recently updated are scanned", repo_slug, _PR_LIST_LIMIT,
                    _PR_LIST_LIMIT)
    return [pr for pr in prs if isinstance(pr, dict)]


def _log_fetch_failure(repo_slug: str, detail: str) -> None:
    """Warn on the first failure of a streak; debug while it persists."""
    level = logging.DEBUG if repo_slug in _failing_repos else logging.WARNING
    _failing_repos.add(repo_slug)
    log.log(level, "PR-event review: %s for %s (retried every poll)",
            detail, repo_slug)


def _updated_ts(pr: dict) -> Optional[float]:
    raw = pr.get("updatedAt")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _held_reason(pr: dict, review_cfg: dict, ctx: _ScanContext) -> str:
    """Draft / pause-label hold that a later event can lift, or ""."""
    if pr.get("isDraft") and not review_cfg["include_drafts"]:
        return "draft"
    labels = pr.get("labels") if isinstance(pr.get("labels"), list) else []
    names = {str(lbl.get("name", "")) for lbl in labels if isinstance(lbl, dict)}
    if ctx.pause_label and ctx.pause_label in names:
        return "pause label"
    return ""


def _skip_reason(pr: dict, review_cfg: dict, ctx: _ScanContext,
                 not_before: float) -> str:
    """Why ``pr`` is not a candidate, or "" when it is."""
    updated = _updated_ts(pr)
    if updated is None or updated < not_before:
        return "not updated since seed / outside max_age_hours"
    held = _held_reason(pr, review_cfg, ctx)
    if held:
        return held
    author = pr.get("author") if isinstance(pr.get("author"), dict) else {}
    login = str(author.get("login", "")).lower()
    if not login or author.get("is_bot") or login in ctx.bot_logins:
        return "bot-authored"
    if str(pr.get("headRefName", "")).startswith(ctx.branch_prefix):
        return "Kōan branch"
    return ""


def _seed_repo(repo_slug: str, prs: List[dict], review_cfg: dict,
               ctx: _ScanContext, fetched_at: float) -> None:
    """Seeding pass: baseline the open PRs, queue nothing.

    The seed is the fetch start, never later than the snapshot it
    baselines, so a push landing after ``gh pr list`` returned is still
    newer than the seed and gets reviewed on the next scan.
    """
    from app.github_notification_tracker import mark_pr_event_seeded

    if not mark_pr_event_seeded(ctx.tracker_dir, repo_slug, at=fetched_at):
        level = logging.DEBUG if repo_slug in _seed_failing_repos else logging.WARNING
        _seed_failing_repos.add(repo_slug)
        log.log(level, "PR-event review: could not record the seed for %s; "
                "nothing is queued for it until it is (retried every poll)",
                repo_slug)
        return
    _seed_failing_repos.discard(repo_slug)
    _track_seed_heads(repo_slug, prs, review_cfg, ctx)
    log.info("PR-event review: seeded %s — only PRs updated from now on count",
             repo_slug)


def _track_seed_heads(repo_slug: str, prs: List[dict], review_cfg: dict,
                      ctx: _ScanContext) -> None:
    """Mark every reviewable head open at seed time as handled.

    A later comment or label bumps ``updatedAt`` past the seed without any
    PR event; without this baseline that pre-seed head would be reviewed.
    Drafts and paused PRs stay untracked: their "ready for review" or
    unpause is a real event that must still queue a review.
    """
    for pr in prs:
        if not (pr.get("number") and pr.get("headRefOid")):
            continue
        if _held_reason(pr, review_cfg, ctx):
            continue
        _mark_handled(ctx, repo_slug, pr)


def _deferred_or_handled(pr: dict, repo_slug: str, ctx: _ScanContext) -> bool:
    """True when this head needs no review from this scan right now.

    A head the requested-review scan already queued is consumed (tracked)
    so it is not reviewed twice once the shared cooldown lapses. A cooldown
    hit alone stays untracked on purpose: retried once the cooldown lapses.
    """
    from app.github_notification_tracker import (
        is_review_on_cooldown,
        is_thread_tracked,
    )

    # Same key format as github_command_handler.scan_requested_review_missions.
    request_key = f"review_scan:{repo_slug}#{pr['number']}:{pr['headRefOid']}"
    if is_thread_tracked(ctx.tracker_dir, request_key):
        _mark_handled(ctx, repo_slug, pr)
        return True
    owner, repo = repo_slug.split("/", 1)
    return is_review_on_cooldown(ctx.tracker_dir, owner, repo, str(pr["number"]))


def _queue_pr_review(pr: dict, project_name: str, repo_slug: str,
                     ctx: _ScanContext) -> bool:
    """Queue ``/review`` for one authorized candidate. True when inserted."""
    from app.github_notification_tracker import set_review_cooldown
    from app.utils import insert_pending_mission

    owner, repo = repo_slug.split("/", 1)
    number, web_url = str(pr["number"]), str(pr["url"])
    if _active_mission_exists_for_url(ctx.missions_path, web_url):
        _mark_handled(ctx, repo_slug, pr)
        return False
    try:
        inserted = insert_pending_mission(
            ctx.missions_path, f"- [project:{project_name}] /review {web_url} 📬")
    except OSError as exc:
        log.warning("PR-event review: failed to insert mission for %s: %s",
                    web_url, exc)
        return False
    if not _mark_handled(ctx, repo_slug, pr):
        log.warning("PR-event review: could not record head %s of %s as "
                    "handled; it may be reviewed again after the cooldown",
                    str(pr["headRefOid"])[:12], web_url)
    if inserted:
        set_review_cooldown(ctx.tracker_dir, owner, repo, number)
        log.info("PR-event review: queued /review for %s (head %s)",
                 web_url, str(pr["headRefOid"])[:12])
    return inserted


def _process_repo(project_name: str, repo_slug: str, prs: List[dict],
                  ctx: _ScanContext, fetched_at: float) -> int:
    from app.github_notification_tracker import get_pr_event_seeded_at

    review_cfg = get_pr_event_review_config(
        ctx.config, project_name, ctx.projects_config)
    seeded_at = get_pr_event_seeded_at(ctx.tracker_dir, repo_slug)
    if seeded_at is None:
        _seed_repo(repo_slug, prs, review_cfg, ctx, fetched_at)
        return 0
    not_before = max(seeded_at, time.time() - ctx.max_age_hours * 3600)
    owner, repo = repo_slug.split("/", 1)
    allowed = get_github_authorized_users(ctx.config, project_name, ctx.projects_config)
    queued = 0
    for pr in prs:
        if queued >= review_cfg["max_per_cycle"]:
            break
        if not (pr.get("number") and pr.get("url") and pr.get("headRefOid")):
            continue
        reason = _skip_reason(pr, review_cfg, ctx, not_before)
        if reason:
            log.debug("PR-event review: skip %s#%s (%s)",
                      repo_slug, pr.get("number"), reason)
            continue
        if _is_handled(ctx, repo_slug, pr, review_cfg["on_push"]):
            continue
        if _deferred_or_handled(pr, repo_slug, ctx):
            continue
        if not check_user_permission(owner, repo, pr["author"]["login"], allowed):
            # Also False on a permission-API error — the reason says so.
            log.debug("PR-event review: skip %s#%s (author not authorized "
                      "or permission check failed)", repo_slug, pr["number"])
            continue
        if _queue_pr_review(pr, project_name, repo_slug, ctx):
            queued += 1
    return queued


def _build_context(projects_config: Optional[dict], config: dict,
                   registry: SkillRegistry,
                   instance_dir: str) -> Optional[_ScanContext]:
    nickname = get_github_nickname(config)
    koan_root = os.environ.get("KOAN_ROOT", "")
    if not validate_command("review", registry) or not nickname or not koan_root:
        _warn_missing_prereqs_once(projects_config, config)
        return None
    from app.config import get_branch_prefix, get_review_pause_label

    logins = {nickname.lower(), os.environ.get("GITHUB_USER", "").lower()} - {""}
    return _ScanContext(
        config=config,
        projects_config=projects_config,
        tracker_dir=instance_dir or str(Path(koan_root) / "instance"),
        missions_path=Path(koan_root) / "instance" / "missions.md",
        max_age_hours=get_github_max_age_hours(config),
        bot_logins=frozenset(logins),
        branch_prefix=get_branch_prefix(),
        pause_label=get_review_pause_label(),
    )


def _warn_missing_prereqs_once(projects_config: Optional[dict],
                               config: dict) -> None:
    """Say why the scan is a no-op when some project enabled the feature."""
    global _warned_missing_prereqs
    if _warned_missing_prereqs:
        return
    if not any(get_pr_event_review_config(config, name, projects_config)["enabled"]
               for name, _ in _project_review_scan_repos(projects_config)):
        return
    _warned_missing_prereqs = True
    log.warning("PR-event review is enabled but inactive: it needs "
                "github.nickname, KOAN_ROOT, and a GitHub-enabled /review skill")


def _enabled_repos(ctx: _ScanContext) -> List[Tuple[str, str, dict]]:
    """``(project, repo, resolved config)`` for every enabled project repo."""
    enabled = []
    for project_name, repo_slug in _project_review_scan_repos(ctx.projects_config):
        review_cfg = get_pr_event_review_config(
            ctx.config, project_name, ctx.projects_config)
        if review_cfg["enabled"]:
            enabled.append((project_name, repo_slug, review_cfg))
    return enabled


def _due_repos(ctx: _ScanContext, force: bool) -> List[Tuple[str, str]]:
    from app.github_notification_tracker import (
        is_repo_scan_due,
        prune_pr_event_seeds,
    )

    enabled = _enabled_repos(ctx)
    # Forget seeds of repos no longer enabled, so re-enabling re-seeds. An
    # empty projects config (failed or mid-save load) is not "all disabled":
    # pruning on it would wipe every seed and silently re-baseline.
    if (ctx.projects_config or {}).get("projects"):
        prune_pr_event_seeds(ctx.tracker_dir, {slug for _, slug, _ in enabled})
    due = []
    for project_name, repo_slug, review_cfg in enabled:
        interval = review_cfg["scan_interval_minutes"] * 60
        throttle_key = _throttle_key(repo_slug)
        if force or is_repo_scan_due(ctx.tracker_dir, throttle_key, interval):
            due.append((project_name, repo_slug))
    return due


def _fetch_all(due: List[Tuple[str, str]], config: dict):
    def _fetch(entry):
        project_name, repo_slug = entry
        fetched_at = time.time()  # before the fetch: the seed must not postdate it
        return project_name, repo_slug, _fetch_open_prs(repo_slug), fetched_at

    workers = min(get_github_parallel_workers(config), len(due))
    if workers <= 1:
        return [_fetch(entry) for entry in due]
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="gh-pr-event-scan") as pool:
        return list(pool.map(_fetch, due))


def scan_pr_event_review_missions(
    projects_config: Optional[dict],
    config: dict,
    registry: SkillRegistry,
    instance_dir: str,
    force: bool = False,
) -> int:
    """Queue /review missions for PRs opened or pushed in enabled projects.

    ``force`` (a webhook-triggered or /check_notifications poll) bypasses
    the per-repo scan throttle. Returns the number of missions queued.
    """
    ctx = _build_context(projects_config, config, registry, instance_dir)
    if ctx is None:
        return 0
    due = _due_repos(ctx, force)
    if not due:
        return 0
    from app.github_notification_tracker import mark_repo_scanned

    queued = 0
    for project_name, repo_slug, prs, fetched_at in _fetch_all(due, config):
        if prs is None:
            continue  # fetch failed — leave un-marked so it retries next poll
        mark_repo_scanned(ctx.tracker_dir, _throttle_key(repo_slug))
        queued += _process_repo(project_name, repo_slug, prs, ctx, fetched_at)
    return queued
