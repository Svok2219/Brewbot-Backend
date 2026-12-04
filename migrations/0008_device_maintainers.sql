CREATE TABLE IF NOT EXISTS device_maintainers (
  device_id text PRIMARY KEY REFERENCES devices (device_id) ON DELETE CASCADE,
  email text NOT NULL,
  password_hash text NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS device_maintainers_email_idx
  ON device_maintainers (lower(email));
ALTER TABLE public.device_maintainers
  ADD COLUMN IF NOT EXISTS name text NOT NULL DEFAULT 'Device Maintainer',
  ADD COLUMN IF NOT EXISTS contact text NOT NULL DEFAULT '';
