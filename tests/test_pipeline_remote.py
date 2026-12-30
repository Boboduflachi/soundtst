"""Fifth-round tests: standalone pipeline, edits, URL intake, remote jobs,
trusted assertions, signed callbacks, module toggles and profiles."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import socket
import time

import pytest

from conftest import make_audio, poll_job, tone_bytes, wait_for_status


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found"
    return m.group(1)


def _admin_login(client) -> None:
    page = client.get("/admin/login")
    resp = client.post(
        "/admin/login",
        data={"csrf": _csrf_from(page.text), "username": "admin", "password": "Str0ng!Passw0rd"},
    )
    assert resp.status_code == 303


def _submit_via_form(client, name, submitter="twitchfan", **extra):
    page = client.get("/submit")
    data = {
        "csrf": _csrf_from(page.text),
        "name": name,
        "submitter": submitter,
        "description": "test clip",
        "visibility": "public",
    }
    data.update(extra)
    return client.post(
        "/submit",
        data=data,
        files={"file": ("t.mp3", tone_bytes(seconds=3), "audio/mpeg")},
    )


# ---------------------------------------------------------------------------
# Standalone pipeline package: presets, edit chain, CLI
# ---------------------------------------------------------------------------
def test_presets_and_edit_chain():
    from soundpipeline import PRESETS, build_edit_chain

    assert PRESETS["twitch"]["lufs"] == -20.0
    assert PRESETS["twitch"]["max_duration"] == 10.0
    assert PRESETS["youtube"]["lufs"] == -14.0
    assert PRESETS["podcast"]["channels"] == 1

    chain = build_edit_chain(
        {
            "trim_start": 1.0, "trim_end": 4.0, "eq_high": 3.0, "eq_low": -2.0,
            "comp_enabled": True, "comp_threshold": -18.0, "comp_ratio": 4.0,
            "limiter_enabled": True, "limiter_ceiling": -2.0,
            "gain_db": -3.0, "fade_in_ms": 100, "fade_out_ms": 250,
        },
        duration=6.0,
    )
    joined = ",".join(chain)
    assert "atrim=start=1" in joined and "end=4" in joined
    assert "highshelf" in joined and "lowshelf" in joined
    assert "acompressor" in joined and "alimiter" in joined
    assert "volume=-3dB" in joined
    assert "afade=t=in" in joined and "afade=t=out:st=2.75" in joined


def test_process_file_with_edits(data_dir):
    from soundpipeline import PRESETS, process_file

    src = make_audio("/tmp/t_edit_src.wav", seconds=6)
    spec = {
        **PRESETS["twitch"],
        "edits": {
            "trim_end": 2.0, "eq_high": 2.0, "comp_enabled": True,
            "comp_ratio": 3.0, "fade_out_ms": 200,
        },
    }
    result = process_file(src, "/tmp/t_edit_out.mp3", spec)
    assert result["ok"], result["error"]
    assert result["duration_seconds"] == pytest.approx(2.0, abs=0.6)
    assert abs(result["loudness_lufs"] - (-20.0)) < 3


def test_cli_main_json(data_dir, capsys):
    from soundpipeline.cli import main

    src = make_audio("/tmp/t_cli.wav", seconds=3)
    rc = main([src, "--out", "/tmp/t_cli_out.mp3", "--preset", "twitch", "--trim-end", "2", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["duration_seconds"] == pytest.approx(2.0, abs=0.6)
    assert os.path.exists("/tmp/t_cli_out.mp3")


def test_clean_edits_clamps_and_rejects_bad_trim():
    from app.processing import clean_edits, has_edits

    cleaned = clean_edits({
        "eq_high": 99, "eq_low": -99, "comp_enabled": True,
        "comp_ratio": 500, "fade_in_ms": -5, "trim_start": 0.5,
    })
    assert cleaned["eq_high"] == 12.0
    assert cleaned["eq_low"] == -12.0
    assert cleaned["comp_ratio"] == 20.0
    assert "fade_in_ms" not in cleaned
    assert has_edits(cleaned)
    assert not has_edits(clean_edits({}))
    assert not has_edits(clean_edits({"eq_mid": 0}))
    with pytest.raises(ValueError):
        clean_edits({"trim_start": 5, "trim_end": 2})


# ---------------------------------------------------------------------------
# Profiles + module toggles
# ---------------------------------------------------------------------------
def test_deployment_profiles():
    from app.config import PROFILE_PRESETS, apply_deployment_profile, effective_modules

    full = apply_deployment_profile({}, "full")
    assert effective_modules(full)["module_public_form"] is True
    assert effective_modules(full)["remote_api_enabled"] is False

    remote = apply_deployment_profile({}, "remote_backend")
    mods = effective_modules(remote)
    assert mods["module_public_form"] is False
    assert mods["module_review"] is True
    assert mods["module_exports"] is True
    assert mods["remote_api_enabled"] is True
    assert mods["intake_url_enabled"] is True

    batch = apply_deployment_profile({}, "batch")
    assert effective_modules(batch)["module_review"] is False

    custom = apply_deployment_profile({"module_review": "false"}, "custom")
    assert effective_modules(custom)["module_review"] is False
    assert PROFILE_PRESETS["remote_backend"]["module_public_form"] == "false"


def test_module_spreadsheet_toggle(data_dir):
    from app.config import set_settings
    from app.processing import process_submission

    set_settings({"module_spreadsheet": "false"})
    row = process_submission(
        name="nosheet", submitter="fan", description="d", visibility="public",
        filename="n.mp3", data=tone_bytes(seconds=2), background=False,
    )
    assert row["status"] == "pending"
    assert not os.path.exists(os.path.join(str(data_dir), "sounds.csv"))
    # bot index still generated (separate module)
    assert os.path.exists(os.path.join(str(data_dir), "bot_index", "sounds.json"))


def test_settings_profile_applies(data_dir):
    from fastapi.testclient import TestClient

    from app.config import get_setting
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin/settings")
        resp = client.post(
            "/admin/settings",
            data={"csrf": _csrf_from(page.text), "deployment_profile": "remote_backend",
                  "remote_api_token": "tok-123"},
        )
        assert resp.status_code == 303
    assert get_setting("deployment_profile") == "remote_backend"
    assert get_setting("module_public_form") == "false"
    assert get_setting("remote_api_enabled") == "true"
    assert get_setting("intake_url_enabled") == "true"


# ---------------------------------------------------------------------------
# URL intake guards + download
# ---------------------------------------------------------------------------
def _fake_resolver_factory(ip):
    def resolver(host, port, proto=0, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    return resolver


def test_url_validator_blocks():
    from app.intake import validate_url

    settings = {"intake_url_hosts": "sndup.net"}

    ok, err = validate_url("http://sndup.net/abc", settings)
    assert not ok and "https" in err

    ok, err = validate_url("https://evil.example.com/file.mp3", settings)
    assert not ok and "allowed list" in err

    ok, _ = validate_url("https://user:pass@sndup.net/abc", settings)
    assert not ok

    # Even an allowlisted literal private IP is refused.
    ok, err = validate_url("https://127.0.0.1/x.mp3", {"intake_url_hosts": "127.0.0.1"})
    assert not ok and "non-public" in err

    # A public name resolving to a private address is refused (SSRF guard).
    ok, err = validate_url(
        "https://sndup.net/abc", settings, resolver=_fake_resolver_factory("10.0.0.5")
    )
    assert not ok and "non-public" in err

    ok, err = validate_url(
        "https://sndup.net/abc", settings, resolver=_fake_resolver_factory("93.184.216.34")
    )
    assert ok, err

    # Suffix entries match subdomains only when dotted.
    suffix = {"intake_url_hosts": ".sndup.net"}
    ok, _ = validate_url(
        "https://cdn.sndup.net/abc", suffix, resolver=_fake_resolver_factory("93.184.216.34")
    )
    assert ok
    ok, _ = validate_url(
        "https://sndup.net/abc", suffix, resolver=_fake_resolver_factory("93.184.216.34")
    )
    assert not ok


class _StreamResp:
    def __init__(self, body=b"", status=200, headers=None):
        self._chunks = [body[i:i + 8] for i in range(0, len(body), 8)] or [b""]
        self.status = status
        self.headers = headers or {}

    def read(self, n=-1):
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_url_fake_and_caps():
    from app.intake import IntakeError, download_url

    settings = {"intake_url_hosts": "sndup.net", "max_upload_mb": "5"}
    resolver = _fake_resolver_factory("93.184.216.34")
    payload = b"fake audio bytes here"

    def opener(request, timeout=0):
        return _StreamResp(payload, headers={"Content-Type": "audio/mpeg"})

    filename, data = download_url(
        "https://sndup.net/abc123", settings, opener=opener, resolver=resolver
    )
    assert data == payload
    assert filename.endswith(".mp3")

    with pytest.raises(IntakeError):
        download_url(
            "https://sndup.net/big", settings, max_bytes=4,
            opener=opener, resolver=resolver,
        )

    # Redirects are re-validated: bouncing to a private IP is refused.
    calls = []

    def redirect_opener(request, timeout=0):
        calls.append(request.full_url)
        return _StreamResp(b"", status=302, headers={"Location": "https://127.0.0.1/x.mp3"})

    with pytest.raises(IntakeError):
        download_url(
            "https://sndup.net/redir", settings,
            opener=redirect_opener, resolver=resolver,
        )
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Remote jobs API, trusted assertions, webhooks
# ---------------------------------------------------------------------------
def _remote_settings(**extra):
    from app.config import set_settings

    base = {
        "remote_api_enabled": "true",
        "remote_api_token": "remote-token-123",
        "auth_mode": "typed",
    }
    base.update(extra)
    set_settings(base)


def _job_submit(client, token="remote-token-123", name="remote-sound", external_id="job-123", **fields):
    data = {
        "name": name,
        "twitch_username": "fanx",
        "description": "from partner",
        "visibility": "public",
        "external_id": external_id,
    }
    data.update(fields)
    return client.post(
        "/api/jobs",
        data=data,
        files={"file": ("r.mp3", tone_bytes(seconds=3), "audio/mpeg")},
        headers={"Authorization": f"Bearer {token}"},
    )


def test_remote_jobs_flow_and_idempotency(data_dir):
    from fastapi.testclient import TestClient

    from app.database import get_conn
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        # Disabled by default.
        assert _job_submit(client).status_code == 403

        _remote_settings()
        assert _job_submit(client, token="nope").status_code == 401

        resp = _job_submit(client)
        assert resp.status_code == 202, resp.text
        payload = resp.json()
        assert payload["job_id"] == "job-123"
        assert payload["status"] == "processing"

        # Replay with the same job id returns the same job, no duplicate row.
        replay = _job_submit(client, name="different-name")
        assert replay.status_code == 202
        assert replay.json()["submission_id"] == payload["submission_id"]
        assert replay.json()["name"] == "remote-sound"

        headers = {"Authorization": "Bearer remote-token-123"}
        done = poll_job(client, "job-123", headers)
        assert done["status"] == "pending"
        assert done["file_url"]
        status = client.get("/api/jobs/job-123", headers=headers)
        assert status.status_code == 200
        assert status.json()["status"] == "pending"
        by_id = client.get(f"/api/jobs/{payload['submission_id']}", headers=headers)
        assert by_id.status_code == 200
        assert client.get("/api/jobs/unknown-job", headers=headers).status_code == 404

        file_resp = client.get("/api/jobs/job-123/file", headers=headers)
        assert file_resp.status_code == 200
        assert file_resp.headers["content-type"].startswith("audio/")

    with get_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM submissions WHERE external_id = 'job-123'"
        ).fetchone()["n"]
        row = conn.execute("SELECT source, original_key FROM submissions WHERE external_id = 'job-123'").fetchone()
    assert n == 1
    assert row["source"] == "remote"
    assert row["original_key"] == "originals/remote-sound.mp3"


def test_remote_trusted_assertion(data_dir):
    from fastapi.testclient import TestClient

    from app.database import get_conn
    from app.main import app
    from app.remote import sign_assertion

    secret = "assertion-secret-456"
    _remote_settings(auth_mode="trusted_assertion", trusted_assertion_secret=secret)
    ts = str(int(time.time()))

    with TestClient(app, follow_redirects=False) as client:
        # Bad signature -> 401.
        resp = _job_submit(
            client, external_id="assert-bad",
            twitch_login="FanX", twitch_user_id="4242", asserted_at=ts,
            assertion_signature="0" * 64,
        )
        assert resp.status_code == 401

        # Correct signature: asserted login wins over any typed username.
        sig = sign_assertion(secret, "FanX", "4242", ts)
        resp = _job_submit(
            client, external_id="assert-good",
            twitch_login="FanX", twitch_user_id="4242", asserted_at=ts,
            assertion_signature=sig,
            twitch_username="someone-else",
        )
        assert resp.status_code == 202, resp.text
        assert resp.json()["submitter"] == "fanx"

        # Expired assertion -> 401.
        old_ts = str(int(time.time()) - 3600)
        old_sig = sign_assertion(secret, "FanX", "4242", old_ts)
        resp = _job_submit(
            client, external_id="assert-old",
            twitch_login="FanX", twitch_user_id="4242", asserted_at=old_ts,
            assertion_signature=old_sig,
        )
        assert resp.status_code == 401

    wait_for_status(external_id="assert-good")
    with get_conn() as conn:
        row = conn.execute(
            "SELECT twitch_id, submitter FROM submissions WHERE external_id = 'assert-good'"
        ).fetchone()
    assert row["twitch_id"] == "4242"
    assert row["submitter"] == "fanx"


def test_webhook_signing_and_send():
    from app.remote import build_payload, send_callback, sign_body

    row = {
        "id": 7, "external_id": "job-9", "name": "horn", "command": "horn2",
        "visibility": "public", "status": "approved", "submitter": "fan",
        "file_url": "/files/horn.mp3", "duration_seconds": 3.0,
        "loudness_lufs": -20.0, "source": "remote", "source_url": None,
        "error": "", "review_note": None, "created_at": "now",
        "reviewed_at": "later",
    }
    payload = build_payload(row, "submission.reviewed")
    assert payload["trigger"] == "!horn2"
    assert payload["job_id"] == "job-9"

    body = json.dumps(payload, sort_keys=True).encode()
    expected = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert sign_body("s3cret", body) == expected

    captured = {}

    class Resp(_StreamResp):
        pass

    def opener(request, timeout=0):
        captured["url"] = request.full_url
        captured["body"] = request.data
        captured["headers"] = {k.lower(): v for k, v in request.headers.items()}
        return Resp(b"ok", status=200)

    settings = {
        "remote_callback_url": "https://partner.example/hook",
        "remote_callback_secret": "s3cret",
        "remote_api_token": "tok",
    }
    assert send_callback(row, settings, event="submission.reviewed", opener=opener) is True
    assert captured["url"] == "https://partner.example/hook"
    assert captured["headers"]["x-speedofsound-signature"] == f"sha256={sign_body('s3cret', captured['body'])}"
    assert captured["headers"]["x-speedofsound-event"] == "submission.reviewed"

    # No callback URL configured -> no-op.
    assert send_callback(row, {}, opener=opener) is False


def test_remote_integration_options(data_dir):
    """Partner choices: token header mode, required external_id, URL delivery."""
    from fastapi.testclient import TestClient

    from app.main import app

    _remote_settings(
        remote_auth_header="bearer",
        remote_require_external_id="true",
        remote_file_delivery="url",
    )
    with TestClient(app, follow_redirects=False) as client:
        # Bearer-only mode rejects the X- token header.
        resp = client.post(
            "/api/jobs",
            data={
                "name": "opt-sound", "twitch_username": "fanx",
                "description": "", "visibility": "public",
                "external_id": "opt-xheader",
            },
            files={"file": ("r.mp3", tone_bytes(seconds=3), "audio/mpeg")},
            headers={"X-SpeedOfSound-API-Token": "remote-token-123"},
        )
        assert resp.status_code == 401

        # Required external_id: jobs without one are refused.
        resp = _job_submit(client, external_id="")
        assert resp.status_code == 400
        assert "external_id" in resp.json()["error"]

        # Bearer auth works; URL delivery returns an absolute file_url.
        resp = _job_submit(client, external_id="opt-job-1")
        assert resp.status_code == 202, resp.text
        payload = resp.json()
        assert payload["file_delivery"] == "url"

        headers = {"Authorization": "Bearer remote-token-123"}
        done = poll_job(client, "opt-job-1", headers)
        assert done["file_url"].startswith("http://testserver/files/")
        status = client.get("/api/jobs/opt-job-1", headers=headers)
        assert status.status_code == 200
        assert status.json()["file_delivery"] == "url"
        assert status.json()["file_url"].startswith("http://testserver/files/")


def test_remote_callback_event_selection():
    """Webhook events are selectable; 'none' disables pushes (polling remains)."""
    from app.remote import send_callback

    row = {
        "id": 7, "external_id": "job-9", "name": "horn", "command": "horn2",
        "visibility": "public", "status": "approved", "submitter": "fan",
        "file_url": "/files/horn.mp3", "duration_seconds": 3.0,
        "loudness_lufs": -20.0, "source": "remote", "source_url": None,
        "error": "", "review_note": None, "created_at": "now",
        "reviewed_at": "later",
    }
    calls = []

    def opener(request, timeout=0):
        calls.append(request.full_url)
        return _StreamResp(b"ok", status=200)

    base = {
        "remote_callback_url": "https://partner.example/hook",
        "remote_callback_secret": "s3cret",
        "remote_api_token": "tok",
    }
    reviewed_only = {**base, "remote_callback_events": "reviewed"}
    assert send_callback(row, reviewed_only, event="submission.processed", opener=opener) is False
    assert calls == []
    assert send_callback(row, reviewed_only, event="submission.reviewed", opener=opener) is True
    assert len(calls) == 1

    none = {**base, "remote_callback_events": "none"}
    assert send_callback(row, none, event="submission.reviewed", opener=opener) is False
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Public form: URL intake + module gate; review edit tools render
# ---------------------------------------------------------------------------
def test_public_url_intake_and_form_module_gate(data_dir, monkeypatch):
    from fastapi.testclient import TestClient

    import app.intake as intake_mod
    from app.config import set_settings
    from app.database import get_conn
    from app.main import app

    def fake_download(url, settings, max_bytes=None, **kw):
        return "linked-clip.mp3", tone_bytes(seconds=3)

    monkeypatch.setattr(intake_mod, "download_url", fake_download)
    set_settings({"intake_url_enabled": "true", "intake_url_hosts": "sndup.net"})

    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        assert "audio_url" in page.text

        resp = client.post(
            "/submit",
            data={
                "csrf": _csrf_from(page.text),
                "name": "linked-sound",
                "submitter": "fan9",
                "description": "via link",
                "visibility": "public",
                "audio_url": "https://sndup.net/xyz",
            },
        )
        assert resp.status_code == 200, resp.text
        assert "processing" in resp.text

        row = wait_for_status("linked-sound")
        conn = None
        assert row["source"] == "url"
        assert row["source_url"] == "https://sndup.net/xyz"
        assert row["status"] == "pending"

        # Turning the public-form module off removes the form entirely.
        set_settings({"module_public_form": "false"})
        page = client.get("/submit")
        assert "handled elsewhere" in page.text
        resp = client.post(
            "/submit",
            data={"csrf": client.cookies.get("soundtst_csrf", ""), "name": "blocked-sound",
                  "submitter": "fan9", "description": "d", "visibility": "public"},
            files={"file": ("t.mp3", tone_bytes(seconds=2), "audio/mpeg")},
        )
        assert "partner site" in resp.text


def test_review_edit_tools_render(data_dir):
    from fastapi.testclient import TestClient

    from app.database import get_conn
    from app.main import app

    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/submit")
        resp = client.post(
            "/submit",
            data={
                "csrf": _csrf_from(page.text),
                "name": "edit-me",
                "submitter": "fan1",
                "description": "d",
                "visibility": "public",
            },
            files={"file": ("e.mp3", tone_bytes(seconds=5), "audio/mpeg")},
        )
        assert resp.status_code == 200
        row = wait_for_status("edit-me")
        assert row["status"] == "pending"
        assert row["original_key"] == "originals/edit-me.mp3"

        _admin_login(client)
        dashboard = client.get("/admin")
        assert "Fine-tune" in dashboard.text  # tiny bar above the panel
        assert 'name="edit_segments"' in dashboard.text
        assert 'name="edit_trim_end"' not in dashboard.text

        resp = client.post(
            "/admin/review",
            data={
                "csrf": _csrf_from(dashboard.text),
                "submission_id": row["id"],
                "action": "approve",
                "edit_segments": "[[0, 2]]",
                "edit_eq_high": "3",
                "edit_comp_enabled": "on",
                "edit_comp_ratio": "4",
                "edit_fade_out_ms": "200",
            },
        )
        assert resp.status_code == 303, resp.text

    with get_conn() as conn:
        row = conn.execute("SELECT * FROM submissions WHERE name = 'edit-me'").fetchone()
    assert row["status"] == "approved"
    assert row["duration_seconds"] == pytest.approx(2.0, abs=0.6)
    edits = json.loads(row["edits_json"])
    assert edits["segments"] == [[0.0, 2.0]]
    assert edits["eq_high"] == 3.0
    assert edits["comp_enabled"] is True
    assert abs(row["loudness_lufs"] - (-23.0)) < 3


def test_old_database_migrates_new_columns(tmp_path, monkeypatch):
    """Upgrading a pre-fifth-round DB must add columns before indexing."""
    import sqlite3

    data = tmp_path / "old-data"
    data.mkdir()
    monkeypatch.setenv("SOUNDTST_DATA_DIR", str(data))
    conn = sqlite3.connect(str(data / "soundtst.db"))
    conn.execute(
        "CREATE TABLE submissions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "name TEXT NOT NULL UNIQUE, submitter TEXT NOT NULL, "
        "visibility TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
        "created_at TEXT NOT NULL)"
    )
    conn.commit()
    conn.close()

    from app.database import get_conn, init_db

    init_db()  # must not raise on the missing external_id column
    with get_conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(submissions)")}
        idx = c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_submissions_external'"
        ).fetchone()
    assert {"source", "external_id", "original_key", "edits_json"} <= cols
    assert idx is not None
