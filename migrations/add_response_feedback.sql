-- Thumbs up/down on AI answers, used to tune prompts and build eval sets.
ALTER TABLE public.interview_responses
    ADD COLUMN IF NOT EXISTS feedback smallint CHECK (feedback IN (-1, 1)),
    ADD COLUMN IF NOT EXISTS feedback_note text,
    ADD COLUMN IF NOT EXISTS feedback_at timestamptz;
