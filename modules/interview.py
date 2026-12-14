from uuid import UUID

from modules.database import get_pool


async def get_interview_profiles(
    user_id: str,
    *,
    include_resume: bool = True,
) -> list[dict]:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if include_resume:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, name, role, resume_text, is_default, sort_order,
                           created_at, updated_at
                    FROM public.interview_profiles
                    WHERE user_id = $1::uuid
                    ORDER BY is_default DESC, sort_order ASC, created_at DESC
                    """,
                    user_id,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, user_id, name, role, is_default, sort_order,
                           created_at, updated_at
                    FROM public.interview_profiles
                    WHERE user_id = $1::uuid
                    ORDER BY is_default DESC, sort_order ASC, created_at DESC
                    """,
                    user_id,
                )
        out = [dict(r) for r in rows]
        if not include_resume:
            for d in out:
                d["resume_text"] = None
        return out
    except Exception as e:
        print(f"Error fetching interview profiles: {e}")
        return []


async def list_interview_sessions(
    user_id: str,
    *,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """
    Past interview sessions for the user, newest first.
    Joins profile name for dashboard display.
    """
    if limit < 1:
        limit = 1
    if limit > 100:
        limit = 100
    if offset < 0:
        offset = 0
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    s.id,
                    s.user_id,
                    s.profile_id,
                    s.started_at,
                    s.ended_at,
                    s.job_title,
                    s.job_description,
                    s.duration_seconds,
                    p.name AS profile_name,
                    (SELECT count(*) FROM public.interview_responses r WHERE r.session_id = s.id)::int AS answer_count
                FROM public.interview_sessions s
                LEFT JOIN public.interview_profiles p ON p.id = s.profile_id
                WHERE s.user_id = $1::uuid
                ORDER BY s.started_at DESC NULLS LAST, s.id DESC
                LIMIT $2 OFFSET $3
                """,
                user_id,
                limit,
                offset,
            )
        return [dict(r) for r in rows]
    except Exception as e:
        print(f"Error listing interview sessions: {e}")
        return []


async def save_interview_profile(
    user_id: str,
    job_role: str,
    name: str,
    resume_text: str,
    is_default: bool,
) -> dict | None:
    """
    Maps API job_role -> DB column `role`.
    `resume_text` stores extracted plain text from the uploaded resume file.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                if is_default:
                    await conn.execute(
                        """
                        UPDATE public.interview_profiles
                        SET is_default = false
                        WHERE user_id = $1::uuid
                        """,
                        user_id,
                    )
                row = await conn.fetchrow(
                    """
                    INSERT INTO public.interview_profiles
                        (user_id, name, role, resume_text, is_default)
                    VALUES ($1::uuid, $2, $3, $4, $5)
                    RETURNING id, user_id, name, role, resume_text, is_default,
                              sort_order, created_at, updated_at
                    """,
                    user_id,
                    name,
                    job_role,
                    resume_text,
                    is_default,
                )
        return dict(row) if row else None
    except Exception as e:
        print(f"Error saving interview profile: {e}")
        return None


async def create_interview_session(
    user_id: str,
    profile_id: UUID,
    job_title: str,
    job_description: str,
) -> UUID | None:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO public.interview_sessions
                    (user_id, profile_id, job_title, job_description)
                SELECT $1::uuid, $2, $3, $4
                FROM public.interview_profiles p
                WHERE p.id = $2 AND p.user_id = $1::uuid
                RETURNING id
                """,
                user_id,
                profile_id,
                job_title,
                job_description,
            )
        return row["id"] if row else None
    except Exception as e:
        print(f"Error creating interview session: {e}")
        return None


async def get_open_interview_session(user_id: str) -> dict | None:
    """
    The user's most recent not-yet-ended session, if any.
    Shape: { "id": UUID, "profile_id": UUID, "job_title": str, "job_description": str,
             "elapsed_seconds": float, "plan_tier": str }
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    s.id,
                    s.profile_id,
                    s.job_title,
                    s.job_description,
                    EXTRACT(EPOCH FROM now() - s.started_at)::float8 AS elapsed_seconds,
                    COALESCE(sub.plan_tier, 'free') AS plan_tier
                FROM public.interview_sessions s
                LEFT JOIN public.subscriptions sub ON sub.user_id = s.user_id
                WHERE s.user_id = $1::uuid AND s.ended_at IS NULL
                ORDER BY s.started_at DESC
                LIMIT 1
                """,
                user_id,
            )
        return dict(row) if row else None
    except Exception as e:
        print(f"Error checking open interview session: {e}")
        return None


async def close_expired_session(user_id: str, session_id: UUID, limit_seconds: int) -> None:
    """End a session the client never closed, billing it at exactly its cap."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE public.interview_sessions
                SET ended_at = started_at + ($3::int * interval '1 second'),
                    duration_seconds = $3::int
                WHERE id = $1 AND user_id = $2::uuid AND ended_at IS NULL
                """,
                session_id,
                user_id,
                limit_seconds,
            )
    except Exception as e:
        print(f"Error closing expired interview session: {e}")


async def interview_session_belongs_to_user(user_id: str, session_id: UUID) -> bool:
    """True if interview_sessions row exists for this id and user."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT 1
                FROM public.interview_sessions
                WHERE id = $1 AND user_id = $2::uuid
                """,
                session_id,
                user_id,
            )
        return row is not None
    except Exception as e:
        print(f"Error checking interview session: {e}")
        return False


async def get_interview_session_detail(user_id: str, session_id: UUID) -> dict | None:
    """
    One past session and everything asked and answered in it, oldest first.
    None if the session does not exist or belongs to someone else.
    Shape: { ...session fields, "responses": [ {id, query, response, query_type, created_at} ] }
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        session = await conn.fetchrow(
            """
            SELECT
                s.id, s.profile_id, s.started_at, s.ended_at, s.job_title,
                s.job_description, s.duration_seconds, p.name AS profile_name
            FROM public.interview_sessions s
            LEFT JOIN public.interview_profiles p ON p.id = s.profile_id
            WHERE s.id = $1 AND s.user_id = $2::uuid
            """,
            session_id,
            user_id,
        )
        if not session:
            return None
        responses = await conn.fetch(
            """
            SELECT id, query, response, query_type, created_at
            FROM public.interview_responses
            WHERE session_id = $1
            ORDER BY created_at, id
            """,
            session_id,
        )
    return {**dict(session), "responses": [dict(r) for r in responses]}


async def get_session_prompt_context(user_id: str, session_id: UUID) -> dict | None:
    """
    Returns resume + job context for a session owned by user, plus what is
    needed to decide whether the session may still be used.
    Shape: { "resume_text": str|None, "job_title": str|None, "job_description": str|None,
             "ended_at": datetime|None, "elapsed_seconds": float, "plan_tier": str }
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    p.resume_text,
                    s.job_title,
                    s.job_description,
                    s.ended_at,
                    EXTRACT(EPOCH FROM now() - s.started_at)::float8 AS elapsed_seconds,
                    COALESCE(sub.plan_tier, 'free') AS plan_tier
                FROM public.interview_sessions s
                LEFT JOIN public.interview_profiles p ON p.id = s.profile_id
                LEFT JOIN public.subscriptions sub ON sub.user_id = s.user_id
                WHERE s.id = $1 AND s.user_id = $2::uuid
                """,
                session_id,
                user_id,
            )
        return dict(row) if row else None
    except Exception as e:
        print(f"Error fetching interview session context: {e}")
        return None


async def insert_interview_response(
    user_id: str,
    session_id: UUID,
    query: str,
    response: str,
    response_type: str,
) -> dict | None:
    """
    response_type is stored in column `query_type` (e.g. 'screen', 'transcript').
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO public.interview_responses
                    (session_id, query, response, query_type)
                SELECT $2, $3, $4, $5
                FROM public.interview_sessions s
                WHERE s.id = $2 AND s.user_id = $1::uuid
                RETURNING id, session_id, query, response, query_type, created_at
                """,
                user_id,
                session_id,
                query,
                response,
                response_type,
            )
        return dict(row) if row else None
    except Exception as e:
        print(f"Error inserting interview response: {e}")
        return None


async def get_recent_responses(user_id: str, session_id: UUID, limit: int = 30) -> list[dict]:
    """
    The session's most recent question/answer pairs, oldest first, as
    [{query, response}]. Empty if the session is not the user's or on any error —
    missing history must never block an answer.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT r.query, r.response
                FROM public.interview_responses r
                JOIN public.interview_sessions s ON s.id = r.session_id
                WHERE r.session_id = $1 AND s.user_id = $2::uuid
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT $3
                """,
                session_id,
                user_id,
                limit,
            )
        return [dict(r) for r in reversed(rows)]
    except Exception as e:
        print(f"Error fetching recent interview responses: {e}")
        return []


async def set_response_feedback(user_id: str, response_id: UUID, rating: int, note: str | None) -> bool:
    """Record a thumbs up (1) / down (-1) on one of the user's own answers. False if not theirs."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE public.interview_responses r
            SET feedback = $3, feedback_note = $4, feedback_at = now()
            FROM public.interview_sessions s
            WHERE r.id = $1 AND s.id = r.session_id AND s.user_id = $2::uuid
            RETURNING r.id
            """,
            response_id,
            user_id,
            rating,
            note,
        )
    return row is not None
