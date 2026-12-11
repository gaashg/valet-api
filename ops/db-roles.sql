-- valet — Copyright (C) 2026 Gaash
--
-- This program is free software: you can redistribute it and/or modify
-- it under the terms of the GNU Affero General Public License as published
-- by the Free Software Foundation, either version 3 of the License, or
-- (at your option) any later version. See <https://www.gnu.org/licenses/>.
--
-- Additional terms under Section 7(b): see the NOTICE file.

-- The database roles (design review DR-5): app_rw for the API, app_retention for the
-- audit-log purge, app_backup for the weekly backup.
--
-- Run it in the SQL editor of each Supabase project, as postgres:
--   - once, after `alembic upgrade head` (migration 0018);
--   - again after a restore: the backup brings the tables back without their grants.
-- Running it again changes nothing.
--
-- Part 1 is migration 0018: the roles, and their grants on the app's tables. Part 2 is
-- Supabase's own schemas, which a plain PostgreSQL (the tests, CI) doesn't have. Part 3
-- shows what each role may do: every row should say true. A grant can fail with only a
-- warning, so part 3 checks the schemas too.
--
-- No passwords here. Give each role its password and LOGIN with psql's \password, which
-- sends only a hash (../docs/setup-guide.md, step 6).

-- 1. The roles, and the app's tables. The same as migrations/versions/0018_database_roles.py.

do $$
begin
  if not exists (select from pg_roles where rolname = 'app_rw') then
    create role app_rw nologin bypassrls;
  end if;
  if not exists (select from pg_roles where rolname = 'app_retention') then
    create role app_retention nologin bypassrls;
  end if;
  if not exists (select from pg_roles where rolname = 'app_backup') then
    create role app_backup nologin bypassrls;
  end if;
end
$$;

grant usage on schema public to app_rw, app_retention, app_backup;

grant select, insert, update, delete on all tables in schema public to app_rw;
revoke update, delete on audit_log from app_rw;
revoke insert, update, delete on alembic_version from app_rw;
alter default privileges in schema public grant select, insert, update, delete on tables to app_rw;

grant select, delete on audit_log to app_retention;

grant select on all tables in schema public to app_backup;
grant select on all sequences in schema public to app_backup;
alter default privileges in schema public grant select on tables to app_backup;
alter default privileges in schema public grant select on sequences to app_backup;

-- 2. Supabase's schemas. postgres may use the auth schema but not grant it (checked on
-- dev, 2026-12-11), so a grant there would do nothing.
--   - The backup reads the auth tables through pg_read_all_data, which postgres may grant:
--     SELECT on every table and USAGE on every schema, and no right to write. It's less
--     than the owner's string the backup used before.
--   - The server doesn't read auth.users. The usage screen then counts every account as
--     active, far under Supabase's 50,000 a month.

do $$
begin
  if to_regclass('auth.users') is not null then
    begin
      grant pg_read_all_data to app_backup;
    exception when insufficient_privilege then
      raise warning 'backup, accounts: %', sqlerrm;
    end;
  end if;
  if to_regclass('storage.objects') is not null then
    -- The usage screen adds up the floor plans' sizes.
    begin
      grant usage on schema storage to app_rw;
      grant select (bucket_id, metadata) on storage.objects to app_rw;
    exception when insufficient_privilege then
      raise warning 'usage screen, storage: %', sqlerrm;
    end;
  end if;
end
$$;

-- 3. What each role may do. Every row should say true; null means "not on Supabase".

select what, ok from (values
  ('the three roles exist and skip RLS (no policies, design 2.1)',
    (select count(*) = 3 from pg_roles
      where rolname in ('app_rw', 'app_retention', 'app_backup')
        and rolbypassrls and not rolsuper and not rolcreaterole and not rolcreatedb)),
  ('app_rw reads and writes every table but two',
    (select bool_and(has_table_privilege('app_rw', c.oid, 'select')
                 and has_table_privilege('app_rw', c.oid, 'insert')
                 and has_table_privilege('app_rw', c.oid, 'update')
                 and has_table_privilege('app_rw', c.oid, 'delete'))
      from pg_class c
      where c.relnamespace = 'public'::regnamespace and c.relkind = 'r'
        and c.relname not in ('audit_log', 'alembic_version'))),
  ('app_rw adds to the audit log and reads it, and nothing more',
    has_table_privilege('app_rw', 'public.audit_log', 'select')
      and has_table_privilege('app_rw', 'public.audit_log', 'insert')
      and not has_table_privilege('app_rw', 'public.audit_log', 'update')
      and not has_table_privilege('app_rw', 'public.audit_log', 'delete')
      and not has_table_privilege('app_rw', 'public.audit_log', 'truncate')),
  ('app_rw only reads the migration version',
    has_table_privilege('app_rw', 'public.alembic_version', 'select')
      and not has_table_privilege('app_rw', 'public.alembic_version', 'update')),
  ('app_rw can''t change the schema, or read Supabase''s accounts',
    not has_schema_privilege('app_rw', 'public', 'create')
      and (to_regnamespace('auth') is null
        or not has_schema_privilege('app_rw', 'auth', 'usage'))),
  ('app_retention reads and deletes the audit log, and nothing more',
    has_table_privilege('app_retention', 'public.audit_log', 'select')
      and has_table_privilege('app_retention', 'public.audit_log', 'delete')
      and not has_table_privilege('app_retention', 'public.audit_log', 'update')
      and not has_table_privilege('app_retention', 'public.bookings', 'select')),
  ('app_backup reads every table, and writes none',
    (select bool_and(has_table_privilege('app_backup', c.oid, 'select')
                 and not has_table_privilege('app_backup', c.oid, 'insert')
                 and not has_table_privilege('app_backup', c.oid, 'update')
                 and not has_table_privilege('app_backup', c.oid, 'delete'))
      from pg_class c
      where c.relnamespace = 'public'::regnamespace and c.relkind = 'r')),
  ('usage screen: app_rw adds up the floor plans',
    case when to_regclass('storage.objects') is null then null
      else has_schema_privilege('app_rw', 'storage', 'usage')
        and has_column_privilege('app_rw', 'storage.objects', 'bucket_id', 'select')
        and has_column_privilege('app_rw', 'storage.objects', 'metadata', 'select') end),
  ('backup: app_backup reads the accounts and their 2FA, and writes none',
    case when to_regclass('auth.users') is null then null
      else has_schema_privilege('app_backup', 'auth', 'usage')
        and has_table_privilege('app_backup', 'auth.users', 'select')
        and has_table_privilege('app_backup', 'auth.identities', 'select')
        and has_table_privilege('app_backup', 'auth.mfa_factors', 'select')
        and not has_table_privilege('app_backup', 'auth.users', 'update') end)
) as checks(what, ok);
