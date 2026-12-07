# Backups

The free Supabase tier has no backups, so `.github/workflows/backup.yml` makes one every week (design 6.2, 6.5 and 10.3):

- Sundays at 01:17 UTC, or by hand from the Actions tab ("Backup", then "Run workflow").
- Two files, each encrypted with GPG to the system admin's public key:
  - `public-<date>.dump.gpg`: the app's tables and the Alembic version.
  - `auth-<date>.dump.gpg`: Supabase Auth's accounts, password hashes and 2FA, so people can still log in after a restore. Sessions are left out.
- They are kept for 8 weeks, as the run's artifact `db-backup-<date>`.
- The plain dump never touches the disk: `pg_dump` streams straight into `gpg`.

What it does not hold:

- **Floor plans.** They live in Supabase Storage. Keep the original images, and upload them again after a restore.
- **The pg_cron job, and the Auth and Storage settings.** Set them up again (below).
- **The keys.** The data inside is still field-encrypted (design 5.4). Reading it needs `FIELD_ENCRYPTION_KEYS` and `EMAIL_HASH_KEYS` from the password manager.

This repo is public, so anyone signed in to GitHub can download the artifacts. Only the GPG encryption protects them, which is why the private key never goes near a cloud service.

## Setup, once

All of this uses `gpg` from Git for Windows, in Git Bash. Nothing needs to be downloaded.

1. Make the key pair. `gpg` asks for a passphrase. Use a long one, and keep it in the password manager.

   ```bash
   gpg --quick-generate-key "valet backup" default default never
   ```

2. Keep the private key offline. Save it to two USB sticks, never to a cloud folder or the password manager (design 6.5). The copy in your laptop's keyring can stay: the passphrase protects it.

   ```bash
   gpg --armor --export-secret-keys "valet backup" > valet-backup-private.asc
   # copy the file to both sticks, then delete it from the laptop
   ```

3. Put the public key in the repo, as a **variable**, not a secret (it is not secret).
   - Go to GitHub → valet-api → Settings → Secrets and variables → Actions → Variables.
   - Make `BACKUP_PUBLIC_KEY`, with the whole output of `gpg --armor --export "valet backup"`.
   - The workflow refuses to run if the variable holds a private key.

4. Put the database address in the repo as a **secret**.
   - Go to Settings → Secrets and variables → Actions → Secrets.
   - Make `BACKUP_DATABASE_URL`, with the production project's **Session pooler** string (port 5432, with `?sslmode=require`). Not the dev one in the local `.env`. GitHub's runners have no IPv6, so the direct connection doesn't work. The Transaction pooler (6543) can't run `pg_dump`.
   - A read-only role can't do this job. Every table has RLS on, and only the tables' owner can dump them.

5. Run the workflow by hand once.
   - Check that it is green, and that the log's "Encrypting to" fingerprint is your key's (`gpg --fingerprint "valet backup"`).
   - Then do the drill below with that backup.

## Every month

- Open the Actions tab → Backup: the last Sunday's run is green and has its artifact.
- Merge Dependabot's pull requests for the actions. They update the pinned commit SHAs.
- GitHub turns off scheduled workflows in a repo with no commits for 60 days, and sends an email first. Turn it back on from the same page.

## Every quarter: the restore drill

This restores the latest backup into a throwaway local database, and proves that the backup opens and that the keys read every value. It takes about 10 minutes.

Before it, update the `postgres:17` image digest in `backup.yml` (`PG_IMAGE`). It is pinned because it runs with the database secret, and Dependabot doesn't update it. Read the current digest in Git Bash. This reads one header and downloads no image:

```bash
t=$(curl -s "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/postgres:pull" | python -c "import sys,json; print(json.load(sys.stdin)['token'])")
curl -sI -H "Authorization: Bearer $t" -H "Accept: application/vnd.oci.image.index.v1+json"   https://registry-1.docker.io/v2/library/postgres/manifests/17 | grep -i docker-content-digest
```

Put it in `PG_IMAGE` (`postgres:17@sha256:...`), commit, and run the workflow by hand. The drill then tests that run's backup.

Run it in Git Bash, from `parking-api`. Your local `.env` gives the other settings.

1. Download the artifact: open the Actions tab → Backup → the latest run → Artifacts. Unzip it next to `parking-api`, outside the repo.

2. Decrypt the backup and restore it.

   ```bash
   gpg --output ../public.dump --decrypt ../public-<date>.dump.gpg
   gpg --output ../auth.dump --decrypt ../auth-<date>.dump.gpg

   uv run python -m devtools.portable_pg start
   B=../.tools/pgsql/bin; URL=postgresql://postgres@127.0.0.1:54329
   "$B/createdb" -h 127.0.0.1 -p 54329 -U postgres restore_drill
   "$B/psql" -d $URL/restore_drill -c "create extension btree_gist"
   # The dump creates the public schema, which already exists: leave that step out.
   "$B/pg_restore" --list ../public.dump | grep -vE " (SCHEMA - public|COMMENT - SCHEMA public) " > ../toc.txt
   "$B/pg_restore" --no-owner --no-privileges --exit-on-error --use-list=../toc.txt \
     --dbname=$URL/restore_drill ../public.dump
   "$B/pg_restore" --list ../auth.dump | grep -c "TABLE DATA"   # 3
   ```

3. Check it with the production keys. Copy each one from the password manager and paste it at the prompt. `read -rs` keeps it off the screen and out of the shell history.

   ```bash
   read -rs FIELD_ENCRYPTION_KEYS; read -rs EMAIL_HASH_KEYS
   export FIELD_ENCRYPTION_KEYS EMAIL_HASH_KEYS DATABASE_URL=$URL/restore_drill
   uv run alembic current                               # the newest migration, "(head)"
   uv run python -m app.cli reencrypt-fields --check    # "every value decrypts"
   uv run python -m app.cli rehash-emails --check       # "N accounts, 0 hashed with an older key"
   ```

4. Clean up.

   ```bash
   unset FIELD_ENCRYPTION_KEYS EMAIL_HASH_KEYS DATABASE_URL
   "$B/dropdb" -h 127.0.0.1 -p 54329 -U postgres restore_drill
   rm ../public.dump ../auth.dump ../toc.txt ../*.dump.gpg
   ```

If a step fails, the backups can't be trusted until it is fixed. That is what the drill is for.

## Restoring production

Everything since the backup is lost: up to a week of bookings and free time. Afterwards, tell the residents through the admin's message to the building.

Restore into a **new** Supabase project. It is safer than cleaning the damaged one.

**Before anything else, save the deletion journal** (design review DR-6). The backup holds the accounts deleted since it was made, and they must be deleted again:

- If the old database still answers, run `uv run python -m app.cli list-deletions > ../deletions.txt` with `DATABASE_URL` set to it.
- In any case, copy the `deleted: <id> <date>` lines from the system admin's Telegram chat since the backup's date, and add them to `../deletions.txt`. They are there for a database that is lost.

**The keys:** if a key was rotated since the backup, the backup needs the old one. Take it from the password manager (retired keys are kept 9 weeks), and put it back in the list alongside the newest until step 8.

Download and decrypt the latest backup as in the drill: step 1, and the two `gpg` commands of step 2. Set `B=../.tools/pgsql/bin`, and set `URL` to the new project's Session pooler string.

1. Set up the new project as the first time (PROGRESS.md, stage 0): region, Auth settings, URL configuration, the Send Email hook and 2FA (TOTP).

2. In its SQL editor, run `create extension if not exists btree_gist with schema extensions;`.

3. Restore the accounts, then the tables.

   ```bash
   "$B/pg_restore" --data-only --no-owner --exit-on-error --dbname="$URL" ../auth.dump
   "$B/pg_restore" --list ../public.dump | grep -vE " (SCHEMA - public|COMMENT - SCHEMA public) " > ../toc.txt
   "$B/pg_restore" --no-owner --no-privileges --exit-on-error --use-list=../toc.txt \
     --dbname="$URL" ../public.dump
   ```

4. Run the drill's step 3 checks against `$URL`.

5. Bring the rest back:
   - Run `ops/tick-schedule.sql` in the SQL editor.
   - Run `uv run python -m app.cli create-storage-bucket`, and upload the floor plans again.

6. In Vercel, point the API's settings at the new project, then redeploy:
   - `DATABASE_URL` (the Transaction pooler string)
   - `SUPABASE_URL` and the Supabase keys

7. Update the `BACKUP_DATABASE_URL` secret.

8. Delete again the accounts deleted since the backup. No one is notified: they were told the first time.

   It deletes in Supabase Auth too, so it needs the new project's keys. Paste the secret key at the prompt, as in the drill:

   ```bash
   read -rs SUPABASE_SECRET_KEY; export SUPABASE_SECRET_KEY SUPABASE_URL=https://<new-project>.supabase.co
   DATABASE_URL="$URL" uv run python -m app.cli reapply-deletions ../deletions.txt
   unset SUPABASE_SECRET_KEY SUPABASE_URL
   ```

   It reads every id in the file, adds the ones in the restored journal, and prints how many were deleted, already gone, skipped or failed. Run it again if any failed. A skipped one is the system admin: revoke the flag first (`revoke-system-admin`), then run it again. Then delete `../deletions.txt`. If an old key was put back for the restore, run `reencrypt-fields` and `rehash-emails`, and take it out again.

Everyone logs in again, because the new project signs new sessions. Passwords and 2FA still work.
