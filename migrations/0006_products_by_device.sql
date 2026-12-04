ALTER TABLE public.products
  ADD COLUMN IF NOT EXISTS device_id text;

DO $$
DECLARE
  sole_device text;
BEGIN
  -- A sole registered kiosk is the only unambiguous automatic assignment.
  SELECT min(device_id) INTO sole_device FROM public.devices HAVING count(*) = 1;

  IF sole_device IS NOT NULL THEN
    UPDATE public.products SET device_id = sole_device WHERE device_id IS NULL;
  END IF;

  IF EXISTS (SELECT 1 FROM public.products WHERE device_id IS NULL) THEN
    RAISE EXCEPTION 'Existing products require device assignments before migration 0006 can finish'
      USING HINT = 'Add products.device_id if needed, assign each product to its kiosk, and rerun this migration.';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.products'::regclass AND conname = 'products_device_id_fkey'
  ) THEN
    ALTER TABLE public.products ADD CONSTRAINT products_device_id_fkey
      FOREIGN KEY (device_id) REFERENCES public.devices (device_id) ON DELETE CASCADE;
  END IF;
END $$;

ALTER TABLE public.products
  ALTER COLUMN device_id SET NOT NULL;
