# dreamhost-ddns-api

A small dynamic DNS (DDNS) updater for **DreamHost's new DNS API**: `https://api.dreamhost.com/v1`, which replaced
DreamHost's retired legacy API.

DreamHost retired its legacy API (the `https://api.dreamhost.com/?cmd=dns-...` style, with the key in the query string)
in late November 2026, and legacy API keys stopped working. Older DreamHost DDNS scripts and cron jobs that use the
legacy `dns-add_record` / `dns-remove_record` commands no longer work. This script does the same job against the new
`/v1` API.

It is **one Python file that uses only the standard library** (Python 3.10+), so you can drop `dreamhost_ddns.py` on a
machine and run it from cron. It can also be installed with `pip`, which adds a `dreamhost-ddns` command.

> Unofficial. Not affiliated with or endorsed by DreamHost.

## What you need

A **new** DreamHost API key (legacy keys don't work). In the DreamHost panel go to *API Keys*, create a key and give the
**DNS** scope **Full Access**. That grants `dns:read` (list records) and `dns:write` (add, update and remove records).

## Install

Just the script:

```bash
curl -LO https://raw.githubusercontent.com/citation6812/dreamhost-ddns-api/main/dreamhost_ddns.py
```

Or with pip (once published on PyPI):

```bash
pip install dreamhost-ddns-api
```

## Configuration

Copy [`examples/dreamhost-ddns.ini`](examples/dreamhost-ddns.ini), e.g. to `~/.config/dreamhost-ddns.ini`:

```ini
[dreamhost]
api_key = "<your new DreamHost API key>"
records = home.example.com
```

and lock it down, because anyone with this key can edit your DNS:

```bash
chmod 600 ~/.config/dreamhost-ddns.ini
```

| Key | Required | Meaning |
| --- | --- | --- |
| `api_key` | yes | New-style DreamHost API key (sent as `Authorization: Bearer ...`). |
| `records` | yes | Full record name(s) to keep updated, comma-separated, e.g. `home.example.com, vpn.example.com`. |
| `zone` | no | The DreamHost zone holding the record(s). If omitted, it is found automatically. |
| `ipv6` | no | `yes` to also keep an AAAA record updated with your public IPv6 address (default `no`). |
| `ip_lookup_url` | no | Your own IPv4 lookup service (plain-text IP). Defaults: `https://api.ipify.org`, then `https://ipv4.icanhazip.com`. |
| `ipv6_lookup_url` | no | Same for IPv6. Defaults: `https://api6.ipify.org`, then `https://ipv6.icanhazip.com`. |
| `task_timeout` | no | Seconds to wait for DreamHost to finish a change (default 900). |
| `base_url` | no | API base URL (default `https://api.dreamhost.com/v1`). |
| `prune_duplicates` | no | What to do when a name has **more than one** A (or AAAA) record. Default `no`: warn, change nothing, exit 4. `yes`: update one record and delete the extra old ones (never protected ones). Env: `DREAMHOST_DDNS_PRUNE_DUPLICATES`. |

Every key can be overridden by an environment variable named `DREAMHOST_DDNS_` + the key in capitals, e.g.
`DREAMHOST_DDNS_API_KEY`, `DREAMHOST_DDNS_RECORDS`. A plain `DREAMHOST_API_KEY` in the environment is ignored.

## Run

```bash
python3 dreamhost_ddns.py --config ~/.config/dreamhost-ddns.ini --dry-run   # show what would change
python3 dreamhost_ddns.py --config ~/.config/dreamhost-ddns.ini
```

(Or `dreamhost-ddns --config ...` if installed with pip.) `-v` / `--verbose` adds debug logging, including the number of
DreamHost API calls made.

### Cron

Every 5 minutes, appending to a log:

```cron
*/5 * * * * python3 /home/user/dreamhost_ddns.py --config /home/user/.config/dreamhost-ddns.ini >> /home/user/dreamhost-ddns.log 2>&1
```

When nothing changed, a run makes one IP lookup and one DreamHost list call (a GET) per record, and no writes. DreamHost
limits writes per account to 300 POST/hour and 100 DELETE/hour; writes only happen when your IP changes.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | OK: records updated, or already up to date. |
| 1 | Configuration error. |
| 2 | Every record failed (IP lookup or DreamHost API error). |
| 3 | Some records failed (e.g. IPv4 updated but the IPv6 lookup failed). |
| 4 | Skipped: a name has more than one A/AAAA record and `prune_duplicates` is off, so nothing was changed for it. Reported when no record failed; 2 or 3 take precedence if something failed. |

Log lines look like:

```text
2026-12-08 00:25:01 INFO home.example.com A: up to date (8.8.4.4)
2026-12-08 00:30:02 INFO home.example.com A: updated 1.1.1.1 -> 8.8.4.4
```

The API key is never logged.

## How it works

For each record (and for AAAA too if `ipv6 = yes`):

1. **Public IP.** The lookup URL (or the defaults) is tried in order; the answer must be a public address of the right
   family.
2. **List.** `GET /v1/dns/{zone}?name=<relative name>&type=A`. Without `zone`, each parent of the name is tried, most
   specific first, until DreamHost answers 200 instead of 404 "domain not found".
3. **Compare.** If the current IP is already in the record and there are no other A records at that name, nothing is
   written.
4. **Update.** Otherwise, if an old A/AAAA record exists at that name, it is replaced in place with one
   `PUT /v1/dns/{zone}`:

   ```json
   {"currentRecord": {"name": "home", "type": "A", "value": "<old ip, exactly as listed>"},
    "newRecord":     {"name": "home", "type": "A", "fields": {"ip": "<new ip>"}}}
   ```

   If there is no record of that type yet, it is created with `POST /v1/dns/{zone}` and
   `{"records":[{"name":"home","type":"A","fields":{"ip":"<new ip>"}}]}`. Either way the script waits for DreamHost's
   task (`GET /v1/tasks/{taskId}`: first check after 30 s, then every 60 s).

5. **Several records at one name.** If the name has more than one A (or AAAA) record, the default is to leave them all
   alone: the script logs a warning with the count and the IPs, changes nothing, and exits with 4. Only with
   `prune_duplicates = yes` does it update one record (PUT) and remove the extra old ones with `DELETE /v1/dns/{zone}`,
   sending `name`, `type` and `value` exactly as the list returned them. Records DreamHost marks as protected are never
   removed either way.

Writes carry an `Idempotency-Key` header (reused on retries). 429/500/502/503/504 are retried with backoff, honouring
`Retry-After` up to 120 s. Records DreamHost marks as protected are never removed.

## Development

Written with AI assistance (Grok Bot); reviewed, tested against the live DreamHost API, and maintained by Christopher Ryman.

```bash
git clone https://github.com/citation6812/dreamhost-ddns-api && cd dreamhost-ddns-api
python -m venv .venv && . .venv/bin/activate
pip install -e ".[test]"
python -m pytest
```

The tests never touch the network: they run against a small fake of the DreamHost API on a local port
(`tests/conftest.py`), and the IP lookups are mocked.

## Disclaimer

This is an independent project. It is not affiliated with, endorsed by, or supported by DreamHost. Use it at your own risk. It changes live DNS records, and a mistake or an API change on DreamHost's side could break your DNS. Test with a throwaway record first and keep a copy of your DNS settings. The software is provided "as is", without warranty of any kind, and the authors are not liable for any damage, downtime, or loss arising from its use. See [LICENSE](LICENSE) for the full terms.

## License

MIT, see [LICENSE](LICENSE).
