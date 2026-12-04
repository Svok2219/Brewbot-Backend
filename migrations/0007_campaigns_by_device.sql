ALTER TABLE public.campaigns
  ADD COLUMN IF NOT EXISTS device_id text;

DROP INDEX IF EXISTS public.campaigns_one_active_idx;

DO $$
DECLARE
  first_device text;
BEGIN
  IF EXISTS (SELECT 1 FROM public.campaigns WHERE device_id IS NULL) THEN
    SELECT min(device_id) INTO first_device FROM public.devices;
    IF first_device IS NULL THEN
      RAISE EXCEPTION 'Register a device before migrating existing campaigns';
    END IF;

    -- Preserve the reach of global ads while retaining existing kiosk overrides.
    INSERT INTO public.campaigns (device_id, headline, supporting_text, artwork_url, is_active, created_at, updated_at)
    SELECT device.device_id, legacy.headline, legacy.supporting_text, legacy.artwork_url,
           legacy.is_active, legacy.created_at, legacy.updated_at
    FROM public.campaigns AS legacy
    CROSS JOIN public.devices AS device
    WHERE legacy.device_id IS NULL AND device.device_id <> first_device
      AND (NOT legacy.is_active OR NOT EXISTS (
        SELECT 1 FROM public.campaigns AS current
        WHERE current.device_id = device.device_id AND current.is_active
      ));

    UPDATE public.campaigns AS legacy
    SET device_id = first_device,
        is_active = legacy.is_active AND NOT EXISTS (
          SELECT 1 FROM public.campaigns AS current
          WHERE current.device_id = first_device AND current.is_active
        )
    WHERE legacy.device_id IS NULL;
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.campaigns'::regclass AND conname = 'campaigns_device_id_fkey'
  ) THEN
    ALTER TABLE public.campaigns ADD CONSTRAINT campaigns_device_id_fkey
      FOREIGN KEY (device_id) REFERENCES public.devices (device_id) ON DELETE CASCADE;
  END IF;
END $$;

ALTER TABLE public.campaigns ALTER COLUMN device_id SET NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS campaigns_one_active_device_idx
  ON public.campaigns (device_id) WHERE is_active;
