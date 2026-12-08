#!/usr/bin/env python3
"""dreamhost-ddns-api: keep DreamHost DNS A/AAAA records in sync with your public IP.

Uses DreamHost's new ``/v1`` DNS API (``https://api.dreamhost.com/v1``), which replaced the
retired legacy API that older DreamHost DDNS scripts rely on. Standard library only.

Flow per record and address family:
  1. find the public IP (lookup service, then a fallback);
  2. list the zone's A (and AAAA) records once (with zone set), or find the zone by walking
     the parents of a single name;
  3. if one of them already has this IP, change nothing (no writes);
  4. otherwise, if an old record exists, replace it with one PUT, or create it with POST if
     there is none, and wait for DreamHost's task. Missing names are created together in one
     POST; updates are one PUT per name (the PUT endpoint takes a single record).
  5. if the name has more than one A (or AAAA) record, nothing is changed and a warning is
     logged, unless prune_duplicates is enabled; then one record is updated with PUT and the
     extra old records are removed with DELETE.

Exit codes: 0 = ok (updated or already up to date), 1 = configuration error,
2 = every record failed, 3 = some records failed, 4 = skipped (duplicate records, nothing
changed; takes precedence over 0 but not over 2 or 3).
"""

from __future__ import annotations

import argparse
import configparser
import ipaddress
import json
import logging
import os
import random
import re
import stat
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

__version__ = "0.1.1"

DEFAULT_BASE_URL = "https://api.dreamhost.com/v1"
DEFAULT_IPV4_URLS = ("https://api.ipify.org", "https://ipv4.icanhazip.com")
DEFAULT_IPV6_URLS = ("https://api6.ipify.org", "https://ipv6.icanhazip.com")

#: Environment variables that override the config file. (Deliberately prefixed so a generic
#: DREAMHOST_API_KEY in the environment is never picked up by accident.)
ENV_PREFIX = "DREAMHOST_DDNS_"

TASK_SUCCESS = "success"
TASK_FAILED = frozenset({"failure", "died", "killed", "canceled", "cancelled"})
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_409_CODES = frozenset({"operation_in_progress", "idempotency_key_in_progress"})
#: Longest Retry-After we sleep for; a longer one (e.g. an hourly quota) fails fast so the
#: next cron run can try again.
MAX_RETRY_DELAY = 120.0

#: POST /v1/dns/{zone}: 1-38 records per request, "no more than 30 records of the same type".
MAX_SAME_TYPE_PER_POST = 30

_TASK_ID_RE = re.compile(r"^[1-9][0-9]*$")
_NAME_RE = re.compile(r"^[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?$")

log = logging.getLogger("dreamhost_ddns")
USER_AGENT = f"dreamhost-ddns-api/{__version__}"


def log_change(msg: str, *args: Any) -> None:
    """INFO line about a record that was (or, in a dry run, would be) added, updated or removed.

    Shown by default and with --changes; hidden by -q.
    """
    log.info(msg, *args, extra={"change": True})


class _OutputFilter(logging.Filter):
    """For --changes: keep WARNING and above, plus INFO lines marked as changes."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING or getattr(record, "change", False)


class ConfigError(Exception):
    """Bad or missing configuration (exit code 1)."""


class DDNSError(Exception):
    """Something went wrong while updating (lookup or DreamHost API)."""


class DreamHostError(DDNSError):
    def __init__(self, message: str, *, status: Optional[int] = None,
                 code: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class _NoRedirects(HTTPRedirectHandler):
    """Never follow redirects, so the Bearer key can't be sent to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = build_opener(_NoRedirects)


def http_request(method: str, url: str, *, headers: Optional[Dict[str, str]] = None,
                 body: Optional[bytes] = None, timeout: float = 30.0
                 ) -> Tuple[int, Dict[str, str], bytes]:
    """One HTTP request with urllib. Returns (status, headers, body); HTTP errors included."""
    req = Request(url, data=body, method=method, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except HTTPError as exc:
        try:
            data = exc.read()
        finally:
            exc.close()
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, data


# --------------------------------------------------------------------------- config

class Config:
    def __init__(self) -> None:
        self.api_key = ""
        self.records: List[str] = []
        self.zone: Optional[str] = None
        self.ipv6 = False
        self.ip_lookup_url: Optional[str] = None
        self.ipv6_lookup_url: Optional[str] = None
        self.base_url = DEFAULT_BASE_URL
        self.task_timeout = 900.0
        self.prune_duplicates = False

    def __repr__(self) -> str:  # never leak the key
        return f"Config(records={self.records!r}, zone={self.zone!r}, ipv6={self.ipv6!r})"


def _norm_name(name: Optional[str]) -> str:
    return (name or "").strip().rstrip(".").lower()


def _parse_bool(value: str, what: str) -> bool:
    v = value.strip().strip("\"'").lower()
    if v in ("1", "yes", "true", "on"):
        return True
    if v in ("0", "no", "false", "off", ""):
        return False
    raise ConfigError(f"{what} must be yes or no, not {value!r}.")


def _split_list(value: str) -> List[str]:
    return [_norm_name(p) for p in re.split(r"[,\s]+", value) if _norm_name(p)]


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def normalize_base_url(value: Optional[str]) -> str:
    """Validate the API base URL; upgrade the legacy ``https://api.dreamhost.com/`` to ``/v1``."""
    raw = _strip_quotes(value or "")
    if not raw:
        return DEFAULT_BASE_URL
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"base_url {raw!r} is not a valid http(s) URL.")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1"):
        raise ConfigError("base_url must use https (the API key would be sent unencrypted).")
    path = parsed.path.rstrip("/") or "/v1"
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _belongs_to_zone(fqdn: str, zone: str) -> bool:
    return fqdn == zone or fqdn.endswith("." + zone)


def load_config(path: Optional[str], env: Optional[Mapping[str, str]] = None) -> Config:
    """Read the INI file (if given) and apply ``DREAMHOST_DDNS_*`` environment overrides."""
    env = os.environ if env is None else env
    parser = configparser.ConfigParser(interpolation=None)
    if path:
        if not os.path.isfile(path):
            raise ConfigError(f"Config file {path} not found.")
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            if mode & 0o077:
                log.warning("Config file %s is readable by other users (mode %o); "
                            "consider: chmod 600 %s", path, mode, path)
            with open(path, encoding="utf-8") as fh:
                parser.read_file(fh)
        except (OSError, configparser.Error) as exc:
            raise ConfigError(f"Could not read config file {path}: {exc}") from None
    elif not any(k.startswith(ENV_PREFIX) for k in env):
        raise ConfigError("No config file given (use --config PATH) and no "
                          f"{ENV_PREFIX}* environment variables set.")

    values: Dict[str, str] = {}
    if parser.has_section("dreamhost"):
        values.update({k: v for k, v in parser.items("dreamhost")})
    for key in ("api_key", "records", "zone", "ipv6", "ip_lookup_url", "ipv6_lookup_url",
                "base_url", "task_timeout", "prune_duplicates"):
        env_value = env.get(ENV_PREFIX + key.upper())
        if env_value is not None and env_value != "":
            values[key] = env_value

    cfg = Config()
    cfg.api_key = _strip_quotes(values.get("api_key", ""))
    if not cfg.api_key:
        raise ConfigError(f"No API key: set api_key in the config file or {ENV_PREFIX}API_KEY.")
    cfg.records = _split_list(values.get("records", ""))
    if not cfg.records:
        raise ConfigError("No records: set records = home.example.com[, other.example.com].")
    for rec in cfg.records:
        if not _NAME_RE.match(rec) or "." not in rec:
            raise ConfigError(f"{rec!r} is not a valid fully qualified record name.")
    zone = _norm_name(values.get("zone"))
    cfg.zone = zone or None
    if cfg.zone and not _NAME_RE.match(cfg.zone):
        raise ConfigError(f"zone {cfg.zone!r} is not a valid DNS zone name.")
    if cfg.zone:
        outside = [r for r in cfg.records if not _belongs_to_zone(r, cfg.zone)]
        if outside:
            raise ConfigError(f"Record(s) not in zone {cfg.zone}: {', '.join(outside)}.")
    if len(cfg.records) > 1:
        if not cfg.zone:
            raise ConfigError(
                f"{len(cfg.records)} records are configured but no zone is set. With two or "
                "more records, set zone to the DreamHost zone that holds them all (e.g. "
                "zone = example.com), so they can be checked with a single list call.")
    cfg.ipv6 = _parse_bool(values.get("ipv6", "no"), "ipv6")
    cfg.prune_duplicates = _parse_bool(values.get("prune_duplicates", "no"), "prune_duplicates")
    cfg.ip_lookup_url = _strip_quotes(values.get("ip_lookup_url", "")) or None
    cfg.ipv6_lookup_url = _strip_quotes(values.get("ipv6_lookup_url", "")) or None
    for url in (cfg.ip_lookup_url, cfg.ipv6_lookup_url):
        if url and urlparse(url).scheme not in ("http", "https"):
            raise ConfigError(f"IP lookup URL {url!r} must be http(s).")
    cfg.base_url = normalize_base_url(values.get("base_url"))
    if values.get("task_timeout"):
        try:
            cfg.task_timeout = float(_strip_quotes(values["task_timeout"]))
        except ValueError:
            raise ConfigError("task_timeout must be a number of seconds.") from None
        if cfg.task_timeout <= 0:
            raise ConfigError("task_timeout must be positive.")
    return cfg


# ------------------------------------------------------------------- public IP lookup

def get_public_ip(version: int, urls: Iterable[str], *, timeout: float = 15.0,
                  requester: Callable[..., Tuple[int, Dict[str, str], bytes]] = http_request
                  ) -> str:
    """Return the public IPv4 (version=4) or IPv6 (6) address, trying each URL in turn."""
    problems = []
    for url in urls:
        try:
            status, _, data = requester("GET", url, headers={"User-Agent": USER_AGENT,
                                                             "Accept": "text/plain"},
                                        timeout=timeout)
        except (URLError, OSError) as exc:
            problems.append(f"{url}: {type(exc).__name__}")
            continue
        text = data.decode("utf-8", "replace").strip()
        if status != 200:
            problems.append(f"{url}: HTTP {status}")
            continue
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            problems.append(f"{url}: response is not an IP address")
            continue
        if ip.version != version:
            problems.append(f"{url}: returned an IPv{ip.version} address")
            continue
        if not ip.is_global or ip.is_multicast:
            problems.append(f"{url}: returned a non-public address")
            continue
        log.debug("Public IPv%d %s (from %s)", version, ip.compressed, url)
        return ip.compressed
    raise DDNSError(f"Could not determine the public IPv{version} address ("
                    + "; ".join(problems) + ").")


# ------------------------------------------------------------------ DreamHost client

class DreamHostClient:
    """Minimal DreamHost ``/v1`` DNS client (list, add, delete, task polling) on urllib."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, *,
                 timeout: float = 30.0, max_attempts: int = 4, task_timeout: float = 900.0,
                 task_first_poll_delay: float = 30.0, task_poll_interval: float = 60.0,
                 requester: Callable[..., Tuple[int, Dict[str, str], bytes]] = http_request,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.task_timeout = task_timeout
        self.task_first_poll_delay = task_first_poll_delay
        self.task_poll_interval = task_poll_interval
        self._request_fn = requester
        self._sleep = sleep
        self._monotonic = monotonic
        self.calls = {"GET": 0, "POST": 0, "PUT": 0, "DELETE": 0}

    def __repr__(self) -> str:
        return f"DreamHostClient(base_url={self.base_url!r})"

    def _redact(self, text: str) -> str:
        return text.replace(self._api_key, "***") if self._api_key else text

    def request(self, method: str, path: str, *, json_body: Optional[dict] = None,
                params: Optional[dict] = None) -> Dict[str, Any]:
        url = self.base_url + path + ("?" + urlencode(params) if params else "")
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json",
                   "User-Agent": USER_AGENT}
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            # One key per intended operation, reused on retries, so a timed-out write is
            # never executed twice.
            headers["Idempotency-Key"] = str(uuid.uuid4())

        last_error: Optional[DreamHostError] = None
        for attempt in range(1, self.max_attempts + 1):
            self.calls[method] = self.calls.get(method, 0) + 1
            try:
                status, resp_headers, data = self._request_fn(
                    method, url, headers=headers, body=body, timeout=self.timeout)
            except (URLError, OSError) as exc:
                last_error = DreamHostError(
                    f"Could not reach the DreamHost API ({type(exc).__name__}).")
                if attempt < self.max_attempts:
                    self._sleep(self._backoff(attempt))
                    continue
                raise last_error from None

            if 200 <= status < 300:
                return self._parse_json(data, status)

            error = self._parse_error(status, resp_headers, data)
            retryable = status in RETRY_STATUSES or (
                status == 409 and error.code in RETRY_409_CODES)
            if retryable and attempt < self.max_attempts:
                delay = self._retry_delay(resp_headers, attempt)
                if delay > MAX_RETRY_DELAY:
                    raise DreamHostError(
                        f"{error} -- DreamHost asks to wait {delay:.0f}s (longer than this "
                        "script waits); the next run will try again.",
                        status=status, code=error.code)
                log.debug("%s %s -> HTTP %s; retrying in %.1fs", method, path, status, delay)
                self._sleep(delay)
                last_error = error
                continue
            raise error
        raise last_error or DreamHostError("DreamHost API request failed.")  # pragma: no cover

    @staticmethod
    def _backoff(attempt: int) -> float:
        return min(2 ** (attempt - 1), 30) + random.uniform(0, 0.5)

    def _retry_delay(self, headers: Mapping[str, str], attempt: int) -> float:
        retry_after = headers.get("retry-after")
        if retry_after:
            try:
                return max(float(retry_after), 0.0)
            except ValueError:
                pass
        return self._backoff(attempt)

    @staticmethod
    def _parse_json(data: bytes, status: int) -> Dict[str, Any]:
        if not data:
            return {}
        try:
            body = json.loads(data)
        except ValueError:
            raise DreamHostError("DreamHost API returned a non-JSON response.",
                                 status=status) from None
        if not isinstance(body, dict):
            raise DreamHostError("DreamHost API returned an unexpected JSON document.",
                                 status=status)
        return body

    def _parse_error(self, status: int, headers: Mapping[str, str], data: bytes) -> DreamHostError:
        try:
            body = json.loads(data) if data else None
        except ValueError:
            body = None
        correlation = headers.get("correlation-id")
        if not isinstance(body, dict) or "code" not in body:
            snippet = data.decode("utf-8", "replace").strip().replace("\n", " ")[:200]
            msg = f"DreamHost API error (HTTP {status})" + (f": {snippet}" if snippet else "")
            return DreamHostError(self._redact(msg), status=status)
        code = str(body.get("code"))
        parts = [f"DreamHost API error (HTTP {status} {code}): {body.get('message', '')}".rstrip(": ")]
        required = [str(p) for p in (body.get("requiredPermissions") or [])]
        if required:
            parts.append("required permissions: " + ", ".join(required))
        correlation = body.get("correlationId") or correlation
        if correlation:
            parts.append(f"correlationId: {correlation}")
        return DreamHostError(self._redact("; ".join(parts)), status=status, code=code)

    # -- DNS

    @staticmethod
    def zone_path(zone: str) -> str:
        zone = _norm_name(zone)
        if not _NAME_RE.match(zone):
            raise ConfigError(f"{zone!r} is not a valid DNS zone name.")
        return "/dns/" + quote(zone, safe="")

    def list_records(self, zone: str, *, name: Optional[str] = None,
                     rtype: Optional[str] = None) -> List[Dict[str, Any]]:
        params = {}
        if name is not None:
            params["name"] = name
        if rtype is not None:
            params["type"] = rtype
        body = self.request("GET", self.zone_path(zone), params=params or None)
        return [r for r in (body.get("data") or []) if isinstance(r, dict)]

    def add_record(self, zone: str, name: str, rtype: str, ip: str) -> None:
        body = {"records": [{"name": name, "type": rtype, "fields": {"ip": ip}}]}
        try:
            result = self.request("POST", self.zone_path(zone), json_body=body)
        except DreamHostError as exc:
            if exc.code == "dns_record_already_exists":
                log.info("%s %s %s already exists.", name, rtype, ip)
                return
            raise
        self.wait_for_task(result, f"adding {rtype} {ip} for {name} in {zone}")

    def add_records(self, zone: str, items: List[Tuple[str, str, str]]) -> None:
        """Create several records with one POST (the API allows 1-38 per request, at most 30
        of the same type) and wait for the single task."""
        for start in range(0, len(items), MAX_SAME_TYPE_PER_POST):
            chunk = items[start:start + MAX_SAME_TYPE_PER_POST]
            body = {"records": [{"name": n, "type": t, "fields": {"ip": ip}}
                                for n, t, ip in chunk]}
            try:
                result = self.request("POST", self.zone_path(zone), json_body=body)
            except DreamHostError as exc:
                if exc.code == "dns_record_already_exists" and len(chunk) == 1:
                    log.info("%s %s %s already exists.", *chunk[0])
                    return
                raise
            self.wait_for_task(result, f"adding {len(chunk)} record(s) in {zone}")

    def update_record(self, zone: str, record: Dict[str, Any], new_ip: str) -> None:
        """Replace an existing A/AAAA record's IP in one PUT.

        ``currentRecord`` identifies the old record with name/type/value exactly as the list
        returned them; ``newRecord`` keeps the same name and type with ``fields.ip`` = new IP.
        """
        body = {
            "currentRecord": {"name": record.get("name"), "type": record.get("type"),
                              "value": record.get("value")},
            "newRecord": {"name": record.get("name"), "type": record.get("type"),
                          "fields": {"ip": new_ip}},
        }
        result = self.request("PUT", self.zone_path(zone), json_body=body)
        self.wait_for_task(result, f"updating {record.get('type')} {record.get('value')} "
                                  f"to {new_ip}")

    def delete_record(self, zone: str, record: Dict[str, Any]) -> None:
        # Send name/type/value exactly as the list returned them (DreamHost: don't reconstruct).
        body = {"record": {"name": record.get("name"), "type": record.get("type"),
                           "value": record.get("value")}}
        try:
            result = self.request("DELETE", self.zone_path(zone), json_body=body)
        except DreamHostError as exc:
            if exc.status == 404:
                return  # already gone
            raise
        self.wait_for_task(result, f"removing old {record.get('type')} {record.get('value')}")

    def wait_for_task(self, result: Dict[str, Any], what: str) -> None:
        status = str(result.get("status") or "").lower()
        raw_id = result.get("taskId")
        task_id = str(raw_id) if raw_id is not None else ""
        if status == TASK_SUCCESS or (not task_id and status not in TASK_FAILED):
            return
        if status in TASK_FAILED:
            raise DreamHostError(f"DreamHost task failed while {what} (status: {status}).")
        if not _TASK_ID_RE.match(task_id):
            raise DreamHostError(f"DreamHost returned an invalid task id while {what}.")
        deadline = self._monotonic() + self.task_timeout
        interval = self.task_first_poll_delay  # wait 30 s, then check every 60 s
        while True:
            self._sleep(interval)
            task = self.request("GET", "/tasks/" + task_id)
            status = str(task.get("status") or "").lower()
            if status == TASK_SUCCESS:
                return
            if status in TASK_FAILED:
                raise DreamHostError(
                    f"DreamHost task {task_id} failed while {what} (status: {status}).")
            if self._monotonic() >= deadline:
                raise DreamHostError(
                    f"Timed out after {self.task_timeout:.0f}s waiting for DreamHost task "
                    f"{task_id} ({what}); last status: {status or 'unknown'}.")
            interval = self.task_poll_interval


# ------------------------------------------------------------------------- updating

def _record_ip(record: Mapping[str, Any]) -> Optional[str]:
    value = record.get("value")
    if not isinstance(value, str) or not value.strip():
        fields = record.get("fields")
        value = fields.get("ip") if isinstance(fields, dict) else None
    try:
        return ipaddress.ip_address(_strip_quotes(value or "")).compressed
    except ValueError:
        return None


def _same_name(record: Mapping[str, Any], rel: str, fqdn: str) -> bool:
    return (_norm_name(record.get("name")) == rel
            or _norm_name(record.get("domain")) == fqdn
            or (rel == "@" and _norm_name(record.get("name")) == fqdn))


def split_zone(fqdn: str, zone: Optional[str]) -> Tuple[str, str]:
    """Return (zone, relative name) when the zone is known."""
    if fqdn == zone:
        return zone, "@"
    return zone, fqdn[: -(len(zone) + 1)]  # type: ignore[arg-type]


@dataclass
class NamePlan:
    """What to do for one record name and address family, decided from the listing."""

    fqdn: str
    rel: str
    rtype: str
    new_ip: str
    action: str  # "unchanged" | "skipped" | "update" | "create"
    target: Optional[Dict[str, Any]] = None  # existing record to PUT
    extras: List[Dict[str, Any]] = field(default_factory=list)  # old records to DELETE (prune)

    @property
    def label(self) -> str:
        return f"{self.fqdn} {self.rtype}"


def plan_name(fqdn: str, zone: str, rtype: str, new_ip: str, zone_records: List[Dict[str, Any]],
              *, prune_duplicates: bool) -> NamePlan:
    """Decide the action for one name from the zone listing (no API calls)."""
    rel = split_zone(fqdn, zone)[1]
    records = [r for r in zone_records if _same_name(r, rel, fqdn)
               and str(r.get("type", "")).upper() == rtype]
    current = [(r, _record_ip(r)) for r in records]
    have_new = [r for r, ip in current if ip == new_ip]
    stale = [r for r, ip in current if ip != new_ip]
    plan = NamePlan(fqdn, rel, rtype, new_ip, "unchanged")

    if len(records) > 1 and not prune_duplicates:
        ips = ", ".join(ip or str(r.get("value")) for r, ip in current)
        log.warning("%s: found %d %s records (%s); skipping and changing nothing. "
                    "Remove the extras yourself, or set prune_duplicates = true to let this "
                    "script update one and delete the rest.", plan.label, len(records), rtype,
                    ips)
        plan.action = "skipped"
        return plan

    if have_new and not stale:
        log.info("%s: up to date (%s)", plan.label, new_ip)
        return plan

    if not have_new:
        target = next((r for r in stale if not r.get("isProtected")), None)
        if target is not None:
            plan.action = "update"
            plan.target = target
            stale = [r for r in stale if r is not target]
        elif not stale:
            plan.action = "create"
    # have_new and stale (only reachable with prune_duplicates): just remove the extras.
    plan.extras = stale
    return plan


def _ip_text(record: Mapping[str, Any]) -> str:
    return _record_ip(record) or str(record.get("value"))


def execute_plans(client: DreamHostClient, zone: str, plans: List[NamePlan], *,
                  dry_run: bool) -> Dict[int, str]:
    """Carry out the planned writes. Returns {plan index: "changed" | "failed"}.

    Creates are batched into one POST; updates (PUT) and deletes are one request per record,
    because the API's PUT and DELETE take a single record each.
    """
    results: Dict[int, str] = {}

    def mark(i: int, status: str) -> None:
        if results.get(i) != "failed":
            results[i] = status

    # 1. Creates: one POST for all missing names.
    creates = [(i, p) for i, p in enumerate(plans) if p.action == "create"]
    if creates:
        names = ", ".join(p.label for _, p in creates)
        if dry_run:
            for _, p in creates:
                log_change("%s: [dry-run] would add %s", p.label, p.new_ip)
        else:
            try:
                client.add_records(zone, [(p.rel, p.rtype, p.new_ip) for _, p in creates])
                for _, p in creates:
                    log_change("%s: added %s", p.label, p.new_ip)
            except DDNSError as exc:
                log.error("Creating %d record(s) failed (%s): %s", len(creates), names, exc)
                for i, _ in creates:
                    mark(i, "failed")

    # 2. Updates: one PUT per name.
    for i, p in enumerate(plans):
        if p.action != "update" or p.target is None:
            continue
        old_ip = _ip_text(p.target)
        if dry_run:
            log_change("%s: [dry-run] would update %s -> %s", p.label, old_ip, p.new_ip)
            continue
        try:
            client.update_record(zone, p.target, p.new_ip)
            log_change("%s: updated %s -> %s", p.label, old_ip, p.new_ip)
        except DDNSError as exc:
            log.error("%s: update %s -> %s failed: %s", p.label, old_ip, p.new_ip, exc)
            mark(i, "failed")

    # 3. Extra duplicates (prune_duplicates only): one DELETE per record.
    for i, p in enumerate(plans):
        for old in p.extras:
            old_ip = _ip_text(old)
            if old.get("isProtected"):
                log.warning("%s: old record %s is protected by DreamHost; not removing it",
                            p.label, old_ip)
                continue
            if dry_run:
                log_change("%s: [dry-run] would remove old %s", p.label, old_ip)
                continue
            try:
                client.delete_record(zone, old)
                log_change("%s: removed old %s", p.label, old_ip)
            except DDNSError as exc:
                log.error("%s: removing old %s failed: %s", p.label, old_ip, exc)
                mark(i, "failed")

    for i, p in enumerate(plans):
        if p.action in ("create", "update") or p.extras:
            results.setdefault(i, "changed")
    return results


def run(cfg: Config, *, dry_run: bool = False,
        client: Optional[DreamHostClient] = None,
        ip_lookup: Callable[[int, Iterable[str]], str] = get_public_ip) -> int:
    client = client or DreamHostClient(cfg.api_key, cfg.base_url, task_timeout=cfg.task_timeout)
    families = [("A", 4, ([cfg.ip_lookup_url] if cfg.ip_lookup_url else []) + list(DEFAULT_IPV4_URLS))]
    if cfg.ipv6:
        families.append(("AAAA", 6, ([cfg.ipv6_lookup_url] if cfg.ipv6_lookup_url else [])
                         + list(DEFAULT_IPV6_URLS)))

    ok = failed = skipped = 0

    # Public IPs first (no DreamHost calls).
    ips: Dict[str, str] = {}
    for rtype, version, urls in families:
        try:
            ips[rtype] = ip_lookup(version, urls)
        except DDNSError as exc:
            log.error("%s", exc)
            failed += len(cfg.records)

    # Zone + one listing per zone (all needed types in a single GET).
    zone = cfg.zone
    zone_records: Optional[List[Dict[str, Any]]] = None
    if ips and zone is None:
        if len(cfg.records) > 1:
            raise ConfigError("zone is required when two or more records are configured.")
        fqdn = cfg.records[0]
        labels = fqdn.split(".")
        probes = 0
        for candidate in [".".join(labels[i:]) for i in range(0, len(labels) - 1)]:
            try:
                # Filtered by the name, as before, so the answer stays small.
                zone_records = client.list_records(candidate, name=split_zone(fqdn, candidate)[1])
            except DreamHostError as exc:
                if exc.status in (400, 404):
                    log.debug("%s is not a DreamHost DNS zone (HTTP %s)", candidate, exc.status)
                    probes += 1
                    continue
                log.error("%s", exc)
                failed += len(ips) * len(cfg.records)
                zone_records = None
                break
            zone = candidate
            if probes:
                log.info("Tip: set zone = %s in the config to skip zone lookup and save API "
                         "calls", zone)
            break
        else:
            log.error("No DreamHost DNS zone found for %s. Set zone in the config if the zone "
                      "has a different name.", fqdn)
            failed += len(ips) * len(cfg.records)
    elif ips:
        outside = [r for r in cfg.records if not _belongs_to_zone(r, zone)]
        if outside:
            raise ConfigError(f"Record(s) not in zone {zone}: {', '.join(outside)}.")
        try:
            types = ",".join(rtype for rtype, _, _ in families if rtype in ips)
            zone_records = client.list_records(zone, rtype=types or None)
        except DDNSError as exc:
            log.error("%s", exc)
            failed += len(ips) * len(cfg.records)

    if zone is not None and zone_records is not None:
        plans: List[NamePlan] = []
        for rtype, _, _ in families:
            if rtype not in ips:
                continue
            for fqdn in cfg.records:
                plans.append(plan_name(fqdn, zone, rtype, ips[rtype], zone_records,
                                       prune_duplicates=cfg.prune_duplicates))
        results = execute_plans(client, zone, plans, dry_run=dry_run)
        for i, p in enumerate(plans):
            if p.action == "skipped":
                skipped += 1
            elif results.get(i) == "failed":
                failed += 1
            else:
                ok += 1

    log.debug("DreamHost API calls this run: %s", client.calls)
    if failed and ok:
        return 3
    if failed:
        return 2
    if skipped:
        return 4
    return 0


# ------------------------------------------------------------------------------ CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dreamhost-ddns",
        description="Update DreamHost DNS A/AAAA records to your public IP using the new "
                    "DreamHost /v1 API.")
    parser.add_argument("-c", "--config", help="INI config file (mode 600 recommended)")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="show what would change without writing to DreamHost")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    output.add_argument("-q", "--quiet", action="store_true",
                        help="only warnings and errors (silent on success, recommended for cron)")
    output.add_argument("--changes", action="store_true",
                        help="only warnings, errors, and a line for each record that was "
                             "added, updated or removed (including dry-run)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.verbose:
        level = logging.DEBUG
    elif args.quiet:
        level = logging.WARNING
    else:
        level = logging.INFO  # --changes starts here and filters out plain INFO lines
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                           datefmt="%Y-%m-%d %H:%M:%S"))
    if args.changes:
        handler.addFilter(_OutputFilter())
    # Configure this module's logger directly (not the root logger), so repeated calls in one
    # process replace the handler instead of stacking them.
    for old in list(log.handlers):
        log.removeHandler(old)
        old.close()
    log.addHandler(handler)
    log.setLevel(level)
    try:
        cfg = load_config(args.config)
        return run(cfg, dry_run=args.dry_run)
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 1
    except KeyboardInterrupt:
        log.error("Interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
