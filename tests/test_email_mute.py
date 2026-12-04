"""EMAIL_MUTED_RECIPIENTS: a muted address gets no mail from any job, except
sign-in/account mail and deliberate test sends (Ford, 2026-12-03)."""
from __future__ import annotations

import pytest

from api import notify


@pytest.fixture()
def sent(monkeypatch):
    calls: list[dict] = []

    def fake_raw(**kw):
        calls.append(kw)
        return True

    monkeypatch.setattr(notify, "_send_via_resend_raw", fake_raw)
    from api import email_archive
    monkeypatch.setattr(email_archive, "record", lambda **kw: None)
    monkeypatch.setenv("EMAIL_MUTED_RECIPIENTS", "ford.genereaux@gmail.com")
    return calls


def _send(**kw):
    kw.setdefault("subject", "Fleet digest")
    kw.setdefault("html", "<p>x</p>")
    return notify._send_via_resend(product="array_operator", **kw)


def test_fully_muted_send_is_skipped_and_reported_delivered(sent):
    assert _send(to="Ford.Genereaux+norwich@gmail.com") is True
    assert sent == []
    assert notify._send_outcome.get() == "muted"
    assert notify.last_resend_id() is None


def test_dotless_and_display_name_forms_match(sent):
    assert _send(to=["Ford <fordgenereaux@googlemail.com>"]) is True
    assert sent == []


def test_other_recipients_still_get_it(sent):
    assert _send(to=["fordgenereaux@gmail.com", "owner@example.org"],
                 bcc="ford.genereaux@gmail.com", cc=["ops@example.org"]) is True
    assert len(sent) == 1
    assert sent[0]["to"] == "owner@example.org"
    assert sent[0]["cc"] == ["ops@example.org"]
    assert sent[0]["bcc"] is None


def test_copied_recipient_is_promoted_when_main_recipient_is_muted(sent):
    _send(to="ford.genereaux@gmail.com", cc="client@example.org")
    assert sent[0]["to"] == "client@example.org"
    assert sent[0]["cc"] is None


def test_comma_string_recipient_list_is_filtered(sent):
    _send(to="ford.genereaux@gmail.com, client@example.org")
    assert sent[0]["to"] == "client@example.org"


def test_a_different_gmail_account_is_not_muted(sent):
    _send(to="ford.genereaux1@gmail.com")
    assert sent[0]["to"] == "ford.genereaux1@gmail.com"


@pytest.mark.parametrize("filename,func", [
    ("account.py", "issue_magic_link"),
    ("account.py", "update_email"),
    ("app.py", "test_email"),
    ("array_owners.py", "test_alert_settings"),
])
def test_sign_in_and_test_sends_are_never_muted(sent, filename, func):
    src = (f"def {func}(send):\n"
           f"    return send(to='ford.genereaux@gmail.com', subject='Sign in',"
           f" html='<a>link</a>', product='array_operator')\n")
    ns: dict = {}
    exec(compile(src, f"/app/api/{filename}", "exec"), ns)
    assert ns[func](notify._send_via_resend) is True
    assert len(sent) == 1
    assert sent[0]["to"] == "ford.genereaux@gmail.com"


def test_no_mute_configured_changes_nothing(sent, monkeypatch):
    monkeypatch.delenv("EMAIL_MUTED_RECIPIENTS", raising=False)
    _send(to="ford.genereaux@gmail.com", bcc=["x@example.org"])
    assert sent[0]["to"] == "ford.genereaux@gmail.com"
    assert sent[0]["bcc"] == ["x@example.org"]
