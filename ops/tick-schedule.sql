-- valet — Copyright (C) 2026 Gaash
--
-- This program is free software: you can redistribute it and/or modify
-- it under the terms of the GNU Affero General Public License as published
-- by the Free Software Foundation, either version 3 of the License, or
-- (at your option) any later version. See <https://www.gnu.org/licenses/>.
--
-- Additional terms under Section 7(b): see the NOTICE file.

-- The 5-minute tick (design 4.1, 10.3): pg_cron in Supabase calls the server.
--
-- Run once per Supabase project, in the SQL editor, after the API is deployed.
-- Before running, replace the two placeholders below. Don't save the real values in
-- this file: the secret lives only in Supabase Vault.
--   <INTERNAL_ROUTE_SECRET>  the same value as INTERNAL_ROUTE_SECRET in Vercel
--   <API_HOST>               the API's Vercel address, such as parking-api-xyz.vercel.app
--
-- Database -> Extensions can also turn on pg_cron and pg_net.

create extension if not exists pg_cron;
create extension if not exists pg_net;

-- The secret, encrypted at rest by Vault. To change it later:
--   select vault.update_secret(
--     (select id from vault.secrets where name = 'internal_route_secret'), '<new value>');
select vault.create_secret('<INTERNAL_ROUTE_SECRET>', 'internal_route_secret');

-- Every 5 minutes. Bookings start and end on 10-minute marks, so this is exact enough.
-- Running it twice never sends twice: every notification has a unique key.
-- Running this file again replaces the job: cron.schedule updates a job with the same name.
select cron.schedule(
  'shchenia-tick',
  '*/5 * * * *',
  $$
  select net.http_post(
    url := 'https://<API_HOST>/api/internal/tick',
    headers := jsonb_build_object(
      'Content-Type', 'application/json',
      'X-Internal-Secret',
      (select decrypted_secret from vault.decrypted_secrets
        where name = 'internal_route_secret')
    ),
    body := '{}'::jsonb,
    -- A cold start of the Python server can take a few seconds.
    timeout_milliseconds := 15000
  );
  -- pg_cron never cleans its own run history: one row per run, about 105,000 a year
  -- (design review DR-14). Keep 7 days. This runs as the job's owner, so it needs no
  -- grant in the cron schema, and it removes about one row per run.
  delete from cron.job_run_details where end_time < now() - interval '7 days';
  $$
);

-- Checks:
--   select jobname, schedule, active from cron.job;
--   select status, return_message, start_time from cron.job_run_details
--     order by start_time desc limit 5;
--   select status_code, content, created from net._http_response
--     order by created desc limit 5;
-- Stop it:
--   select cron.unschedule('shchenia-tick');
