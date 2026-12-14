"""
Aggregates for the admin dashboard.

One entry point, `get_admin_stats`, runs every aggregate on a single
connection and returns a JSON-ready dict. Read-only throughout.
"""
from datetime import date, datetime, timedelta, timezone

from modules.database import get_pool

# Website tracking started mid-September 2026; anything before that is absent,
# not zero. The dashboard labels the affected figures with this date.
TRACKING_STARTED_ON = date(2026, 9, 12)

DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 365

# A session's length. Prefer what the app reported; fall back to the clock
# difference for rows ended before the app sent a duration.
DURATION_SECONDS = (
    "coalesce(nullif(duration_seconds, 0), extract(epoch FROM (ended_at - started_at))::int)"
)

# Buckets chosen around the two session caps: 10 minutes free, 30 minutes paid.
DURATION_BUCKETS = ("<1 min", "1-5 min", "5-10 min", "10-20 min", "20-30 min", "30 min+")


def _rate(numerator: int, denominator: int) -> float | None:
    """Conversion percentage, or None when there is no base to divide by."""
    if not denominator:
        return None
    return round(numerator * 100.0 / denominator, 1)


def _zero_filled(rows: list[dict], start: date, end: date, keys: tuple[str, ...]) -> list[dict]:
    """
    Expand sparse per-day rows into one entry per day in the window, so a quiet
    day renders as a zero rather than vanishing from the chart.
    """
    by_day = {r["day"]: r for r in rows}
    out = []
    cursor = start
    while cursor <= end:
        row = by_day.get(cursor)
        entry = {"date": cursor.isoformat()}
        for k in keys:
            entry[k] = int(row[k]) if row and row.get(k) is not None else 0
        out.append(entry)
        cursor += timedelta(days=1)
    return out


def _ordered_buckets(rows: list) -> list[dict]:
    """Bucket counts in time order, including the buckets nobody landed in."""
    counts = {r["bucket"]: int(r["sessions"]) for r in rows}
    return [{"bucket": b, "sessions": counts.get(b, 0)} for b in DURATION_BUCKETS]


async def get_admin_stats(days: int = DEFAULT_WINDOW_DAYS) -> dict:
    days = max(1, min(int(days or DEFAULT_WINDOW_DAYS), MAX_WINDOW_DAYS))
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    start_day = since.date()
    end_day = now.date()

    pool = await get_pool()
    async with pool.acquire() as conn:
        # ── headline totals (all time) ──────────────────────────────────────
        users_total = await conn.fetchval('SELECT count(*) FROM neon_auth."user"')
        users_7d = await conn.fetchval(
            'SELECT count(*) FROM neon_auth."user" WHERE "createdAt" >= $1',
            now - timedelta(days=7),
        )
        users_window = await conn.fetchval(
            'SELECT count(*) FROM neon_auth."user" WHERE "createdAt" >= $1', since
        )
        sessions_total = await conn.fetchval("SELECT count(*) FROM public.interview_sessions")
        sessions_window = await conn.fetchval(
            "SELECT count(*) FROM public.interview_sessions WHERE started_at >= $1", since
        )
        # Only ended sessions have a duration worth averaging.
        avg_duration = await conn.fetchval(
            """
            SELECT avg(duration_seconds)::int
            FROM public.interview_sessions
            WHERE ended_at IS NOT NULL AND duration_seconds > 0
            """
        )
        sessions_ended = await conn.fetchval(
            "SELECT count(*) FROM public.interview_sessions WHERE ended_at IS NOT NULL"
        )

        # ── funnel over the window ──────────────────────────────────────────
        visitors = await conn.fetchval(
            """
            SELECT count(DISTINCT coalesce(visitor_id, id::text))
            FROM public.site_events
            WHERE event = 'page_view' AND source = 'web' AND created_at >= $1
            """,
            since,
        )
        page_views = await conn.fetchval(
            """
            SELECT count(*) FROM public.site_events
            WHERE event = 'page_view' AND source = 'web' AND created_at >= $1
            """,
            since,
        )
        downloads = await conn.fetchval(
            """
            SELECT count(*) FROM public.site_events
            WHERE event = 'download_click' AND created_at >= $1
            """,
            since,
        )
        downloaders = await conn.fetchval(
            """
            SELECT count(DISTINCT coalesce(visitor_id, id::text))
            FROM public.site_events
            WHERE event = 'download_click' AND created_at >= $1
            """,
            since,
        )

        # ── daily series ────────────────────────────────────────────────────
        signup_rows = await conn.fetch(
            """
            SELECT date_trunc('day', "createdAt")::date AS day, count(*) AS signups
            FROM neon_auth."user"
            WHERE "createdAt" >= $1
            GROUP BY 1
            """,
            since,
        )
        event_rows = await conn.fetch(
            """
            SELECT
                date_trunc('day', created_at)::date AS day,
                count(DISTINCT CASE WHEN event = 'page_view'
                      THEN coalesce(visitor_id, id::text) END) AS visitors,
                count(*) FILTER (WHERE event = 'download_click') AS downloads
            FROM public.site_events
            WHERE created_at >= $1 AND source = 'web'
            GROUP BY 1
            """,
            since,
        )
        session_rows = await conn.fetch(
            """
            SELECT date_trunc('day', started_at)::date AS day, count(*) AS sessions
            FROM public.interview_sessions
            WHERE started_at >= $1
            GROUP BY 1
            """,
            since,
        )

        # ── revenue (all time: too few purchases to window usefully) ────────
        revenue_total = await conn.fetchval("SELECT coalesce(sum(amount), 0) FROM public.purchases")
        paying_users = await conn.fetchval("SELECT count(DISTINCT user_id) FROM public.purchases")
        plan_rows = await conn.fetch(
            """
            SELECT plan_id, count(*) AS purchases, sum(amount) AS amount, sum(sessions) AS sessions
            FROM public.purchases
            GROUP BY plan_id
            ORDER BY sum(amount) DESC
            """
        )

        # ── traffic detail ──────────────────────────────────────────────────
        referrers = await conn.fetch(
            """
            SELECT coalesce(nullif(referrer, ''), 'direct') AS referrer, count(*) AS views
            FROM public.site_events
            WHERE event = 'page_view' AND created_at >= $1
            GROUP BY 1 ORDER BY 2 DESC LIMIT 10
            """,
            since,
        )
        pages = await conn.fetch(
            """
            SELECT coalesce(nullif(split_part(path, '?', 1), ''), '/') AS path, count(*) AS views
            FROM public.site_events
            WHERE event = 'page_view' AND created_at >= $1
            GROUP BY 1 ORDER BY 2 DESC LIMIT 10
            """,
            since,
        )
        campaigns = await conn.fetch(
            """
            SELECT utm_source, utm_medium, utm_campaign, count(*) AS views
            FROM public.site_events
            WHERE created_at >= $1 AND utm_source IS NOT NULL
            GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 10
            """,
            since,
        )
        countries = await conn.fetch(
            """
            SELECT country, count(DISTINCT coalesce(visitor_id, id::text)) AS visitors
            FROM public.site_events
            WHERE created_at >= $1 AND country IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC LIMIT 10
            """,
            since,
        )

        # ── desktop app events (empty until a build with analytics ships) ───
        app_rows = await conn.fetch(
            """
            SELECT event, count(*) AS n, count(DISTINCT visitor_id) AS installs
            FROM public.site_events
            WHERE source = 'app' AND created_at >= $1
            GROUP BY 1 ORDER BY 2 DESC
            """,
            since,
        )

        # ── desktop app: people, session length, session detail ─────────────
        # Everything here but the event-derived rows comes from
        # `interview_sessions`, so it is populated regardless of which app
        # build a user is on. The event-derived rows stay empty until a build
        # carrying analytics is released.
        app_users = await conn.fetchrow(
            """
            SELECT
                count(DISTINCT user_id) FILTER (WHERE started_at >= $1) AS active_window,
                count(DISTINCT user_id) FILTER (WHERE started_at >= $2) AS active_7d,
                count(DISTINCT user_id) AS active_total
            FROM public.interview_sessions
            """,
            since,
            now - timedelta(days=7),
        )
        repeat_users = await conn.fetchval(
            """
            SELECT count(*) FROM (
                SELECT user_id FROM public.interview_sessions
                WHERE started_at >= $1
                GROUP BY user_id HAVING count(*) > 1
            ) t
            """,
            since,
        )
        session_health = await conn.fetchrow(
            """
            SELECT
                count(*) FILTER (WHERE started_at >= $1 AND ended_at IS NOT NULL) AS ended_window,
                count(*) FILTER (WHERE started_at >= $1 AND ended_at IS NULL) AS open_window,
                count(*) FILTER (
                    WHERE ended_at IS NULL AND started_at < $2
                ) AS stale_open
            FROM public.interview_sessions
            """,
            since,
            now - timedelta(hours=24),
        )
        duration = await conn.fetchrow(
            f"""
            SELECT
                count(*) AS sample,
                avg({DURATION_SECONDS})::int AS avg_seconds,
                percentile_cont(0.5) WITHIN GROUP (ORDER BY {DURATION_SECONDS})::int AS median_seconds,
                percentile_cont(0.9) WITHIN GROUP (ORDER BY {DURATION_SECONDS})::int AS p90_seconds,
                coalesce(sum({DURATION_SECONDS}), 0)::bigint AS total_seconds
            FROM public.interview_sessions
            WHERE ended_at IS NOT NULL AND started_at >= $1
            """,
            since,
        )
        bucket_rows = await conn.fetch(
            f"""
            SELECT
                CASE
                    WHEN {DURATION_SECONDS} < 60 THEN '<1 min'
                    WHEN {DURATION_SECONDS} < 300 THEN '1-5 min'
                    WHEN {DURATION_SECONDS} < 600 THEN '5-10 min'
                    WHEN {DURATION_SECONDS} < 1200 THEN '10-20 min'
                    WHEN {DURATION_SECONDS} < 1800 THEN '20-30 min'
                    ELSE '30 min+'
                END AS bucket,
                count(*) AS sessions
            FROM public.interview_sessions
            WHERE ended_at IS NOT NULL AND started_at >= $1
            GROUP BY 1
            """,
            since,
        )
        top_user_rows = await conn.fetch(
            """
            SELECT u.email, count(*) AS sessions, max(s.started_at) AS last_session
            FROM public.interview_sessions s
            JOIN neon_auth."user" u ON u.id = s.user_id
            WHERE s.started_at >= $1
            GROUP BY u.email
            ORDER BY count(*) DESC, max(s.started_at) DESC
            LIMIT 10
            """,
            since,
        )
        role_rows = await conn.fetch(
            """
            SELECT nullif(btrim(job_title), '') AS job_title, count(*) AS sessions
            FROM public.interview_sessions
            WHERE started_at >= $1 AND nullif(btrim(job_title), '') IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC LIMIT 10
            """,
            since,
        )

        # Event-derived: why a session ended, which tier ran it, which build.
        reason_rows = await conn.fetch(
            """
            SELECT coalesce(meta->>'ended_reason', 'unknown') AS reason, count(*) AS sessions
            FROM public.site_events
            WHERE source = 'app' AND event = 'session_end' AND created_at >= $1
            GROUP BY 1 ORDER BY 2 DESC
            """,
            since,
        )
        tier_rows = await conn.fetch(
            """
            SELECT coalesce(meta->>'plan_tier', 'unknown') AS plan_tier, count(*) AS sessions
            FROM public.site_events
            WHERE source = 'app' AND event = 'session_start' AND created_at >= $1
            GROUP BY 1 ORDER BY 2 DESC
            """,
            since,
        )
        version_rows = await conn.fetch(
            """
            SELECT coalesce(app_version, 'unknown') AS app_version,
                   count(DISTINCT visitor_id) AS installs
            FROM public.site_events
            WHERE source = 'app' AND created_at >= $1
            GROUP BY 1 ORDER BY 2 DESC LIMIT 10
            """,
            since,
        )
        installs = await conn.fetchrow(
            """
            SELECT
                count(DISTINCT visitor_id) AS installs,
                count(*) FILTER (WHERE event = 'app_launch') AS launches
            FROM public.site_events
            WHERE source = 'app' AND created_at >= $1
            """,
            since,
        )

    series = {
        r["day"]: {"signups": r["signups"]} for r in signup_rows
    }
    for r in event_rows:
        series.setdefault(r["day"], {}).update(
            {"visitors": r["visitors"], "downloads": r["downloads"]}
        )
    for r in session_rows:
        series.setdefault(r["day"], {}).update({"sessions": r["sessions"]})
    merged = [{"day": day, **vals} for day, vals in series.items()]

    return {
        "generated_at": now.isoformat(),
        "range_days": days,
        "tracking_started_on": TRACKING_STARTED_ON.isoformat(),
        "totals": {
            "users": users_total,
            "users_new_7d": users_7d,
            "users_new_window": users_window,
            "sessions": sessions_total,
            "sessions_window": sessions_window,
            "sessions_ended": sessions_ended,
            "avg_session_seconds": avg_duration or 0,
            "page_views": page_views,
            "downloads": downloads,
        },
        "funnel": {
            "visitors": visitors,
            "download_clicks": downloads,
            "unique_downloaders": downloaders,
            "signups": users_window,
            "sessions_started": sessions_window,
            "rates": {
                "visitor_to_download": _rate(downloaders, visitors),
                "download_to_signup": _rate(users_window, downloaders),
                "signup_to_session": _rate(sessions_window, users_window),
            },
        },
        "timeseries": _zero_filled(
            merged, start_day, end_day, ("signups", "visitors", "downloads", "sessions")
        ),
        "revenue": {
            "total_paise": int(revenue_total or 0),
            "paying_users": paying_users,
            "by_plan": [
                {
                    "plan_id": r["plan_id"],
                    "purchases": r["purchases"],
                    "amount_paise": int(r["amount"] or 0),
                    "sessions_sold": int(r["sessions"] or 0),
                }
                for r in plan_rows
            ],
        },
        "traffic": {
            "referrers": [dict(r) for r in referrers],
            "pages": [dict(r) for r in pages],
            "campaigns": [dict(r) for r in campaigns],
            "countries": [dict(r) for r in countries],
        },
        "app_events": [dict(r) for r in app_rows],
        "app": {
            "users": {
                "active_window": app_users["active_window"],
                "active_7d": app_users["active_7d"],
                "active_total": app_users["active_total"],
                "repeat_window": repeat_users,
                "sessions_per_active_user": (
                    round(sessions_window / app_users["active_window"], 1)
                    if app_users["active_window"]
                    else None
                ),
                "share_of_signups": _rate(app_users["active_total"], users_total),
            },
            "sessions": {
                "window": sessions_window,
                "ended_window": session_health["ended_window"],
                "open_window": session_health["open_window"],
                "stale_open": session_health["stale_open"],
                "completion_rate": _rate(session_health["ended_window"], sessions_window),
            },
            "duration": {
                "sample": duration["sample"],
                "avg_seconds": duration["avg_seconds"] or 0,
                "median_seconds": duration["median_seconds"] or 0,
                "p90_seconds": duration["p90_seconds"] or 0,
                "total_hours": round(int(duration["total_seconds"] or 0) / 3600.0, 1),
            },
            "duration_buckets": _ordered_buckets(bucket_rows),
            "ended_reasons": [dict(r) for r in reason_rows],
            "by_tier": [dict(r) for r in tier_rows],
            "versions": [dict(r) for r in version_rows],
            "installs": {
                "installs": installs["installs"],
                "launches": installs["launches"],
            },
            "top_users": [
                {
                    "email": r["email"],
                    "sessions": r["sessions"],
                    "last_session": r["last_session"].isoformat() if r["last_session"] else None,
                }
                for r in top_user_rows
            ],
            "top_roles": [dict(r) for r in role_rows],
        },
    }
