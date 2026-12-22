-- Add organizer-defined draw conditions and private participant wishes.
ALTER TABLE public.draws
    ADD COLUMN IF NOT EXISTS budget text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS rules text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS wishes_enabled boolean NOT NULL DEFAULT true;

ALTER TABLE public.draw_participants
    ADD COLUMN IF NOT EXISTS wish_text text;
