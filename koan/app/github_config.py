"""GitHub notification configuration helpers.

Reads GitHub-specific settings from config.yaml (global) and projects.yaml
(per-project override) for the notification-driven commands feature.

Config schema in config.yaml:
    notification_polling:
      check_interval_seconds: 60
      max_check_interval_seconds: 300
    github:
      nickname: "koan-bot"
      commands_enabled: true
      authorized_users: ["*"]
      max_age_hours: 24
      reply_enabled: false
      reply_authorized_users: ["*"]   # separate from command permissions
      reply_rate_limit: 5             # max replies per user per hour
      ack_enabled: false              # post acknowledgment when a command is queued (opt-in)
      check_interval_seconds: 60       # optional provider override
      pr_event_review:                # review on PR events (opt-in, default off)
        enabled: false
        on_push: true                 # re-review each new head SHA
        include_drafts: false
        max_per_cycle: 3              # per repo per scan, min 1
        scan_interval_minutes: 5      # per-repo throttle, 0 = every poll

Per-project override in projects.yaml:
    projects:
      myproject:
        github:
          authorized_users: ["alice", "bob"]
          reply_authorized_users: ["*"]
          pr_event_review:            # keys override config.yaml one by one
            enabled: true
"""

import logging
from typing import List, Optional

log = logging.getLogger(__name__)

# Webhook receiver defaults. These live here (not in github_webhook) so the
# dependency flows one way — github_webhook imports github_config, never the
# reverse — avoiding the circular import the lazy imports used to mask.
#
# Port chosen to avoid collision with the dashboard (5001) and common dev
# servers. Host defaults to loopback: tunnels (smee/cloudflared) run on the same
# host and forward to localhost, so the receiver is never directly exposed.
DEFAULT_WEBHOOK_PORT = 8474
DEFAULT_WEBHOOK_HOST = "127.0.0.1"


def get_github_nickname(config: dict) -> str:
    """Get the bot's GitHub @mention nickname from config.yaml.

    Returns empty string if not configured.
    """
    github = config.get("github") or {}
    return str(github.get("nickname", "")).strip()


def get_github_commands_enabled(config: dict) -> bool:
    """Check if GitHub notification commands are enabled in config.yaml."""
    github = config.get("github") or {}
    return bool(github.get("commands_enabled", False))


def get_github_authorized_users(config: dict, project_name: Optional[str] = None,
                                 projects_config: Optional[dict] = None) -> List[str]:
    """Get the list of authorized GitHub users.

    If project_name and projects_config are provided, checks for per-project
    override first. Falls back to global config.yaml setting.

    Returns ["*"] for wildcard (all users), or a list of GitHub usernames.
    Returns empty list if not configured.
    """
    # Check per-project override first
    if project_name and projects_config:
        from app.projects_config import get_project_github_authorized_users
        project_users = get_project_github_authorized_users(projects_config, project_name)
        if project_users:
            return project_users

    # Fall back to global config.yaml
    github = config.get("github") or {}
    users = github.get("authorized_users", [])
    return users if isinstance(users, list) else []


def get_github_natural_language(config: dict, project_name: Optional[str] = None,
                                projects_config: Optional[dict] = None) -> bool:
    """Check if natural-language intent parsing is enabled for GitHub @mentions.

    When enabled, unrecognized commands are sent to Claude for intent
    classification before falling back to error/reply paths.

    Checks per-project override first (via projects.yaml), then falls back
    to global config.yaml setting.  Default: False.
    """
    # Check per-project override first
    if project_name and projects_config:
        from app.projects_config import get_project_github_natural_language
        project_value = get_project_github_natural_language(projects_config, project_name)
        if project_value is not None:
            return project_value

    # Fall back to global config.yaml
    github = config.get("github") or {}
    return bool(github.get("natural_language", False))


def get_github_intent_config(config: dict) -> dict:
    """Resolve natural-language intent-ladder knobs with clamped defaults.

    Reads ``github.intent`` from config.yaml:
        keyword_window: tokens after the @mention scanned for a skill keyword
            (min 1, default 5).
        min_confidence: model promotes only at/above this certainty
            (clamped to 0.0–1.0, default 0.75).
    """
    github = config.get("github") or {}
    intent = github.get("intent") or {}
    try:
        window = int(intent.get("keyword_window", 5))
    except (TypeError, ValueError):
        log.warning(
            "invalid github.intent.keyword_window %r; using default 5",
            intent.get("keyword_window"),
        )
        window = 5
    try:
        conf = float(intent.get("min_confidence", 0.75))
    except (TypeError, ValueError):
        log.warning(
            "invalid github.intent.min_confidence %r; using default 0.75",
            intent.get("min_confidence"),
        )
        conf = 0.75
    return {
        "keyword_window": max(1, window),
        "min_confidence": min(1.0, max(0.0, conf)),
    }


def get_github_reply_authorized_users(config: dict, project_name: Optional[str] = None,
                                       projects_config: Optional[dict] = None) -> Optional[List[str]]:
    """Get the list of users authorized to receive AI replies.

    Separate from command authorized_users — allows broader audience for
    read-only replies while keeping command permissions restricted.

    Returns a list of usernames or ["*"] if explicitly configured.
    Returns None if not configured (caller should fall back to authorized_users).
    """
    # Check per-project override first
    if project_name and projects_config:
        from app.projects_config import get_project_github_reply_authorized_users
        project_users = get_project_github_reply_authorized_users(projects_config, project_name)
        if project_users is not None:
            return project_users

    # Fall back to global config.yaml
    github = config.get("github") or {}
    users = github.get("reply_authorized_users")
    if users is None:
        return None
    return users if isinstance(users, list) else None


def get_github_reply_rate_limit(config: dict) -> int:
    """Get the max number of AI replies per user per hour.

    Prevents API quota abuse when replies are open to a broad audience.
    Default: 5. Floor: 1.
    """
    github = config.get("github") or {}
    try:
        val = int(github.get("reply_rate_limit", 5))
        return max(1, val)
    except (ValueError, TypeError):
        return 5


def get_github_reply_enabled(config: dict) -> bool:
    """Check if AI-powered replies to non-command @mentions are enabled.

    When enabled, the bot will generate contextual replies to questions
    from authorized users, rather than only responding to known commands.
    """
    github = config.get("github") or {}
    return bool(github.get("reply_enabled", False))


def get_github_max_age_hours(config: dict) -> int:
    """Get max age in hours for processing notifications.

    Notifications older than this are ignored (stale protection).
    Default: 24 hours.
    """
    github = config.get("github") or {}
    try:
        return int(github.get("max_age_hours", 24))
    except (ValueError, TypeError):
        return 24


def get_github_stale_drain_hours(config: dict) -> int:
    """Get the age threshold for draining stale notifications in multi-instance mode.

    In multi-instance mode, notifications from unregistered repos are
    normally left untouched for sibling instances.  However, notifications
    older than this threshold are safe to mark as read — no sibling will
    process them at that point, and leaving them accumulates cruft that
    can block future @mention detection on the same thread.

    Default: 48 hours.  Set to 0 to disable stale draining entirely.
    """
    github = config.get("github") or {}
    try:
        return int(github.get("stale_drain_hours", 48))
    except (ValueError, TypeError):
        return 48


def get_github_check_interval(config: dict) -> int:
    """Get the minimum interval in seconds between notification checks.

    Controls throttling of GitHub API calls for notification polling.
    Default: 60 seconds.
    """
    from app.notification_config import get_notification_check_interval

    return get_notification_check_interval(config, "github")


def get_github_max_check_interval(config: dict) -> int:
    """Get the maximum backoff interval in seconds for notification checks.

    When consecutive checks find no notifications, the interval grows
    exponentially up to this cap. Default: 300 seconds (5 minutes).
    """
    from app.notification_config import get_notification_max_check_interval

    return get_notification_max_check_interval(config, "github")


def get_github_parallel_workers(config: dict) -> int:
    """Max worker threads for concurrent notification processing.

    During cold start the bot may receive many notifications at once
    (typically 10+ from a 24h lookback). Each notification triggers
    several sequential ``gh`` API calls (fetch comment, check subject
    state, mark read, react). Processing them serially adds 5-20s of
    wall-clock latency during startup.

    Workers >1 process notifications concurrently; the work is I/O bound
    (subprocess + HTTP) so threads scale linearly. Default: 4.
    Floor: 1 (effectively disables parallelism). Ceiling: 16 (above
    that GitHub secondary rate limits become a risk).
    """
    github = config.get("github") or {}
    try:
        val = int(github.get("parallel_workers", 4))
        return max(1, min(16, val))
    except (ValueError, TypeError):
        return 4


def get_review_scan_interval_minutes(config: dict) -> int:
    """Minimum minutes between requested-review scans of the same repo.

    The notification-independent review scan polls each configured repo with
    ``gh pr list`` as a fallback for review requests GitHub omits from the
    notifications API. Without throttling this runs on every poll cycle and,
    across many repos, consumes the GitHub API rate budget. The scan is a
    fallback (notifications are the primary path), so a per-repo interval
    trades a bounded worst-case detection latency for a large API-load cut.

    Default: 15 minutes. ``0`` disables throttling (scan every poll).
    Floor: 0.
    """
    github = config.get("github") or {}
    try:
        val = int(github.get("review_scan_interval_minutes", 15))
        return max(0, val)
    except (ValueError, TypeError):
        return 15


def get_mention_scan_interval_minutes(config: dict) -> int:
    """Minimum minutes between fallback @mention scans of the same repo.

    Notifications are still the primary GitHub command path. This scan is a
    bounded fallback for cases where GitHub records a mention in the timeline
    but does not return a notification thread to the bot account.

    Default: 5 minutes. ``0`` disables throttling (scan every poll). Floor: 0.
    """
    github = config.get("github") or {}
    try:
        val = int(github.get("mention_scan_interval_minutes", 5))
        return max(0, val)
    except (ValueError, TypeError):
        return 5


# pull_request actions that mean "this PR's reviewable state may have changed".
# "synchronize" (new commits) is opt-out via pr_event_review.on_push.
PR_EVENT_REVIEW_BASE_ACTIONS = frozenset({"opened", "reopened", "ready_for_review"})
PR_EVENT_REVIEW_PUSH_ACTION = "synchronize"

_PR_EVENT_REVIEW_DEFAULTS = {
    "enabled": False,
    "on_push": True,
    "include_drafts": False,
    "max_per_cycle": 3,
    "scan_interval_minutes": 5,
}


_TRUE_WORDS = frozenset({"true", "yes", "on", "1"})
_FALSE_WORDS = frozenset({"false", "no", "off", "0"})
# (key, value) pairs already warned about: the resolver runs every poll.
_warned_invalid_pr_event_review: set = set()


def _warn_invalid_once(key: str, value, default) -> None:
    marker = (key, repr(value))
    if marker in _warned_invalid_pr_event_review:
        return
    _warned_invalid_pr_event_review.add(marker)
    log.warning("github.pr_event_review.%s: invalid value %r, using default %r",
                key, value, default)


def _bool_or_default(key: str, value, default: bool) -> bool:
    """Real booleans, or explicit true/false words; never truthiness.

    ``bool("false")`` is True, so a quoted ``enabled: "false"`` would
    silently turn the opt-in feature on.
    """
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower() if isinstance(value, (str, int)) else None
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    _warn_invalid_once(key, value, default)
    return default


def _int_at_least(key: str, value, default: int, floor: int) -> int:
    if not isinstance(value, bool):
        try:
            return max(floor, int(value))
        except (TypeError, ValueError):
            pass
    _warn_invalid_once(key, value, default)
    return default


def get_pr_event_review_config(config: dict, project_name: Optional[str] = None,
                               projects_config: Optional[dict] = None) -> dict:
    """Resolve ``github.pr_event_review``: defaults < config.yaml < projects.yaml.

    Each key resolves independently, so a project can set only
    ``enabled: true`` and inherit the global ``max_per_cycle``.
    """
    merged = dict(_PR_EVENT_REVIEW_DEFAULTS)
    github = config.get("github") or {}
    block = github.get("pr_event_review")
    if isinstance(block, dict):
        merged.update(block)
    if project_name and projects_config:
        from app.projects_config import get_project_github_pr_event_review
        merged.update(get_project_github_pr_event_review(projects_config, project_name))
    defaults = _PR_EVENT_REVIEW_DEFAULTS
    resolved = {key: _bool_or_default(key, merged[key], defaults[key])
                for key in ("enabled", "on_push", "include_drafts")}
    resolved["max_per_cycle"] = _int_at_least(
        "max_per_cycle", merged["max_per_cycle"], defaults["max_per_cycle"], 1)
    resolved["scan_interval_minutes"] = _int_at_least(
        "scan_interval_minutes", merged["scan_interval_minutes"],
        defaults["scan_interval_minutes"], 0)
    return resolved


def get_pr_event_review_actions(review_cfg: dict) -> frozenset:
    """``pull_request`` actions a resolved pr_event_review config reacts to."""
    if not review_cfg.get("enabled"):
        return frozenset()
    if review_cfg.get("on_push"):
        return PR_EVENT_REVIEW_BASE_ACTIONS | {PR_EVENT_REVIEW_PUSH_ACTION}
    return PR_EVENT_REVIEW_BASE_ACTIONS


def get_pr_event_review_webhook_actions(config: dict,
                                        projects_config: Optional[dict]) -> frozenset:
    """Union of actions any project with pr_event_review enabled wants polled.

    Only projects listed in projects.yaml are scanned, so only they count.
    """
    projects = (projects_config or {}).get("projects") or {}
    if not isinstance(projects, dict):
        return frozenset()
    actions: set = set()
    for name in projects:
        if isinstance(name, str):
            actions |= get_pr_event_review_actions(
                get_pr_event_review_config(config, name, projects_config))
    return frozenset(actions)


def get_github_ack_enabled(config: dict) -> bool:
    """Check if command acknowledgment replies are enabled.

    When enabled, the bot posts a brief reply to the triggering comment
    when a command is queued, so the user knows the bot received it.
    Default: False (opt-in; the emoji reaction already signals receipt).
    """
    github = config.get("github") or {}
    return bool(github.get("ack_enabled", False))


def get_github_subscribe_enabled(config: dict) -> bool:
    """Check if thread subscription monitoring is enabled.

    When enabled, Kōan monitors GitHub threads for new comments and
    queues /reply missions for actionable ones.
    """
    github = config.get("github") or {}
    return bool(github.get("subscribe_enabled", False))


def get_github_subscribe_max_per_cycle(config: dict) -> int:
    """Max subscription notifications to process per polling cycle.

    Prevents excessive API usage when many threads are active.
    Default: 5.
    """
    github = config.get("github") or {}
    try:
        return max(1, int(github.get("subscribe_max_per_cycle", 5)))
    except (ValueError, TypeError):
        return 5


def get_github_max_replies_per_thread(config: dict) -> int:
    """Max bot replies/acks allowed on a single thread per rolling hour.

    Circuit breaker against runaway reply loops: once a thread reaches this
    many bot-posted comments within the window, further acks/errors/replies
    are suppressed (the operator is warned once via Telegram). Set to 0 to
    disable the breaker. Default: 10.
    """
    github = config.get("github") or {}
    try:
        return max(0, int(github.get("max_replies_per_thread_per_hour", 10)))
    except (ValueError, TypeError):
        return 10


def get_github_webhook_enabled(config: dict) -> bool:
    """Check if the push-based webhook receiver is enabled.

    When enabled (and KOAN_GITHUB_WEBHOOK_SECRET is set), the bridge starts a
    local HTTP receiver. Incoming GitHub events trigger an immediate
    notification poll instead of waiting out the polling backoff. Default: off.
    """
    github = config.get("github") or {}
    webhook = github.get("webhook") or {}
    return bool(webhook.get("enabled", False))


def get_github_webhook_port(config: dict) -> int:
    """Port the webhook receiver binds to. Default: 8474.

    A configured value that is non-numeric or outside 1-65535 is rejected and
    the default is used — with a logged warning so the operator can spot the
    typo in startup logs rather than silently binding the wrong port.
    """
    github = config.get("github") or {}
    webhook = github.get("webhook") or {}
    # Distinguish "not configured" (use default silently) from "configured but
    # invalid" (use default *and* warn).
    if "port" not in webhook:
        return DEFAULT_WEBHOOK_PORT
    raw = webhook.get("port")
    try:
        val = int(raw)
        if 1 <= val <= 65535:
            return val
    except (ValueError, TypeError):
        pass
    log.warning(
        "Invalid github.webhook.port %r — must be an integer in 1-65535; "
        "using default %d", raw, DEFAULT_WEBHOOK_PORT,
    )
    return DEFAULT_WEBHOOK_PORT


def get_github_webhook_host(config: dict) -> str:
    """Host the webhook receiver binds to. Default: 127.0.0.1.

    The default is loopback-only because tunnels (smee/cloudflared) run on the
    same host and forward to localhost — the receiver should not be directly
    internet-exposed. Set to "0.0.0.0" only for direct exposure behind your own
    TLS terminator.

    A configured value that is not a non-empty string is rejected and the
    default loopback host is used — with a logged warning, so an operator who
    meant to bind 0.0.0.0 isn't silently left on loopback.
    """
    github = config.get("github") or {}
    webhook = github.get("webhook") or {}
    if "host" not in webhook:
        return DEFAULT_WEBHOOK_HOST
    host = webhook.get("host")
    if isinstance(host, str) and host.strip():
        return host.strip()
    log.warning(
        "Invalid github.webhook.host %r — must be a non-empty string; "
        "using default %s", host, DEFAULT_WEBHOOK_HOST,
    )
    return DEFAULT_WEBHOOK_HOST


def validate_github_config(config: dict) -> Optional[str]:
    """Validate GitHub configuration at startup.

    Returns an error message if config is invalid, or None if valid.
    """
    if not get_github_commands_enabled(config):
        return None  # Feature disabled, no validation needed

    nickname = get_github_nickname(config)
    if not nickname:
        return "GitHub commands enabled but 'github.nickname' is not set in config.yaml"

    warn_reply_wildcard(config)
    return None


def warn_reply_wildcard(config: dict) -> None:
    """Log a warning when reply_enabled + wildcard auth exposes replies to all GitHub users."""
    if not get_github_reply_enabled(config):
        return
    reply_users = get_github_reply_authorized_users(config)
    if reply_users is None:
        reply_users = get_github_authorized_users(config)
    if reply_users == ["*"]:
        log.warning(
            "GitHub reply: authorized to ALL GitHub users with repo write access "
            "— consider restricting reply_authorized_users in config.yaml"
        )
