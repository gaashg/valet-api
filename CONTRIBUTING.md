# Contributing

Thank you for helping. A few things to know before you open a pull request.

## The CLA

Before your first pull request can be merged, sign the [Contributor License Agreement](CLA.md). The cla-assistant check on the pull request asks you to; it takes one click with your GitHub account.

You keep the copyright in your work. The agreement lets the maintainer change the project's license later, including offering a commercial license, without asking every contributor again. The versions already published with your work stay under their license.

## License

The project is under the GNU Affero General Public License, version 3 or later, with the attribution terms in [NOTICE](NOTICE). Every source file starts with the license header. Add it where it is missing with `uv run python -m devtools.license_headers`. A new dependency needs a license that is compatible with the AGPL.

## Before you open a pull request

- `uv run ruff check .` and `uv run ruff format --check .` pass.
- `uv run pytest` passes. The database tests need PostgreSQL 17; see "Database for tests" in `CLAUDE.md`.
- Code, comments and commit messages are in English. Text that people see is in Hebrew, in `app/strings.py`.
- No personal details anywhere: not in code, tests, issues or logs. Use made-up names, emails and phone numbers.
- `CLAUDE.md` has the commands and the conventions.

## Security issues

Please don't open a public issue. Use "Report a vulnerability" in the repo's Security tab, which reaches the maintainer privately.
