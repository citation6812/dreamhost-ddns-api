# Changelog

## 0.1.1 - 2026-12-08

- New `-q` / `--quiet`: print only warnings and errors, so cron or OMV output email stays silent on successful runs.
- New `--changes`: like quiet, but also prints an INFO line when a record is added, updated or removed (including the
  "would ..." lines in a dry run). No "up to date" lines.
- `-v`, `-q` and `--changes` are mutually exclusive. Default output and exit codes are unchanged.
- Without `zone`, if finding the zone took more than one try, an INFO tip suggests setting `zone = <found zone>` to save
  API calls. It is hidden by `-q` and `--changes`.

## 0.1.0 - 2026-12-08

- First release. Dynamic DNS updater for DreamHost's new `/v1` DNS API (replaces scripts built on the retired legacy
  API). One Python file, standard library only, Python 3.10+.
- INI config (API key, record names, optional zone, IPv6/AAAA, IP lookup URLs) with `DREAMHOST_DDNS_*` environment
  overrides.
- Updates an existing A/AAAA record with one PUT; creates a missing one with POST. Multiple names (zone required for two
  or more) share one zone listing, and missing names are created together in one batched POST.
- Names with more than one A/AAAA record are skipped by default (exit code 4); opt in with `prune_duplicates`.
  Protected records are never deleted.
- Task polling: first check 30 s after a write, then every 60 s.
- Live-tested against the DreamHost API, including batched creates.
