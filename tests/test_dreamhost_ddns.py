import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dreamhost_ddns as dd  # noqa: E402
from conftest import API_KEY  # noqa: E402

V4 = "8.8.4.4"
OLD_V4 = "1.1.1.1"
V6 = "2606:4700:4700::1111"


def make_cfg(fake, records="home.example.com", **kw):
    cfg = dd.Config()
    cfg.api_key = API_KEY
    cfg.records = dd._split_list(records)
    cfg.base_url = fake.url
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def fake_lookup(mapping):
    def lookup(version, urls):
        value = mapping.get(version)
        if isinstance(value, Exception):
            raise value
        return value
    return lookup


def client_for(fake, sleeps):
    return dd.DreamHostClient(API_KEY, fake.url, sleep=sleeps.append)


def test_no_change_makes_no_writes(fake):
    fake.add("example.com", "home", "A", V4)
    sleeps = []
    rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, sleeps),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == []
    assert [m for m, _ in fake.requests] == ["GET"]


def test_changed_ip_uses_single_put_like_reference_script(fake):
    fake.add("example.com", "home", "A", OLD_V4)
    rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == ["PUT"]
    put_body = [b for m, b in fake.bodies if m == "PUT"][0]
    assert put_body == {
        "currentRecord": {"name": "home", "type": "A", "value": OLD_V4},
        "newRecord": {"name": "home", "type": "A", "fields": {"ip": V4}},
    }
    assert fake.values("example.com", "home", "A") == [V4]


def test_list_is_filtered_by_name_and_type(fake):
    fake.add("example.com", "home", "A", V4)
    dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, []),
           ip_lookup=fake_lookup({4: V4}))
    gets = [p for m, p in fake.requests if m == "GET" and "/dns/" in p]
    assert gets == ["/v1/dns/example.com?type=A"]  


def test_duplicate_records_skipped_by_default(fake, caplog):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "home", "A", "9.9.9.9")
    with caplog.at_level(logging.WARNING):
        rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, []),
                    ip_lookup=fake_lookup({4: V4}))
    assert rc == 4
    assert fake.writes() == []
    assert fake.values("example.com", "home", "A") == sorted([OLD_V4, "9.9.9.9"])
    assert "found 2 A records" in caplog.text
    assert OLD_V4 in caplog.text and "9.9.9.9" in caplog.text


def test_duplicate_records_including_current_ip_skipped_by_default(fake):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "home", "A", V4)
    rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 4
    assert fake.writes() == []


def test_duplicate_skip_dry_run_also_skips(fake):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "home", "A", "9.9.9.9")
    rc = dd.run(make_cfg(fake, zone="example.com"), dry_run=True, client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 4
    assert fake.writes() == []


def test_opt_in_prune_put_one_delete_rest(fake):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "home", "A", "9.9.9.9")
    rc = dd.run(make_cfg(fake, zone="example.com", prune_duplicates=True),
                client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == ["PUT", "DELETE"]
    assert fake.values("example.com", "home", "A") == [V4]


def test_opt_in_prune_never_deletes_protected(fake):
    fake.add("example.com", "home", "A", OLD_V4, protected=True)
    fake.add("example.com", "home", "A", "9.9.9.9")
    rc = dd.run(make_cfg(fake, zone="example.com", prune_duplicates=True),
                client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == ["PUT"]
    assert fake.values("example.com", "home", "A") == sorted([OLD_V4, V4])


def test_skip_does_not_mask_failures(fake):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "home", "A", "9.9.9.9")
    rc = dd.run(make_cfg(fake, zone="example.com", ipv6=True), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4, 6: dd.DDNSError("no ipv6")}))
    assert rc == 2


def test_missing_record_is_created(fake):
    rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.values("example.com", "home", "A") == [V4]


def test_opt_in_prune_new_already_present_only_removes_stale(fake):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "home", "A", V4)
    rc = dd.run(make_cfg(fake, zone="example.com", prune_duplicates=True),
                client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == ["DELETE"]
    assert fake.values("example.com", "home", "A") == [V4]


def test_dry_run_changes_nothing(fake, caplog):
    fake.add("example.com", "home", "A", OLD_V4)
    with caplog.at_level(logging.INFO):
        rc = dd.run(make_cfg(fake, zone="example.com"), dry_run=True,
                    client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == []
    assert fake.values("example.com", "home", "A") == [OLD_V4]
    assert "[dry-run] would update" in caplog.text


def test_zone_autodetect_and_subdomain(fake):
    rc = dd.run(make_cfg(fake, records="a.b.example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.values("example.com", "a.b", "A") == [V4]


def test_apex_record(fake):
    fake.add("example.com", "@", "A", OLD_V4)
    rc = dd.run(make_cfg(fake, records="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.values("example.com", "@", "A") == [V4]


def test_multiple_records(fake):
    fake.add("example.com", "home", "A", V4)
    rc = dd.run(make_cfg(fake, records="home.example.com, vpn.example.com", zone="example.com"),
                client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == ["POST"]
    assert fake.values("example.com", "vpn", "A") == [V4]


def test_ipv6_aaaa(fake):
    fake.add("example.com", "home", "A", V4)
    rc = dd.run(make_cfg(fake, zone="example.com", ipv6=True), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4, 6: V6}))
    assert rc == 0
    assert fake.values("example.com", "home", "AAAA") == [V6]


def test_ipv6_lookup_failure_is_partial(fake):
    rc = dd.run(make_cfg(fake, zone="example.com", ipv6=True), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4, 6: dd.DDNSError("no ipv6")}))
    assert rc == 3
    assert fake.values("example.com", "home", "A") == [V4]


def test_task_polling_schedule(fake):
    fake.task_polls_needed = 2
    sleeps = []
    rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, sleeps),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert sleeps == [30.0, 60.0, 60.0]


def test_failed_task_is_error(fake):
    fake.final_task_status = "failure"
    rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 2


def test_bad_api_key_and_no_key_leak(fake, caplog):
    cfg = make_cfg(fake, zone="example.com")
    cfg.api_key = "wrong-secret-key"
    with caplog.at_level(logging.DEBUG):
        rc = dd.run(cfg, client=dd.DreamHostClient("wrong-secret-key", fake.url),
                    ip_lookup=fake_lookup({4: V4}))
    assert rc == 2
    assert "401" in caplog.text
    assert "wrong-secret-key" not in caplog.text
    assert "wrong-secret-key" not in repr(cfg)


def test_protected_old_record_left_alone(fake, caplog):
    # Like ddns_2026v3: a protected record is skipped with a warning, nothing is written.
    fake.add("example.com", "home", "A", OLD_V4, protected=True)
    with caplog.at_level(logging.WARNING):
        rc = dd.run(make_cfg(fake, zone="example.com"), client=client_for(fake, []),
                    ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == []
    assert fake.values("example.com", "home", "A") == [OLD_V4]
    assert "protected" in caplog.text


# --- public IP lookup -------------------------------------------------------------

def fake_http(responses):
    calls = []

    def requester(method, url, **kw):
        calls.append(url)
        status, body = responses[url]
        if isinstance(body, Exception):
            raise body
        return status, {}, body.encode()
    requester.calls = calls
    return requester


def test_lookup_falls_back():
    req = fake_http({"https://a": (503, "down"), "https://b": (200, f" {V4}\n")})
    assert dd.get_public_ip(4, ["https://a", "https://b"], requester=req) == V4
    assert req.calls == ["https://a", "https://b"]


def test_lookup_rejects_wrong_family_and_private():
    req = fake_http({"https://a": (200, "2001:db8::1"), "https://b": (200, "192.168.1.5")})
    with pytest.raises(dd.DDNSError):
        dd.get_public_ip(4, ["https://a", "https://b"], requester=req)


def test_lookup_network_error():
    req = fake_http({"https://a": (0, OSError("no route"))})
    with pytest.raises(dd.DDNSError):
        dd.get_public_ip(6, ["https://a"], requester=req)


# --- config -----------------------------------------------------------------------

def write_ini(tmp_path, text, mode=0o600):
    p = tmp_path / "ddns.ini"
    p.write_text(text)
    os.chmod(p, mode)
    return str(p)


def test_config_file(tmp_path):
    path = write_ini(tmp_path, """
[dreamhost]
api_key = "abc"
records = Home.example.com., vpn.example.com
zone = example.com
ipv6 = yes
""")
    cfg = dd.load_config(path, env={})
    assert cfg.api_key == "abc"
    assert cfg.records == ["home.example.com", "vpn.example.com"]
    assert cfg.zone == "example.com"
    assert cfg.ipv6 is True


def test_env_overrides_file_but_generic_key_ignored(tmp_path):
    path = write_ini(tmp_path, "[dreamhost]\napi_key = fromfile\nrecords = a.example.com\n")
    cfg = dd.load_config(path, env={"DREAMHOST_DDNS_API_KEY": "fromenv",
                                    "DREAMHOST_API_KEY": "should-not-be-used"})
    assert cfg.api_key == "fromenv"
    cfg = dd.load_config(path, env={"DREAMHOST_API_KEY": "should-not-be-used"})
    assert cfg.api_key == "fromfile"


def test_prune_duplicates_config_and_env(tmp_path):
    base = "[dreamhost]\napi_key = x\nrecords = a.example.com\n"
    assert dd.load_config(write_ini(tmp_path, base), env={}).prune_duplicates is False
    cfg = dd.load_config(write_ini(tmp_path, base + "prune_duplicates = yes\n"), env={})
    assert cfg.prune_duplicates is True
    cfg = dd.load_config(write_ini(tmp_path, base), env={"DREAMHOST_DDNS_PRUNE_DUPLICATES": "true"})
    assert cfg.prune_duplicates is True
    cfg = dd.load_config(write_ini(tmp_path, base + "prune_duplicates = yes\n"),
                         env={"DREAMHOST_DDNS_PRUNE_DUPLICATES": "no"})
    assert cfg.prune_duplicates is False


def test_missing_key_or_records(tmp_path):
    with pytest.raises(dd.ConfigError):
        dd.load_config(write_ini(tmp_path, "[dreamhost]\nrecords = a.example.com\n"), env={})
    with pytest.raises(dd.ConfigError):
        dd.load_config(write_ini(tmp_path, "[dreamhost]\napi_key = x\n"), env={})
    with pytest.raises(dd.ConfigError):
        dd.load_config(str(tmp_path / "nope.ini"), env={})


def test_loose_permissions_warn(tmp_path, caplog):
    path = write_ini(tmp_path, "[dreamhost]\napi_key = x\nrecords = a.example.com\n", 0o644)
    with caplog.at_level(logging.WARNING):
        dd.load_config(path, env={})
    assert "chmod 600" in caplog.text


def test_base_url_rules():
    assert dd.normalize_base_url("https://api.dreamhost.com/") == dd.DEFAULT_BASE_URL
    assert dd.normalize_base_url(None) == dd.DEFAULT_BASE_URL
    with pytest.raises(dd.ConfigError):
        dd.normalize_base_url("http://api.dreamhost.com/v1")


def test_cli_config_error_exit_code(tmp_path, capsys):
    assert dd.main(["--config", str(tmp_path / "missing.ini")]) == 1


# --- multiple names ---------------------------------------------------------------

NAMES10 = ", ".join(f"h{i}.example.com" for i in range(10))


def dns_gets(fake):
    return [p for m, p in fake.requests if m == "GET" and "/dns/" in p]


def test_multi_requires_zone(tmp_path):
    path = write_ini(tmp_path, "[dreamhost]\napi_key = x\nrecords = a.example.com, b.example.com\n")
    with pytest.raises(dd.ConfigError, match="zone"):
        dd.load_config(path, env={})
    cfg = dd.load_config(write_ini(
        tmp_path, "[dreamhost]\napi_key = x\nrecords = a.example.com, b.example.com\n"
                  "zone = example.com\n"), env={})
    assert cfg.zone == "example.com"
    # a single name still works without zone
    assert dd.load_config(write_ini(
        tmp_path, "[dreamhost]\napi_key = x\nrecords = a.example.com\n"), env={}).zone is None


def test_name_outside_zone_is_config_error(tmp_path):
    with pytest.raises(dd.ConfigError, match="not in zone"):
        dd.load_config(write_ini(
            tmp_path, "[dreamhost]\napi_key = x\nrecords = a.example.com, b.other.org\n"
                      "zone = example.com\n"), env={})


def test_ten_names_no_change_one_list_call(fake):
    for i in range(10):
        fake.add("example.com", f"h{i}", "A", V4)
    rc = dd.run(make_cfg(fake, records=NAMES10, zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert dns_gets(fake) == ["/v1/dns/example.com?type=A"]
    assert fake.writes() == []


def test_ten_missing_names_one_batched_post(fake):
    rc = dd.run(make_cfg(fake, records=NAMES10, zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == ["POST"]
    post = [b for m, b in fake.bodies if m == "POST"][0]
    assert len(post["records"]) == 10
    assert all(fake.values("example.com", f"h{i}", "A") == [V4] for i in range(10))
    task_gets = [p for m, p in fake.requests if "/tasks/" in p]
    assert len(task_gets) == 1  # one task for the batch


def test_updates_are_per_name_put(fake):
    for i in range(3):
        fake.add("example.com", f"h{i}", "A", OLD_V4)
    rc = dd.run(make_cfg(fake, records="h0.example.com, h1.example.com, h2.example.com",
                         zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert fake.writes() == ["PUT", "PUT", "PUT"]
    assert len(dns_gets(fake)) == 1


def test_mixed_create_update_unchanged(fake):
    fake.add("example.com", "h0", "A", V4)      # unchanged
    fake.add("example.com", "h1", "A", OLD_V4)  # update
    rc = dd.run(make_cfg(fake, records="h0.example.com, h1.example.com, h2.example.com",
                         zone="example.com"), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert sorted(fake.writes()) == ["POST", "PUT"]
    assert fake.values("example.com", "h2", "A") == [V4]


def test_skipped_duplicate_does_not_block_others(fake):
    fake.add("example.com", "h0", "A", OLD_V4)
    fake.add("example.com", "h0", "A", "9.9.9.9")  # duplicate -> skipped
    rc = dd.run(make_cfg(fake, records="h0.example.com, h1.example.com", zone="example.com"),
                client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 4
    assert fake.writes() == ["POST"]
    assert fake.values("example.com", "h0", "A") == sorted([OLD_V4, "9.9.9.9"])
    assert fake.values("example.com", "h1", "A") == [V4]


def test_failed_update_does_not_block_create(fake, caplog):
    fake.add("example.com", "h0", "A", OLD_V4)
    fake.final_task_status = "failure"
    with caplog.at_level(logging.ERROR):
        rc = dd.run(make_cfg(fake, records="h0.example.com, h1.example.com", zone="example.com"),
                    client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 2  # both failed (the fake fails every task)
    assert sorted(fake.writes()) == ["POST", "PUT"]  # the create was still attempted
    assert "h0.example.com A" in caplog.text and "h1.example.com A" in caplog.text


def test_failed_batch_create_reports_names(fake, caplog):
    fake.final_task_status = "failure"
    with caplog.at_level(logging.ERROR):
        rc = dd.run(make_cfg(fake, records="h0.example.com, h1.example.com", zone="example.com"),
                    client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 2
    assert "h0.example.com A, h1.example.com A" in caplog.text


def test_ipv6_with_zone_single_list_for_both_types(fake):
    fake.add("example.com", "h0", "A", V4)
    rc = dd.run(make_cfg(fake, records="h0.example.com, h1.example.com", zone="example.com",
                         ipv6=True), client=client_for(fake, []),
                ip_lookup=fake_lookup({4: V4, 6: V6}))
    assert rc == 0
    gets = dns_gets(fake)
    assert len(gets) == 1 and "type=A%2CAAAA" in gets[0]


def test_one_failed_put_others_succeed(fake, caplog):
    fake.add("example.com", "h0", "A", OLD_V4)
    fake.put_fails = True
    with caplog.at_level(logging.ERROR):
        rc = dd.run(make_cfg(fake, records="h0.example.com, h1.example.com", zone="example.com"),
                    client=client_for(fake, []), ip_lookup=fake_lookup({4: V4}))
    assert rc == 3  # h1 created, h0 update failed
    assert fake.values("example.com", "h1", "A") == [V4]
    assert "h0.example.com A: update" in caplog.text


# --- output options: -q / --quiet and --changes ------------------------------------

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@pytest.fixture
def ip_server():
    """Local plain-text IP lookup service, so CLI tests never reach the internet."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = V4.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                              daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/ip"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=False)
def no_task_wait(monkeypatch):
    monkeypatch.setattr(dd.DreamHostClient, "wait_for_task", lambda self, result, what: None)


def cli_config(tmp_path, fake, ip_server, records="home.example.com", zone="example.com",
               **extra):
    path = tmp_path / "cli.ini"
    lines = ["[dreamhost]", f"api_key = {API_KEY}", f"records = {records}", f"zone = {zone}",
             f"base_url = {fake.url}", f"ip_lookup_url = {ip_server}"]
    lines += [f"{k} = {v}" for k, v in extra.items()]
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    return str(path)


def messages(text):
    """Strip the timestamp and level prefix from each output line."""
    return [line.split(" ", 3)[3] for line in text.splitlines() if line.strip()]


def test_quiet_is_silent_when_up_to_date(fake, ip_server, tmp_path, capsys):
    fake.add("example.com", "home", "A", V4)
    cfg = cli_config(tmp_path, fake, ip_server)
    assert dd.main(["-c", cfg]) == 0
    assert "up to date" in capsys.readouterr().out
    assert dd.main(["-c", cfg, "-q"]) == 0
    assert capsys.readouterr().out == ""


def test_quiet_is_silent_on_update_and_create(fake, ip_server, tmp_path, capsys, no_task_wait):
    fake.add("example.com", "home", "A", OLD_V4)
    cfg = cli_config(tmp_path, fake, ip_server, records="home.example.com, new.example.com")
    assert dd.main(["-c", cfg, "--quiet"]) == 0
    assert capsys.readouterr().out == ""
    assert fake.writes() == ["POST", "PUT"]


def test_changes_shows_update_and_create_but_not_up_to_date(fake, ip_server, tmp_path, capsys,
                                                            no_task_wait):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "same", "A", V4)
    cfg = cli_config(tmp_path, fake, ip_server,
                     records="home.example.com, same.example.com, new.example.com")
    assert dd.main(["-c", cfg, "--changes"]) == 0
    out = capsys.readouterr().out
    lines = messages(out)
    assert f"home.example.com A: updated {OLD_V4} -> {V4}" in lines
    assert f"new.example.com A: added {V4}" in lines
    assert "up to date" not in out
    assert all(" INFO " in line for line in out.splitlines())


def test_changes_is_silent_when_up_to_date(fake, ip_server, tmp_path, capsys):
    fake.add("example.com", "home", "A", V4)
    cfg = cli_config(tmp_path, fake, ip_server)
    assert dd.main(["-c", cfg, "--changes"]) == 0
    assert capsys.readouterr().out == ""


def test_changes_dry_run_would_lines(fake, ip_server, tmp_path, capsys):
    fake.add("example.com", "home", "A", OLD_V4)
    cfg = cli_config(tmp_path, fake, ip_server, records="home.example.com, new.example.com")
    assert dd.main(["-c", cfg, "-n", "--changes"]) == 0
    lines = messages(capsys.readouterr().out)
    assert f"home.example.com A: [dry-run] would update {OLD_V4} -> {V4}" in lines
    assert f"new.example.com A: [dry-run] would add {V4}" in lines
    assert fake.writes() == []
    assert dd.main(["-c", cfg, "-n", "-q"]) == 0
    assert capsys.readouterr().out == ""


def test_changes_dry_run_prune_remove(fake, ip_server, tmp_path, capsys):
    fake.add("example.com", "home", "A", V4)
    fake.add("example.com", "home", "A", OLD_V4)
    cfg = cli_config(tmp_path, fake, ip_server, prune_duplicates="yes")
    assert dd.main(["-c", cfg, "-n", "--changes"]) == 0
    assert messages(capsys.readouterr().out) == [
        f"home.example.com A: [dry-run] would remove old {OLD_V4}"]


@pytest.mark.parametrize("flag", ["-q", "--changes"])
def test_quiet_and_changes_still_show_warnings_and_errors(fake, ip_server, tmp_path, capsys,
                                                         flag):
    fake.add("example.com", "home", "A", OLD_V4)
    fake.add("example.com", "home", "A", "9.9.9.9")
    cfg = cli_config(tmp_path, fake, ip_server)
    assert dd.main(["-c", cfg, flag]) == 4
    out = capsys.readouterr().out
    assert "WARNING" in out and "found 2 A records" in out


@pytest.mark.parametrize("flag", ["-q", "--changes"])
def test_quiet_and_changes_still_show_config_error(tmp_path, capsys, flag):
    assert dd.main(["--config", str(tmp_path / "missing.ini"), flag]) == 1
    assert "ERROR Configuration error" in capsys.readouterr().out


def test_verbose_shows_debug(fake, ip_server, tmp_path, capsys):
    fake.add("example.com", "home", "A", V4)
    cfg = cli_config(tmp_path, fake, ip_server)
    assert dd.main(["-c", cfg, "-v"]) == 0
    assert "DEBUG DreamHost API calls this run" in capsys.readouterr().out


@pytest.mark.parametrize("combo", [["-q", "--changes"], ["-q", "-v"], ["--changes", "-v"]])
def test_output_options_are_mutually_exclusive(combo):
    with pytest.raises(SystemExit) as exc:
        dd.build_parser().parse_args(combo)
    assert exc.value.code == 2


def test_repeated_cli_runs_do_not_duplicate_output(fake, ip_server, tmp_path, capsys):
    fake.add("example.com", "home", "A", V4)
    cfg = cli_config(tmp_path, fake, ip_server)
    dd.main(["-c", cfg])
    capsys.readouterr()
    dd.main(["-c", cfg])
    assert len(capsys.readouterr().out.splitlines()) == 1


def test_zone_probe_logs_tip_to_set_zone(fake, caplog):
    with caplog.at_level(logging.INFO):
        rc = dd.run(make_cfg(fake, records="host.example.com"), client=client_for(fake, []),
                    ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert "Tip: set zone = example.com in the config to skip zone lookup" in caplog.text


def test_zone_found_first_try_no_tip(fake, caplog):
    with caplog.at_level(logging.INFO):
        rc = dd.run(make_cfg(fake, records="example.com"), client=client_for(fake, []),
                    ip_lookup=fake_lookup({4: V4}))
    assert rc == 0
    assert "Tip:" not in caplog.text


@pytest.mark.parametrize("flag", ["-q", "--changes"])
def test_zone_tip_hidden_by_quiet_and_changes(fake, ip_server, tmp_path, capsys, flag):
    fake.add("example.com", "host", "A", V4)
    cfg = cli_config(tmp_path, fake, ip_server, records="host.example.com", zone="")
    text = open(cfg).read().replace("zone = \n", "")
    open(cfg, "w").write(text)
    assert dd.main(["-c", cfg]) == 0
    assert "Tip: set zone = example.com" in capsys.readouterr().out
    assert dd.main(["-c", cfg, flag]) == 0
    assert capsys.readouterr().out == ""
