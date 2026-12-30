"""Review-tool revamp: slider/waveform edit tools, new noise/gate/speed
edits, one-card-at-a-time pager markup, and sending approved sounds back
to the review queue (with spreadsheet + bot-index resync)."""
import os
import re

import pytest

from conftest import make_audio, tone_bytes


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "csrf token not found"
    return m.group(1)


def _admin_login(client, password="Str0ng!Passw0rd"):
    page = client.get("/admin/login")
    return client.post("/admin/login", data={
        "csrf": _csrf_from(page.text), "username": "admin", "password": password})


def _sync_row(name, submitter="fan"):
    from app.processing import process_submission

    return process_submission(name=name, submitter=submitter, description="d",
                              visibility="public", filename="e.mp3",
                              data=tone_bytes(seconds=3), background=False)


# ---------------------------------------------------------------------------
# New engine edits: clean/clamp, chain building, real render
# ---------------------------------------------------------------------------
def test_clean_edits_new_tools_clamp():
    from app.processing import clean_edits

    cleaned = clean_edits({
        "hp_freq": 9999, "lp_freq": 99999,
        "noise_enabled": True, "noise_nr": 500, "noise_floor": 0,
        "gate_enabled": True, "gate_threshold": -200, "gate_ratio": 99,
        "gate_attack": 99999, "gate_release": 0,
        "speed": 9,
    })
    assert cleaned["hp_freq"] == 2000.0
    assert cleaned["lp_freq"] == 20000.0
    assert cleaned["noise_nr"] == 97.0
    assert cleaned["noise_floor"] == -20.0
    assert cleaned["gate_threshold"] == -80.0
    assert cleaned["gate_ratio"] == 20.0
    assert cleaned["gate_attack"] == 2000.0
    assert cleaned["speed"] == 2.0
    # Speed 1.0 and disabled tools stay out of the dict.
    assert "speed" not in clean_edits({"speed": 1.0})
    assert "noise_nr" not in clean_edits({"noise_nr": 50})
    assert "gate_threshold" not in clean_edits({})


def test_edits_from_form_maps_new_fields():
    from app.processing import edits_from_form

    cleaned = edits_from_form({
        "edit_gate_enabled": "on", "edit_gate_threshold": "-30",
        "edit_speed": "1.5", "edit_noise_enabled": "on", "edit_noise_nr": "25",
        "edit_hp_freq": "80",
    })
    assert cleaned["gate_enabled"] is True
    assert cleaned["gate_threshold"] == -30.0
    assert cleaned["speed"] == 1.5
    assert cleaned["noise_enabled"] is True
    assert cleaned["noise_nr"] == 25.0
    assert cleaned["hp_freq"] == 80.0


def test_edit_chain_contains_new_filters():
    from soundpipeline import build_edit_chain

    chain = build_edit_chain({
        "speed": 2.0, "hp_freq": 80, "lp_freq": 12000,
        "noise_enabled": True, "noise_nr": 20, "noise_floor": -40,
        "gate_enabled": True, "gate_threshold": -45, "gate_ratio": 4,
        "gate_attack": 10, "gate_release": 250,
        "trim_start": 1, "fade_out_ms": 200,
    }, duration=6.0)
    joined = ",".join(chain)
    assert "atempo=2" in joined
    assert "highpass=f=80" in joined
    assert "lowpass=f=12000" in joined
    assert "afftdn=nr=20:nf=-40" in joined
    assert "agate=threshold=" in joined and "ratio=4" in joined
    # fades account for the doubled speed (5s trimmed -> 2.5s played)
    assert "afade=t=out:st=2.3" in joined


def test_process_file_with_new_edits(data_dir):
    from soundpipeline import PRESETS, process_file

    src = make_audio("/tmp/t_newtools_src.wav", seconds=4)
    spec = {
        **PRESETS["twitch"],
        "edits": {
            "speed": 2.0, "hp_freq": 80, "lp_freq": 12000,
            "noise_enabled": True, "noise_nr": 20,
            "gate_enabled": True, "gate_threshold": -45,
        },
    }
    result = process_file(src, "/tmp/t_newtools_out.mp3", spec)
    assert result["ok"], result["error"]
    assert result["duration_seconds"] == pytest.approx(2.0, abs=0.6)


# ---------------------------------------------------------------------------
# Review page: one-card pager + new tool markup
# ---------------------------------------------------------------------------
def test_review_page_pager_and_tools_markup(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    _sync_row("pager-a")
    _sync_row("pager-b")
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin").text
    # Pager controls for one-card-at-a-time navigation.
    assert 'id="review-prev"' in page
    assert 'id="review-next"' in page
    assert 'id="review-position"' in page
    # Only the first card starts visible; the rest render hidden in the stack.
    assert 'review-card" style="display:none;"' in page
    # Transport cluster: play toggle, spectrum analyzer, vertical meter.
    assert "data-play-toggle" in page
    assert "data-spectrum" in page
    assert "data-meter-peak" in page
    assert 'class="ctl"' in page  # horizontal slider rows, not stacked fields
    # Waveform trimmer + playhead buttons.
    assert "data-wave-wrap" in page
    assert "data-trim-start-btn" in page
    assert "data-trim-end-btn" in page
    assert 'name="edit_segments"' in page  # CUT model hidden field
    assert 'name="edit_trim_start"' not in page
    assert 'name="edit_trim_end"' not in page
    # Layout v3: info card + transport top-left, errors/spectrum right
    # column, tiny action bar, waveform inside the panel grid.
    assert 'class="review-upper"' in page
    assert 'class="info-card"' in page
    assert 'class="cell-info"' in page
    assert 'class="cell-right"' in page
    assert 'class="edit-tools-bar"' in page
    assert 'class="btn primary btn-approve"' in page
    assert 'class="btn danger btn-reject"' in page
    assert 'name="note"' in page  # reject-reason field lives on the bar
    assert "data-cut" in page  # CUT button remade onto the bar
    assert 'class="tool-group wave-card"' in page
    assert "Auto-trim silence" in page  # trim checkbox folded into Fades
    assert "Trim options" not in page  # ...and its old card is gone
    assert '<details class="edit-tools"' not in page  # panel no longer collapses
    assert 'class="form-row review-actions"' not in page  # approve/reject moved up
    # Slider tools (no number spinners for trim/EQ any more).
    assert 'name="edit_gate_threshold"' in page
    assert 'name="edit_noise_nr"' in page
    assert 'name="edit_speed"' in page
    assert 'name="edit_hp_freq"' in page
    assert "data-preset-select" in page  # presets live in the header dropdown
    assert 'value="save"' in page  # ...with a save-current-as-preset entry
    assert "data-preset-reset" in page  # thin Reset button beside the dropdown
    assert "data-zoom-in" in page and "data-zoom-out" in page
    # Compact bottom row: Fades + Dynamics only (2 per card x 2 stacked cards).
    assert page.count("tool-group bottom-card") >= 2
    assert 'id="cmd-' in page  # trigger word sits compactly in the EQ panel
    assert "trigger-ctl" in page
    assert 'type="number" id="trimstart' not in page
    assert 'type="number" id="eqlow' not in page


# ---------------------------------------------------------------------------
# Send approved back to the review queue
# ---------------------------------------------------------------------------
def test_return_to_pending_resyncs_spreadsheet_and_index(data_dir):
    from app.config import set_settings
    from app.processing import get_submission, return_to_pending, review

    set_settings({"spreadsheet_backend": "csv", "csv_path": "sounds.csv"})
    row = _sync_row("boomerang1", submitter="fan9")
    approved = review(row["id"], "approve", "", "admin")
    assert approved["status"] == "approved"

    csv_file = os.path.join(str(data_dir), "sounds.csv")
    idx_file = os.path.join(str(data_dir), "bot_index", "sounds.json")
    with open(csv_file, encoding="utf-8-sig") as fh:
        rev_line = [ln for ln in fh if "boomerang1" in ln][0]
    assert ",approved," in rev_line
    with open(idx_file, encoding="utf-8") as fh:
        assert "boomerang1" in fh.read()

    back = return_to_pending(row["id"])
    assert back["status"] == "pending"
    assert back["reviewed_at"] is None
    assert back["reviewed_by"] is None
    assert get_submission(row["id"])["status"] == "pending"

    # Spreadsheet regenerated with the row back at pending...
    with open(csv_file, encoding="utf-8-sig") as fh:
        pend_line = [ln for ln in fh if "boomerang1" in ln][0]
    assert ",pending," in pend_line
    # ...and the approved-only bot index no longer lists it.
    with open(idx_file, encoding="utf-8") as fh:
        assert "boomerang1" not in fh.read()


def test_return_to_pending_refuses_non_approved(data_dir):
    from app.processing import return_to_pending

    row = _sync_row("notapproved")
    with pytest.raises(ValueError):
        return_to_pending(row["id"])  # still pending


def test_return_to_queue_route_from_all_submissions(data_dir):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.processing import get_submission, review

    row = _sync_row("sendback1", submitter="fan7")
    review(row["id"], "approve", "", "admin")
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        all_page = client.get("/admin/submissions")
        assert 'action="/admin/return-to-queue"' in all_page.text
        assert "Send back to review" in all_page.text
        resp = client.post("/admin/return-to-queue", data={
            "csrf": _csrf_from(all_page.text), "submission_id": row["id"]})
        assert resp.status_code == 303
        assert "sent+back+to+the+review+queue" in resp.headers.get("location", "")
        assert get_submission(row["id"])["status"] == "pending"
        # Second send-back now refuses (no longer approved) with an error.
        resp2 = client.post("/admin/return-to-queue", data={
            "csrf": _csrf_from(all_page.text), "submission_id": row["id"]})
        assert resp2.status_code == 303
        assert "err=" in resp2.headers.get("location", "")
        assert get_submission(row["id"])["status"] == "pending"



def test_errors_box_in_top_split_with_standalone_fallback(data_dir):
    """Processing errors live in the errors box in the right column
    of the review card while one is on screen, and fall back to a
    compact standalone card when the queue is empty."""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.processing import process_submission, review

    pending_row = _sync_row("rackpending")
    bad = process_submission(name="brokensound", submitter="fan", description="d",
                             visibility="public", filename="bad.mp3",
                             data=b"definitely not audio", background=False)
    assert bad["status"] == "error"
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin").text
        assert 'class="tool-group errors-box"' in page
        assert 'id="retry-form-' in page  # rack buttons link to hidden forms
        assert "errors-card" not in page  # no duplicate standalone card
        assert "brokensound" in page
        # Empty the queue: the compact standalone card takes over.
        review(pending_row["id"], "approve", "", "admin")
        page2 = client.get("/admin").text
        assert "errors-card" in page2
        assert "errors-box" not in page2


def test_queue_counts_live_in_sidebar(data_dir):
    """The Pending/Approved/Rejected/Errors counts are a permanent
    sidebar block on every admin page, not a dashboard-only row."""
    from fastapi.testclient import TestClient

    from app.main import app

    _sync_row("sidebarstats")
    with TestClient(app, follow_redirects=False) as client:
        _admin_login(client)
        page = client.get("/admin").text
        assert "side-stats-grid" in page
        assert "stat stat-pending side-stat" in page
        assert '<section class="stats"' not in page  # dashboard row removed
        settings = client.get("/admin/settings").text
        assert "side-stats-grid" in settings  # permanent across admin pages
